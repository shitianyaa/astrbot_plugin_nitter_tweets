"""定时推文串行准备、媒体策略与失败重试。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace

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
    from .candidates import CandidateCollectionResult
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
    from scheduler.candidates import CandidateCollectionResult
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


@dataclass(slots=True)
class PreparedDispatch:
    """即时目标已尝试投递。缓冲目标仍持有这些批次的媒体，等待投递后释放。"""

    pending_batches: list[PendingTweetBatch]
    immediate_targets: list[str]
    buffered_targets: list[str]
    group_label: str
    batch_summary: str


class PrepareStage:
    """按发现顺序准备单条推文。宿主提供可中断步骤、投递入口和存储。"""

    def __init__(self, host):
        self._host = host

    async def prepare(
        self,
        group: ScheduleGroup,
        result: ScheduledCheckResult,
        candidates: CandidateCollectionResult,
        immediate_targets: list[str],
        buffered_targets: list[str],
    ) -> PreparedDispatch:
        host = self._host
        group_label = host._push_group_label(group)
        summary = host._format_push_batch_summary(
            candidates.batches,
            group_label,
            action_text="本次检查发现",
            group_type=group.group_type,
        )
        summary = host._append_fetch_failure_summary(
            summary, dict(result.failed_users), group_type=group.group_type
        )
        if group.hide_media_text:
            summary = ""
        # 保留原宿主的批次入口，允许插件子类定制单轮的准备行为。
        host._set_discovered_batch_progress(candidates.batches)
        pending, _ = await host._prepare_discovered_batches_serial(
            group,
            candidates.batches,
            result,
            result.targets[0],
            candidates.seen_map,
            immediate_targets,
            buffered_targets,
            group.send_target_interval,
            group.send_user_interval,
            group_label,
            BatchSummaryTracker(summary),
            0,
        )
        return PreparedDispatch(
            pending, immediate_targets, buffered_targets, group_label, summary
        )

    @staticmethod
    def set_discovered_batch_progress(
        discovered_batches: list[PendingTweetBatch],
    ) -> None:
        account_total = len(discovered_batches)
        for account_index, discovered_batch in enumerate(discovered_batches, 1):
            discovered_batch.account_index = account_index
            discovered_batch.account_total = account_total

    @translation_task
    async def prepare_discovered_batches_serial(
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
        host = self._host
        pending_batches: list[PendingTweetBatch] = []
        current_batch: PendingTweetBatch | None = None
        total = sum(len(batch.tweets) for batch in discovered_batches)
        current = 0
        plan = batch_plan(
            host.translator,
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
                    host._push_stage("prepare", current, total)
                    current_batch = host._single_tweet_batch(
                        discovered_batch,
                        tweet,
                        tweet_index,
                        seen_map,
                    )
                    if not current_batch.media_only:
                        translation_index += 1
                    ready = await self._prepare_candidate(
                        group,
                        result,
                        current_batch,
                        target_umo,
                        seen_map,
                        plan,
                        translation_index,
                    )
                    if not ready:
                        current_batch = None
                        continue
                    prepared_count += 1
                    (
                        pending_batches,
                        immediate_batches_sent,
                    ) = await host._send_or_buffer_immediate_batch(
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
                host._log_prepare_progress(
                    username,
                    prepared_count,
                    len(new_tweets),
                    group.group_type,
                )
        except BaseException:
            batches_to_clean = list(pending_batches)
            if current_batch is not None:
                batches_to_clean.append(current_batch)
            await host._cleanup_batch_media_many(batches_to_clean)
            raise
        return pending_batches, immediate_batches_sent

    async def _prepare_candidate(
        self,
        group: ScheduleGroup,
        result: ScheduledCheckResult,
        batch: PendingTweetBatch,
        target_umo: str,
        seen_map: dict[str, list[str]],
        plan,
        translation_index: int,
    ) -> bool:
        """保留准备前的快照。中断由外层统一清理，不能计入准备失败。"""
        host = self._host
        retry_tweet = deepcopy(batch.tweets[0])
        try:
            prepared = await host._interruptible_push_step(
                lambda: host._prepare_immediate_batch(
                    batch,
                    target_umo,
                    translate_enabled=group.translate_enabled,
                    plan=plan,
                    translation_index=translation_index,
                )
            )
        except Exception as exc:
            await host._cleanup_batch_media(batch)
            await host._track_prepare_retry(
                group.group_id, result, batch, retry_tweet, seen_map, str(exc)
            )
            return False

        if prepared.media_status != MEDIA_STATUS_READY:
            await host._handle_media_prepare_status(
                result,
                batch,
                prepared.media_status,
                prepared.media_error,
                retry_tweet,
                seen_map,
                group.group_id,
            )
            return False
        await host._handle_immediate_prepare_success(group, prepared, seen_map)
        return True

    async def track_prepare_retry(
        self, group_id, result, batch, tweet, seen_map, error
    ) -> None:
        host = self._host
        source = format_subscription_source(batch.username, result.group_type)
        reason = sanitize_diagnostic(redact_instance_urls(error or "没有可用媒体"))
        async with host._push_control_lock:
            host._push_checkpoint()
            try:
                attempts = await host.storage.record_prepare_retry(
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
        await host._store_incremental_seen_ids(
            group_id, batch.username, [tweet.status_id], seen_map, handled=True
        )

    async def translate_subscription(
        self, tweets: list[TweetItem], target: str | None, *, enabled: bool
    ):
        if enabled:
            return await self._host.translator.attach_translations(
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

    async def prepare_immediate_batch(
        self,
        batch: PendingTweetBatch,
        target_umo: str,
        *,
        translate_enabled: bool = False,
        plan=None,
        translation_index: int = 0,
    ) -> PreparedBatchResult:
        host = self._host
        if plan is not None and not batch.media_only:
            translation_report = await plan.prepare(translation_index)
        else:
            translate = getattr(
                host, "_translate_subscription", self.translate_subscription
            )
            translation_report = await translate(
                batch.tweets,
                target_umo,
                enabled=translate_enabled and not batch.media_only,
            )
        media_status = MEDIA_STATUS_READY
        media_error = ""
        if batch.media_only:
            media_results_method = getattr(
                host.media, "attach_media_with_results", None
            )
            if callable(media_results_method):
                reports = await media_results_method(
                    batch.tweets, apply_media_limit=True
                )
                report = reports[0] if reports else None
                media_status = str(getattr(report, "status", MEDIA_STATUS_NO_CANDIDATE))
                media_error = str(getattr(report, "error", "") or "")
            else:
                await host.media.attach_media(batch.tweets, apply_media_limit=True)
                has_media = getattr(
                    host, "_has_prepared_media", self.has_prepared_media
                )
                media_status = (
                    MEDIA_STATUS_READY
                    if has_media(batch.tweets)
                    else MEDIA_STATUS_NO_CANDIDATE
                )
        else:
            await host.media.attach_media(batch.tweets, apply_media_limit=True)
        return PreparedBatchResult(
            batch=batch,
            translation_report=translation_report,
            media_status=media_status,
            media_error=media_error,
        )

    @staticmethod
    def single_tweet_batch(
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

    async def handle_immediate_prepare_success(
        self,
        group: ScheduleGroup,
        prepared: PreparedBatchResult,
        seen_map: dict[str, list[str]],
    ) -> None:
        batch = prepared.batch
        if batch.media_only:
            return
        self._host._log_ai_process_results(
            format_subscription_source(batch.username, group.group_type),
            batch.tweets,
            prepared.translation_report,
            progress_index=batch.tweet_index,
            progress_total=batch.tweet_total,
        )

    def log_prepare_progress(
        self,
        username: str,
        prepared_count: int,
        total_count: int,
        group_type: str = "blogger",
    ) -> None:
        source_label = format_subscription_source(username, group_type)
        self._host._log_verbose_info(
            f"[NitterTweets] 订阅源准备完成: source={source_label}, {prepared_count}/"
            f"{total_count} new tweets for scheduled push"
        )

    def media_only_effective(self, group: ScheduleGroup) -> bool:
        if group.hide_media_text:
            return True
        if not group.media_only_enabled:
            return False
        reason = getattr(
            self._host,
            "_media_only_unavailable_reason",
            self.media_only_unavailable_reason,
        )
        return not reason(group)

    async def handle_media_prepare_status(
        self,
        result: ScheduledCheckResult,
        batch: PendingTweetBatch,
        status: str,
        error: str,
        retry_tweet: TweetItem,
        seen_map: dict[str, list[str]],
        group_id: str,
    ) -> None:
        host = self._host
        batch.media_status = status
        await host._cleanup_batch_media(batch)
        status_id = str(batch.tweets[0].status_id or "") if batch.tweets else ""
        source_label = format_subscription_source(batch.username, result.group_type)
        if status == MEDIA_STATUS_POLICY_SKIPPED:
            result.media_only_skipped += 1
            if status_id:
                await host.storage.mark_schedule_tweets(
                    group_id, batch.username, [status_id], "media_policy_skipped"
                )
                await host._store_incremental_seen_ids(
                    group_id,
                    batch.username,
                    [status_id],
                    seen_map,
                    handled=True,
                )
            host._log_verbose_info(
                "[NitterTweets] 仅媒体推文按全局媒体策略跳过: "
                f"source={source_label}, status={status_id}"
            )
            return

        await host._track_prepare_retry(
            group_id, result, batch, retry_tweet, seen_map, error
        )

    @staticmethod
    def has_prepared_media(tweets: list[TweetItem]) -> bool:
        return any(
            media.path and (media.is_image or media.is_video)
            for tweet in tweets
            for media in getattr(tweet, "media", [])
        )

    def media_only_unavailable_reason(self, group: ScheduleGroup) -> str:
        return media_only_unavailable_reason(
            self._host.config,
            media_only_enabled=group.media_only_enabled,
        )
