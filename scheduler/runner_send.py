"""发送阶段：即时/合并推送、缓存清理、push history 与目标拆分。

`NitterTweetScheduler` 的 mixin：只通过 `self` 协作，不 import 宿主类。
这里负责为每个目标标记终态（成功、失败或过滤跳过）；共享 seen 仍由
`runner.py` 在所有目标处理完成后统一写入。
"""

from __future__ import annotations

import asyncio
import inspect

from astrbot.api import logger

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
    from ..delivery import MergedSendOutcome, SendOutcome, TweetSender
    from ..rendering import TweetMessageRenderer
    from ..shared import TweetItem, format_subscription_source, safe_block_log
    from ..shared.group_ids import DEFAULT_GROUP_NAME, is_default_group
    from .config import ScheduleGroup
    from .formatting import _format_limited_values as scheduler_format_limited_values
    from .models import (
        BatchSummaryTracker,
        PendingTweetBatch,
        ScheduledCheckResult,
        ScheduledPushResult,
    )
except ImportError:
    from ai import format_ai_tweet_summary
    from config import (
        config_get,
        configured_merge_tweet_threshold,
        parse_config_bool,
    )
    from delivery import MergedSendOutcome, SendOutcome, TweetSender
    from rendering import TweetMessageRenderer
    from scheduler.config import ScheduleGroup
    from scheduler.formatting import (
        _format_limited_values as scheduler_format_limited_values,
    )
    from scheduler.models import (
        BatchSummaryTracker,
        PendingTweetBatch,
        ScheduledCheckResult,
        ScheduledPushResult,
    )
    from shared import TweetItem, format_subscription_source, safe_block_log
    from shared.group_ids import DEFAULT_GROUP_NAME, is_default_group


