"""多账号合并转发：分块、去视频降级和 payload 拒绝后的递归二分。

`TweetSender` 的 mixin：只通过 `self` / `cls` 协作，不 import 宿主类。
判定 payload 是否被拒（`_is_forward_payload_rejected_error`）仍在
`delivery/sender.py`，这里通过 `self` 调用。
"""

from __future__ import annotations

from dataclasses import replace

try:
    from ..shared.delivery_trace import (
        record_route,
        record_split,
        record_skipped,
        record_warning,
        record_plain_fallback,
    )
    from .diagnostics import log_delivery_result
except ImportError:
    from shared.delivery_trace import (
        record_route,
        record_split,
        record_skipped,
        record_warning,
        record_plain_fallback,
    )
    from delivery.diagnostics import log_delivery_result

try:
    from astrbot.api.all import MessageChain
except ImportError:
    from astrbot.api.event import MessageChain

try:
    from astrbot.api.message_components import Plain
except ImportError:
    from astrbot.core.message.components import Plain

try:
    from ..rendering import TweetBatch
    from ..shared.observability import safe_block_log
    from .default import build_message_chain
    from .outcomes import (
        MergedSendOutcome,
        SendAttempt,
        combine_warnings,
        split_delivery_status,
    )
except ImportError:
    from delivery import MergedSendOutcome, SendAttempt
    from delivery.default import build_message_chain
    from delivery.outcomes import (
        combine_warnings,
        split_delivery_status,
    )
    from rendering import TweetBatch
    from shared.observability import safe_block_log


