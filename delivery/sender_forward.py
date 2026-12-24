"""单账号合并转发：事件路径与 UMO 路径的分块、去视频降级与递归二分。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    try:
        from .sender import TweetSender
    except ImportError:
        from delivery.sender import TweetSender


try:
    from ..shared.delivery_trace import (
        record_warning,
        record_split,
        record_skipped,
        record_rejection,
        delivery_reason,
        record_route,
        record_plain_fallback,
    )
except ImportError:
    from shared.delivery_trace import (
        record_warning,
        record_split,
        record_skipped,
        record_rejection,
        delivery_reason,
        record_route,
        record_plain_fallback,
    )


try:
    from astrbot.api.all import MessageChain
except ImportError:
    from astrbot.api.event import MessageChain

try:
    from astrbot.api.message_components import Plain
except ImportError:
    from astrbot.core.message.components import Plain

try:
    from ..shared import TweetItem
    from ..shared.observability import safe_block_log, sanitize_sensitive_text
    from .default import build_message_chain
    from .outcomes import (
        DeliveryResult,
        SendAttempt,
        SendOutcome,
        combine_warnings,
        split_delivery_status,
    )
except ImportError:
    from delivery import DeliveryResult, SendOutcome
    from delivery.outcomes import SendAttempt
    from delivery.default import build_message_chain
    from delivery.outcomes import (
        combine_warnings,
        split_delivery_status,
    )
    from shared import TweetItem
    from shared.observability import safe_block_log, sanitize_sensitive_text


@dataclass(frozen=True, slots=True)
class ForwardDeliveryCoordinator:
    """单账号合并转发路径。"""

    sender: TweetSender

    def classify_exception(
        self,
        exc: Exception,
        label: str,
        target: str,
        *,
        tweet_count: int | None = None,
    ) -> str:
        """分类并记录合并转发发送异常（拒收优先于不确定送达）。

        返回 ``rejected`` / ``uncertain`` / ``retryable``；``uncertain`` 的
        提示与降级决策由调用方处理，保持各入口原有的送达计数差异。
        """
        sender = self.sender
        kind = sender._classify_send_error(exc)
        if kind == "rejected":
            sender.last_send_rejected = True
            safe_block_log(
                record_rejection(sender._is_snowluma_receipt_error(exc)),
                f"[NitterTweets] {label}{sender._forward_rejection_description(exc)}",
            )
        elif kind == "retryable":
            safe_block_log(
                "debug", f"[NitterTweets] {label}失败: {delivery_reason(exc)}"
            )
        return kind

    async def send_event_part(self, *args, **kwargs) -> DeliveryResult:
        """分块和递归拆分均只向上层返回本段结果，不继承父包的拒收。"""
        sender = self.sender
        with sender._rejection_scope():
            accepted = await sender._send_event_forward_chunk(*args, **kwargs)
            return DeliveryResult(bool(accepted), sender.last_send_rejected)

    async def send_event_chunks(
        self,
        event,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        notices: list[str] | None = None,
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        on_delivered=None,
    ) -> bool:
        sender = self.sender
        chunks = sender._tweet_chunks(tweets)
        indexed_chunks = []
        index = tweet_start_index
        for chunk in chunks:
            indexed_chunks.append((index, chunk))
            index += len(chunk)
        has_failed_chunk = False
        any_chunk_rejected = False
        for chunk_index, chunk in indexed_chunks:
            result = await sender._send_event_forward_part(
                event,
                username,
                instance,
                chunk,
                notices=notices if chunk_index == tweet_start_index else None,
                tweet_start_index=chunk_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
                on_delivered=on_delivered,
            )
            any_chunk_rejected |= result.rejected
            if not result.accepted:
                has_failed_chunk = True
                if not result.rejected or sender.forward_reject_plain_fallback_enabled:
                    break
        sender.last_send_rejected = any_chunk_rejected
        return not has_failed_chunk

    async def send_event_chunk(
        self,
        event,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        notices: list[str] | None = None,
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        on_delivered=None,
    ) -> bool:
        sender = self.sender
        nodes = sender.renderer.build_nodes(
            event,
            username,
            instance,
            tweets,
            notices=notices,
            start_index=tweet_start_index,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
        )
        raw_nodes = sender.renderer.build_onebot_nodes(
            event,
            username,
            instance,
            tweets,
            notices=notices,
            start_index=tweet_start_index,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
        )
        last_exc: Exception | None = None
        forward_rejected = False
        try:
            await event.send(event.chain_result([nodes]))
            sender._notify_delivered(on_delivered, len(tweets))
            return True
        except Exception as exc:
            target = sanitize_sensitive_text(sender._event_target(event))
            kind = sender._classify_forward_send_exception(
                exc, "发送合并转发节点", target, tweet_count=len(tweets)
            )
            if kind == "rejected":
                last_exc = exc
                forward_rejected = sender._is_forward_payload_rejected_error(exc)
            elif kind == "uncertain":
                sender._log_uncertain_delivery(
                    "manual forwarded tweets", sender._event_target(event), exc
                )
                sender._notify_delivered(on_delivered, len(tweets))
                return True

        # OneBot raw forward (PATH encoding, before transport gradient).
        if last_exc is None:
            try:
                if await sender._send_onebot_forward(event, raw_nodes):
                    sender._notify_delivered(on_delivered, len(tweets))
                    return True
                safe_block_log(
                    "debug",
                    f"[NitterTweets] 发送 OneBot 合并转发消息失败: action returned false (tweets={len(tweets)})",
                )
            except Exception as exc:
                last_exc = exc
                target = sanitize_sensitive_text(sender._event_target(event))
                kind = sender._classify_forward_send_exception(
                    exc, "发送 OneBot 合并转发消息", target, tweet_count=len(tweets)
                )
                if kind == "rejected":
                    forward_rejected = (
                        forward_rejected
                        or sender._is_forward_payload_rejected_error(exc)
                    )
                elif kind == "uncertain":
                    sender._log_uncertain_delivery(
                        "manual OneBot forward fallback",
                        sender._event_target(event),
                        exc,
                    )
                    sender._notify_delivered(on_delivered, len(tweets))
                    return True

        # Split recognized OneBot rejects (including SnowLuma receipt errors).
        # false return (no exception) is treated as payload reject so we can split.
        should_split = last_exc is None or forward_rejected

        # 传输编码降级是无损的，必须排在去视频降级之前。payload 被拒是体积问题，
        # `_retry_forward_with_transport` 自己会跳过那种情况。
        if not should_split:

            async def rebuild_and_send(builder, _encoding):
                retry_nodes = sender.renderer.build_onebot_nodes(
                    event,
                    username,
                    instance,
                    tweets,
                    notices=notices,
                    start_index=tweet_start_index,
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                    media_segment_builder=builder,
                )
                try:
                    if await sender._send_onebot_forward(event, retry_nodes):
                        return True
                except Exception as exc:
                    kind = sender._classify_send_error(exc)
                    if kind == "rejected":
                        return sender._send_exception_attempt(
                            exc,
                            "manual OneBot forward transport retry",
                            sender._event_target(event),
                        )
                    if kind == "uncertain":
                        sender._log_uncertain_delivery(
                            "manual OneBot forward transport retry",
                            sender._event_target(event),
                            exc,
                        )
                        return SendAttempt(success=False, uncertain=True)
                    safe_block_log(
                        "debug",
                        f"[NitterTweets] 换传输编码重发合并转发失败: {delivery_reason(exc)}",
                    )
                return None

            transport_result = await sender._retry_forward_with_transport(
                lambda: sender._delivery_adapter_for_event(event),
                tweets,
                rebuild_and_send=rebuild_and_send,
                last_error=last_exc,
            )
            if transport_result:
                if getattr(transport_result, "rejected", False):
                    sender.last_send_rejected = True
                    forward_rejected = (
                        forward_rejected
                        or sender._attempt_forward_rejected(transport_result)
                    )
                else:
                    sender._notify_delivered(on_delivered, len(tweets))
                    return True

        # 有损降级：去视频重试（排在无损传输梯度之后）
        if not media_only and any(
            m.is_video for t in tweets for m in t.media if m.path
        ):
            raw_nodes_nv = sender.renderer.build_onebot_nodes(
                event,
                username,
                instance,
                tweets,
                exclude_videos=True,
                notices=notices,
                start_index=tweet_start_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            try:
                if await sender._send_onebot_forward(event, raw_nodes_nv):
                    record_warning("已去除视频")
                    safe_block_log(
                        "warning", "[NitterTweets] 初次失败后已发送去除视频的合并转发"
                    )
                    sender._notify_delivered(on_delivered, len(tweets))
                    return True
            except Exception as exc:
                last_exc = exc
                target = sanitize_sensitive_text(sender._event_target(event))
                kind = sender._classify_forward_send_exception(
                    exc,
                    "发送去除视频的合并转发消息",
                    target,
                    tweet_count=len(tweets),
                )
                if kind == "rejected":
                    forward_rejected = (
                        forward_rejected
                        or sender._is_forward_payload_rejected_error(exc)
                    )
                elif kind == "uncertain":
                    sender._log_uncertain_delivery(
                        "manual tweets without videos", sender._event_target(event), exc
                    )
                    sender._notify_delivered(on_delivered, len(tweets))
                    return True
            try:
                nodes_nv = sender.renderer.build_nodes(
                    event,
                    username,
                    instance,
                    tweets,
                    exclude_videos=True,
                    notices=notices,
                    start_index=tweet_start_index,
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                )
                await event.send(event.chain_result([nodes_nv]))
                record_warning("已去除视频")
                safe_block_log(
                    "warning", "[NitterTweets] 初次失败后已发送去除视频的合并转发"
                )
                sender._notify_delivered(on_delivered, len(tweets))
                return True
            except Exception as exc:
                target = sanitize_sensitive_text(sender._event_target(event))
                kind = sender._classify_forward_send_exception(
                    exc,
                    "发送去除视频的合并转发节点",
                    target,
                    tweet_count=len(tweets),
                )
                if kind == "rejected":
                    forward_rejected = (
                        forward_rejected
                        or sender._is_forward_payload_rejected_error(exc)
                    )
                elif kind == "uncertain":
                    sender._log_uncertain_delivery(
                        "manual tweets without videos", sender._event_target(event), exc
                    )
                    sender._notify_delivered(on_delivered, len(tweets))
                    return True

        should_split = should_split or forward_rejected
        remaining = tweets
        remaining_index = tweet_start_index
        remaining_notices = notices
        has_rejected_part = False
        any_part_rejected = False
        if should_split:
            parts = sender._split_tweets_for_forward_retry(tweets)
            if parts:
                record_split()
                safe_block_log(
                    "debug",
                    f"[NitterTweets] 合并转发失败，拆成 {len(parts)} 段重试 (tweets={len(tweets)})",
                )
                index = tweet_start_index
                for offset, part in enumerate(parts):
                    part_delivered = 0

                    def record_part_delivered(count: int, _part: list = part) -> None:
                        nonlocal part_delivered
                        try:
                            delivered = max(0, int(count))
                        except (TypeError, ValueError, OverflowError):
                            return
                        delivered = min(len(_part) - part_delivered, delivered)
                        if delivered <= 0:
                            return
                        part_delivered += delivered
                        sender._notify_delivered(on_delivered, delivered)

                    result = await sender._send_event_forward_part(
                        event,
                        username,
                        instance,
                        part,
                        notices=notices if offset == 0 else None,
                        tweet_start_index=index,
                        media_only=media_only,
                        omit_status_url=omit_status_url,
                        hide_original_when_translated=hide_original_when_translated,
                        link_style=link_style,
                        on_delivered=record_part_delivered,
                    )
                    any_part_rejected |= result.rejected
                    if result.accepted and part_delivered < len(part):
                        record_part_delivered(len(part) - part_delivered)
                    if not result.accepted:
                        if (
                            result.rejected
                            and not sender.forward_reject_plain_fallback_enabled
                        ):
                            has_rejected_part = True
                            index += len(part)
                            continue
                        # Never re-send already-delivered parts as a full-batch fallback.
                        remaining = list(part[part_delivered:])
                        for later in parts[offset + 1 :]:
                            remaining.extend(later)
                        remaining_index = index + part_delivered
                        remaining_notices = (
                            notices if offset == 0 and part_delivered == 0 else None
                        )
                        # 仅未送达的尾段决定能否降级，父包的拒收已被拆分结果取代。
                        sender.last_send_rejected = result.rejected
                        break
                    index += len(part)
                else:
                    sender.last_send_rejected = any_part_rejected
                    return not has_rejected_part

        if not remaining:
            sender.last_send_rejected |= any_part_rejected
            return not has_rejected_part

        if (
            sender.last_send_rejected
            and not sender.forward_reject_plain_fallback_enabled
        ):
            safe_block_log(
                "debug" if record_warning("部分内容未送达") else "warning",
                f"[NitterTweets] 合并转发未获成功回执，跳过直发与纯文本降级: {len(remaining)} 条推文",
            )
            return False

        # Final fallback: direct send only the undelivered remainder.
        safe_block_log(
            "info",
            f"[NitterTweets] 合并转发仍失败，降级直发 (tweets={len(remaining)}/{len(tweets)})",
        )
        try:
            adapter = sender._delivery_adapter_for_event(event)
            record_route(adapter, False)
            accepted = await adapter.send_event(
                event,
                username,
                instance,
                remaining,
                notices=remaining_notices,
                tweet_start_index=remaining_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            if accepted:
                sender._notify_delivered(on_delivered, len(remaining))
            return accepted and not has_rejected_part
        except Exception as exc:
            kind = sender._classify_send_error(exc)
            if kind == "uncertain":
                sender._log_uncertain_delivery(
                    "manual direct after forward fail", sender._event_target(event), exc
                )
                sender._notify_delivered(on_delivered, len(remaining))
                return not has_rejected_part
            if kind == "rejected":
                sender.last_send_rejected = True
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 合并转发降级直发{sender._forward_rejection_description(exc)}",
                )
                return False
            safe_block_log(
                "warning",
                f"[NitterTweets] 合并转发降级直发仍失败: {delivery_reason(exc)}",
            )
            return False
        finally:
            if any_part_rejected:
                sender.last_send_rejected = True

    async def send_chunks_to_umo(
        self,
        context,
        umo: str,
        username: str,
        instance: str,
        tweets: list[TweetItem],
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
        chunks = sender._tweet_chunks(tweets)
        indexed_chunks = []
        index = tweet_start_index
        for chunk in chunks:
            indexed_chunks.append((len(indexed_chunks), index, chunk))
            index += len(chunk)
        errors: list[str] = []
        warnings: list[str] = []
        delivery_errors: list[str] = []
        delivered: list[str] = []
        chunk_status = "success"
        for item in indexed_chunks:
            outcome = await sender._send_umo_chunk(
                sender._status_ids_from_tweets(item[2]),
                lambda: sender._send_forward_chunk_to_umo(
                    context,
                    umo,
                    username,
                    instance,
                    item[2],
                    group_label=group_label if item[0] == 0 else "",
                    header_text=header_text if item[0] == 0 else "",
                    batch_summary=batch_summary if item[0] == 0 else "",
                    tweet_start_index=item[1],
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                ),
            )
            if outcome.error:
                errors.append(outcome.error)
            if outcome.warning:
                warnings.append(outcome.warning)
            status = sender._normalized_delivery_status(outcome)
            chunk_status = split_delivery_status(chunk_status, outcome)
            outcome_delivery_error = getattr(outcome, "delivery_error", "")
            if outcome_delivery_error:
                delivery_errors.append(outcome_delivery_error)
            delivered.extend(
                getattr(outcome, "delivered_status_ids", ())
                or sender._status_ids_from_tweets(item[2])
                if outcome.success
                else getattr(outcome, "delivered_status_ids", ())
            )
            if not outcome.success:
                delivery_error = "; ".join(delivery_errors) or "; ".join(errors)
                return SendOutcome(
                    success=False,
                    error="; ".join(errors) or outcome.error,
                    warning=combine_warnings(*warnings),
                    delivery_status=(
                        "uncertain"
                        if chunk_status == "uncertain"
                        else "partial_failed"
                        if delivered or status == "partial_failed"
                        else "failed"
                    ),
                    delivery_error=delivery_error or outcome.error,
                    delivered_status_ids=sender._dedupe_status_ids(delivered),
                )
        final_delivery_error = "; ".join(delivery_errors)
        if chunk_status != "success" and not final_delivery_error:
            final_delivery_error = "; ".join(errors)
        return SendOutcome(
            success=True,
            error="; ".join(errors),
            warning=combine_warnings(*warnings),
            delivery_status=chunk_status,
            delivery_error=final_delivery_error,
            delivered_status_ids=sender._dedupe_status_ids(delivered),
        )

    async def send_chunk_to_umo(
        self,
        context,
        umo: str,
        username: str,
        instance: str,
        tweets: list[TweetItem],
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
        nodes = sender.renderer.build_nodes_for_uin(
            10000,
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
            link_style=link_style,
        )
        attempt = await sender._send_context_message(
            context, umo, MessageChain([nodes]), "scheduled forwarded tweets"
        )
        if attempt.success:
            return SendOutcome(
                success=True,
                delivered_status_ids=sender._status_ids_from_tweets(tweets),
            )
        if not attempt.retryable:
            return SendOutcome(
                success=attempt.uncertain,
                error=attempt.error,
                warning=attempt.warning,
            )
        forward_rejected = sender._attempt_forward_rejected(attempt)

        # 去掉视频后重试
        if not media_only and any(
            m.is_video for t in tweets for m in t.media if m.path
        ):
            nodes_nv = sender.renderer.build_nodes_for_uin(
                10000,
                username,
                instance,
                tweets,
                start_index=tweet_start_index,
                exclude_videos=True,
                group_label=group_label,
                header_text=header_text,
                batch_summary=batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            attempt_nv = await sender._send_context_message(
                context,
                umo,
                MessageChain([nodes_nv]),
                "scheduled tweets without videos",
            )
            if attempt_nv.success:
                record_warning("已去除视频")
                safe_block_log(
                    "warning", "[NitterTweets] 初次失败后已发送去除视频的定时推文"
                )
                return SendOutcome(
                    success=not media_only,
                    error=attempt.error,
                    delivery_status="partial_failed",
                    delivery_error=attempt.error,
                    delivered_status_ids=(
                        () if media_only else sender._status_ids_from_tweets(tweets)
                    ),
                )
            if not attempt_nv.retryable:
                retry_accepted = attempt_nv.uncertain
                return SendOutcome(
                    success=retry_accepted and not media_only,
                    error=attempt_nv.error or attempt.error,
                    warning=attempt_nv.warning,
                    delivery_status=("partial_failed" if retry_accepted else "failed"),
                    delivery_error=attempt_nv.error or attempt.error,
                    delivered_status_ids=(
                        sender._status_ids_from_tweets(tweets)
                        if retry_accepted and not media_only
                        else ()
                    ),
                )
            forward_rejected = forward_rejected or sender._attempt_forward_rejected(
                attempt_nv
            )
            attempt = attempt_nv

        # Only split recognized OneBot payload rejects.
        # Other retryable errors (timeout/network) fall through to plain text.
        reject = forward_rejected or sender._attempt_forward_rejected(attempt)
        remaining = tweets
        remaining_index = tweet_start_index
        remaining_header = header_text
        remaining_summary = batch_summary
        any_part_sent = False
        delivered: list[str] = []
        split_error = ""
        split_warning = ""
        split_status = "success"
        if reject:
            parts = sender._split_tweets_for_forward_retry(tweets)
            if parts:
                record_split()
                safe_block_log(
                    "debug",
                    f"[NitterTweets] 定时合并转发失败，拆成 {len(parts)} 段重试 (tweets={len(tweets)})",
                )
                index = tweet_start_index
                for offset, part in enumerate(parts):
                    part_outcome = await sender._send_umo_chunk(
                        sender._status_ids_from_tweets(part),
                        lambda: sender._send_forward_chunk_to_umo(
                            context,
                            umo,
                            username,
                            instance,
                            part,
                            group_label=group_label if offset == 0 else "",
                            header_text=header_text if offset == 0 else "",
                            batch_summary=batch_summary if offset == 0 else "",
                            tweet_start_index=index,
                            media_only=media_only,
                            omit_status_url=omit_status_url,
                            hide_original_when_translated=hide_original_when_translated,
                            link_style=link_style,
                        ),
                    )
                    split_warning = combine_warnings(
                        split_warning, part_outcome.warning
                    )
                    split_status = split_delivery_status(split_status, part_outcome)
                    if split_status != "success":
                        split_error = (
                            getattr(part_outcome, "delivery_error", "")
                            or part_outcome.error
                            or split_error
                        )
                    part_delivered = tuple(
                        getattr(part_outcome, "delivered_status_ids", ()) or ()
                    )
                    if part_outcome.success and not part_delivered:
                        part_delivered = sender._status_ids_from_tweets(part)
                    delivered.extend(part_delivered)
                    if part_delivered:
                        any_part_sent = True
                    if not part_outcome.success:
                        split_error = (
                            getattr(part_outcome, "delivery_error", "")
                            or part_outcome.error
                        )
                        tail = []
                        for later in parts[offset:]:
                            tail.extend(later)
                        delivered_set = set(sender._dedupe_status_ids(delivered))
                        remaining_with_offsets = [
                            (tail_offset, tweet)
                            for tail_offset, tweet in enumerate(tail)
                            if not tweet.status_id
                            or str(tweet.status_id) not in delivered_set
                        ]
                        remaining = [tweet for _, tweet in remaining_with_offsets]
                        if remaining_with_offsets:
                            remaining_index = index + remaining_with_offsets[0][0]
                        keep_leading_text = offset == 0 and not any_part_sent
                        remaining_header = header_text if keep_leading_text else ""
                        remaining_summary = batch_summary if keep_leading_text else ""
                        break
                    any_part_sent = True
                    index += len(part)
                else:
                    return SendOutcome(
                        success=True,
                        error=split_error,
                        warning=split_warning,
                        delivery_status=split_status,
                        delivery_error=split_error,
                        delivered_status_ids=sender._dedupe_status_ids(delivered),
                    )

        if not remaining:
            error = (
                split_error or attempt.error or "forward split produced empty remainder"
            )
            return SendOutcome(
                success=False,
                error=error,
                warning=split_warning,
                delivery_status=(
                    "partial_failed" if any_part_sent or delivered else "failed"
                ),
                delivery_error=error,
                delivered_status_ids=sender._dedupe_status_ids(delivered),
            )

        # Prefer media-capable direct send for undelivered remainder only.
        # If any split part already delivered, never re-send the full batch.
        safe_block_log(
            "info",
            f"[NitterTweets] 定时合并转发仍失败，降级直发 (tweets={len(remaining)}/{len(tweets)})",
        )
        fallback = await sender._send_direct_to_umo(
            context,
            umo,
            username,
            instance,
            remaining,
            group_label=group_label,
            header_text=remaining_header,
            batch_summary=remaining_summary,
            tweet_start_index=remaining_index,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
        )
        fallback_delivered = tuple(getattr(fallback, "delivered_status_ids", ()) or ())
        if fallback.success:
            delivered.extend(
                fallback_delivered or sender._status_ids_from_tweets(remaining)
            )
            return SendOutcome(
                success=True,
                error=attempt.error or fallback.error or split_error,
                warning=combine_warnings(split_warning, fallback.warning),
                delivery_status=(
                    "partial_failed"
                    if attempt.error or fallback.error or split_error or any_part_sent
                    else "success"
                ),
                delivery_error=attempt.error or fallback.error or split_error or "",
                delivered_status_ids=sender._dedupe_status_ids(delivered),
            )
        if fallback_delivered:
            delivered.extend(fallback_delivered)
            delivered_set = set(sender._dedupe_status_ids(delivered))
            remaining_with_offsets = [
                (offset, tweet)
                for offset, tweet in enumerate(remaining)
                if not tweet.status_id or str(tweet.status_id) not in delivered_set
            ]
            remaining = [tweet for _, tweet in remaining_with_offsets]
            if remaining_with_offsets:
                remaining_index += remaining_with_offsets[0][0]
            remaining_header = ""
            remaining_summary = ""
            any_part_sent = True
            if not remaining:
                error = (
                    getattr(fallback, "delivery_error", "")
                    or fallback.error
                    or split_error
                )
                return SendOutcome(
                    success=False,
                    error=error,
                    warning=combine_warnings(split_warning, fallback.warning),
                    delivery_status="partial_failed",
                    delivery_error=error,
                    delivered_status_ids=sender._dedupe_status_ids(delivered),
                )

        if media_only:
            error = (
                getattr(fallback, "delivery_error", "")
                or fallback.error
                or split_error
                or attempt.error
                or "media-only delivery failed"
            )
            return SendOutcome(
                success=False,
                error=error,
                warning=combine_warnings(split_warning, fallback.warning),
                delivery_status="partial_failed" if delivered else "failed",
                delivery_error=error,
                delivered_status_ids=sender._dedupe_status_ids(delivered),
            )

        is_rejected = (
            reject
            or (
                bool(split_error)
                and sender._is_forward_payload_rejected_error(
                    Exception(str(split_error))
                )
            )
            or (
                bool(fallback.error)
                and sender._is_forward_payload_rejected_error(
                    Exception(str(fallback.error))
                )
            )
        )
        if is_rejected and not sender.forward_reject_plain_fallback_enabled:
            omitted_ids = sender._status_ids_from_tweets(remaining)
            delivered.extend(omitted_ids)
            err_msg = (
                getattr(fallback, "delivery_error", "")
                or fallback.error
                or split_error
                or attempt.error
            )
            safe_block_log(
                record_skipped(umo, omitted_ids),
                f"[NitterTweets] 合并转发未获成功回执，跳过纯文本降级并标记已处理: {len(omitted_ids)} 条推文",
            )
            return SendOutcome(
                success=True,
                mode="rejected_omitted",
                error=err_msg,
                warning=combine_warnings(
                    split_warning, "合并转发未获成功回执，已跳过相关推文并标记已处理"
                ),
                delivery_status="partial_failed",
                delivery_error=err_msg,
                delivered_status_ids=sender._dedupe_status_ids(delivered),
            )

        # Second-level: plain text (lighter payload) for remainder only.
        record_plain_fallback()
        plain = await sender._send_context_message(
            context,
            umo,
            build_message_chain(
                [
                    Plain(
                        sender.renderer.format_plain(
                            username,
                            instance,
                            remaining,
                            start_index=remaining_index,
                            group_label=group_label,
                            header_text=remaining_header,
                            batch_summary=remaining_summary,
                            media_only=media_only,
                            omit_status_url=omit_status_url,
                            hide_original_when_translated=hide_original_when_translated,
                            link_style=link_style,
                        )
                    )
                ],
                link_style=link_style,
            ),
            "scheduled tweet plain fallback",
        )
        plain_ok = plain.success or plain.uncertain
        if plain.success and not media_only:
            delivered.extend(sender._status_ids_from_tweets(remaining))
        # Do not mark whole-batch success when only some split parts arrived:
        # scheduler would advance seen and permanently drop the remainder.
        # Prefer possible re-push of the first part over silent loss.
        if plain_ok and media_only:
            error = (
                plain.error
                or fallback.error
                or split_error
                or attempt.error
                or "media-only fallback omitted media"
            )
            return SendOutcome(
                success=False,
                error=error,
                warning=combine_warnings(
                    split_warning, fallback.warning, plain.warning
                ),
                delivery_status="partial_failed" if delivered else "failed",
                delivery_error=error,
                delivered_status_ids=sender._dedupe_status_ids(delivered),
            )
        if plain_ok:
            return SendOutcome(
                success=True,
                error=attempt.error or plain.error or fallback.error or split_error,
                warning=combine_warnings(
                    split_warning, fallback.warning, plain.warning
                ),
                delivery_status=(
                    "partial_failed"
                    if attempt.error
                    or plain.error
                    or fallback.error
                    or split_error
                    or any_part_sent
                    else "success"
                ),
                delivery_error=(
                    attempt.error or plain.error or fallback.error or split_error or ""
                ),
                delivered_status_ids=sender._dedupe_status_ids(delivered),
            )
        error = plain.error or fallback.error or split_error or attempt.error
        return SendOutcome(
            success=False,
            error=error,
            warning=combine_warnings(split_warning, fallback.warning, plain.warning),
            delivery_status=(
                "partial_failed" if any_part_sent or delivered else "failed"
            ),
            delivery_error=error or "",
            delivered_status_ids=sender._dedupe_status_ids(delivered),
        )
