from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from itertools import count
from typing import Any

try:
    from ..shared.delivery_trace import delivery_reason
    from ..shared.observability import safe_block_log
    from ..shared.push_control import before_platform_send, wait_before_platform_retry
except ImportError:
    from shared.delivery_trace import delivery_reason
    from shared.observability import safe_block_log
    from shared.push_control import before_platform_send, wait_before_platform_retry

try:
    from astrbot.api.all import MessageChain
except ImportError:
    from astrbot.api.event import MessageChain

try:
    from astrbot.api.message_components import Plain
except ImportError:
    from astrbot.core.message.components import Plain

from .default import DefaultDeliveryAdapter
from .outcomes import SendAttempt, SendOutcome
from .qq_official_support import (
    MARKDOWN_NOT_ALLOWED_CODES,
    MARKDOWN_NOT_ALLOWED_ERROR,
    MARKDOWN_NOT_ALLOWED_ERRORS,
    MAX_MESSAGE_CHARS,
    RATE_LIMIT_CODES,
    RATE_LIMIT_DEFAULT_WAIT_SECONDS,
    RATE_LIMIT_MAX_WAIT_SECONDS,
    RATE_LIMIT_RETRY_PADDING_SECONDS,
    chunk_text_components,
    ensure_group_proactive_scene,
    is_markdown_not_allowed,
    is_plain_component,
    message_type_name,
    official_api,
    plain_chain_text,
    rate_limit_retry_delay,
    rate_limit_wait_seconds,
    recorded_session_scene,
    resolve_direct_sender,
    resolved_session_id,
)


