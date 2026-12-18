from __future__ import annotations

from dataclasses import replace
import inspect

from .default import DefaultDeliveryAdapter
from .media_transport import (
    MediaEncoding,
    apply_memo,
    media_kind,
    media_size_bytes,
    size_bucket,
)
from .outcomes import SendAttempt, SendOutcome
from .sender_transport import _build_media_segment, _log_transport, transport_status

try:
    from ..shared.push_control import before_platform_send
except ImportError:
    from shared.push_control import before_platform_send

try:
    from ..shared import safe_call
    from ..shared.delivery_trace import record_recovery, record_warning
    from ..shared.observability import safe_block_log
except ImportError:
    from shared import safe_call
    from shared.delivery_trace import record_recovery, record_warning
    from shared.observability import safe_block_log


class OneBotDeliveryAdapter(DefaultDeliveryAdapter):
    name = "onebot"

    @property
    def supports_merged_forward(self) -> bool:
        return True

    @property
    def should_split_direct_videos(self) -> bool:
        return True

    @property
    def should_split_direct_images(self) -> bool:
        return True

    def media_transport_ladder(self, media, **kwargs) -> tuple[str, ...]:
        """OneBot is the one adapter that hands a path to a separate process.

        NapCat / LLOneBot / Lagrange may run in another container or on another
        host, where ``file:///`` is unreadable. Fall back to other wire encodings
        before the lossy content degradation gets a chance to drop the media.
        """
        policy = getattr(self.sender, "transport_policy", None)
        if policy is None:
            return super().media_transport_ladder(media, **kwargs)
        ladder = policy.ladder_for(media, **kwargs)
        if policy.config.mode != "path_only":
            if kwargs.get("allow_base64", True) and MediaEncoding.BASE64 not in ladder:
                size = media_size_bytes(media)
                reason = (
                    "over_limit"
                    if size and size > policy.config.base64_max_bytes
                    else "unavailable"
                )
                _log_transport(
                    media_kind(media),
                    "base64",
                    size_bucket(size),
                    reason,
                    "encoding policy",
                )
            if (
                policy.config.url_fallback
                and getattr(media, "url", "")
                and MediaEncoding.URL not in ladder
            ):
                _log_transport(
                    media_kind(media),
                    "url",
                    "unknown",
                    "not_allowed",
                    "encoding policy",
                )
        return ladder

    def _event_call_action(self, event):
        client = getattr(event, "bot", None)
        if hasattr(client, "api") and hasattr(client.api, "call_action"):
            return client.api.call_action
        if hasattr(client, "call_action"):
            return client.call_action
        return self.profile.call_action

    async def send_event_forward(self, event, raw_nodes: list[dict]) -> bool:
        call_action = self._event_call_action(event)
        if call_action is None:
            return False

        group_id = safe_call(event, "get_group_id")
        if group_id:
            await self.call_forward_action(
                call_action,
                "send_group_forward_msg",
                {"group_id": int(group_id)},
                raw_nodes,
            )
            return True

        user_id = safe_call(event, "get_sender_id")
        if user_id:
            await self.call_forward_action(
                call_action,
                "send_private_forward_msg",
                {"user_id": int(user_id)},
                raw_nodes,
            )
            return True

        return False

    async def send_event_media_segment(
        self, event, segment: dict | list[dict], label: str
    ):
        """Send media segments, optionally with text, through a raw OneBot action.

        Going around AstrBot's component chain is what gives the transport layer
        control over the ``file`` value. Without ``call_action`` we return ``None``
        so the caller falls back to the unchanged component path.
        """
        call_action = self._event_call_action(event)
        if call_action is None:
            return None

        group_id = safe_call(event, "get_group_id")
        if group_id:
            action = "send_group_msg"
            payload = {"group_id": int(group_id)}
            target = str(group_id)
        else:
            user_id = safe_call(event, "get_sender_id")
            if not user_id:
                return None
            action = "send_private_msg"
            payload = {"user_id": int(user_id)}
            target = str(user_id)

        return await self._call_message_action(
            call_action, action, payload, segment, label, target
        )

    async def send_umo_media_segment(
        self, context, umo: str, segment: dict | list[dict], label: str
    ):
        call_action = self.sender._onebot_call_action_for_umo(context, umo)
        if call_action is None:
            return None

        message_type, session_id = self.onebot_target_from_umo(umo)
        if not session_id:
            return None

        action = "send_group_msg"
        payload = {"group_id": session_id}
        if message_type in {"private", "friend", "friendmessage", "privatemessage"}:
            action = "send_private_msg"
            payload = {"user_id": session_id}

        return await self._call_message_action(
            call_action, action, payload, segment, label, umo
        )

    async def _call_message_action(
        self,
        call_action,
        action: str,
        payload: dict,
        segment: dict | list[dict],
        label: str,
        target: str,
    ) -> SendAttempt:
        try:
            await before_platform_send()
            await call_action(
                action,
                **payload,
                message=segment if isinstance(segment, list) else [segment],
            )
        except Exception as exc:
            return self.sender._send_exception_attempt(exc, label, target)
        return SendAttempt(success=True)

    async def send_umo_forward(
        self,
        context,
        umo: str,
        raw_nodes: list[dict],
        label: str,
    ) -> SendAttempt:
        call_action = self.sender._onebot_call_action_for_umo(context, umo)
        if call_action is None:
            return SendAttempt(
                success=False,
                retryable=True,
                error="OneBot call_action unavailable for proactive merged forward",
            )

        message_type, session_id = self.onebot_target_from_umo(umo)
        if not session_id:
            return SendAttempt(
                success=False,
                retryable=True,
                error=f"invalid OneBot target UMO: {umo}",
            )

        action = "send_group_forward_msg"
        base_payload = {"group_id": session_id}
        if message_type in {"private", "friend", "friendmessage", "privatemessage"}:
            action = "send_private_forward_msg"
            base_payload = {"user_id": session_id}

        try:
            await self.call_forward_action(
                call_action,
                action,
                base_payload,
                raw_nodes,
            )
        except Exception as exc:
            return self.sender._send_exception_attempt(exc, label, umo)

        return SendAttempt(success=True)

    @staticmethod
    def onebot_target_from_umo(umo: str) -> tuple[str, int | str]:
        parts = str(umo or "").split(":", 2)
        message_type = parts[1].strip().lower() if len(parts) >= 2 else ""
        raw_session_id = parts[2].strip() if len(parts) >= 3 else ""
        try:
            session_id: int | str = int(raw_session_id)
        except (TypeError, ValueError):
            session_id = raw_session_id
        return message_type, session_id

    @staticmethod
    async def call_forward_action(
        call_action,
        action: str,
        base_payload: dict,
        raw_nodes: list[dict],
    ) -> None:
        # Validate the callable's arguments before counting a submission.
        try:
            signature = inspect.signature(call_action)
        except (TypeError, ValueError):
            signature = None

        first_error = None
        for parameter in ("messages", "message"):
            payload = {**base_payload, parameter: raw_nodes}
            try:
                if signature is not None:
                    signature.bind(action, **payload)
            except TypeError:
                if parameter == "messages":
                    continue
                if first_error is not None:
                    raise first_error from None
                raise

            await before_platform_send()
            try:
                await call_action(action, **payload)
                return
            except TypeError as exc:
                if parameter == "message":
                    raise
                first_error = exc

    async def _send_split_direct_videos_event(
        self, event, username, instance, tweets, **options
    ) -> bool:
        async def send_chain(components, label):
            return await self.sender._send_event_chain(
                event, self._message_chain(components), label
            )

        async def send_segments(segments, label):
            return await self.send_event_media_segment(event, segments, label)

        async def send_video(media, component, label):
            return await self._send_event_media_item(
                event,
                media,
                component_send=self._event_component_sender(
                    self.sender, event, component, label
                ),
                label=label,
            )

        async def fallback(tweet, kwargs):
            accepted = await super(
                OneBotDeliveryAdapter, self
            )._send_split_direct_videos_event(
                event, username, instance, [tweet], **kwargs
            )
            return SendOutcome(success=accepted)

        outcome = await self._send_direct_tweets(
            username,
            instance,
            tweets,
            options,
            send_chain,
            send_segments,
            send_video,
            fallback,
            event_mode=True,
        )
        return outcome.success

    async def _send_split_direct_videos_to_umo(
        self, context, umo, username, instance, tweets, **options
    ) -> SendOutcome:
        async def send_chain(components, label):
            return await self.sender._send_context_message(
                context, umo, self._message_chain(components), label
            )

        async def send_segments(segments, label):
            return await self.send_umo_media_segment(context, umo, segments, label)

        async def send_video(media, component, label):
            return await self._send_umo_media_item(
                context,
                umo,
                media,
                component_send=self._umo_component_sender(
                    self.sender, context, umo, component, label
                ),
                label=label,
            )

        async def fallback(tweet, kwargs):
            return await super(
                OneBotDeliveryAdapter, self
            )._send_split_direct_videos_to_umo(
                context, umo, username, instance, [tweet], **kwargs
            )

        return await self._send_direct_tweets(
            username,
            instance,
            tweets,
            options,
            send_chain,
            send_segments,
            send_video,
            fallback,
        )

    async def _send_direct_image_body(
        self, components, image_items, send_chain, send_segments
    ) -> SendAttempt:
        if not image_items:
            return (
                await send_chain(components, "OneBot direct tweet text")
                if components
                else SendAttempt(success=True)
            )

        # Each image keeps its own size/URL policy and encoding memo. Rebuild the
        # whole message on retry so text and all images stay together.
        memo = getattr(self.sender, "transport_memo", None)
        platform_id = self.profile.platform_id
        ladders = []
        preferred = memo.preferred(platform_id, "image") if memo else ""
        for media, _component in image_items:
            ladder = self.media_transport_ladder(media, allow_skip=False)
            ladders.append(apply_memo(ladder, preferred))
        if (
            preferred
            and preferred != "path"
            and any(row[0] == preferred for row in ladders)
        ):
            _log_transport("image", preferred, "batch", "preferred", "direct images")
        last = SendAttempt(
            success=False, retryable=True, error="no usable image encoding"
        )
        mixed_components = components + [component for _media, component in image_items]
        attempted = []
        for step in range(max(map(len, ladders))):
            encodings = [ladder[min(step, len(ladder) - 1)] for ladder in ladders]
            encoding_name = encodings[0] if len(set(encodings)) == 1 else "mixed"
            segments = [self.sender.renderer.raw_text(c.text) for c in components]
            for (media, _component), encoding in zip(image_items, encodings):
                segment = await _build_media_segment(media, encoding)
                if segment is None:
                    _log_transport(
                        "image", encoding, "batch", "unavailable", "direct images"
                    )
                    break
                segments.append(segment)
            else:
                attempt = await send_segments(
                    segments, "OneBot direct tweet with images"
                )
                if attempt is None:
                    # No raw action: AstrBot supports a mixed Plain/Image chain.
                    result = await send_chain(
                        mixed_components, "OneBot direct tweet with images"
                    )
                    _log_transport(
                        "image",
                        "component",
                        "batch",
                        transport_status(result),
                        "direct images",
                    )
                    return result
                attempted.append(encoding_name)
                _log_transport(
                    "image",
                    encoding_name,
                    "batch",
                    transport_status(attempt),
                    "direct images",
                )
                if attempt.success:
                    record_recovery(attempted)
                    if memo is not None and len(set(encodings)) == 1:
                        memo.record_success(platform_id, "image", encodings[0])
                    return attempt
                if memo is not None:
                    memo.forget(platform_id, "image")
                if attempt.uncertain or attempt.rejected or not attempt.retryable:
                    return attempt
                last = attempt
        return last

    async def _send_direct_tweets(
        self,
        username,
        instance,
        tweets,
        options,
        send_chain,
        send_segments,
        send_video,
        fallback,
        *,
        event_mode=False,
    ) -> SendOutcome:
        renderer = self.sender.renderer
        result = SendOutcome(success=True)
        delivered_ids: list[str] = []
        media_only = options.get("media_only", False)
        for offset, tweet in enumerate(tweets):
            kwargs = dict(options)
            kwargs["tweet_start_index"] = options.get("tweet_start_index", 1) + offset
            if offset:
                for key in ("notices", "header_text", "group_label", "batch_summary"):
                    kwargs.pop(key, None)
            render_options = dict(kwargs)
            render_options["start_index"] = render_options.pop("tweet_start_index")
            components = renderer.build_direct_components(
                username,
                instance,
                [tweet],
                include_images=False,
                include_videos=False,
                **render_options,
            )
            image_items = renderer.build_direct_image_items([tweet])
            body = await self._send_direct_image_body(
                components, image_items, send_chain, send_segments
            )
            if not (body.success or body.uncertain):
                if body.rejected and image_items:
                    # A content rejection must not resend the same image bytes.
                    if media_only:
                        outcome = SendOutcome(success=False)
                    else:
                        text_tweet = replace(
                            tweet, media=[m for m in tweet.media if not m.is_image]
                        )
                        outcome = await fallback(text_tweet, kwargs)
                        notice = renderer.build_image_send_failed_notice_components(
                            [tweet],
                            rejected=True,
                            omit_status_url=options.get("omit_status_url", True),
                        )
                        if notice:
                            await send_chain(
                                notice, "OneBot direct image rejected notice"
                            )
                    record_warning("图片被拒收")
                    fallback_error = outcome.delivery_error or outcome.error
                    outcome.error = outcome.delivery_error = (
                        f"{fallback_error}; image rejected: {body.error}"
                        if fallback_error
                        else body.error
                    )
                    outcome.delivery_status = (
                        "partial_failed" if outcome.success else "failed"
                    )
                elif body.retryable:
                    # Different payload: split text/images only after transport
                    # retries have finished, never after uncertain delivery.
                    outcome = await fallback(tweet, kwargs)
                else:
                    outcome = SendOutcome(
                        success=False,
                        error=body.error,
                        delivery_status="failed",
                        delivery_error=body.error,
                    )
            else:
                outcome = SendOutcome(success=True, warning=body.warning)
                videos = renderer.build_direct_video_items([tweet])
                if media_only and not (image_items or videos):
                    outcome.success = False
                    outcome.delivery_status = "failed"
                for media, component in videos:
                    video = (
                        await send_video(media, component, "OneBot direct video")
                    ).attempt
                    if video.success or video.uncertain:
                        outcome.warning = outcome.warning or video.warning
                        continue
                    outcome.success = not media_only and (
                        not event_mode or video.retryable
                    )
                    record_warning("视频未送达")
                    safe_block_log("warning", "[NitterTweets] 直发视频未送达")
                    outcome.error = outcome.delivery_error = video.error
                    outcome.delivery_status = "partial_failed"
                    if not media_only and outcome.success:
                        notice = renderer.build_video_omitted_notice_components([tweet])
                        if notice:
                            notice_attempt = await send_chain(
                                notice, "OneBot direct video omitted notice"
                            )
                            outcome.warning = outcome.warning or notice_attempt.warning
                            if event_mode:
                                outcome.success = (
                                    notice_attempt.success or notice_attempt.uncertain
                                )
                    break
            for field in ("error", "delivery_error"):
                errors = (getattr(outcome, field), getattr(result, field))
                setattr(result, field, "; ".join(dict.fromkeys(filter(None, errors))))
            result.warning = result.warning or outcome.warning
            if outcome.delivery_status != "success":
                result.delivery_status = outcome.delivery_status
            if not outcome.success:
                if delivered_ids:
                    result.delivery_status = "partial_failed"
                    result.delivered_status_ids = tuple(dict.fromkeys(delivered_ids))
                result.success = False
                return result
            status_id = str(getattr(tweet, "status_id", "") or "")
            if status_id:
                delivered_ids.append(status_id)
        return result
