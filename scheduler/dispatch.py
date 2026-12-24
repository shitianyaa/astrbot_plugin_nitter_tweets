"""定时推送、平台回执、历史记录与来源进度结算。"""

from __future__ import annotations

import asyncio
import inspect

try:
    from ..shared.delivery_trace import delivery_reason, was_skipped
except ImportError:
    from shared.delivery_trace import delivery_reason, was_skipped

try:
    from ..shared.push_control import (
        PushStopped,
        before_platform_send,
        platform_chunk_completed,
        platform_submitting,
        platform_tweet_ids,
        wait_before_platform_retry,
    )
except ImportError:
    from shared.push_control import (
        PushStopped,
        before_platform_send,
        platform_chunk_completed,
        platform_submitting,
        platform_tweet_ids,
        wait_before_platform_retry,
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
    from ..ai import format_ai_tweet_summary
    from ..config import (
        config_get,
        configured_merge_tweet_threshold,
        parse_config_bool,
    )
    from ..delivery import MergedSendOutcome, SendOutcome
    from ..delivery.outcomes import (
        ChunkDeliveryReceipt,
        TweetDeliveryReceipt,
        build_chunk_receipt,
        delivery_history_error,
        delivery_history_ids,
        delivery_history_status,
        delivery_is_complete,
    )
    from ..rendering import TweetMessageRenderer
    from ..shared import TweetItem, format_subscription_source, safe_block_log
    from ..shared.group_ids import DEFAULT_GROUP_NAME, is_default_group
    from .candidates import CandidateCollectionResult
    from .config import ScheduleGroup
    from .prepare import PreparedDispatch
    from .formatting import _format_limited_values as scheduler_format_limited_values
    from .models import (
        BatchSummaryTracker,
        PendingTweetBatch,
        ScheduledCheckResult,
        ScheduledPushResult,
        SourceStatus,
    )
except ImportError:
    from ai import format_ai_tweet_summary
    from config import (
        config_get,
        configured_merge_tweet_threshold,
        parse_config_bool,
    )
    from delivery import MergedSendOutcome, SendOutcome
    from delivery.outcomes import (
        ChunkDeliveryReceipt,
        TweetDeliveryReceipt,
        build_chunk_receipt,
        delivery_history_error,
        delivery_history_ids,
        delivery_history_status,
        delivery_is_complete,
    )
    from rendering import TweetMessageRenderer
    from scheduler.candidates import CandidateCollectionResult
    from scheduler.config import ScheduleGroup
    from scheduler.prepare import PreparedDispatch
    from scheduler.formatting import (
        _format_limited_values as scheduler_format_limited_values,
    )
    from scheduler.models import (
        BatchSummaryTracker,
        PendingTweetBatch,
        ScheduledCheckResult,
        ScheduledPushResult,
        SourceStatus,
    )
    from shared import TweetItem, format_subscription_source, safe_block_log
    from shared.group_ids import DEFAULT_GROUP_NAME, is_default_group


class DispatchStage:
    """按目标结算投递回执，全部目标处理完毕后提交来源进度。"""

    def __init__(self, host, *, format_summary=format_ai_tweet_summary):
        self._host = host
        self._format_summary = format_summary

    async def finish(
        self,
        group: ScheduleGroup,
        result: ScheduledCheckResult,
        candidates: CandidateCollectionResult,
        prepared: PreparedDispatch,
        notify_no_updates: bool | None,
    ) -> None:
        """按依赖顺序提交本轮进度。取消或持久化中断时，后续步骤不能执行。"""
        if prepared.pending_batches:
            await self._flush_buffered(group, result, candidates.seen_map, prepared)

        await self._backfill_copies(group.group_id, candidates)
        await self._rebuild_incomplete_baselines(group, result, candidates)
        await self._advance_watermarks(group.group_id, result, candidates)

        if (
            not candidates.recovering
            and not group.hide_media_text
            and self._host._should_notify_no_updates(result, notify_no_updates, group)
        ):
            self._host._push_stage("send")
            await self._host._send_no_update_notice(result, group.send_target_interval)

    async def _flush_buffered(
        self,
        group: ScheduleGroup,
        result: ScheduledCheckResult,
        seen_map: dict[str, list[str]],
        prepared: PreparedDispatch,
    ) -> None:
        batches = prepared.pending_batches
        try:
            await self._host._send_prepared_batches(
                batches,
                result,
                prepared.buffered_targets,
                group.send_target_interval,
                group.send_user_interval,
                record_merge_placeholders=not prepared.immediate_targets,
                merge_existing_stats=bool(prepared.immediate_targets),
                group_label=prepared.group_label,
                batch_summary=prepared.batch_summary,
                history_group_id=group.group_id,
                history_source="scheduled",
            )
            for batch in batches:
                await self._commit_delivered_batch(
                    group.group_id, result.targets, batch, seen_map
                )
        finally:
            await self._host._cleanup_batch_media_many(batches)

    async def _commit_delivered_batch(
        self,
        group_id: str,
        targets: list[str],
        batch: PendingTweetBatch,
        seen_map: dict[str, list[str]],
    ) -> None:
        # seen 是分组共享的。显式处理的发送失败也算终态，尚未尝试的目标不算。
        if not self._host._all_targets_delivered(targets, batch):
            return
        ids = [tweet.status_id for tweet in batch.tweets if tweet.status_id]
        if ids:
            await self._host._store_incremental_seen_ids(
                group_id, batch.username, ids, seen_map, handled=True
            )

    async def _backfill_copies(
        self, group_id: str, candidates: CandidateCollectionResult
    ) -> None:
        owners = candidates.owners
        seen_map = candidates.seen_map
        for username, status_ids in candidates.candidate_sources.items():
            handled = [
                sid
                for sid in status_ids
                if sid in owners
                and owners[sid] != username
                and sid in seen_map.get(owners[sid], [])
            ]
            if handled:
                await self._host._store_incremental_seen_ids(
                    group_id, username, handled, seen_map, handled=True
                )

    async def _rebuild_incomplete_baselines(
        self,
        group: ScheduleGroup,
        result: ScheduledCheckResult,
        candidates: CandidateCollectionResult,
    ) -> None:
        for username, rebuild in candidates.incomplete_baseline_candidates.items():
            source_label = format_subscription_source(username, group.group_type)
            if not rebuild.selected_ids.issubset(candidates.seen_map.get(username, [])):
                result.source_statuses[username] = SourceStatus.BASELINE_REBUILD_FAILED
                rebuild_error = "本轮推送仍有内容未处理，保留旧水位"
                result.baseline_rebuild_failed_users[username] = rebuild_error
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 定时抓取 {source_label} 扫描未完整，{rebuild_error}",
                )
                continue
            await self._host._commit_baseline_rebuild(
                group=group,
                username=username,
                source_label=source_label,
                seen_map=candidates.seen_map,
                baseline_ids=rebuild.baseline_ids,
                result=result,
                outcome_note=(
                    f"已按单轮推送上限 {group.max_tweets_per_check} 条处理"
                    "并自动重建基准，旧积压可能被跳过"
                ),
            )

    async def _advance_watermarks(
        self,
        group_id: str,
        result: ScheduledCheckResult,
        candidates: CandidateCollectionResult,
    ) -> None:
        for username, (anchors, selected) in candidates.watermark_candidates.items():
            if not selected.issubset(candidates.seen_map.get(username, [])):
                result.source_statuses[username] = SourceStatus.DELIVERY_FAILED
                continue
            await self._host._set_scan_watermark(group_id, username, anchors)
            if username not in result.filtered_empty_users:
                result.source_statuses[username] = SourceStatus.UPDATED

    # 平台提交、分块回执与中断恢复

    def check_scheduled_send(self) -> None:
        if getattr(self._host, "_active_push", None) is not None:
            self._host._push_checkpoint()

    async def unsent_target_tweets(self, group_id, target, tweets):
        if getattr(self._host, "_active_push", None) is None:
            return tweets
        previous = await self._host.storage.get_schedule_deliveries(
            group_id, target, [tweet.status_id for tweet in tweets]
        )
        return [tweet for tweet in tweets if tweet.status_id not in previous]

    async def submit_scheduled_target(self, group_id, target, batches, send):
        host = self._host
        check = getattr(host, "_active_push", None)
        if check is None:
            return await send()
        host._push_stage("send", check.current, check.total)
        host._push_checkpoint()
        items = [
            (batch.username, batch.instance, tweet)
            for batch, tweets in batches
            for tweet in tweets
        ]
        ids = [tweet.status_id for _, _, tweet in items]
        sources = scheduler_format_limited_values(
            [
                format_subscription_source(batch.username, check.result.group_type)
                for batch, _ in batches
            ],
            limit=3,
        )
        scope = f"group={group_id}, source={sources}"
        try:
            await host.storage.begin_schedule_delivery(
                group_id, target, items, submitted=False
            )
        except Exception as exc:
            safe_block_log(
                "error",
                f"[NitterTweets] 保存待发送记录失败: {scope}, error={exc}",
            )
            raise PushStopped("push_storage_failed") from exc
        check.pending_submission_ids.clear()
        completed: dict[str, TweetDeliveryReceipt] = {}
        items_by_id = {item[2].status_id: item for item in items}

        async def record_submitting(chunk_ids):
            try:
                await host.storage.begin_schedule_delivery(
                    group_id, target, [items_by_id[sid] for sid in chunk_ids]
                )
            except Exception as exc:
                safe_block_log(
                    "error",
                    f"[NitterTweets] 保存待发送记录失败: {scope}, error={exc}",
                )
                raise PushStopped("push_storage_failed") from exc

        async def record_completed(receipt: ChunkDeliveryReceipt):
            host._track_chunk_receipt(completed, receipt)
            await host._settle_scheduled_target(
                group_id,
                target,
                [completed[sid] for sid in receipt.status_ids if sid in completed],
                scope=scope,
                count_outcomes=False,
            )
            # A later checkpoint can submit the same tweet again.
            check.pending_submission_ids.difference_update(receipt.status_ids)

        ids_token = platform_tweet_ids.set(tuple(ids))
        completed_token = platform_chunk_completed.set(record_completed)
        submitting_token = platform_submitting.set(record_submitting)
        try:
            host._push_checkpoint()
            outcome = await send()
        except (PushStopped, asyncio.CancelledError):
            await host._settle_interrupted_target(
                group_id, target, ids, completed, scope
            )
            raise
        except Exception as exc:
            await host._settle_interrupted_target(
                group_id, target, ids, completed, scope, error=exc
            )
            raise
        finally:
            platform_submitting.reset(submitting_token)
            platform_chunk_completed.reset(completed_token)
            platform_tweet_ids.reset(ids_token)
        receipt = build_chunk_receipt(ids, outcome)
        settled_ids = {row.status_id for row in receipt.tweets}
        unattempted = [sid for sid in ids if sid not in settled_ids]
        await host._settle_scheduled_target(
            group_id,
            target,
            [completed.get(row.status_id, row) for row in receipt.tweets],
            unattempted,
            scope=scope,
        )
        return outcome

    @staticmethod
    def track_chunk_receipt(
        completed: dict[str, TweetDeliveryReceipt], receipt: ChunkDeliveryReceipt
    ) -> None:
        for row in receipt.tweets:
            previous = completed.get(row.status_id)
            # A later retry can resolve a failure. Keep a confirmed split receipt
            # when an enclosing chunk only reports the aggregate outcome.
            if previous is None or (
                row.record_history
                and row.status in {"success", "partial_failed", "uncertain"}
                and (
                    not previous.record_history
                    or (previous.status == "failed" and not receipt.aggregate)
                )
            ):
                completed[row.status_id] = row

    async def settle_interrupted_target(
        self, group_id, target, ids, completed, scope, *, error=None
    ):
        rows = []
        unsent = []
        for sid in ids:
            row = completed.get(sid)
            if row and row.record_history and row.status != "failed":
                rows.append(row)
            elif sid in self._host._active_push.pending_submission_ids:
                rows.append(
                    TweetDeliveryReceipt(
                        sid, "uncertain", "发送中断，平台投递结果待核实", True
                    )
                )
            elif row is not None:
                rows.append(row)
            elif error is not None:
                rows.append(TweetDeliveryReceipt(sid, "failed", str(error), True))
            else:
                unsent.append(sid)
        await self._host._settle_scheduled_target(
            group_id, target, rows, unsent, scope=scope
        )

    async def settle_scheduled_target(
        self, group_id, target, rows, unsent=(), *, scope, count_outcomes=True
    ):
        try:
            await self._host.storage.settle_schedule_delivery(
                group_id, target, rows, unsent
            )
        except Exception as exc:
            safe_block_log(
                "error",
                f"[NitterTweets] 保存投递结果失败: {scope}, error={exc}",
            )
            raise PushStopped("push_storage_failed") from exc
        result = self._host._active_push.result
        if count_outcomes:
            statuses = [
                "skipped" if was_skipped(target, row.status_id) else row.status
                for row in rows
                if row.record_history
            ]
            result.delivery_outcomes.update(statuses)
            if statuses:
                result.target_outcomes.setdefault(target, set()).update(statuses)
        result.cleared_delivery_intents += len(unsent)

    # 目标过滤、即时投递与媒体清理

    @property
    def send_batch_summary_enabled(self) -> bool:
        return parse_config_bool(
            config_get(
                getattr(self._host, "config", {}), "send_batch_summary_enabled", True
            ),
            True,
        )

    def tweets_for_target(
        self,
        batch: PendingTweetBatch,
        target_umo: str,
        result: ScheduledCheckResult | None = None,
    ) -> tuple[list, int]:
        host = self._host
        reader = getattr(host, "config_reader", None)
        blocked_users_cache = getattr(host, "_target_blocked_users_cache", None)
        if blocked_users_cache is None:
            try:
                blocked_users_cache = (
                    reader.target_blocked_users() if reader is not None else {}
                )
            except Exception as exc:
                safe_block_log(
                    "warning",
                    "[NitterTweets] 读取目标作者黑名单失败，"
                    "本轮跳过目标黑名单过滤: "
                    f"error={type(exc).__name__}",
                )
                blocked_users_cache = {}
            host._target_blocked_users_cache = blocked_users_cache
        blocked_users = {
            str(username).casefold()
            for username in blocked_users_cache.get(target_umo, [])
        }
        if not blocked_users:
            return batch.tweets, 0

        allowed_tweets = [
            tweet
            for tweet in batch.tweets
            if str(getattr(tweet, "username", "") or "").casefold() not in blocked_users
        ]
        filtered_count = len(batch.tweets) - len(allowed_tweets)
        if filtered_count and result is not None:
            result.target_blocked_filtered += filtered_count
            host._log_verbose_info(
                "[NitterTweets] 按推送目标过滤作者: "
                f"source={batch.username}, "
                f"filtered={filtered_count}"
            )
        return allowed_tweets, filtered_count

    async def send_no_update_notice(
        self, result: ScheduledCheckResult, target_interval: float
    ) -> None:
        text = result.format_message("Nitter 定时检查无更新")
        success = 0
        for target_index, umo in enumerate(result.targets):
            try:
                chain = MessageChain([Plain(text)])
                await before_platform_send()
                sent = await self._host.context.send_message(umo, chain)
                if sent is not False:
                    success += 1
                else:
                    safe_block_log(
                        "warning",
                        "[NitterTweets] 发送无更新提示失败: "
                        "error=未找到目标平台或平台不支持主动发送",
                    )
            except Exception as exc:
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 发送无更新提示失败: error={delivery_reason(exc)}",
                )
            if target_index < len(result.targets) - 1 and target_interval > 0:
                await wait_before_platform_retry(target_interval, asyncio.sleep)
        self._host._log_verbose_info(
            f"[NitterTweets] 无更新提示发送完成: success={success}/{len(result.targets)}"
        )

    async def send_or_buffer_immediate_batch(
        self,
        batch: PendingTweetBatch,
        group: ScheduleGroup,
        pending_batches: list[PendingTweetBatch],
        result: ScheduledCheckResult,
        immediate_targets: list[str],
        buffered_targets: list[str],
        target_interval: float,
        user_interval: float,
        group_label: str,
        immediate_batch_summary_tracker: BatchSummaryTracker,
        immediate_batches_sent: int,
        seen_map: dict[str, list[str]],
        *,
        batch_progress: tuple[int, int],
    ) -> tuple[list[PendingTweetBatch], int]:
        host = self._host
        buffered = False
        try:
            if immediate_targets:
                if immediate_batches_sent > 0 and user_interval > 0:
                    await wait_before_platform_retry(user_interval, asyncio.sleep)
                await host._send_per_user_updates(
                    [batch],
                    result,
                    immediate_targets,
                    target_interval,
                    0.0,
                    group_label=group_label,
                    batch_summary_tracker=immediate_batch_summary_tracker,
                    batch_progress=batch_progress,
                    history_group_id=group.group_id,
                    history_source="scheduled",
                )
                immediate_batches_sent += 1
            if buffered_targets:
                pending_batches.append(batch)
                buffered = True
            elif immediate_targets:
                await self._commit_delivered_batch(
                    group.group_id, immediate_targets, batch, seen_map
                )
        finally:
            # 只有成功移交给缓冲队列的批次才能留到合并投递后清理。
            if not buffered:
                await host._cleanup_batch_media(batch)
        return pending_batches, immediate_batches_sent

    async def cleanup_batch_media(self, batch: PendingTweetBatch) -> None:
        """Clean one prepared batch at most once, shielding active cleanup from cancellation."""
        if batch.media_cleaned:
            return
        batch.media_cleaned = True
        work = asyncio.create_task(
            asyncio.to_thread(self._host.media.cleanup_after_send, batch.tweets)
        )
        cancelled: asyncio.CancelledError | None = None
        while not work.done():
            try:
                await asyncio.wait({work})
            except asyncio.CancelledError as exc:
                cancelled = exc
        exc = work.exception()
        if exc is not None:
            batch.media_cleaned = False
            if cancelled is not None:
                raise cancelled from exc
            raise exc
        if cancelled is not None:
            raise cancelled

    async def cleanup_batch_media_many(self, batches: list[PendingTweetBatch]) -> None:
        cancelled: asyncio.CancelledError | None = None
        for batch in batches:
            try:
                await self._host._cleanup_batch_media(batch)
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
            except Exception as exc:
                safe_block_log(
                    "warning",
                    "[NitterTweets] 批量媒体清理失败，继续清理其余批次: "
                    f"source={format_subscription_source(batch.username)}, error={type(exc).__name__}",
                )
        if cancelled is not None:
            raise cancelled

    async def _pending_target_batches(
        self,
        group_id: str,
        target: str,
        batches: list[PendingTweetBatch],
        result: ScheduledCheckResult,
        on_target_delivered,
    ) -> tuple[list[tuple[PendingTweetBatch, list[TweetItem]]], int]:
        """过滤目标黑名单和已结算的回执，没有剩余推文的批次可直接完成。"""
        host = self._host
        host._check_scheduled_send()
        pending = []
        filtered = 0
        for batch in batches:
            if target in batch.delivered_targets:
                continue
            tweets, count = host._tweets_for_target(batch, target, result)
            tweets = await host._unsent_target_tweets(group_id, target, tweets)
            filtered += count
            if tweets:
                pending.append((batch, tweets))
            else:
                await host._mark_batch_target_delivered(
                    batch, target, on_target_delivered
                )
        return pending, filtered

    async def _finish_target(
        self,
        group_id: str,
        target: str,
        batches: list[tuple[PendingTweetBatch, list[TweetItem]]],
        source: str,
        on_target_delivered,
        outcome: SendOutcome | MergedSendOutcome,
    ) -> bool:
        """成功与已处理的失败均结束该目标。受控推送已在结算回执时写入历史。"""
        host = self._host
        success = delivery_history_status(outcome) == "success"
        attempted = getattr(outcome, "attempted_status_ids", None)
        attempted_set = (
            None if attempted is None else {str(sid) for sid in attempted if str(sid)}
        )
        for batch, tweets in batches:
            if attempted_set is not None and any(
                str(tweet.status_id) not in attempted_set
                for tweet in tweets
                if tweet.status_id
            ):
                continue
            await host._mark_batch_target_delivered(batch, target, on_target_delivered)
        if getattr(host, "_active_push", None) is not None:
            return success

        # 兼容单独调用发送入口的宿主。部分送达时按整个目标的回执筛选历史。
        candidate_tweets = [
            tweet
            for _, tweets in batches
            for tweet in tweets
            if attempted_set is None
            or not tweet.status_id
            or str(tweet.status_id) in attempted_set
        ]
        history_ids = set(host._delivery_history_status_ids(outcome, candidate_tweets))
        for batch, tweets in batches:
            ids = tuple(
                str(tweet.status_id)
                for tweet in tweets
                if tweet.status_id
                and str(tweet.status_id) in history_ids
                and (attempted_set is None or str(tweet.status_id) in attempted_set)
            )
            if ids:
                await host._record_batch_push_history(
                    group_id,
                    batch,
                    target,
                    source,
                    delivery_status=host._delivery_history_status(outcome),
                    delivery_error=host._delivery_history_error(outcome),
                    status_ids=ids,
                )
        return success

    async def _fail_target(
        self,
        group_id: str,
        target: str,
        batches: list[tuple[PendingTweetBatch, list[TweetItem]]],
        source: str,
        on_target_delivered,
        error: Exception,
    ) -> None:
        """仅在推文发送调用抛错时执行。概括发送异常和取消不走这里。"""
        host = self._host
        for batch, tweets in batches:
            await host._mark_batch_target_delivered(batch, target, on_target_delivered)
            if getattr(host, "_active_push", None) is None:
                await host._record_failed_batch_push_history(
                    group_id, batch, target, source, tweets, str(error)
                )

    async def _send_target_summary(
        self,
        target: str,
        tracker: BatchSummaryTracker | None,
        filtered: int,
        result: ScheduledCheckResult,
    ) -> None:
        host = self._host
        if tracker is None or filtered or not host.send_batch_summary_enabled:
            return
        summary = tracker.for_target(target)
        if not summary:
            return
        host._check_scheduled_send()
        outcome = await host.sender.send_summary_to_umo(host.context, target, summary)
        if not outcome.success:
            safe_block_log(
                "warning",
                "[NitterTweets] 定时推送概括发送失败: "
                f"error={delivery_reason(outcome.error)}",
            )
        if outcome.warning:
            result.delivery_warnings.append(outcome.warning)
        # 平台返回失败也只尝试一次，避免每条推文都重复发送概括。
        tracker.mark_delivered(target)

    async def send_per_user_updates(
        self,
        batches,
        result: ScheduledCheckResult,
        targets: list[str],
        target_interval: float,
        user_interval: float,
        merge_existing_stats: bool = False,
        group_label: str = "",
        batch_summary: str = "",
        batch_summary_tracker: BatchSummaryTracker | None = None,
        batch_progress: tuple[int, int] | None = None,
        on_target_delivered=None,
        history_group_id: str = "",
        history_source: str = "scheduled",
    ) -> int:
        host = self._host
        if batch_summary and batch_summary_tracker is None:
            batch_summary_tracker = BatchSummaryTracker(batch_summary)

        total_success = 0
        for batch_index, batch in enumerate(batches):
            success = 0
            attempted = 0
            for target_index, umo in enumerate(targets):
                (
                    target_batches,
                    target_filtered_count,
                ) = await self._pending_target_batches(
                    history_group_id, umo, [batch], result, on_target_delivered
                )
                if not target_batches:
                    continue
                _, target_tweets = target_batches[0]
                attempted += 1
                send_attempted = False
                send_settled = False
                try:
                    header_text = host._scheduled_update_header(batch, batch_progress)
                    await self._send_target_summary(
                        umo, batch_summary_tracker, target_filtered_count, result
                    )
                    tweet_start_index = host._scheduled_tweet_start_index(
                        batch,
                        batch_progress,
                    )
                    send_kwargs = {
                        "group_label": group_label,
                        "header_text": header_text,
                        "batch_summary": "",
                        "tweet_start_index": tweet_start_index,
                    }
                    if batch.media_only:
                        send_kwargs["media_only"] = True
                    send_kwargs["omit_status_url"] = bool(
                        getattr(batch, "omit_status_url", True)
                    )
                    send_kwargs["hide_original_when_translated"] = bool(
                        getattr(batch, "hide_original_when_translated", False)
                    )
                    send_attempted = True
                    sender = (
                        host.sender.without_media_text()
                        if batch.hide_media_text
                        else host.sender
                    )
                    outcome = await host._submit_scheduled_target(
                        history_group_id,
                        umo,
                        target_batches,
                        lambda: sender.send_to_umo_with_outcome(
                            host.context,
                            umo,
                            batch.username,
                            batch.instance,
                            target_tweets,
                            **send_kwargs,
                        ),
                    )
                    delivery_complete = await self._finish_target(
                        history_group_id,
                        umo,
                        target_batches,
                        history_source,
                        on_target_delivered,
                        outcome,
                    )
                    send_settled = True
                    if delivery_complete:
                        success += 1
                    if outcome.warning:
                        result.delivery_warnings.append(outcome.warning)
                except Exception as exc:
                    safe_block_log(
                        "warning",
                        "[NitterTweets] 定时推送失败: "
                        f"source={format_subscription_source(batch.username, result.group_type)}, "
                        f"error={delivery_reason(exc)}",
                    )
                    if send_attempted and not send_settled:
                        await self._fail_target(
                            history_group_id,
                            umo,
                            target_batches,
                            history_source,
                            on_target_delivered,
                            exc,
                        )
                if target_index < len(targets) - 1 and target_interval > 0:
                    await wait_before_platform_retry(target_interval, asyncio.sleep)
            host._record_scheduled_push(
                result,
                batch,
                success,
                attempted,
                merge_existing_stats=merge_existing_stats,
            )
            total_success += success
            if batch_progress:
                progress_text = f" progress={batch_progress[0]}/{batch_progress[1]}"
            elif len(batches) > 1:
                progress_text = f" progress={batch_index + 1}/{len(batches)}"
            else:
                progress_text = ""
            host._log_verbose_info(
                f"[NitterTweets] 推送完成{progress_text}: "
                f"source={format_subscription_source(batch.username, result.group_type)}, "
                f"tweets={len(batch.tweets)}, "
                f"targets={success}/{len(targets)}"
            )
            if batch_index < len(batches) - 1 and user_interval > 0:
                await wait_before_platform_retry(user_interval, asyncio.sleep)
        return total_success

    # 历史重推的单目标发送

    async def send_replay_to_umo(
        self,
        umo: str,
        batches: list[PendingTweetBatch],
        *,
        group_id: str,
        group_label: str,
        omit_status_url: bool,
        hide_original_when_translated: bool,
    ) -> MergedSendOutcome:
        """批量重推单目标发送：满足合并条件走合并转发管线，否则逐条直发。

        重推是恢复动作：逐条直发时每条推文独立成功/失败，
        避免整包大消息被平台一次性拒收。
        """
        host = self._host
        merge_applies = host.sender.supports_merged_forward_for_umo(
            host.context, umo
        ) and host._should_merge_batches(batches, host._merge_tweet_threshold())
        if not merge_applies:
            return await host._send_replay_tweets_individually(
                umo,
                batches,
                group_id=group_id,
                group_label=group_label,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
            )
        completed: dict[str, TweetDeliveryReceipt] = {}
        submitted = set()

        async def record_submitting(chunk_ids):
            submitted.update(chunk_ids)

        tweet_ids = host._status_ids_for_history(
            tweet for batch in batches for tweet in batch.tweets
        )
        ids_token = platform_tweet_ids.set(tweet_ids)
        submitting_token = platform_submitting.set(record_submitting)
        completed_token = platform_chunk_completed.set(
            lambda receipt: host._track_chunk_receipt(completed, receipt)
        )
        try:
            outcome = await host.sender.send_merged_to_umo(
                host.context,
                umo,
                host._tweet_batches(batches),
                group_label=group_label,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                replay=True,
            )
        except Exception as exc:
            outcome = MergedSendOutcome(
                success=False,
                mode="failed",
                error=str(exc) or "send failed",
                delivery_status="failed",
                attempted_status_ids=tuple(submitted | completed.keys()),
            )
        finally:
            platform_chunk_completed.reset(completed_token)
            platform_submitting.reset(submitting_token)
            platform_tweet_ids.reset(ids_token)
        receipt = build_chunk_receipt(tweet_ids, outcome)
        rows = {row.status_id: row for row in receipt.tweets}
        rows.update(
            {row.status_id: row for row in completed.values() if row.record_history}
        )
        for batch in batches:
            for tweet in batch.tweets:
                row = rows.get(str(tweet.status_id or ""))
                if row and row.record_history:
                    await host._record_tweet_push_history(
                        group_id, batch, tweet, umo, "replay", row.status, row.error
                    )
        return outcome

    async def send_replay_tweets_individually(
        self,
        umo: str,
        batches: list[PendingTweetBatch],
        *,
        group_id: str,
        group_label: str,
        omit_status_url: bool,
        hide_original_when_translated: bool,
    ) -> MergedSendOutcome:
        host = self._host
        delivered: list[str] = []
        errors: list[str] = []
        warnings: list[str] = []
        delivered_count = 0
        total = sum(len(batch.tweets) for batch in batches)
        sent_count = 0
        for batch in batches:
            for tweet in batch.tweets:
                try:
                    outcome = await host.sender.send_to_umo_with_outcome(
                        host.context,
                        umo,
                        batch.username,
                        batch.instance,
                        [tweet],
                        group_label=group_label if sent_count == 0 else "",
                        tweet_start_index=sent_count + 1,
                        omit_status_url=omit_status_url,
                        hide_original_when_translated=hide_original_when_translated,
                    )
                except Exception as exc:
                    outcome = SendOutcome(
                        success=False,
                        error=str(exc) or "send failed",
                        delivery_status="failed",
                    )
                error = host._delivery_history_error(outcome)
                await host._record_tweet_push_history(
                    group_id,
                    batch,
                    tweet,
                    umo,
                    "replay",
                    host._delivery_history_status(outcome),
                    error,
                )
                sent_count += 1
                if host._delivery_is_complete(outcome):
                    delivered_count += 1
                    status_id = str(getattr(tweet, "status_id", "") or "")
                    if status_id:
                        delivered.append(status_id)
                else:
                    if error:
                        errors.append(error)
                    warning = str(getattr(outcome, "warning", "") or "")
                    if warning:
                        warnings.append(warning)
        if delivered_count == 0:
            success, aggregated_status = False, "failed"
        elif delivered_count == total:
            success, aggregated_status = True, "success"
        else:
            success, aggregated_status = True, "partial_failed"
        unique_errors = list(dict.fromkeys(errors))
        return MergedSendOutcome(
            success=success,
            mode="direct_per_tweet",
            error="; ".join(unique_errors),
            warning="; ".join(dict.fromkeys(warnings)),
            delivery_status=aggregated_status,
            delivery_error="; ".join(unique_errors),
            delivered_status_ids=tuple(dict.fromkeys(delivered)),
        )

    # 投递统计与历史记录

    @staticmethod
    def scheduled_update_header(
        batch: PendingTweetBatch, batch_progress: tuple[int, int] | None = None
    ) -> str:
        del batch, batch_progress
        return ""

    @staticmethod
    def scheduled_tweet_start_index(
        batch: PendingTweetBatch,
        batch_progress: tuple[int, int] | None = None,
    ) -> int:
        if batch_progress and batch_progress[0] > 0:
            return batch_progress[0]
        if batch.tweet_index > 0:
            return max(batch.tweet_index - len(batch.tweets) + 1, 1)
        return 1

    def log_ai_process_results(
        self,
        username: str,
        tweets,
        translation_report=None,
        progress_index: int = 0,
        progress_total: int = 0,
    ) -> None:
        total = progress_total or len(tweets)
        start = progress_index or 1
        if translation_report is None:
            return
        for offset, tweet in enumerate(tweets):
            safe_block_log(
                "debug",
                self._format_summary(
                    username,
                    tweet,
                    translation_report,
                    start + offset,
                    total,
                ),
            )

    def record_scheduled_push(
        self,
        result: ScheduledCheckResult,
        batch: PendingTweetBatch,
        success_targets: int,
        total_targets: int,
        *,
        merge_existing_stats: bool = False,
    ) -> None:
        batch_key = self._host._scheduled_batch_key(batch)
        if merge_existing_stats:
            for push in result.pushes:
                if push.batch_key == batch_key:
                    push.success_targets += success_targets
                    push.total_targets += total_targets
                    return
        result.pushes.append(
            ScheduledPushResult(
                username=batch.username,
                new_count=len(batch.tweets),
                success_targets=success_targets,
                total_targets=total_targets,
                batch_key=batch_key,
            )
        )

    @staticmethod
    def scheduled_batch_key(batch: PendingTweetBatch) -> str:
        status_ids = tuple(
            str(getattr(tweet, "status_id", "")) for tweet in batch.tweets
        )
        return repr((batch.username, batch.instance, status_ids))

    async def record_batch_push_history(
        self,
        group_id: str,
        batch: PendingTweetBatch,
        target_umo: str,
        source: str,
        delivery_status: str = "success",
        delivery_error: str = "",
        status_ids: tuple[str, ...] | None = None,
    ) -> None:
        if not group_id:
            return
        selected_status_ids = None if status_ids is None else set(status_ids)
        for tweet in batch.tweets:
            status_id = getattr(tweet, "status_id", "")
            if (
                selected_status_ids is not None
                and str(status_id) not in selected_status_ids
            ):
                continue
            await self._host._record_tweet_push_history(
                group_id,
                batch,
                tweet,
                target_umo,
                source,
                delivery_status,
                delivery_error,
            )

    async def record_tweet_push_history(
        self,
        group_id: str,
        batch: PendingTweetBatch,
        tweet: TweetItem,
        target_umo: str,
        source: str,
        delivery_status: str,
        delivery_error: str,
    ) -> None:
        if not getattr(tweet, "status_id", ""):
            return
        try:
            await self._host.storage.record_push_history(
                group_id,
                batch.username,
                tweet,
                target_umo,
                source,
                batch.instance,
                delivery_status,
                delivery_error,
            )
        except Exception as exc:
            safe_block_log(
                "warning",
                "[NitterTweets] 记录推送历史失败: "
                f"group={group_id}, source={format_subscription_source(batch.username)}, "
                f"status={tweet.status_id}, error={type(exc).__name__}",
            )

    async def record_failed_batch_push_history(
        self,
        group_id: str,
        batch: PendingTweetBatch,
        target_umo: str,
        source: str,
        tweets,
        error: str,
    ) -> None:
        status_ids = self._host._status_ids_for_history(tweets)
        if not status_ids:
            return
        await self._host._record_batch_push_history(
            group_id,
            batch,
            target_umo,
            source,
            delivery_status="failed",
            delivery_error=str(error or "send failed"),
            status_ids=status_ids,
        )

    # 合并投递与批次路由

    async def send_merged_updates(
        self,
        batches: list[PendingTweetBatch],
        result: ScheduledCheckResult,
        targets: list[str],
        target_interval: float,
        group_label: str = "",
        batch_summary: str = "",
        on_target_delivered=None,
        history_group_id: str = "",
        history_source: str = "scheduled",
    ) -> None:
        host = self._host
        success = 0
        attempts = 0
        for target_index, umo in enumerate(targets):
            target_batches, target_filtered_count = await self._pending_target_batches(
                history_group_id, umo, batches, result, on_target_delivered
            )
            if not target_batches:
                continue
            attempts += 1
            send_attempted = False
            send_settled = False
            try:
                target_batch_objects = [item[0] for item in target_batches]
                merge_kwargs = {
                    "omit_status_url": all(
                        bool(getattr(batch, "omit_status_url", True))
                        for batch in target_batch_objects
                    ),
                    "hide_original_when_translated": all(
                        bool(getattr(batch, "hide_original_when_translated", False))
                        for batch in target_batch_objects
                    ),
                }
                if any(batch.media_only for batch in target_batch_objects):
                    merge_kwargs["media_only"] = True
                send_attempted = True
                sender = (
                    host.sender.without_media_text()
                    if all(batch.hide_media_text for batch in target_batch_objects)
                    else host.sender
                )
                outcome = await host._submit_scheduled_target(
                    history_group_id,
                    umo,
                    target_batches,
                    lambda: sender.send_merged_to_umo(
                        host.context,
                        umo,
                        [
                            (batch.username, batch.instance, tweets)
                            for batch, tweets in target_batches
                        ],
                        group_label=group_label,
                        batch_summary=("" if target_filtered_count else batch_summary),
                        **merge_kwargs,
                    ),
                )
                delivery_complete = await self._finish_target(
                    history_group_id,
                    umo,
                    target_batches,
                    history_source,
                    on_target_delivered,
                    outcome,
                )
                send_settled = True
                if delivery_complete:
                    success += 1
                if outcome.success:
                    if outcome.warning:
                        result.delivery_warnings.append(outcome.warning)
                    if outcome.mode not in {
                        "full_forward",
                        "raw_forward",
                        "forward_without_videos",
                        "raw_forward_without_videos",
                        "uncertain_delivery",
                    }:
                        host._log_verbose_info(
                            f"[NitterTweets] QQ 合并推送使用普通发送路径：mode={outcome.mode}"
                        )
                else:
                    safe_block_log(
                        "warning",
                        f"[NitterTweets] 定时合并推送失败: "
                        f"error={delivery_reason(outcome.error)}",
                    )
            except Exception as exc:
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 定时合并推送失败: error={delivery_reason(exc)}",
                )
                if send_attempted and not send_settled:
                    await self._fail_target(
                        history_group_id,
                        umo,
                        target_batches,
                        history_source,
                        on_target_delivered,
                        exc,
                    )
            if target_index < len(targets) - 1 and target_interval > 0:
                await wait_before_platform_retry(target_interval, asyncio.sleep)

        result.merged_push_success_targets = success
        result.merged_push_total_targets = attempts
        host._log_verbose_info(
            f"[NitterTweets] 合并推送完成: tweets={result.new_tweet_count}, "
            f"users={len(batches)}, qq_targets={success}/{attempts}"
        )

    async def send_prepared_batches(
        self,
        batches: list[PendingTweetBatch],
        result: ScheduledCheckResult,
        targets: list[str],
        target_interval: float,
        user_interval: float,
        record_merge_placeholders: bool = True,
        merge_existing_stats: bool = False,
        group_label: str = "",
        batch_summary: str = "",
        on_target_delivered=None,
        history_group_id: str = "",
        history_source: str = "scheduled",
    ) -> None:
        host = self._host
        if host._should_merge_batches(batches, result.merge_tweet_threshold):
            merge_targets, ordinary_targets = host._split_merge_targets(targets)
        else:
            merge_targets, ordinary_targets = [], targets

        if merge_targets:
            result.push_mode = (
                "mixed" if ordinary_targets or result.pushes else "merged"
            )
        else:
            result.push_mode = "per_user"

        if ordinary_targets or not merge_targets:
            await host._send_per_user_updates(
                batches,
                result,
                ordinary_targets,
                target_interval,
                user_interval,
                merge_existing_stats=merge_existing_stats,
                group_label=group_label,
                batch_summary=batch_summary,
                on_target_delivered=on_target_delivered,
                history_group_id=history_group_id,
                history_source=history_source,
            )
            if not merge_targets:
                return
            if target_interval > 0:
                await wait_before_platform_retry(target_interval, asyncio.sleep)
        elif record_merge_placeholders:
            for batch in batches:
                result.pushes.append(
                    ScheduledPushResult(
                        username=batch.username,
                        new_count=len(batch.tweets),
                        success_targets=0,
                        total_targets=0,
                        batch_key=host._scheduled_batch_key(batch),
                    )
                )
        await host._send_merged_updates(
            batches,
            result,
            merge_targets,
            target_interval,
            group_label=group_label,
            batch_summary=batch_summary,
            on_target_delivered=on_target_delivered,
            history_group_id=history_group_id,
            history_source=history_source,
        )

    # 目标终态、拆分与概括

    @staticmethod
    async def mark_batch_target_delivered(
        batch: PendingTweetBatch,
        target: str,
        on_target_delivered=None,
    ) -> None:
        """Mark a target handled, whether delivery succeeded or was skipped."""
        if on_target_delivered is None:
            batch.delivered_targets.add(target)
            return
        result = on_target_delivered(batch, target)
        if inspect.isawaitable(result):
            await result
        batch.delivered_targets.add(target)

    @classmethod
    def delivery_history_status_ids(cls, outcome, tweets) -> tuple[str, ...]:
        """Return the tweet IDs that should be persisted for this outcome."""
        return delivery_history_ids(outcome, cls.status_ids_for_history(tweets))

    @staticmethod
    def status_ids_for_history(tweets) -> tuple[str, ...]:
        return tuple(
            str(getattr(tweet, "status_id", "") or "")
            for tweet in tweets
            if str(getattr(tweet, "status_id", "") or "")
        )

    delivery_history_status = staticmethod(delivery_history_status)
    delivery_history_error = staticmethod(delivery_history_error)
    delivery_is_complete = staticmethod(delivery_is_complete)

    @staticmethod
    def all_targets_delivered(targets: list[str], batch: PendingTweetBatch) -> bool:
        """Check that every target reached a terminal handled state."""
        return bool(targets) and set(targets).issubset(batch.delivered_targets)

    def merge_tweet_threshold(self) -> int:
        return configured_merge_tweet_threshold(self._host.config)

    @staticmethod
    def should_merge_batches(batches: list[PendingTweetBatch], threshold: int) -> bool:
        if threshold <= 0:
            return False
        return sum(len(batch.tweets) for batch in batches) >= threshold

    def split_immediate_targets(
        self, targets: list[str], merge_threshold: int
    ) -> tuple[list[str], list[str]]:
        if merge_threshold <= 0:
            return targets, []
        split = getattr(self._host, "_split_merge_targets", self.split_merge_targets)
        merge_targets, ordinary_targets = split(targets)
        if not merge_targets:
            return targets, []
        return ordinary_targets, merge_targets

    @staticmethod
    def dedupe_targets(targets: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for target in targets:
            if not target or target in seen:
                continue
            seen.add(target)
            result.append(target)
        return result

    def split_merge_targets(self, targets: list[str]) -> tuple[list[str], list[str]]:
        merge_targets = []
        ordinary_targets = []
        for umo in targets:
            if self._host.sender.supports_merged_forward_for_umo(
                self._host.context, umo
            ):
                merge_targets.append(umo)
            else:
                ordinary_targets.append(umo)
        return merge_targets, ordinary_targets

    def order_targets_for_push(self, targets: list[str]) -> list[str]:
        merge_targets, ordinary_targets = self.split_merge_targets(targets)
        return ordinary_targets + merge_targets

    @staticmethod
    def tweet_batches(batches: list[PendingTweetBatch]) -> list[tuple[str, str, list]]:
        return [(batch.username, batch.instance, batch.tweets) for batch in batches]

    @staticmethod
    def format_push_batch_summary(
        batches: list[PendingTweetBatch],
        group_label: str,
        action_text: str,
        group_type: str = "blogger",
    ) -> str:
        if not batches:
            return ""
        return TweetMessageRenderer.format_batch_summary(
            DispatchStage.tweet_batches(batches),
            group_label=group_label,
            action_text=action_text,
            group_type=group_type,
        )

    @staticmethod
    def append_fetch_failure_summary(
        summary: str,
        failed_users: dict[str, str],
        group_type: str = "blogger",
    ) -> str:
        if not failed_users:
            return summary
        failed_items = []
        for user, error in failed_users.items():
            label = format_subscription_source(user, group_type)
            failed_items.append(f"{label}: {error}")
        failure_summary = "抓取失败：" + scheduler_format_limited_values(
            failed_items,
            limit=5,
            separator="；",
        )
        if summary.strip():
            return f"{summary.rstrip()}\n{failure_summary}"
        return failure_summary

    @staticmethod
    def push_group_label(group: ScheduleGroup) -> str:
        if is_default_group(group.group_id):
            return DEFAULT_GROUP_NAME
        return str(group.name or group.group_id).strip() or group.group_id