class SchedulerSendMixin:
    """定时推送的发送路径。"""

    def _check_scheduled_send(self) -> None:
        if getattr(self, "_active_push", None) is not None:
            self._push_checkpoint()

    async def _unsent_target_tweets(self, group_id, target, tweets):
        if getattr(self, "_active_push", None) is None:
            return tweets
        previous = await self.storage.get_schedule_deliveries(
            group_id, target, [tweet.status_id for tweet in tweets]
        )
        return [tweet for tweet in tweets if tweet.status_id not in previous]

    async def _submit_scheduled_target(self, group_id, target, batches, send):
        check = getattr(self, "_active_push", None)
        if check is None:
            return await send()
        self._push_stage("send", check.current, check.total)
        self._push_checkpoint()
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
            await self.storage.begin_schedule_delivery(
                group_id, target, items, submitted=False
            )
        except Exception as exc:
            safe_block_log(
                "error", f"[NitterTweets] 保存待发送记录失败: {scope}, error={exc}"
            )
            raise PushStopped("push_storage_failed") from exc
        check.pending_submission_ids.clear()
        completed = {}
        items_by_id = {item[2].status_id: item for item in items}

        async def record_submitting(chunk_ids):
            try:
                await self.storage.begin_schedule_delivery(
                    group_id, target, [items_by_id[sid] for sid in chunk_ids]
                )
            except Exception as exc:
                safe_block_log(
                    "error", f"[NitterTweets] 保存待发送记录失败: {scope}, error={exc}"
                )
                raise PushStopped("push_storage_failed") from exc

        async def record_completed(chunk_ids, outcome):
            self._track_chunk_delivery_rows(completed, chunk_ids, outcome)
            await self._settle_scheduled_target(
                group_id,
                target,
                [completed[sid] for sid in chunk_ids if sid in completed],
                scope=scope,
                count_outcomes=False,
            )
            # A later checkpoint can submit the same tweet again.
            check.pending_submission_ids.difference_update(chunk_ids)

        ids_token = platform_tweet_ids.set(tuple(ids))
        completed_token = platform_chunk_completed.set(record_completed)
        submitting_token = platform_submitting.set(record_submitting)
        try:
            self._push_checkpoint()
            outcome = await send()
        except (PushStopped, asyncio.CancelledError):
            await self._settle_interrupted_target(
                group_id, target, ids, completed, scope
            )
            raise
        except Exception as exc:
            await self._settle_interrupted_target(
                group_id, target, ids, completed, scope, error=exc
            )
            raise
        finally:
            platform_submitting.reset(submitting_token)
            platform_chunk_completed.reset(completed_token)
            platform_tweet_ids.reset(ids_token)
        rows = self._delivery_rows(ids, outcome)
        await self._settle_scheduled_target(
            group_id, target, [completed.get(row[0], row) for row in rows], scope=scope
        )
        return outcome

    def _delivery_rows(self, ids, outcome):
        attempted = getattr(outcome, "attempted_status_ids", None)
        if attempted is not None:
            attempted = set(attempted)
            ids = [sid for sid in ids if sid in attempted]
        history_ids = set(self._delivery_history_ids(outcome, ids))
        status = self._delivery_history_status(outcome)
        error = self._delivery_history_error(outcome)
        if getattr(outcome, "rejected", False) and not outcome.success:
            return [
                (sid, status if sid in history_ids else "failed", error, True)
                for sid in ids
            ]
        return [(sid, status, error, sid in history_ids) for sid in ids]

    def _track_chunk_delivery_rows(self, completed, ids, outcome) -> None:
        # A replay aggregate can include tweets with different receipts.
        aggregate = getattr(outcome, "attempted_status_ids", None) is not None
        for row in self._delivery_rows(ids, outcome):
            status_id, status, _, record_history = row
            previous = completed.get(status_id)
            # A later retry can resolve a failure. Keep a confirmed split receipt
            # when an enclosing chunk only reports the aggregate outcome.
            if previous is None or (
                record_history
                and status in {"success", "partial_failed", "uncertain"}
                and (not previous[3] or (previous[1] == "failed" and not aggregate))
            ):
                completed[status_id] = row

    async def _settle_interrupted_target(
        self, group_id, target, ids, completed, scope, *, error=None
    ):
        rows = []
        unsent = []
        for sid in ids:
            row = completed.get(sid)
            if row and row[3] and row[1] != "failed":
                rows.append(row)
            elif sid in self._active_push.pending_submission_ids:
                rows.append((sid, "uncertain", "发送中断，平台投递结果待核实", True))
            elif row is not None:
                rows.append(row)
            elif error is not None:
                rows.append((sid, "failed", str(error), True))
            else:
                unsent.append(sid)
        await self._settle_scheduled_target(group_id, target, rows, unsent, scope=scope)

    async def _settle_scheduled_target(
        self, group_id, target, rows, unsent=(), *, scope, count_outcomes=True
    ):
        try:
            await self.storage.settle_schedule_delivery(group_id, target, rows, unsent)
        except Exception as exc:
            safe_block_log(
                "error", f"[NitterTweets] 保存投递结果失败: {scope}, error={exc}"
            )
            raise PushStopped("push_storage_failed") from exc
        result = self._active_push.result
        if count_outcomes:
            result.delivery_outcomes.update(
                state for _, state, _, written in rows if written
            )
        result.cleared_delivery_intents += len(unsent)

    @property
    def send_batch_summary_enabled(self) -> bool:
        return parse_config_bool(
            config_get(getattr(self, "config", {}), "send_batch_summary_enabled", True),
            True,
        )

    def _tweets_for_target(
        self,
        batch: PendingTweetBatch,
        target_umo: str,
        result: ScheduledCheckResult | None = None,
    ) -> tuple[list, int]:
        reader = getattr(self, "config_reader", None)
        blocked_users_cache = getattr(self, "_target_blocked_users_cache", None)
        if blocked_users_cache is None:
            try:
                blocked_users_cache = (
                    reader.target_blocked_users() if reader is not None else {}
                )
            except Exception as exc:
                logger.warning(
                    "[NitterTweets] 读取目标作者黑名单失败，"
                    "本轮跳过目标黑名单过滤: "
                    f"error={type(exc).__name__}: {exc}"
                )
                blocked_users_cache = {}
            self._target_blocked_users_cache = blocked_users_cache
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
            self._log_verbose_info(
                "[NitterTweets] 按推送目标过滤作者: "
                f"source={batch.username}, "
                f"filtered={filtered_count}"
            )
        return allowed_tweets, filtered_count

    async def _send_no_update_notice(
        self, result: ScheduledCheckResult, target_interval: float
    ) -> None:
        text = result.format_message("Nitter 定时检查无更新")
        success = 0
        for target_index, umo in enumerate(result.targets):
            try:
                chain = MessageChain([Plain(text)])
                await before_platform_send()
                sent = await self.context.send_message(umo, chain)
                if sent is not False:
                    success += 1
                else:
                    safe_block_log(
                        "warning",
                        "[NitterTweets] 发送无更新提示失败: "
                        f"target={umo}, error=未找到目标平台或平台不支持主动发送",
                    )
            except Exception as exc:
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 发送无更新提示失败: target={umo}, error={exc}",
                )
            if target_index < len(result.targets) - 1 and target_interval > 0:
                await wait_before_platform_retry(target_interval, asyncio.sleep)
        self._log_verbose_info(
            f"[NitterTweets] 无更新提示发送完成: success={success}/{len(result.targets)}"
        )

    async def _send_or_buffer_immediate_batch(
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
        if buffered_targets:
            try:
                if immediate_targets:
                    if immediate_batches_sent > 0 and user_interval > 0:
                        await wait_before_platform_retry(user_interval, asyncio.sleep)
                    await self._send_per_user_updates(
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
                pending_batches.append(batch)
            except BaseException:
                await self._cleanup_batch_media(batch)
                raise
            return pending_batches, immediate_batches_sent

        try:
            if immediate_targets:
                if immediate_batches_sent > 0 and user_interval > 0:
                    await wait_before_platform_retry(user_interval, asyncio.sleep)
                await self._send_per_user_updates(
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
                if (
                    # Normal send outcomes are terminally marked in the sender;
                    # keep this guard for preparation/cancellation paths that
                    # can leave a target unhandled.
                    self._all_targets_delivered(immediate_targets, batch)
                    and batch.tweets[0].status_id
                ):
                    await self._store_incremental_seen_ids(
                        group.group_id,
                        batch.username,
                        [batch.tweets[0].status_id],
                        seen_map,
                        handled=True,
                    )
                immediate_batches_sent += 1
        finally:
            await self._cleanup_batch_media(batch)
        return pending_batches, immediate_batches_sent

    async def _cleanup_batch_media(self, batch: PendingTweetBatch) -> None:
        """Clean one prepared batch at most once, including cancellation paths."""
        if batch.media_cleaned:
            return
        batch.media_cleaned = True
        try:
            await asyncio.to_thread(self.media.cleanup_after_send, batch.tweets)
        except BaseException:
            batch.media_cleaned = False
            raise

    async def _cleanup_batch_media_many(self, batches: list[PendingTweetBatch]) -> None:
        for batch in batches:
            try:
                await self._cleanup_batch_media(batch)
            except Exception as exc:
                logger.warning(
                    "[NitterTweets] 批量媒体清理失败，继续清理其余批次: "
                    f"source={format_subscription_source(batch.username)}, error={exc}"
                )

    async def _send_per_user_updates(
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
        if batch_summary and batch_summary_tracker is None:
            batch_summary_tracker = BatchSummaryTracker(batch_summary)

        total_success = 0
        for batch_index, batch in enumerate(batches):
            success = 0
            attempted = 0
            for target_index, umo in enumerate(targets):
                self._check_scheduled_send()
                if umo in batch.delivered_targets:
                    continue
                target_tweets, target_filtered_count = self._tweets_for_target(
                    batch, umo, result
                )
                target_tweets = await self._unsent_target_tweets(
                    history_group_id, umo, target_tweets
                )
                if not target_tweets:
                    await self._mark_batch_target_delivered(
                        batch, umo, on_target_delivered
                    )
                    continue
                attempted += 1
                send_attempted = False
                send_settled = False
                try:
                    header_text = self._scheduled_update_header(batch, batch_progress)
                    target_batch_summary = (
                        batch_summary_tracker.for_target(umo)
                        if batch_summary_tracker is not None
                        else ""
                    )
                    if not self.send_batch_summary_enabled or target_filtered_count:
                        target_batch_summary = ""
                    if target_batch_summary:
                        self._check_scheduled_send()
                        summary_outcome = await self.sender.send_summary_to_umo(
                            self.context,
                            umo,
                            target_batch_summary,
                        )
                        if not summary_outcome.success:
                            safe_block_log(
                                "warning",
                                "[NitterTweets] 定时推送概括发送失败: "
                                f"target={umo}, error={summary_outcome.error}",
                            )
                        if summary_outcome.warning:
                            result.delivery_warnings.append(summary_outcome.warning)
                        if batch_summary_tracker is not None:
                            # A target receives at most one standalone summary;
                            # a failed attempt must not be repeated before each tweet.
                            batch_summary_tracker.mark_delivered(umo)
                    tweet_start_index = self._scheduled_tweet_start_index(
                        batch,
                        batch_progress,
                    )
                    send_kwargs = {
                        # omit_status_url/link_style filled below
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
                        self.sender.without_media_text()
                        if batch.hide_media_text
                        else self.sender
                    )
                    outcome = await self._submit_scheduled_target(
                        history_group_id,
                        umo,
                        [(batch, target_tweets)],
                        lambda: sender.send_to_umo_with_outcome(
                            self.context,
                            umo,
                            batch.username,
                            batch.instance,
                            target_tweets,
                            **send_kwargs,
                        ),
                    )
                    delivery_complete = self._delivery_is_complete(outcome)
                    # A failed send is terminal for this scheduled batch. Mark
                    # the target handled so successful targets are not sent the
                    # same tweet again on the next interval.
                    await self._mark_batch_target_delivered(
                        batch, umo, on_target_delivered
                    )
                    history_status_ids = self._delivery_history_status_ids(
                        outcome, target_tweets
                    )
                    if (
                        history_status_ids
                        and getattr(self, "_active_push", None) is None
                    ):
                        await self._record_batch_push_history(
                            history_group_id,
                            batch,
                            umo,
                            history_source,
                            delivery_status=self._delivery_history_status(outcome),
                            delivery_error=self._delivery_history_error(outcome),
                            status_ids=history_status_ids,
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
                        f"target={umo}, error={exc}",
                    )
                    if send_attempted and not send_settled:
                        await self._mark_batch_target_delivered(
                            batch, umo, on_target_delivered
                        )
                        if getattr(self, "_active_push", None) is None:
                            await self._record_failed_batch_push_history(
                                history_group_id,
                                batch,
                                umo,
                                history_source,
                                target_tweets,
                                str(exc),
                            )
                if target_index < len(targets) - 1 and target_interval > 0:
                    await wait_before_platform_retry(target_interval, asyncio.sleep)
            self._record_scheduled_push(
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
            self._log_verbose_info(
                f"[NitterTweets] 推送完成{progress_text}: "
                f"source={format_subscription_source(batch.username, result.group_type)}, "
                f"tweets={len(batch.tweets)}, "
                f"targets={success}/{len(targets)}"
            )
            if batch_index < len(batches) - 1 and user_interval > 0:
                await wait_before_platform_retry(user_interval, asyncio.sleep)
        return total_success

    _send_ordinary_batches = _send_per_user_updates

    async def _send_replay_to_umo(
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
        merge_applies = self.sender.supports_merged_forward_for_umo(
            self.context, umo
        ) and self._should_merge_batches(batches, self._merge_tweet_threshold())
        if not merge_applies:
            return await self._send_replay_tweets_individually(
                umo,
                batches,
                group_id=group_id,
                group_label=group_label,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
            )
        completed = {}
        submitted = set()

        async def record_submitting(chunk_ids):
            submitted.update(chunk_ids)

        tweet_ids = self._status_ids_for_history(
            tweet for batch in batches for tweet in batch.tweets
        )
        ids_token = platform_tweet_ids.set(tweet_ids)
        submitting_token = platform_submitting.set(record_submitting)
        completed_token = platform_chunk_completed.set(
            lambda chunk_ids, outcome: self._track_chunk_delivery_rows(
                completed, chunk_ids, outcome
            )
        )
        try:
            outcome = await self.sender.send_merged_to_umo(
                self.context,
                umo,
                self._tweet_batches(batches),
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
        rows = {row[0]: row for row in self._delivery_rows(tweet_ids, outcome)}
        rows.update({status_id: row for status_id, row in completed.items() if row[3]})
        for batch in batches:
            for tweet in batch.tweets:
                row = rows.get(str(tweet.status_id or ""))
                if row and row[3]:
                    await self._record_tweet_push_history(
                        group_id, batch, tweet, umo, "replay", row[1], row[2]
                    )
        return outcome

    async def _send_replay_tweets_individually(
        self,
        umo: str,
        batches: list[PendingTweetBatch],
        *,
        group_id: str,
        group_label: str,
        omit_status_url: bool,
        hide_original_when_translated: bool,
    ) -> MergedSendOutcome:
        delivered: list[str] = []
        errors: list[str] = []
        warnings: list[str] = []
        delivered_count = 0
        total = sum(len(batch.tweets) for batch in batches)
        sent_count = 0
        for batch in batches:
            for tweet in batch.tweets:
                try:
                    outcome = await self.sender.send_to_umo_with_outcome(
                        self.context,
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
                error = self._delivery_history_error(outcome)
                await self._record_tweet_push_history(
                    group_id,
                    batch,
                    tweet,
                    umo,
                    "replay",
                    self._delivery_history_status(outcome),
                    error,
                )
                sent_count += 1
                if self._delivery_is_complete(outcome):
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

    @staticmethod
    def _scheduled_update_header(
        batch: PendingTweetBatch, batch_progress: tuple[int, int] | None = None
    ) -> str:
        del batch, batch_progress
        return ""

    @staticmethod
    def _scheduled_tweet_start_index(
        batch: PendingTweetBatch,
        batch_progress: tuple[int, int] | None = None,
    ) -> int:
        if batch_progress and batch_progress[0] > 0:
            return batch_progress[0]
        if batch.tweet_index > 0:
            return max(batch.tweet_index - len(batch.tweets) + 1, 1)
        return 1

    def _log_ai_process_results(
        self,
        username: str,
        tweets,
        translation_report=None,
        progress_index: int = 0,
        progress_total: int = 0,
    ) -> None:
        total = progress_total or len(tweets)
        start = progress_index or 1
        if not getattr(self.translator, "enabled", True):
            return
        for offset, tweet in enumerate(tweets):
            safe_block_log(
                "debug",
                format_ai_tweet_summary(
                    username,
                    tweet,
                    translation_report,
                    start + offset,
                    total,
                ),
            )

    def _record_scheduled_push(
        self,
        result: ScheduledCheckResult,
        batch: PendingTweetBatch,
        success_targets: int,
        total_targets: int,
        *,
        merge_existing_stats: bool = False,
    ) -> None:
        batch_key = self._scheduled_batch_key(batch)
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
    def _scheduled_batch_key(batch: PendingTweetBatch) -> str:
        status_ids = tuple(
            str(getattr(tweet, "status_id", "")) for tweet in batch.tweets
        )
        return repr((batch.username, batch.instance, status_ids))

    async def _record_batch_push_history(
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
            await self._record_tweet_push_history(
                group_id,
                batch,
                tweet,
                target_umo,
                source,
                delivery_status,
                delivery_error,
            )

    async def _record_tweet_push_history(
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
            await self.storage.record_push_history(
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
                f"status={tweet.status_id}, target={target_umo}, error={exc}",
            )

    async def _record_failed_batch_push_history(
        self,
        group_id: str,
        batch: PendingTweetBatch,
        target_umo: str,
        source: str,
        tweets,
        error: str,
    ) -> None:
        status_ids = self._status_ids_for_history(tweets)
        if not status_ids:
            return
        await self._record_batch_push_history(
            group_id,
            batch,
            target_umo,
            source,
            delivery_status="failed",
            delivery_error=str(error or "send failed"),
            status_ids=status_ids,
        )

    async def _send_merged_updates(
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
        success = 0
        attempts = 0
        for target_index, umo in enumerate(targets):
            self._check_scheduled_send()
            target_batches: list[tuple[PendingTweetBatch, list]] = []
            target_filtered_count = 0
            for batch in batches:
                if umo in batch.delivered_targets:
                    continue
                target_tweets, filtered_count = self._tweets_for_target(
                    batch, umo, result
                )
                target_tweets = await self._unsent_target_tweets(
                    history_group_id, umo, target_tweets
                )
                target_filtered_count += filtered_count
                if not target_tweets:
                    await self._mark_batch_target_delivered(
                        batch, umo, on_target_delivered
                    )
                    continue
                target_batches.append((batch, target_tweets))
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
                    self.sender.without_media_text()
                    if all(batch.hide_media_text for batch in target_batch_objects)
                    else self.sender
                )
                outcome = await self._submit_scheduled_target(
                    history_group_id,
                    umo,
                    target_batches,
                    lambda: sender.send_merged_to_umo(
                        self.context,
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
                delivery_complete = self._delivery_is_complete(outcome)
                # A failed merge is also terminal for this scheduled batch;
                # otherwise successful targets receive the same tweets again.
                for batch, _ in target_batches:
                    await self._mark_batch_target_delivered(
                        batch, umo, on_target_delivered
                    )
                history_status_ids = self._delivery_history_status_ids(
                    outcome,
                    [
                        tweet
                        for _, target_tweets in target_batches
                        for tweet in target_tweets
                    ],
                )
                if history_status_ids and getattr(self, "_active_push", None) is None:
                    selected_status_ids = set(history_status_ids)
                    for batch, target_tweets in target_batches:
                        batch_status_ids = tuple(
                            str(tweet.status_id)
                            for tweet in target_tweets
                            if tweet.status_id
                            and str(tweet.status_id) in selected_status_ids
                        )
                        if not batch_status_ids:
                            continue
                        await self._record_batch_push_history(
                            history_group_id,
                            batch,
                            umo,
                            history_source,
                            delivery_status=self._delivery_history_status(outcome),
                            delivery_error=self._delivery_history_error(outcome),
                            status_ids=batch_status_ids,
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
                        self._log_verbose_info(
                            f"[NitterTweets] QQ 合并推送使用普通发送路径：mode={outcome.mode}"
                        )
                else:
                    safe_block_log(
                        "warning",
                        f"[NitterTweets] 定时合并推送失败: target={umo}, "
                        f"error={outcome.error}",
                    )
            except Exception as exc:
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 定时合并推送失败: target={umo}, error={exc}",
                )
                if send_attempted and not send_settled:
                    for batch, target_tweets in target_batches:
                        await self._mark_batch_target_delivered(
                            batch, umo, on_target_delivered
                        )
                        if getattr(self, "_active_push", None) is None:
                            await self._record_failed_batch_push_history(
                                history_group_id,
                                batch,
                                umo,
                                history_source,
                                target_tweets,
                                str(exc),
                            )
            if target_index < len(targets) - 1 and target_interval > 0:
                await wait_before_platform_retry(target_interval, asyncio.sleep)

        result.merged_push_success_targets = success
        result.merged_push_total_targets = attempts
        self._log_verbose_info(
            f"[NitterTweets] 合并推送完成: tweets={result.new_tweet_count}, "
            f"users={len(batches)}, qq_targets={success}/{attempts}"
        )

    async def _send_prepared_batches(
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
        if self._should_merge_batches(batches, result.merge_tweet_threshold):
            merge_targets, ordinary_targets = self._split_merge_targets(targets)
        else:
            merge_targets, ordinary_targets = [], targets

        if merge_targets:
            result.push_mode = (
                "mixed" if ordinary_targets or result.pushes else "merged"
            )
            if ordinary_targets:
                await self._send_per_user_updates(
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
                            batch_key=self._scheduled_batch_key(batch),
                        )
                    )
            await self._send_merged_updates(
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
            return

        result.push_mode = "per_user"
        await self._send_per_user_updates(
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

    @staticmethod
    async def _mark_batch_target_delivered(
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
    def _delivery_history_status_ids(cls, outcome, tweets) -> tuple[str, ...]:
        """Return the tweet IDs that should be persisted for this outcome."""
        return cls._delivery_history_ids(outcome, cls._status_ids_for_history(tweets))

    @classmethod
    def _delivery_history_ids(cls, outcome, available) -> tuple[str, ...]:
        available = tuple(available)
        if cls._delivery_is_complete(outcome):
            return available
        status = str(getattr(outcome, "delivery_status", "") or "").strip().lower()
        if status != "partial_failed":
            return available
        delivered = {
            str(status_id or "")
            for status_id in getattr(outcome, "delivered_status_ids", ()) or ()
            if str(status_id or "")
        }
        if not delivered:
            return available
        return tuple(status_id for status_id in available if status_id in delivered)

    @staticmethod
    def _status_ids_for_history(tweets) -> tuple[str, ...]:
        return tuple(
            str(getattr(tweet, "status_id", "") or "")
            for tweet in tweets
            if str(getattr(tweet, "status_id", "") or "")
        )

    @staticmethod
    def _delivery_uncertain(outcome) -> bool:
        if (
            getattr(outcome, "uncertain", False)
            or str(getattr(outcome, "delivery_status", "") or "").strip().lower()
            == "uncertain"
            or getattr(outcome, "mode", "") == "uncertain_delivery"
        ):
            return True
        try:
            warning = getattr(outcome, "warning", "")
        except Exception:
            # Optional diagnostic text cannot invalidate the platform receipt.
            return False
        return TweetSender.UNCERTAIN_DELIVERY_WARNING in str(warning or "")

    @staticmethod
    def _delivery_history_status(outcome) -> str:
        status = str(getattr(outcome, "delivery_status", "") or "").strip().lower()
        if SchedulerSendMixin._delivery_uncertain(outcome):
            return "uncertain"
        if status == "partial_failed":
            if not SchedulerSendMixin._delivery_is_complete(outcome) and not getattr(
                outcome, "delivered_status_ids", ()
            ):
                return "failed"
            return status
        return (
            "success" if SchedulerSendMixin._delivery_is_complete(outcome) else "failed"
        )

    @staticmethod
    def _delivery_history_error(outcome) -> str:
        status = str(getattr(outcome, "delivery_status", "") or "").strip().lower()
        if SchedulerSendMixin._delivery_history_status(outcome) == "uncertain":
            return str(
                getattr(outcome, "warning", "")
                or getattr(outcome, "error", "")
                or "平台回执待核实"
            )
        if (
            SchedulerSendMixin._delivery_is_complete(outcome)
            and status != "partial_failed"
        ):
            return ""
        if status == "partial_failed":
            return str(
                getattr(outcome, "delivery_error", "")
                or getattr(outcome, "error", "")
                or ""
            )
        return str(
            getattr(outcome, "delivery_error", "")
            or getattr(outcome, "error", "")
            or "send failed"
        )

    @staticmethod
    def _delivery_is_complete(outcome) -> bool:
        """Return whether an outcome counts as a successful delivery."""
        return (
            bool(getattr(outcome, "success", False))
            and not SchedulerSendMixin._delivery_uncertain(outcome)
            and str(getattr(outcome, "delivery_status", "success") or "success")
            .strip()
            .lower()
            != "failed"
        )

    @staticmethod
    def _all_targets_delivered(targets: list[str], batch: PendingTweetBatch) -> bool:
        """Check that every target reached a terminal handled state."""
        return bool(targets) and set(targets).issubset(batch.delivered_targets)

    def _merge_tweet_threshold(self) -> int:
        return configured_merge_tweet_threshold(self.config)

    @staticmethod
    def _should_merge_batches(batches: list[PendingTweetBatch], threshold: int) -> bool:
        if threshold <= 0:
            return False
        return sum(len(batch.tweets) for batch in batches) >= threshold

    def _split_immediate_targets(
        self, targets: list[str], merge_threshold: int
    ) -> tuple[list[str], list[str]]:
        if merge_threshold <= 0:
            return targets, []
        merge_targets, ordinary_targets = self._split_merge_targets(targets)
        if not merge_targets:
            return targets, []
        return ordinary_targets, merge_targets

    @staticmethod
    def _dedupe_targets(targets: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for target in targets:
            if not target or target in seen:
                continue
            seen.add(target)
            result.append(target)
        return result

    def _split_merge_targets(self, targets: list[str]) -> tuple[list[str], list[str]]:
        merge_targets = []
        ordinary_targets = []
        for umo in targets:
            if self.sender.supports_merged_forward_for_umo(self.context, umo):
                merge_targets.append(umo)
            else:
                ordinary_targets.append(umo)
        return merge_targets, ordinary_targets

    def _order_targets_for_push(self, targets: list[str]) -> list[str]:
        ordinary_targets = []
        merge_targets = []
        for umo in targets:
            if self.sender.supports_merged_forward_for_umo(self.context, umo):
                merge_targets.append(umo)
            else:
                ordinary_targets.append(umo)
        return ordinary_targets + merge_targets

    @staticmethod
    def _tweet_batches(batches: list[PendingTweetBatch]) -> list[tuple[str, str, list]]:
        return [(batch.username, batch.instance, batch.tweets) for batch in batches]

    @staticmethod
    def _format_push_batch_summary(
        batches: list[PendingTweetBatch],
        group_label: str,
        action_text: str,
        group_type: str = "blogger",
    ) -> str:
        if not batches:
            return ""
        return TweetMessageRenderer.format_batch_summary(
            SchedulerSendMixin._tweet_batches(batches),
            group_label=group_label,
            action_text=action_text,
            group_type=group_type,
        )

    @staticmethod
    def _append_fetch_failure_summary(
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
    def _push_group_label(group: ScheduleGroup) -> str:
        if is_default_group(group.group_id):
            return DEFAULT_GROUP_NAME
        return str(group.name or group.group_id).strip() or group.group_id
