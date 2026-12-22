"""准备阶段：串行翻译/媒体准备与 media_only 判定。

`NitterTweetScheduler` 的 mixin：只通过 `self` 协作，不 import 宿主类。
准备完成后经 `self._send_or_buffer_immediate_batch` 交给发送路径（见 runner_send）。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

try:
    from ..ai import batch_plan, translation_task
    from ..config import media_only_unavailable_reason
    from ..shared import (
        TweetItem,
        format_subscription_source,
        redact_instance_urls,
        safe_block_log,
        sanitize_diagnostic,
    )
    from ..shared.push_control import PushStopped
    from ..shared.media_status import (
        MEDIA_STATUS_NO_CANDIDATE,
        MEDIA_STATUS_POLICY_SKIPPED,
        MEDIA_STATUS_READY,
    )
    from .config import ScheduleGroup
    from .models import (
        BatchSummaryTracker,
        PendingTweetBatch,
        PreparedBatchResult,
        ScheduledCheckResult,
    )
except ImportError:
    from ai import batch_plan, translation_task
    from config import media_only_unavailable_reason
    from scheduler.config import ScheduleGroup
    from scheduler.models import (
        BatchSummaryTracker,
        PendingTweetBatch,
        PreparedBatchResult,
        ScheduledCheckResult,
    )
    from shared import (
        TweetItem,
        format_subscription_source,
        redact_instance_urls,
        safe_block_log,
        sanitize_diagnostic,
    )
    from shared.push_control import PushStopped
    from shared.media_status import (
        MEDIA_STATUS_NO_CANDIDATE,
        MEDIA_STATUS_POLICY_SKIPPED,
        MEDIA_STATUS_READY,
    )


class SchedulerPrepareMixin:
    """准备批次与 media_only 策略。"""

    @staticmethod
    def _set_discovered_batch_progress(
        discovered_batches: list[PendingTweetBatch],
    ) -> None:
        account_total = len(discovered_batches)
        for account_index, discovered_batch in enumerate(discovered_batches, 1):
            discovered_batch.account_index = account_index
            discovered_batch.account_total = account_total

    @translation_task
    async def _prepare_discovered_batches_serial(
        self,
        group: ScheduleGroup,
        discovered_batches: list[PendingTweetBatch],
        result: ScheduledCheckResult,
        target_umo: str,
        seen_map: dict[str, list[str]],
        immediate_targets: list[str],
        buffered_targets: list[str],
        target_interval: float,
        user_interval: float,
        group_label: str,
        immediate_batch_summary_tracker: BatchSummaryTracker,
        immediate_batches_sent: int,
    ) -> tuple[list[PendingTweetBatch], int]:
        pending_batches: list[PendingTweetBatch] = []
        current_batch: PendingTweetBatch | None = None
        total = sum(len(batch.tweets) for batch in discovered_batches)
        current = 0
        plan = batch_plan(
            self.translator,
            (
                tweet
                for b in discovered_batches
                if not b.media_only
                for tweet in b.tweets
            ),
            target_umo,
            enabled=group.translate_enabled,
        )
        translation_index = -1
        try:
            for discovered_batch in discovered_batches:
                username = discovered_batch.username
                new_tweets = discovered_batch.tweets
                prepared_count = 0
                for tweet_index, tweet in enumerate(new_tweets, 1):
                    current += 1
                    self._push_stage("prepare", current, total)
                    current_batch = self._single_tweet_batch(
                        discovered_batch,
                        tweet,
                        tweet_index,
                        seen_map,
                    )
                    retry_tweet = deepcopy(tweet)
                    if not current_batch.media_only:
                        translation_index += 1
                    try:
                        prepared = await self._interruptible_push_step(
                            lambda: self._prepare_immediate_batch(
                                current_batch,
                                target_umo,
                                translate_enabled=group.translate_enabled,
                                plan=plan,
                                translation_index=translation_index,
                            )
                        )
                    except Exception as exc:
                        await self._cleanup_batch_media(current_batch)
                        await self._track_prepare_retry(
                            group.group_id,
                            result,
                            current_batch,
                            retry_tweet,
                            seen_map,
                            str(exc),
                        )
                        current_batch = None
                        continue

                    if prepared.media_status != MEDIA_STATUS_READY:
                        await self._handle_media_prepare_status(
                            result,
                            current_batch,
                            prepared.media_status,
                            prepared.media_error,
                            retry_tweet,
                            seen_map,
                            group.group_id,
                        )
                        current_batch = None
                        continue

                    await self._handle_immediate_prepare_success(
                        group, prepared, seen_map
                    )
                    prepared_count += 1
                    (
                        pending_batches,
                        immediate_batches_sent,
                    ) = await self._send_or_buffer_immediate_batch(
                        current_batch,
                        group,
                        pending_batches,
                        result,
                        immediate_targets,
                        buffered_targets,
                        target_interval,
                        user_interval,
                        group_label,
                        immediate_batch_summary_tracker,
                        immediate_batches_sent,
                        seen_map,
                        batch_progress=(tweet_index, len(new_tweets)),
                    )
                    current_batch = None
                self._log_prepare_progress(
                    username,
                    prepared_count,
                    len(new_tweets),
                    group.group_type,
                )
        except BaseException:
            batches_to_clean = list(pending_batches)
            if current_batch is not None:
                batches_to_clean.append(current_batch)
            await self._cleanup_batch_media_many(batches_to_clean)
            raise
        return pending_batches, immediate_batches_sent

    async def _track_prepare_retry(
        self, group_id, result, batch, tweet, seen_map, error
    ) -> None:
        source = format_subscription_source(batch.username, result.group_type)
        reason = sanitize_diagnostic(redact_instance_urls(error or "没有可用媒体"))
        async with self._push_control_lock:
            self._push_checkpoint()
            try:
                attempts = await self.storage.record_prepare_retry(
                    group_id,
                    batch.username,
                    tweet,
                    batch.instance,
                    result.targets,
                    "媒体准备重试耗尽：" + reason,
                    3,
                )
            except Exception as exc:
                safe_block_log(
                    "error",
                    f"[NitterTweets] 保存媒体重试失败: group={group_id}, "
                    f"source={source}, status={tweet.status_id}, error={exc}",
                )
                raise PushStopped("push_storage_failed") from exc
        if attempts < 3:
            result.media_only_retrying += 1
            safe_block_log(
                "debug",
                f"[NitterTweets] 媒体准备失败，下轮重试: group={group_id}, "
                f"source={source}, status={tweet.status_id}, attempts={attempts}/3, error={reason}",
            )
            return
        result.prepare_exhausted += 1
        result.prepare_exhausted_details.append(
            f"{source}（推文 {tweet.status_id}）{reason}"
        )
        await self._store_incremental_seen_ids(
            group_id, batch.username, [tweet.status_id], seen_map, handled=True
        )

    async def _translate_subscription(
        self, tweets: list[TweetItem], target: str | None, *, enabled: bool
    ):
        if enabled:
            return await self.translator.attach_translations(
                tweets, target, enabled=True
            )
        # Retry and history snapshots may contain a previous translation.
        for tweet in tweets:
            tweet.translation = ""
            tweet.translation_partial = False
            if tweet.quote and (
                tweet.quote.translation or tweet.quote.translation_partial
            ):
                tweet.quote = replace(
                    tweet.quote, translation="", translation_partial=False
                )
            tweet.ai_warnings = [
                warning for warning in tweet.ai_warnings if "翻译" not in str(warning)
            ]
        return None

    async def _prepare_immediate_batch(
        self,
        batch: PendingTweetBatch,
        target_umo: str,
        *,
        translate_enabled: bool = False,
        plan=None,
        translation_index: int = 0,
    ) -> PreparedBatchResult:
        if plan is not None and not batch.media_only:
            translation_report = await plan.prepare(translation_index)
        else:
            translation_report = await self._translate_subscription(
                batch.tweets,
                target_umo,
                enabled=translate_enabled and not batch.media_only,
            )
        media_status = MEDIA_STATUS_READY
        media_error = ""
        if batch.media_only:
            media_results_method = getattr(
                self.media, "attach_media_with_results", None
            )
            if callable(media_results_method):
                reports = await media_results_method(
                    batch.tweets, apply_media_limit=True
                )
                report = reports[0] if reports else None
                media_status = str(getattr(report, "status", MEDIA_STATUS_NO_CANDIDATE))
                media_error = str(getattr(report, "error", "") or "")
            else:
                await self.media.attach_media(batch.tweets, apply_media_limit=True)
                media_status = (
                    MEDIA_STATUS_READY
                    if self._has_prepared_media(batch.tweets)
                    else MEDIA_STATUS_NO_CANDIDATE
                )
        else:
            await self.media.attach_media(batch.tweets, apply_media_limit=True)
        return PreparedBatchResult(
            batch=batch,
            translation_report=translation_report,
            media_status=media_status,
            media_error=media_error,
        )

    @staticmethod
    def _single_tweet_batch(
        discovered_batch: PendingTweetBatch,
        tweet: TweetItem,
        tweet_index: int,
        seen_map: dict[str, list[str]],
    ) -> PendingTweetBatch:
        return PendingTweetBatch(
            username=discovered_batch.username,
            instance=discovered_batch.instance,
            tweets=[tweet],
            fetched_ids=[tweet.status_id] if tweet.status_id else [],
            seen_ids=seen_map.get(discovered_batch.username, []),
            account_index=discovered_batch.account_index,
            account_total=discovered_batch.account_total,
            tweet_index=tweet_index,
            tweet_total=len(discovered_batch.tweets),
            media_only=discovered_batch.media_only,
            hide_media_text=discovered_batch.hide_media_text,
            omit_status_url=bool(getattr(discovered_batch, "omit_status_url", True)),
            hide_original_when_translated=bool(
                getattr(discovered_batch, "hide_original_when_translated", False)
            ),
        )

    async def _handle_immediate_prepare_success(
        self,
        group: ScheduleGroup,
        prepared: PreparedBatchResult,
        seen_map: dict[str, list[str]],
    ) -> None:
        batch = prepared.batch
        if batch.media_only:
            return
        self._log_ai_process_results(
            format_subscription_source(batch.username, group.group_type),
            batch.tweets,
            prepared.translation_report,
            progress_index=batch.tweet_index,
            progress_total=batch.tweet_total,
        )

    def _log_prepare_progress(
        self,
        username: str,
        prepared_count: int,
        total_count: int,
        group_type: str = "blogger",
    ) -> None:
        source_label = format_subscription_source(username, group_type)
        self._log_verbose_info(
            f"[NitterTweets] 订阅源准备完成: source={source_label}, {prepared_count}/"
            f"{total_count} new tweets for scheduled push"
        )

    def _media_only_effective(self, group: ScheduleGroup) -> bool:
        return bool(
            group.hide_media_text
            or (
                group.media_only_enabled
                and not self._media_only_unavailable_reason(group)
            )
        )

    async def _handle_media_prepare_status(
        self,
        result: ScheduledCheckResult,
        batch: PendingTweetBatch,
        status: str,
        error: str,
        retry_tweet: TweetItem,
        seen_map: dict[str, list[str]],
        group_id: str,
    ) -> None:
        batch.media_status = status
        await self._cleanup_batch_media(batch)
        status_id = str(batch.tweets[0].status_id or "") if batch.tweets else ""
        source_label = format_subscription_source(batch.username, result.group_type)
        if status == MEDIA_STATUS_POLICY_SKIPPED:
            result.media_only_skipped += 1
            if status_id:
                await self.storage.mark_schedule_tweets(
                    group_id, batch.username, [status_id], "media_policy_skipped"
                )
                await self._store_incremental_seen_ids(
                    group_id,
                    batch.username,
                    [status_id],
                    seen_map,
                    handled=True,
                )
            self._log_verbose_info(
                "[NitterTweets] 仅媒体推文按全局媒体策略跳过: "
                f"source={source_label}, status={status_id}"
            )
            return

        await self._track_prepare_retry(
            group_id, result, batch, retry_tweet, seen_map, error
        )

    @staticmethod
    def _has_prepared_media(tweets: list[TweetItem]) -> bool:
        return any(
            media.path and (media.is_image or media.is_video)
            for tweet in tweets
            for media in getattr(tweet, "media", [])
        )

    def _media_only_unavailable_reason(self, group: ScheduleGroup) -> str:
        return media_only_unavailable_reason(
            self.config,
            media_only_enabled=group.media_only_enabled,
        )
