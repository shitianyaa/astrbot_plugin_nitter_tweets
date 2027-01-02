"""保留定时投递和历史重推使用的发送入口。"""

from __future__ import annotations

from functools import wraps

try:
    from ..delivery import default as _delivery_default
    from . import dispatch as _dispatch
except ImportError:
    from delivery import default as _delivery_default
    from scheduler import dispatch as _dispatch

DispatchStage = _dispatch.DispatchStage

# 保留旧模块的导入路径和类型注解解析所需的符号。
BatchSummaryTracker = _dispatch.BatchSummaryTracker
ChunkDeliveryReceipt = _dispatch.ChunkDeliveryReceipt
DEFAULT_GROUP_NAME = _dispatch.DEFAULT_GROUP_NAME
MergedSendOutcome = _dispatch.MergedSendOutcome
MessageChain = _delivery_default.MessageChain
PendingTweetBatch = _dispatch.PendingTweetBatch
Plain = _delivery_default.Plain
PushStopped = _dispatch.PushStopped
ScheduleGroup = _dispatch.ScheduleGroup
ScheduledCheckResult = _dispatch.ScheduledCheckResult
ScheduledPushResult = _dispatch.ScheduledPushResult
SendOutcome = _dispatch.SendOutcome
TweetDeliveryReceipt = _dispatch.TweetDeliveryReceipt
TweetItem = _dispatch.TweetItem
TweetMessageRenderer = _dispatch.TweetMessageRenderer
asyncio = _dispatch.asyncio
before_platform_send = _dispatch.before_platform_send
build_chunk_receipt = _dispatch.build_chunk_receipt
config_get = _dispatch.config_get
configured_merge_tweet_threshold = _dispatch.configured_merge_tweet_threshold
delivery_history_error = _dispatch.delivery_history_error
delivery_history_ids = _dispatch.delivery_history_ids
delivery_history_status = _dispatch.delivery_history_status
delivery_is_complete = _dispatch.delivery_is_complete
delivery_reason = _dispatch.delivery_reason
format_ai_tweet_summary = _dispatch.format_ai_tweet_summary
format_subscription_source = _dispatch.format_subscription_source
inspect = _dispatch.inspect
is_default_group = _dispatch.is_default_group
parse_config_bool = _dispatch.parse_config_bool
platform_chunk_completed = _dispatch.platform_chunk_completed
platform_submitting = _dispatch.platform_submitting
platform_tweet_ids = _dispatch.platform_tweet_ids
safe_block_log = _dispatch.safe_block_log
scheduler_format_limited_values = _dispatch.scheduler_format_limited_values
wait_before_platform_retry = _dispatch.wait_before_platform_retry
was_skipped = _dispatch.was_skipped


def _delegate_signature(method):
    return wraps(method, assigned=("__doc__", "__annotations__"))