class SenderMergedForwardMixin:
    """跨账号合并转发路径。"""

    @log_delivery_result
    async def send_merged_to_umo(
        self,
        context,
        umo: str,
        batches: list[TweetBatch],
        group_label: str = "",
        batch_summary: str = "",
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        *,
        replay: bool = False,
    ) -> MergedSendOutcome:
        with self._rejection_scope(publish=True):
            adapter = self._delivery_adapter_for_umo(context, umo)
            if link_style == "plain":
                link_style = self.resolve_link_style(getattr(adapter, "name", ""))
            tweet_count = self._count_batch_tweets(batches)
            merged = (
                adapter.supports_merged_forward
                and self._should_use_merge_for_count(tweet_count)
            )
            record_route(adapter, merged)
            if not merged:
                return await self._send_merged_direct_to_umo(
                    context,
                    umo,
                    batches,
                    group_label,
                    batch_summary,
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                )

            if self._should_chunk_forward_tweets(tweet_count):
                return await self._send_merged_forward_chunks_to_umo(
                    context,
                    umo,
                    batches,
                    group_label,
                    batch_summary,
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                    replay=replay,
                )

            return await self._send_merged_forward_chunk_to_umo(
                context,
                umo,
                batches,
                group_label,
                batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
                replay=replay,
            )

    async def _send_merged_forward_chunks_to_umo(
        self,
        context,
        umo: str,
        batches: list[TweetBatch],
        group_label: str = "",
        batch_summary: str = "",
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        *,
        replay: bool = False,
    ) -> MergedSendOutcome:
        omitted_videos = 0

        def track_omitted_videos(outcome: MergedSendOutcome) -> None:
            nonlocal omitted_videos
            omitted_videos += outcome.omitted_videos

        chunked_batches = []
        start_index = 1
        for chunk_index, chunk in enumerate(self._batch_chunks(batches)):
            chunked_batches.append((chunk_index, start_index, chunk))
            start_index += self._count_batch_tweets(chunk)
        errors: list[str] = []
        warnings: list[str] = []
        delivery_errors: list[str] = []
        delivered: list[str] = []
        attempted: list[str] = []
        chunk_status = "success"
        rejected_chunk = False
        for indexed_chunk in chunked_batches:
            chunk_ids = self._status_ids_from_batches(indexed_chunk[2])
            outcome = await self._send_umo_chunk(
                chunk_ids,
                lambda: self._send_merged_forward_chunk_to_umo(
                    context,
                    umo,
                    indexed_chunk[2],
                    group_label if indexed_chunk[0] == 0 else "",
                    batch_summary if indexed_chunk[0] == 0 else "",
                    tweet_start_index=indexed_chunk[1],
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                    replay=replay,
                ),
            )
            track_omitted_videos(outcome)
            if outcome.error:
                errors.append(outcome.error)
            if outcome.warning:
                warnings.append(outcome.warning)
            status = self._normalized_delivery_status(outcome)
            chunk_status = split_delivery_status(chunk_status, outcome)
            outcome_delivery_error = getattr(outcome, "delivery_error", "")
            if outcome_delivery_error:
                delivery_errors.append(outcome_delivery_error)
            reported_ids = getattr(outcome, "attempted_status_ids", None)
            attempted.extend(chunk_ids if reported_ids is None else reported_ids)
            uncertain = replay and self._merged_replay_uncertain(outcome)
            delivered.extend(
                getattr(outcome, "delivered_status_ids", ())
                or (chunk_ids if outcome.success and not uncertain else ())
            )
            if outcome.success and not uncertain:
                continue
            if replay and not uncertain and getattr(outcome, "rejected", False):
                rejected_chunk = True
                continue
            delivery_error = "; ".join(delivery_errors) or "; ".join(errors)
            return MergedSendOutcome(
                success=False,
                mode=outcome.mode,
                omitted_videos=omitted_videos,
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
                delivered_status_ids=self._dedupe_status_ids(delivered),
                attempted_status_ids=tuple(attempted) if replay else None,
            )
        final_delivery_error = "; ".join(delivery_errors)
        if chunk_status != "success" and not final_delivery_error:
            final_delivery_error = "; ".join(errors)
        return MergedSendOutcome(
            success=not rejected_chunk,
            mode="chunked_forward",
            omitted_videos=omitted_videos,
            error="; ".join(errors),
            warning=combine_warnings(*warnings),
            delivery_status=(
                "failed" if rejected_chunk and not delivered else chunk_status
            ),
            delivery_error=final_delivery_error,
            delivered_status_ids=self._dedupe_status_ids(delivered),
            attempted_status_ids=tuple(attempted) if replay else None,
        )

    @classmethod
    def _merged_replay_uncertain(cls, outcome: MergedSendOutcome) -> bool:
        return (
            outcome.mode == "uncertain_delivery"
            or cls._normalized_delivery_status(outcome) == "uncertain"
        )

    async def _send_merged_forward_chunk_to_umo(
        self,
        context,
        umo: str,
        batches: list[TweetBatch],
        group_label: str = "",
        batch_summary: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        *,
        replay: bool = False,
    ) -> MergedSendOutcome:
        omitted_videos = self._count_attached_videos(batches)
        has_video = self._merged_forward_has_video(batches)
        raw_forward_available = (
            has_video and self._onebot_call_action_for_umo(context, umo) is not None
        )
        attempt = SendAttempt(
            success=False,
            retryable=True,
            error="video merged forward not attempted",
        )
        forward_rejected = False
        if raw_forward_available:
            raw_nodes = self.renderer.build_merged_onebot_nodes_for_uin(
                10000,
                batches,
                start_index=tweet_start_index,
                group_label=group_label,
                batch_summary=batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            attempt = await self._send_onebot_umo_forward(
                context, umo, raw_nodes, "merged scheduled tweets"
            )
            if attempt.success:
                return MergedSendOutcome(success=True, mode="raw_forward")
            if not attempt.retryable:
                return MergedSendOutcome(
                    success=attempt.uncertain,
                    mode="uncertain_delivery" if attempt.uncertain else "failed",
                    omitted_videos=omitted_videos,
                    error=attempt.error,
                    warning=attempt.warning,
                )
            forward_rejected = self._attempt_forward_rejected(attempt)

            # 换传输编码重发是无损的，排在下面的去视频降级之前。
            merged_tweets = [tweet for _u, _i, tweets in batches for tweet in tweets]

            async def rebuild_and_send(builder, _encoding):
                retry_nodes = self.renderer.build_merged_onebot_nodes_for_uin(
                    10000,
                    batches,
                    start_index=tweet_start_index,
                    group_label=group_label,
                    batch_summary=batch_summary,
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                    media_segment_builder=builder,
                )
                retry_attempt = await self._send_onebot_umo_forward(
                    context, umo, retry_nodes, "merged scheduled tweets transport retry"
                )
                if (
                    retry_attempt.success
                    or retry_attempt.rejected
                    or retry_attempt.uncertain
                    or not retry_attempt.retryable
                ):
                    return retry_attempt
                return None

            retried = await self._retry_forward_with_transport(
                lambda: self._delivery_adapter_for_umo(context, umo),
                merged_tweets,
                rebuild_and_send=rebuild_and_send,
                last_attempt=attempt,
            )
            if retried is not None:
                if getattr(retried, "rejected", False):
                    attempt = retried
                    forward_rejected = (
                        forward_rejected or self._attempt_forward_rejected(retried)
                    )
                elif getattr(retried, "success", False) or getattr(
                    retried, "uncertain", False
                ):
                    return MergedSendOutcome(
                        success=True,
                        mode=(
                            "uncertain_delivery"
                            if getattr(retried, "uncertain", False)
                            else "raw_forward"
                        ),
                        warning=getattr(retried, "warning", ""),
                    )
                else:
                    attempt = retried

        if not raw_forward_available:
            nodes = self.renderer.build_merged_nodes_for_uin(
                10000,
                batches,
                start_index=tweet_start_index,
                group_label=group_label,
                batch_summary=batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            attempt = await self._send_context_message(
                context, umo, MessageChain([nodes]), "merged scheduled tweets"
            )
            if attempt.success:
                return MergedSendOutcome(success=True, mode="full_forward")
            if not attempt.retryable:
                return MergedSendOutcome(
                    success=attempt.uncertain,
                    mode="uncertain_delivery" if attempt.uncertain else "failed",
                    omitted_videos=omitted_videos,
                    error=attempt.error,
                    warning=attempt.warning,
                )
            forward_rejected = self._attempt_forward_rejected(attempt)

        if omitted_videos and not media_only:
            raw_nodes_nv = self.renderer.build_merged_onebot_nodes_for_uin(
                10000,
                batches,
                start_index=tweet_start_index,
                exclude_videos=True,
                group_label=group_label,
                batch_summary=batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            raw_retry_attempt = await self._send_onebot_umo_forward(
                context,
                umo,
                raw_nodes_nv,
                "merged tweets without videos",
            )
            if raw_retry_attempt.success:
                record_warning("已去除视频")
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 初次失败后已发送去除 {omitted_videos} 个视频/GIF 附件的合并推文",
                )
                return MergedSendOutcome(
                    success=not media_only,
                    mode="raw_forward_without_videos",
                    omitted_videos=omitted_videos,
                    error=attempt.error,
                    delivery_status="partial_failed",
                    delivery_error=attempt.error,
                )
            if not raw_retry_attempt.retryable:
                retry_accepted = raw_retry_attempt.uncertain
                return MergedSendOutcome(
                    success=retry_accepted and not media_only,
                    mode=("uncertain_delivery" if retry_accepted else "failed"),
                    omitted_videos=omitted_videos,
                    error=raw_retry_attempt.error or attempt.error,
                    warning=raw_retry_attempt.warning,
                    delivery_status=("partial_failed" if retry_accepted else "failed"),
                    delivery_error=raw_retry_attempt.error or attempt.error,
                )
            forward_rejected = forward_rejected or self._attempt_forward_rejected(
                raw_retry_attempt
            )
            nodes_nv = self.renderer.build_merged_nodes_for_uin(
                10000,
                batches,
                start_index=tweet_start_index,
                exclude_videos=True,
                group_label=group_label,
                batch_summary=batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            retry_attempt = await self._send_context_message(
                context,
                umo,
                MessageChain([nodes_nv]),
                "merged tweets without videos",
            )
            if retry_attempt.success:
                record_warning("已去除视频")
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 初次失败后已发送去除 {omitted_videos} 个视频/GIF 附件的合并推文",
                )
                return MergedSendOutcome(
                    success=not media_only,
                    mode="forward_without_videos",
                    omitted_videos=omitted_videos,
                    error=attempt.error,
                    delivery_status="partial_failed",
                    delivery_error=attempt.error,
                )
            if not retry_attempt.retryable:
                retry_accepted = retry_attempt.uncertain
                return MergedSendOutcome(
                    success=retry_accepted and not media_only,
                    mode=("uncertain_delivery" if retry_accepted else "failed"),
                    omitted_videos=omitted_videos,
                    error=retry_attempt.error or attempt.error,
                    warning=retry_attempt.warning,
                    delivery_status=("partial_failed" if retry_accepted else "failed"),
                    delivery_error=retry_attempt.error or attempt.error,
                )
            forward_rejected = forward_rejected or self._attempt_forward_rejected(
                retry_attempt
            )
            attempt = retry_attempt

        reject = forward_rejected or self._attempt_forward_rejected(attempt)
        remaining_batches = batches
        remaining_start_index = tweet_start_index
        remaining_group_label = group_label
        remaining_summary = batch_summary
        delivered: list[str] = []
        split_error = ""
        split_warning = ""
        split_status = "success"
        split_omitted_videos = 0
        if reject:
            attempted_parts: list[str] = []
            parts = self._split_batches_for_forward_retry(batches)
            if parts:
                split_rejected = False
                record_split()
                safe_block_log(
                    "debug",
                    f"[NitterTweets] 定时多批次合并转发失败，拆成 {len(parts)} 段重试 (tweets={self._count_batch_tweets(batches)})",
                )
                index = tweet_start_index
                for offset, part in enumerate(parts):
                    part_ids = self._status_ids_from_batches(part)
                    part_outcome = await self._send_umo_chunk(
                        part_ids,
                        lambda: self._send_merged_forward_chunk_to_umo(
                            context,
                            umo,
                            part,
                            group_label if offset == 0 else "",
                            batch_summary if offset == 0 else "",
                            tweet_start_index=index,
                            media_only=media_only,
                            omit_status_url=omit_status_url,
                            hide_original_when_translated=hide_original_when_translated,
                            link_style=link_style,
                            replay=replay,
                        ),
                    )
                    split_warning = combine_warnings(
                        split_warning, part_outcome.warning
                    )
                    split_omitted_videos += part_outcome.omitted_videos
                    if replay:
                        reported_ids = part_outcome.attempted_status_ids
                        attempted_parts.extend(
                            part_ids if reported_ids is None else reported_ids
                        )
                        uncertain = self._merged_replay_uncertain(part_outcome)
                        if uncertain or not (
                            part_outcome.success or part_outcome.rejected
                        ):
                            return replace(
                                part_outcome,
                                warning=split_warning,
                                success=False,
                                delivery_status=(
                                    "uncertain"
                                    if uncertain
                                    else part_outcome.delivery_status
                                ),
                                omitted_videos=split_omitted_videos,
                                delivered_status_ids=self._dedupe_status_ids(
                                    [*delivered, *part_outcome.delivered_status_ids]
                                ),
                                attempted_status_ids=tuple(attempted_parts),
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
                        part_delivered = self._status_ids_from_batches(part)
                    delivered.extend(part_delivered)
                    if not part_outcome.success:
                        split_error = (
                            getattr(part_outcome, "delivery_error", "")
                            or part_outcome.error
                        )
                        if replay:
                            # Only explicit rejection can reach this branch in a replay.
                            split_rejected = True
                            index += self._count_batch_tweets(part)
                            continue
                        tail = []
                        for later in parts[offset:]:
                            tail.extend(later)
                        (
                            remaining_batches,
                            first_remaining_offset,
                        ) = self._batches_without_status_ids(tail, delivered)
                        remaining_start_index = index + first_remaining_offset
                        keep_leading_text = offset == 0 and not delivered
                        remaining_group_label = group_label if keep_leading_text else ""
                        remaining_summary = batch_summary if keep_leading_text else ""
                        break
                    index += self._count_batch_tweets(part)
                else:
                    error = (
                        (split_error or attempt.error)
                        if split_status != "success"
                        else ""
                    )
                    return MergedSendOutcome(
                        success=not split_rejected,
                        mode="split_forward",
                        omitted_videos=split_omitted_videos,
                        error=error,
                        warning=split_warning,
                        delivery_status=(
                            "failed"
                            if split_rejected and not delivered
                            else split_status
                        ),
                        delivery_error=error,
                        delivered_status_ids=self._dedupe_status_ids(delivered),
                        rejected=split_rejected,
                        attempted_status_ids=tuple(attempted_parts) if replay else None,
                    )

        if not remaining_batches:
            error = (
                split_error or attempt.error or "forward split produced empty remainder"
            )
            return MergedSendOutcome(
                success=False,
                mode="failed",
                omitted_videos=split_omitted_videos or omitted_videos,
                error=error,
                warning=split_warning,
                delivery_status="partial_failed" if delivered else "failed",
                delivery_error=error,
                delivered_status_ids=self._dedupe_status_ids(delivered),
            )

        if media_only:
            error = split_error or attempt.error or "media-only delivery failed"
            return MergedSendOutcome(
                success=False,
                mode="failed",
                omitted_videos=split_omitted_videos or omitted_videos,
                error=error,
                warning=split_warning,
                delivery_status="partial_failed" if delivered else "failed",
                delivery_error=error,
                delivered_status_ids=self._dedupe_status_ids(delivered),
            )

        is_rejected = reject or (
            bool(split_error)
            and self._is_forward_payload_rejected_error(Exception(str(split_error)))
        )
        if is_rejected and not getattr(
            self, "forward_reject_plain_fallback_enabled", False
        ):
            omitted_ids = self._status_ids_from_batches(remaining_batches)
            err_msg = split_error or attempt.error
            if replay:
                return MergedSendOutcome(
                    success=False,
                    mode="rejected_omitted",
                    omitted_videos=split_omitted_videos or omitted_videos,
                    error=err_msg,
                    delivery_status="partial_failed" if delivered else "failed",
                    delivery_error=err_msg,
                    delivered_status_ids=self._dedupe_status_ids(delivered),
                    rejected=True,
                )
            delivered.extend(omitted_ids)
            safe_block_log(
                record_skipped(umo, omitted_ids),
                f"[NitterTweets] 合并转发未获成功回执，跳过纯文本降级并标记已处理: {len(omitted_ids)} 条推文",
            )
            return MergedSendOutcome(
                success=True,
                mode="rejected_omitted",
                omitted_videos=split_omitted_videos or omitted_videos,
                error=err_msg,
                warning=combine_warnings(
                    split_warning, "合并转发未获成功回执，已跳过相关推文并标记已处理"
                ),
                delivery_status="partial_failed",
                delivery_error=err_msg,
                delivered_status_ids=self._dedupe_status_ids(delivered),
            )

        remaining_ids = self._status_ids_from_batches(remaining_batches)
        fallback_chain = build_message_chain(
            [
                Plain(
                    self.renderer.format_merged_plain(
                        remaining_batches,
                        start_index=remaining_start_index,
                        group_label=remaining_group_label,
                        batch_summary=remaining_summary,
                        media_only=media_only,
                        omit_status_url=omit_status_url,
                        hide_original_when_translated=hide_original_when_translated,
                        link_style=link_style,
                    )
                )
            ],
            link_style=link_style,
        )

        async def send_fallback():
            record_plain_fallback()
            fallback = await self._send_context_message(
                context, umo, fallback_chain, "merged scheduled tweet fallback"
            )
            error = split_error or attempt.error
            if fallback.uncertain:
                mode, status = "uncertain_delivery", "uncertain"
            elif fallback.success:
                mode, status = "plain_fallback", "partial_failed"
            else:
                mode, status = "failed", "failed"
                error = fallback.error or error
            return MergedSendOutcome(
                success=fallback.success or (fallback.uncertain and not replay),
                mode=mode,
                omitted_videos=split_omitted_videos or omitted_videos,
                error=error,
                warning=combine_warnings(split_warning, fallback.warning),
                delivery_status=status,
                delivery_error=error,
                delivered_status_ids=remaining_ids if fallback.success else (),
                rejected=replay and fallback.rejected,
            )

        fallback = await self._send_umo_chunk(remaining_ids, send_fallback)
        fallback.delivered_status_ids = self._dedupe_status_ids(
            [*delivered, *fallback.delivered_status_ids]
        )
        if delivered and fallback.delivery_status == "failed":
            fallback.delivery_status = "partial_failed"
        return fallback
