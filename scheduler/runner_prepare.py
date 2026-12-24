"""保留调度器准备阶段的兼容入口。"""

from __future__ import annotations

from functools import wraps

try:
    from . import prepare as _prepare
except ImportError:
    from scheduler import prepare as _prepare

PrepareStage = _prepare.PrepareStage

# 保留旧模块的导入路径和类型注解解析所需的符号。
BatchSummaryTracker = _prepare.BatchSummaryTracker
MEDIA_STATUS_NO_CANDIDATE = _prepare.MEDIA_STATUS_NO_CANDIDATE
MEDIA_STATUS_POLICY_SKIPPED = _prepare.MEDIA_STATUS_POLICY_SKIPPED
MEDIA_STATUS_READY = _prepare.MEDIA_STATUS_READY
PendingTweetBatch = _prepare.PendingTweetBatch
PreparedBatchResult = _prepare.PreparedBatchResult
PushStopped = _prepare.PushStopped
ScheduleGroup = _prepare.ScheduleGroup
ScheduledCheckResult = _prepare.ScheduledCheckResult
TweetItem = _prepare.TweetItem
batch_plan = _prepare.batch_plan
deepcopy = _prepare.deepcopy
format_subscription_source = _prepare.format_subscription_source
media_only_unavailable_reason = _prepare.media_only_unavailable_reason
redact_instance_urls = _prepare.redact_instance_urls
replace = _prepare.replace
safe_block_log = _prepare.safe_block_log
sanitize_diagnostic = _prepare.sanitize_diagnostic
translation_task = _prepare.translation_task


def _delegate_signature(method):
    return wraps(method, assigned=("__doc__", "__annotations__"))


class SchedulerPrepareMixin:
    """按调用时的宿主绑定协作者，浅副本不共享调度状态。"""

    @_delegate_signature(PrepareStage.prepare_discovered_batches_serial)
    async def _prepare_discovered_batches_serial(
        self, *args, **kwargs
    ) -> tuple[list[PendingTweetBatch], int]:
        return await PrepareStage(self).prepare_discovered_batches_serial(
            *args, **kwargs
        )

    @_delegate_signature(PrepareStage.track_prepare_retry)
    async def _track_prepare_retry(self, *args, **kwargs) -> None:
        return await PrepareStage(self).track_prepare_retry(*args, **kwargs)

    async def _translate_subscription(
        self, tweets: list[TweetItem], target: str | None, *, enabled: bool
    ):
        return await PrepareStage(self).translate_subscription(
            tweets, target, enabled=enabled
        )

    @_delegate_signature(PrepareStage.prepare_immediate_batch)
    async def _prepare_immediate_batch(self, *args, **kwargs) -> PreparedBatchResult:
        return await PrepareStage(self).prepare_immediate_batch(*args, **kwargs)

    async def _handle_immediate_prepare_success(
        self,
        group: ScheduleGroup,
        prepared: PreparedBatchResult,
        seen_map: dict[str, list[str]],
    ) -> None:
        return await PrepareStage(self).handle_immediate_prepare_success(
            group, prepared, seen_map
        )

    @_delegate_signature(PrepareStage.log_prepare_progress)
    def _log_prepare_progress(self, *args, **kwargs) -> None:
        return PrepareStage(self).log_prepare_progress(*args, **kwargs)

    def _media_only_effective(self, group: ScheduleGroup) -> bool:
        return PrepareStage(self).media_only_effective(group)

    @_delegate_signature(PrepareStage.handle_media_prepare_status)
    async def _handle_media_prepare_status(self, *args, **kwargs) -> None:
        return await PrepareStage(self).handle_media_prepare_status(*args, **kwargs)

    def _media_only_unavailable_reason(self, group: ScheduleGroup) -> str:
        return PrepareStage(self).media_only_unavailable_reason(group)

    _set_discovered_batch_progress = staticmethod(
        PrepareStage.set_discovered_batch_progress
    )
    _single_tweet_batch = staticmethod(PrepareStage.single_tweet_batch)
    _has_prepared_media = staticmethod(PrepareStage.has_prepared_media)