class QQOfficialDeliveryAdapter(DefaultDeliveryAdapter):
    """QQ Official delivery supporting both qq-bot-python-sdk and legacy botpy.

    Although AstrBot >=4.28 supports ``use_markdown_`` on its proactive
    ``send_by_session`` path (and v4.30+ defaults proactive messages to native
    Markdown), AstrBot's session router still depends on in-memory
    ``_session_scene`` / ``_session_last_message_id`` state and falls back to
    raw Markdown text when native Markdown is rejected.

    Sending Markdown UMO text directly through the official SDK client avoids
    cold-start group skips after AstrBot restarts and preserves clean
    plain-text fallback rendering.  Media stays on AstrBot's public
    ``MessageChain`` path (with group scene warm-up when safe) so QQ Official
    reuses AstrBot's inline and chunked uploads while keeping Markdown and
    media in separate messages.
    """

    name = "qq_official"
    MARKDOWN_NOT_ALLOWED_ERROR = MARKDOWN_NOT_ALLOWED_ERROR
    MARKDOWN_NOT_ALLOWED_ERRORS = MARKDOWN_NOT_ALLOWED_ERRORS
    MARKDOWN_NOT_ALLOWED_CODES = MARKDOWN_NOT_ALLOWED_CODES
    RATE_LIMIT_CODES = RATE_LIMIT_CODES
    RATE_LIMIT_DEFAULT_WAIT_SECONDS = RATE_LIMIT_DEFAULT_WAIT_SECONDS
    RATE_LIMIT_MAX_WAIT_SECONDS = RATE_LIMIT_MAX_WAIT_SECONDS
    RATE_LIMIT_RETRY_PADDING_SECONDS = RATE_LIMIT_RETRY_PADDING_SECONDS
    MAX_MESSAGE_CHARS = MAX_MESSAGE_CHARS
    _msg_seq = count(1)

    _official_api = staticmethod(official_api)
    _is_markdown_not_allowed = staticmethod(is_markdown_not_allowed)
    rate_limit_retry_delay = staticmethod(rate_limit_retry_delay)
    _is_plain_component = staticmethod(is_plain_component)
    _plain_chain_text = staticmethod(plain_chain_text)

    @staticmethod
    def _message_chain(
        components,
        *,
        link_style: str = "plain",
        plain_text: str | None = None,
    ) -> MessageChain:
        chain = MessageChain(components)
        use_markdown = link_style == "qq_official_md"
        if hasattr(chain, "use_markdown"):
            chain.use_markdown(use_markdown)
        else:
            # Keep compatibility with lightweight AstrBot MessageChain
            # implementations used by older runtimes and tests.
            chain.use_markdown_ = use_markdown
        if plain_text is not None:
            chain._qq_official_plain_text = plain_text
        return chain

    @staticmethod
    def _has_attached_media(sender: Any, tweets: list) -> bool:
        for tweet in tweets:
            for media in getattr(tweet, "media", ()) or ():
                if not getattr(media, "path", None):
                    continue
                if getattr(media, "is_image", False) and sender.send_image_attachments:
                    return True
                if getattr(media, "is_video", False) and sender.send_video_attachments:
                    return True
        return False

    @staticmethod
    def _event_link_style(link_style: str) -> str:
        if link_style in {"plain", "qq_official_md"}:
            return "qq_official_md"
        return "plain"

    @classmethod
    def _chunk_text_components(
        cls,
        md_components: list,
        plain_components: list | None = None,
        plain_fallback: str | None = None,
    ) -> list[tuple[list, str | None]]:
        return chunk_text_components(
            md_components,
            plain_components=plain_components,
            plain_fallback=plain_fallback,
            limit=cls.MAX_MESSAGE_CHARS,
        )

    @classmethod
    def _rate_limit_stop_attempt(
        cls, exc: Exception, delay: float, *, repeated: bool
    ) -> SendAttempt:
        if repeated:
            warning = f"QQ 官方限流仍未解除，需等待 {delay:g} 秒，已跳过降级重试。"
            log_prefix = "[NitterTweets] QQ 官方限流仍未解除，跳过降级重试"
        else:
            warning = f"QQ 官方限流，需等待 {delay:g} 秒，已跳过降级重试。"
            log_prefix = "[NitterTweets] QQ 官方限流等待过长，跳过降级重试"
        safe_block_log(
            "warning",
            f"{log_prefix}: retry_after={delay:g}s, error={delivery_reason(exc)}",
        )
        return SendAttempt(
            success=False,
            retryable=False,
            error=str(exc),
            warning=warning,
        )

    async def _wait_for_rate_limit(
        self, exc: Exception
    ) -> tuple[SendAttempt | None, bool]:
        """Handle a single rate-limit backoff; returns ``(stop_attempt, did_wait)``."""

        delay = self.rate_limit_retry_delay(exc)
        if delay is None:
            return None, False
        if delay > self.RATE_LIMIT_MAX_WAIT_SECONDS:
            return self._rate_limit_stop_attempt(exc, delay, repeated=False), False

        wait_seconds = rate_limit_wait_seconds(
            exc,
            delay,
            max_wait=self.RATE_LIMIT_MAX_WAIT_SECONDS,
            padding=self.RATE_LIMIT_RETRY_PADDING_SECONDS,
        )
        safe_block_log(
            "info",
            f"[NitterTweets] QQ 官方限流，等待后重试同一条消息: retry_after={delay:g}s, wait={wait_seconds:g}s",
        )
        await wait_before_platform_retry(wait_seconds, asyncio.sleep)
        return None, True

    async def retry_after_flood_control(
        self,
        send_call,
        label: str,
        target: str,
        exc: Exception,
    ) -> SendAttempt | None:
        stop_attempt, did_wait = await self._wait_for_rate_limit(exc)
        if stop_attempt is not None:
            return stop_attempt
        if not did_wait:
            return None

        try:
            sent = await send_call()
        except Exception as retry_exc:
            retry_delay = self.rate_limit_retry_delay(retry_exc)
            if retry_delay is not None:
                return self._rate_limit_stop_attempt(
                    retry_exc, retry_delay, repeated=True
                )
            return self.sender._send_exception_attempt(retry_exc, label, target)

        if sent is False:
            error = "未找到目标平台或平台不支持主动发送"
            safe_block_log(
                "warning",
                f"[NitterTweets] QQ 官方发送失败: error={delivery_reason(error)}",
            )
            return SendAttempt(success=False, retryable=True, error=error)
        return SendAttempt(success=True)

    @staticmethod
    def _direct_result_attempt(result: Any) -> SendAttempt:
        if result is None or result is False:
            return SendAttempt(
                success=False,
                retryable=True,
                error="QQ Official API 返回空响应",
            )
        return SendAttempt(success=True)

    async def _send_direct_attempt(
        self,
        send_call: Callable[[], Awaitable[Any]],
        label: str,
        umo: str,
        *,
        fallback_call: Callable[[], Awaitable[Any]] | None = None,
        rate_limit_used: bool = False,
    ) -> SendAttempt:
        """Execute a direct official API call with Markdown fallback and single 429 retry."""

        try:
            return self._direct_result_attempt(await send_call())
        except Exception as exc:
            if fallback_call is not None and self._is_markdown_not_allowed(exc):
                return await self._send_direct_attempt(
                    fallback_call,
                    f"{label} plain fallback",
                    umo,
                    fallback_call=None,
                    rate_limit_used=rate_limit_used,
                )

            delay = self.rate_limit_retry_delay(exc)
            if delay is None:
                return self.sender._send_exception_attempt(exc, label, umo)
            if rate_limit_used:
                return self._rate_limit_stop_attempt(exc, delay, repeated=True)

            stop_attempt, did_wait = await self._wait_for_rate_limit(exc)
            if stop_attempt is not None:
                return stop_attempt
            if not did_wait:
                return self.sender._send_exception_attempt(exc, label, umo)

            return await self._send_direct_attempt(
                send_call,
                label,
                umo,
                fallback_call=fallback_call,
                rate_limit_used=True,
            )

    async def send_context_chain(
        self,
        context,
        umo: str,
        chain: MessageChain,
        label: str,
    ) -> SendAttempt | None:
        """Send a Markdown-only UMO chain through the official message API.

        Plain and media chains return ``None`` so ``TweetSender`` keeps using
        AstrBot's normal path. Guild channels recorded as ``channel`` / ``dm``
        also delegate to AstrBot. Markdown text falls back to AstrBot's plain
        path when no official client is available.
        """

        if getattr(chain, "use_markdown_", None) is not True:
            return None

        text = self._plain_chain_text(chain)
        message_type = message_type_name(self.profile)
        if message_type not in {"groupmessage", "friendmessage"}:
            return None

        session_id = resolved_session_id(self.profile, message_type)
        if not text or not session_id:
            return None

        if recorded_session_scene(self.profile, session_id) in {"channel", "dm"}:
            return None

        plain_text = str(getattr(chain, "_qq_official_plain_text", "") or text)
        resolved_sender = resolve_direct_sender(self.profile, message_type)
        if resolved_sender is None:
            return await self._send_plain_context_fallback(
                context,
                umo,
                chain,
                label,
                plain_text=plain_text,
            )

        mode, method, target_key = resolved_sender

        async def send_payload(*, markdown: bool):
            seq = next(self._msg_seq)
            await before_platform_send()
            if mode == "sdk":
                if markdown:
                    return await method(
                        session_id,
                        msg_type=2,
                        msg_seq=seq,
                        markdown={"content": text},
                    )
                return await method(
                    session_id,
                    content=plain_text,
                    msg_type=0,
                    msg_seq=seq,
                )

            payload: dict[str, Any] = {
                target_key: session_id,
                "msg_type": 2 if markdown else 0,
                "msg_seq": seq,
            }
            if markdown:
                payload["markdown"] = {"content": text}
            else:
                payload["content"] = plain_text
            return await method(**payload)

        attempt = await self._send_direct_attempt(
            lambda: send_payload(markdown=True),
            label,
            umo,
            fallback_call=lambda: send_payload(markdown=False),
        )
        if attempt.success and message_type == "groupmessage":
            ensure_group_proactive_scene(self.profile, confirmed_group=True)
        return attempt

    async def _send_plain_context_fallback(
        self,
        context,
        umo: str,
        chain: MessageChain,
        label: str,
        *,
        plain_text: str | None = None,
    ) -> SendAttempt:
        """Use AstrBot's public path without leaking Markdown markers."""

        ensure_group_proactive_scene(self.profile, confirmed_group=False)
        plain_chain = self._message_chain(
            [Plain(plain_text or self._plain_chain_text(chain) or "")],
            link_style="plain",
        )

        async def send_plain():
            await before_platform_send()
            return await context.send_message(umo, plain_chain)

        try:
            sent = await send_plain()
        except Exception as exc:
            flood_attempt = await self.sender._adapter_flood_control_attempt(
                self,
                send_plain,
                label,
                umo,
                exc,
            )
            if flood_attempt is not None:
                return flood_attempt
            return self.sender._send_exception_attempt(exc, label, umo)

        if sent is False:
            return SendAttempt(
                success=False,
                retryable=True,
                error="未找到目标平台或平台不支持主动发送",
            )
        return SendAttempt(success=True)

    async def send_summary_to_umo(
        self,
        context,
        umo: str,
        summary: str,
    ) -> SendOutcome:
        text = summary.strip()
        if not text:
            return SendOutcome(success=True)
        markdown_renderer = getattr(
            self.sender.renderer,
            "qq_official_markdown_text",
            None,
        )
        markdown_text = markdown_renderer(text) if callable(markdown_renderer) else text
        chunks = self._chunk_text_components(
            [Plain(markdown_text)],
            plain_fallback=text,
        )
        warnings: list[str] = []
        last_attempt = SendAttempt(success=True)
        for offset, (chunk_components, chunk_plain) in enumerate(chunks, start=1):
            label = (
                "scheduled summary"
                if len(chunks) == 1
                else f"scheduled summary part {offset}/{len(chunks)}"
            )
            last_attempt = await self.sender._send_context_message(
                context,
                umo,
                self._message_chain(
                    chunk_components,
                    link_style="qq_official_md",
                    plain_text=chunk_plain,
                ),
                label,
            )
            if last_attempt.warning:
                warnings.append(last_attempt.warning)
            if not (last_attempt.success or last_attempt.uncertain):
                return SendOutcome(
                    success=False,
                    error=last_attempt.error,
                    warning="\n".join(warnings),
                )
        return SendOutcome(
            success=True,
            error=last_attempt.error,
            warning="\n".join(warnings),
        )

    async def send_event(
        self,
        event,
        username: str,
        instance: str,
        tweets: list,
        notices: list[str] | None = None,
        header_text: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> bool:
        sender = self.sender
        effective_link_style = self._event_link_style(link_style)
        text_components = sender.renderer.build_direct_components(
            username,
            instance,
            tweets,
            start_index=tweet_start_index,
            include_videos=False,
            include_images=False,
            notices=notices,
            header_text=header_text,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=effective_link_style,
        )
        text_chunks = self._chunk_text_components(text_components)

        if not self._has_attached_media(sender, tweets):
            if len(text_chunks) <= 1:
                return await super().send_event(
                    event,
                    username,
                    instance,
                    tweets,
                    notices=notices,
                    header_text=header_text,
                    tweet_start_index=tweet_start_index,
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=effective_link_style,
                )
            for offset, (chunk_components, _chunk_plain) in enumerate(
                text_chunks, start=1
            ):
                attempt = await self._send_event_chain_with_retry(
                    event,
                    chunk_components,
                    f"QQ Official manual text {offset}/{len(text_chunks)}",
                    link_style=effective_link_style,
                )
                if not (attempt.success or attempt.uncertain):
                    return False
                if attempt.uncertain:
                    return True
            return True

        image_components = sender.renderer.build_direct_image_components(tweets)
        video_components = (
            sender.renderer.build_direct_video_components(tweets)
            if sender.send_video_attachments
            else []
        )

        async def send_chain(
            components,
            label: str,
            _plain_text: str | None = None,
        ) -> SendAttempt:
            return await self._send_event_chain_with_retry(
                event,
                components,
                label,
                link_style=effective_link_style,
            )

        async def send_component(component, label: str) -> SendAttempt:
            return await self._send_event_component_with_retry(
                sender,
                event,
                component,
                label,
                link_style="plain",
            )

        (
            text_delivered,
            media_delivered,
            _error,
            _warning,
        ) = await self._send_media_parts(
            send_chain=send_chain,
            send_component=send_component,
            text_chunks=text_chunks,
            image_components=image_components,
            video_components=video_components,
            tweets=tweets,
            media_only=media_only,
            label_prefix="QQ Official manual",
        )
        return text_delivered and (media_delivered or not media_only)

    async def send_to_umo(
        self,
        context,
        umo: str,
        username: str,
        instance: str,
        tweets: list,
        group_label: str = "",
        header_text: str = "",
        batch_summary: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> SendOutcome:
        sender = self.sender
        effective_link_style = self._event_link_style(link_style)
        text_components = sender.renderer.build_direct_components(
            username,
            instance,
            tweets,
            start_index=tweet_start_index,
            include_videos=False,
            include_images=False,
            group_label=group_label,
            header_text=header_text,
            batch_summary=batch_summary,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=effective_link_style,
        )
        plain_text = sender.renderer.format_plain(
            username,
            instance,
            tweets,
            start_index=tweet_start_index,
            group_label=group_label,
            header_text=header_text,
            batch_summary=batch_summary,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style="plain",
        )
        full_md = "".join(
            str(getattr(c, "text", "") or "")
            for c in text_components
            if self._is_plain_component(c)
        )
        plain_components = (
            sender.renderer.build_direct_components(
                username,
                instance,
                tweets,
                start_index=tweet_start_index,
                include_videos=False,
                include_images=False,
                group_label=group_label,
                header_text=header_text,
                batch_summary=batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style="plain",
            )
            if len(full_md) > self.MAX_MESSAGE_CHARS
            else None
        )
        text_chunks = self._chunk_text_components(
            text_components,
            plain_components=plain_components,
            plain_fallback=plain_text,
        )
        image_components = sender.renderer.build_direct_image_components(tweets)
        video_components = (
            sender.renderer.build_direct_video_components(tweets)
            if sender.send_video_attachments
            else []
        )

        if image_components or video_components:
            # Warm cold-start QQ group scene before media sends (covers
            # media_only + hide_media_text where no text message precedes media).
            ensure_group_proactive_scene(self.profile, confirmed_group=False)

        async def send_chain(
            components,
            label: str,
            chunk_plain_text: str | None = None,
        ) -> SendAttempt:
            return await self._send_context_chain_with_retry(
                context,
                umo,
                components,
                label,
                link_style=effective_link_style,
                plain_text=chunk_plain_text,
            )

        async def send_component(component, label: str) -> SendAttempt:
            return await self._send_context_component_with_retry(
                sender,
                context,
                umo,
                component,
                label,
                link_style="plain",
            )

        text_delivered, media_delivered, error, warning = await self._send_media_parts(
            send_chain=send_chain,
            send_component=send_component,
            text_chunks=text_chunks,
            image_components=image_components,
            video_components=video_components,
            tweets=tweets,
            media_only=media_only,
            label_prefix="QQ Official scheduled",
        )
        delivery_error = error or ""
        media_failed = bool(delivery_error)
        media_delivery_incomplete = media_only and not media_delivered
        success = text_delivered and (media_delivered or not media_only)
        return SendOutcome(
            success=success,
            error=delivery_error,
            warning=warning,
            delivery_status=(
                "partial_failed"
                if media_failed or media_delivery_incomplete
                else "success"
            ),
            delivery_error=delivery_error,
            delivered_status_ids=(
                sender._status_ids_from_tweets(tweets)
                if text_delivered and (not media_only or media_delivered)
                else ()
            ),
        )

    async def _send_event_fallback(
        self,
        event,
        username: str,
        instance: str,
        tweets: list,
        notices: list[str] | None = None,
        header_text: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> bool:
        # Fallback for retryable event send failures using the plugin's clean
        # plain renderer (AstrBot handles Markdown-rejection fallback inline).
        return await super()._send_event_fallback(
            event,
            username,
            instance,
            tweets,
            notices=notices,
            header_text=header_text,
            tweet_start_index=tweet_start_index,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style="plain",
        )

    async def _send_event_chain_with_retry(
        self,
        event,
        components,
        label: str,
        link_style: str = "plain",
    ) -> SendAttempt:
        attempt = await self.sender._send_event_chain(
            event,
            self._message_chain(components, link_style=link_style),
            label,
        )
        if attempt.success or attempt.uncertain or not attempt.retryable:
            return attempt
        return await self.sender._send_event_chain(
            event,
            self._message_chain(components, link_style=link_style),
            label,
        )

    async def _send_context_chain_with_retry(
        self,
        context,
        umo: str,
        components,
        label: str,
        link_style: str = "plain",
        plain_text: str | None = None,
    ) -> SendAttempt:
        attempt = await self.sender._send_context_message(
            context,
            umo,
            self._message_chain(
                components,
                link_style=link_style,
                plain_text=plain_text,
            ),
            label,
        )
        if attempt.success or attempt.uncertain or not attempt.retryable:
            return attempt
        return await self.sender._send_context_message(
            context,
            umo,
            self._message_chain(
                components,
                link_style=link_style,
                plain_text=plain_text,
            ),
            label,
        )

    async def _send_media_parts(
        self,
        *,
        send_chain: Callable[[list, str, str | None], Awaitable[SendAttempt]],
        send_component: Callable[[Any, str], Awaitable[SendAttempt]],
        text_chunks: list[tuple[list, str | None]],
        image_components: list,
        video_components: list,
        tweets: list,
        media_only: bool,
        label_prefix: str,
    ) -> tuple[bool, bool, str, str]:
        """Send the Markdown body chunks first, then each media component separately."""

        text_delivered = False
        image_succeeded = False
        image_failed = False
        video_succeeded = False
        video_failed = False
        errors: list[str] = []
        warnings: list[str] = []

        def collect(attempt: SendAttempt) -> None:
            if attempt.warning:
                warnings.append(attempt.warning)
            if attempt.error:
                errors.append(attempt.error)

        if not text_chunks:
            text_delivered = True
        else:
            for offset, (chunk_components, chunk_plain) in enumerate(
                text_chunks, start=1
            ):
                label = (
                    f"{label_prefix} text"
                    if len(text_chunks) == 1
                    else f"{label_prefix} text {offset}/{len(text_chunks)}"
                )
                text_attempt = await send_chain(chunk_components, label, chunk_plain)
                collect(text_attempt)
                if text_attempt.success:
                    continue
                if text_attempt.uncertain:
                    text_delivered = True
                    if not media_only:
                        return (
                            True,
                            False,
                            errors[-1] if errors else "",
                            "\n".join(warnings),
                        )
                    break
                return (
                    False,
                    False,
                    errors[-1] if errors else "send failed",
                    "\n".join(warnings),
                )
            else:
                text_delivered = True

        for offset, component in enumerate(image_components, start=1):
            attempt = await send_component(
                component,
                f"{label_prefix} image {offset}/{len(image_components)}",
            )
            collect(attempt)
            if attempt.success or attempt.uncertain:
                image_succeeded = True
            else:
                image_failed = True
            # Image failures are reported through ``errors`` but do not add a
            # video-specific omitted notice.

        for offset, component in enumerate(video_components, start=1):
            attempt = await send_component(
                component,
                f"{label_prefix} video {offset}/{len(video_components)}",
            )
            collect(attempt)
            if attempt.success or attempt.uncertain:
                video_succeeded = True
            else:
                video_failed = True

        if video_failed and not media_only:
            notice_components = (
                self.sender.renderer.build_video_omitted_notice_components(tweets)
            )
            if notice_components:
                notice = await send_chain(
                    notice_components,
                    f"{label_prefix} omitted video notice",
                    None,
                )
                collect(notice)

        return (
            text_delivered,
            # Ordinary delivery is complete once the body is accepted; media
            # errors are surfaced through the scheduled outcome's partial
            # status instead of causing the whole tweet to be retried.
            (
                (
                    video_succeeded and not video_failed
                    if video_components
                    else image_succeeded and not image_failed
                    if image_components
                    else False
                )
                if media_only
                else True
            ),
            errors[-1] if errors else "",
            "\n".join(warnings),
        )