class SchedulerSendMixin:
    """按调用时的宿主绑定协作者，浅副本不共享调度状态。"""

    def _check_scheduled_send(self) -> None:
        return DispatchStage(self).check_scheduled_send()

    async def _unsent_target_tweets(self, group_id, target, tweets):
        return await DispatchStage(self).unsent_target_tweets(group_id, target, tweets)

    @_delegate_signature(DispatchStage.submit_scheduled_target)
    async def _submit_scheduled_target(self, *args, **kwargs):
        return await DispatchStage(self).submit_scheduled_target(*args, **kwargs)

    @_delegate_signature(DispatchStage.settle_interrupted_target)
    async def _settle_interrupted_target(self, *args, **kwargs):
        return await DispatchStage(self).settle_interrupted_target(*args, **kwargs)

    @_delegate_signature(DispatchStage.settle_scheduled_target)
    async def _settle_scheduled_target(self, *args, **kwargs):
        return await DispatchStage(self).settle_scheduled_target(*args, **kwargs)

    @property
    def send_batch_summary_enabled(self) -> bool:
        return DispatchStage(self).send_batch_summary_enabled

    def _tweets_for_target(
        self,
        batch: PendingTweetBatch,
        target_umo: str,
        result: ScheduledCheckResult | None = None,
    ) -> tuple[list, int]:
        return DispatchStage(self).tweets_for_target(batch, target_umo, result)

    async def _send_no_update_notice(
        self, result: ScheduledCheckResult, target_interval: float
    ) -> None:
        return await DispatchStage(self).send_no_update_notice(result, target_interval)

    @_delegate_signature(DispatchStage.send_or_buffer_immediate_batch)
    async def _send_or_buffer_immediate_batch(
        self, *args, **kwargs
    ) -> tuple[list[PendingTweetBatch], int]:
        return await DispatchStage(self).send_or_buffer_immediate_batch(*args, **kwargs)

    async def _cleanup_batch_media(self, batch: PendingTweetBatch) -> None:
        return await DispatchStage(self).cleanup_batch_media(batch)

    async def _cleanup_batch_media_many(self, batches: list[PendingTweetBatch]) -> None:
        return await DispatchStage(self).cleanup_batch_media_many(batches)

    @_delegate_signature(DispatchStage.send_per_user_updates)
    async def _send_per_user_updates(self, *args, **kwargs) -> int:
        return await DispatchStage(self).send_per_user_updates(*args, **kwargs)

    @_delegate_signature(DispatchStage.send_replay_to_umo)
    async def _send_replay_to_umo(self, *args, **kwargs) -> MergedSendOutcome:
        return await DispatchStage(self).send_replay_to_umo(*args, **kwargs)

    @_delegate_signature(DispatchStage.send_replay_tweets_individually)
    async def _send_replay_tweets_individually(
        self, *args, **kwargs
    ) -> MergedSendOutcome:
        return await DispatchStage(self).send_replay_tweets_individually(
            *args, **kwargs
        )

    @_delegate_signature(DispatchStage.log_ai_process_results)
    def _log_ai_process_results(self, *args, **kwargs) -> None:
        return DispatchStage(
            self, format_summary=format_ai_tweet_summary
        ).log_ai_process_results(*args, **kwargs)

    @_delegate_signature(DispatchStage.record_scheduled_push)
    def _record_scheduled_push(self, *args, **kwargs) -> None:
        return DispatchStage(self).record_scheduled_push(*args, **kwargs)

    @_delegate_signature(DispatchStage.record_batch_push_history)
    async def _record_batch_push_history(self, *args, **kwargs) -> None:
        return await DispatchStage(self).record_batch_push_history(*args, **kwargs)

    @_delegate_signature(DispatchStage.record_tweet_push_history)
    async def _record_tweet_push_history(self, *args, **kwargs) -> None:
        return await DispatchStage(self).record_tweet_push_history(*args, **kwargs)

    @_delegate_signature(DispatchStage.record_failed_batch_push_history)
    async def _record_failed_batch_push_history(self, *args, **kwargs) -> None:
        return await DispatchStage(self).record_failed_batch_push_history(
            *args, **kwargs
        )

    @_delegate_signature(DispatchStage.send_merged_updates)
    async def _send_merged_updates(self, *args, **kwargs) -> None:
        return await DispatchStage(self).send_merged_updates(*args, **kwargs)

    @_delegate_signature(DispatchStage.send_prepared_batches)
    async def _send_prepared_batches(self, *args, **kwargs) -> None:
        return await DispatchStage(self).send_prepared_batches(*args, **kwargs)

    @classmethod
    def _delivery_history_status_ids(cls, outcome, tweets) -> tuple[str, ...]:
        return delivery_history_ids(outcome, cls._status_ids_for_history(tweets))

    def _merge_tweet_threshold(self) -> int:
        return DispatchStage(self).merge_tweet_threshold()

    def _split_immediate_targets(
        self, targets: list[str], merge_threshold: int
    ) -> tuple[list[str], list[str]]:
        return DispatchStage(self).split_immediate_targets(targets, merge_threshold)

    def _split_merge_targets(self, targets: list[str]) -> tuple[list[str], list[str]]:
        return DispatchStage(self).split_merge_targets(targets)

    def _order_targets_for_push(self, targets: list[str]) -> list[str]:
        return DispatchStage(self).order_targets_for_push(targets)

    _track_chunk_receipt = staticmethod(DispatchStage.track_chunk_receipt)
    _scheduled_update_header = staticmethod(DispatchStage.scheduled_update_header)
    _scheduled_tweet_start_index = staticmethod(
        DispatchStage.scheduled_tweet_start_index
    )
    _scheduled_batch_key = staticmethod(DispatchStage.scheduled_batch_key)
    _mark_batch_target_delivered = staticmethod(
        DispatchStage.mark_batch_target_delivered
    )
    _status_ids_for_history = staticmethod(DispatchStage.status_ids_for_history)
    _all_targets_delivered = staticmethod(DispatchStage.all_targets_delivered)
    _should_merge_batches = staticmethod(DispatchStage.should_merge_batches)
    _dedupe_targets = staticmethod(DispatchStage.dedupe_targets)
    _tweet_batches = staticmethod(DispatchStage.tweet_batches)
    _format_push_batch_summary = staticmethod(DispatchStage.format_push_batch_summary)
    _append_fetch_failure_summary = staticmethod(
        DispatchStage.append_fetch_failure_summary
    )
    _push_group_label = staticmethod(DispatchStage.push_group_label)
    _delivery_history_status = staticmethod(DispatchStage.delivery_history_status)
    _delivery_history_error = staticmethod(DispatchStage.delivery_history_error)
    _delivery_is_complete = staticmethod(DispatchStage.delivery_is_complete)
