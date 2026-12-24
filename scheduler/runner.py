from __future__ import annotations

import asyncio
import datetime as dt
import time

from astrbot.api import logger

try:
    from ..shared import format_subscription_source, safe_block_log
    from ..shared.delivery_trace import trace_delivery_task
    from ..shared.group_ids import GLOBAL_GROUP_ID
    from ..shared.utils import CN_TZ
    from ..storage import PushHistoryRecord, StorageAdapter
    from .candidates import CandidateStage
    from .config import (
        ScheduleGroup,
        SchedulerConfigReader,
        WatchUsersInfo,
    )
    from .dispatch import DispatchStage
    from .prepare import PrepareStage
    from .models import (
        BatchSummaryTracker,
        PendingBaselineRebuild,
        PendingTweetBatch,
        PreparedBatchResult,
        ScheduledCheckResult,
        SchedulerTaskError,
        SourceStatus,
        UserFetchResult,
    )
    from .replay import REPLAY_BATCH_MAX_RECORDS as REPLAY_BATCH_MAX_RECORDS
    from .replay import PushHistoryReplayer
    from .runner_fetch import SchedulerFetchMixin
    from .runner_control import SchedulerControlMixin
    from .runner_prepare import SchedulerPrepareMixin
    from .runner_seen import SchedulerSeenMixin
    from .runner_send import SchedulerSendMixin
    from .runner_status import SchedulerStatusMixin
    from .timing import SchedulePlan, ScheduleTimingTracker
except ImportError:
    from scheduler.candidates import CandidateStage
    from scheduler.config import (
        ScheduleGroup,
        SchedulerConfigReader,
        WatchUsersInfo,
    )
    from scheduler.dispatch import DispatchStage
    from scheduler.prepare import PrepareStage
    from scheduler.models import (
        BatchSummaryTracker,  # noqa: F401  保留原模块导出
        PendingBaselineRebuild,  # noqa: F401  保留原模块导出
        PendingTweetBatch,
        PreparedBatchResult,  # noqa: F401  拆分前定义于此，保留再导出
        ScheduledCheckResult,
        SchedulerTaskError,  # noqa: F401  拆分前定义于此，保留再导出
        SourceStatus,  # noqa: F401  保留原模块导出
        UserFetchResult,  # noqa: F401  拆分前定义于此，保留再导出
    )
    from scheduler.replay import REPLAY_BATCH_MAX_RECORDS as REPLAY_BATCH_MAX_RECORDS
    from scheduler.replay import PushHistoryReplayer
    from scheduler.runner_fetch import SchedulerFetchMixin
    from scheduler.runner_control import SchedulerControlMixin
    from scheduler.runner_prepare import SchedulerPrepareMixin
    from scheduler.runner_seen import SchedulerSeenMixin
    from scheduler.runner_send import SchedulerSendMixin
    from scheduler.runner_status import SchedulerStatusMixin
    from scheduler.timing import SchedulePlan, ScheduleTimingTracker
    from shared import format_subscription_source, safe_block_log  # noqa: F401  保留原模块导出
    from shared.delivery_trace import trace_delivery_task
    from shared.group_ids import GLOBAL_GROUP_ID
    from shared.utils import CN_TZ
    from storage import PushHistoryRecord, StorageAdapter


POLL_SECONDS = 30


class NitterTweetScheduler(
    SchedulerControlMixin,
    SchedulerFetchMixin,
    SchedulerPrepareMixin,
    SchedulerSendMixin,
    SchedulerSeenMixin,
    SchedulerStatusMixin,
):
    def __init__(
        self,
        owner,
        context,
        config,
        nitter,
        media,
        sender,
        translator,
        *,
        plugin_reenabled: bool = False,
        config_upgrade_pending: bool = False,
    ):
        self.owner = owner
        self.context = context
        self.config = config
        self.nitter = nitter
        self.media = media
        self.sender = sender
        self.translator = translator
        self._config_upgrade_pending = config_upgrade_pending
        self.config_reader = SchedulerConfigReader(config, context)
        self.storage = StorageAdapter(owner, config, context)
        self._task: asyncio.Task | None = None
        self._replay_batch_task: asyncio.Task | None = None
        self._replay_batch_stopping = False
        # 单条与批量重推共享的在途记录集合：登记与检查之间不得有挂起点，
        # 防止同一记录同时走两条路径重复发送。
        self._replay_inflight_ids: set[int] = set()
        self._timing = ScheduleTimingTracker()
        # 最近一次检查完成的 Unix 时间戳（含手动与定时）；未执行过为 None。
        # 仅供 WebUI 总览展示，进程重启后重置。
        self._last_check_at: float | None = None
        self._check_lock = asyncio.Lock()
        self._storage_init_lock = asyncio.Lock()
        self._target_blacklist_lock = asyncio.Lock()
        self._storage_ready = asyncio.Event()
        self._storage_init_error = ""
        self._migration_done = False
        self._plugin_reenabled = plugin_reenabled
        self._init_push_control()

    def start(self, reason: str = "") -> None:
        if self._config_upgrade_pending:
            safe_block_log(
                "warning",
                "[NitterTweets] 配置升级未完成，为防误推本次加载不启动自动调度，请修复后重载插件",
            )
            return
        if self._task is not None and not self._task.done():
            logger.info(
                "[NitterTweets] 调度器已在运行 "
                f"({reason}); enabled={self.schedule_enabled}"
            )
            return
        try:
            loop = asyncio.get_running_loop()
            self._push_stopping = False
            self._task = loop.create_task(self._loop())
            self._replay_batch_stopping = False
            groups = self._schedule_groups(log_invalid_targets=False)
            logger.info(
                "[NitterTweets] 调度器已启动 "
                f"({reason}); enabled={self.schedule_enabled}, "
                f"groups={len(groups)}, "
                f"enabled_groups={sum(1 for group in groups if group.enabled)}, "
                f"accounts={sum(len(group.account_keys) for group in groups)}, "
                f"push_targets={sum(len(group.targets) for group in groups)}"
            )
        except RuntimeError:
            logger.info(
                f"[NitterTweets] 当前无运行中的事件循环: reason={reason}; "
                "调度器将等待下一次启动钩子"
            )

    async def stop(self) -> None:
        self._push_stopping = True
        if check := self._active_push:
            check.stop.set()
            await check.finished.wait()
        task = self._task
        try:
            if task is not None:
                if not task.done():
                    task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        except Exception as exc:
            # A task may have failed before unload (for example during a
            # migration retry).  Still close storage and let unload finish.
            safe_block_log("warning", f"[NitterTweets] 调度器停止时任务异常: {exc}")
        finally:
            self._task = None

        replay_task = self._replay_batch_task
        try:
            self._replay_batch_stopping = True
            if replay_task is not None:
                if not replay_task.done():
                    replay_task.cancel()
                try:
                    await replay_task
                except asyncio.CancelledError:
                    pass
        except Exception as exc:
            safe_block_log(
                "warning",
                f"[NitterTweets] 批量重推任务停止时异常: {type(exc).__name__}",
            )
        finally:
            self._replay_batch_task = None

        self.storage.close()
        logger.info("[NitterTweets] 调度器已停止")

    async def _loop(self) -> None:
        logger.info("[NitterTweets] 调度器循环已进入")

        # 存储迁移由后台循环和手动检查共享。失败时保留当前 task，并允许
        # 手动检查成功完成同一初始化后唤醒这里，避免固定等待或并行迁移。
        while not await self._ensure_storage_ready():
            logger.error("[NitterTweets] 调度器将在 5 分钟后重试存储初始化")
            try:
                await asyncio.wait_for(self._storage_ready.wait(), timeout=300)
            except asyncio.TimeoutError:
                continue

        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                safe_block_log("error", f"[NitterTweets] 调度器异常: {exc}")
                await asyncio.sleep(60)
                continue
            await asyncio.sleep(POLL_SECONDS)

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def schedule_enabled(self) -> bool:
        return not self._config_upgrade_pending and any(
            group.enabled and group.has_schedule
            for group in self._schedule_groups(log_invalid_targets=False)
        )

    @property
    def check_lock(self) -> asyncio.Lock:
        """订阅配置写入与分组检查共用的锁。"""
        return self._check_lock

    @property
    def target_blacklist_lock(self) -> asyncio.Lock:
        return self._target_blacklist_lock

    async def ensure_storage_ready(self) -> bool:
        return await self._ensure_storage_ready()

    async def _ensure_storage_ready(self) -> bool:
        """Serialize storage migration for the scheduler and manual checks."""
        if self._migration_done:
            return True

        async with self._storage_init_lock:
            if self._migration_done:
                return True
            started = time.perf_counter()
            logger.info("[NitterTweets] 调度存储初始化开始")
            try:
                schedule_groups = self._schedule_groups(log_invalid_targets=False)
                await self.storage.migrate_and_sync(schedule_groups)
                await self._recover_interrupted_deliveries()
                if self._plugin_reenabled:
                    await self.storage.reset_push_baselines(
                        [group.group_id for group in schedule_groups]
                    )
                    self._plugin_reenabled = False
                (
                    self._push_paused,
                    self._paused_groups,
                ) = await self.storage.get_push_pauses()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                duration_ms = (time.perf_counter() - started) * 1000
                self._storage_init_error = str(exc)
                safe_block_log(
                    "error",
                    "[NitterTweets] 调度存储初始化失败: "
                    f"duration_ms={duration_ms:.1f}, error={exc}",
                )
                return False

            self._migration_done = True
            self._storage_init_error = ""
            self._storage_ready.set()
            duration_ms = (time.perf_counter() - started) * 1000
            logger.info(
                "[NitterTweets] 调度存储初始化完成: "
                f"groups={len(schedule_groups)}, duration_ms={duration_ms:.1f}"
            )
            return True

    async def _recover_interrupted_deliveries(self) -> None:
        counts = await self.storage.recover_schedule_deliveries()
        for group_id, count in counts.items():
            safe_block_log(
                "warning",
                f"[NitterTweets] 恢复未结算的投递记录: group={group_id}，投递待核实 {count} 条",
            )

    async def _tick(self) -> None:
        groups = [
            group
            for group in self._schedule_groups(log_invalid_targets=False)
            if group.enabled and group.has_schedule
        ]
        self._log_enabled_state(bool(groups))
        self._timing.retain_groups({group.group_id for group in groups})
        for group in groups:
            now = dt.datetime.now(CN_TZ)
            reasons = self._scheduled_reasons(group, now)
            if reasons:
                self._log_verbose_info(
                    "[NitterTweets] 定时检查已触发: "
                    f"group={group.group_id}, reasons={', '.join(reasons)}"
                )
                await self.run_check(
                    reason=", ".join(reasons),
                    group_name=group.group_id,
                )

    # 兼容原有读写入口，时间槽始终由同一个 tracker 持有。
    @property
    def _last_interval_slots(self) -> dict[str, int]:
        return self._timing.last_interval_slots

    @_last_interval_slots.setter
    def _last_interval_slots(self, slots: dict[str, int]) -> None:
        self._timing.last_interval_slots = slots

    @property
    def _daily_slots(self) -> dict[str, set[str]]:
        return self._timing.daily_slots

    @_daily_slots.setter
    def _daily_slots(self, slots: dict[str, set[str]]) -> None:
        self._timing.daily_slots = slots

    @property
    def _last_daily_check(self) -> dict[str, dt.datetime]:
        return self._timing.last_daily_check

    @_last_daily_check.setter
    def _last_daily_check(self, checks: dict[str, dt.datetime]) -> None:
        self._timing.last_daily_check = checks

    @property
    def _schedule_plans(self) -> dict[str, SchedulePlan]:
        return self._timing.schedule_plans

    @_schedule_plans.setter
    def _schedule_plans(self, plans: dict[str, SchedulePlan]) -> None:
        self._timing.schedule_plans = plans

    def _scheduled_reasons(self, group: ScheduleGroup, now: dt.datetime) -> list[str]:
        return self._timing.scheduled_reasons(group, now)

    def _seed_schedule_slots(self, group: ScheduleGroup, now: dt.datetime) -> None:
        self._timing.seed_schedule_slots(group, now)

    def _consume_schedule_slots(self, group: ScheduleGroup, reason: str) -> None:
        self._timing.consume_schedule_slots(group, reason, dt.datetime.now(CN_TZ))

    @trace_delivery_task
    async def run_check(
        self,
        reason: str = "manual",
        notify_no_updates: bool | None = None,
        group_name: str = GLOBAL_GROUP_ID,
        target_override: list[str] | None = None,
    ) -> ScheduledCheckResult:
        group = self._schedule_group(group_name)
        if group is None:
            result = self._unknown_group_result(reason, group_name)
            self._reporter.log_check_skipped(result)
            return result

        observable = self._is_observable_check_reason(reason)
        started = time.perf_counter() if observable else 0.0
        if observable:
            self._reporter.log_check_started(group)

        try:
            if not await self._ensure_storage_ready():
                result = self._new_check_result(reason, group, target_override)
                result.skipped_reason = "storage_not_ready"
                self._reporter.log_check_skipped(result, self._storage_init_error)
            elif not observable and self._check_lock.locked():
                result = self._new_check_result(reason, group, target_override)
                result.skipped_reason = "check_already_running"
                self._reporter.log_check_skipped(result)
            else:
                async with self._check_lock:
                    current_group = self._schedule_group(group.group_id)
                    blocked = self._push_block_reason(group.group_id)
                    if current_group is None or blocked or self._push_stopping:
                        result = self._new_check_result(reason, group, target_override)
                        result.skipped_reason = blocked or "push_stopped"
                        return result
                    await self._recover_interrupted_deliveries()
                    reset_token = getattr(current_group, "baseline_reset_token", "")
                    if reset_token:
                        await self.storage.apply_baseline_reset(
                            current_group.group_id, reset_token
                        )
                    result = await self._run_controlled_push(
                        current_group,
                        reason,
                        notify_no_updates,
                        target_override,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if observable:
                duration_ms = (time.perf_counter() - started) * 1000
                self._reporter.log_check_exception(group, reason, duration_ms, exc)
            raise

        self._last_check_at = time.time()
        return result

    @property
    def last_check_at(self) -> float | None:
        """最近一次检查完成时间（Unix 时间戳）；从未执行过返回 None。"""
        return self._last_check_at

    async def replay_push_history(
        self,
        record_id: int,
        target_umos: list[str] | None = None,
    ) -> dict[str, object]:
        return await PushHistoryReplayer(self).replay_push_history(
            record_id, target_umos
        )

    async def _replay_push_history_once(
        self,
        record_id: int,
        target_umos: list[str] | None = None,
    ) -> dict[str, object]:
        return await PushHistoryReplayer(self).replay_push_history_once(
            record_id, target_umos
        )

    async def replay_push_history_batch(
        self,
        record_ids: list[int],
        targets_by_group: dict[str, list[str]] | None = None,
    ) -> dict[str, object]:
        return await PushHistoryReplayer(self).replay_push_history_batch(
            record_ids, targets_by_group
        )

    async def _run_replay_push_history_batch(
        self,
        group_plans: list[tuple[ScheduleGroup, list[PushHistoryRecord], list[str]]],
        inflight_ids: list[int],
    ) -> None:
        return await PushHistoryReplayer(self).run_replay_push_history_batch(
            group_plans, inflight_ids
        )

    async def _replay_push_history_group(
        self,
        group: ScheduleGroup,
        records: list[PushHistoryRecord],
        targets: list[str],
    ) -> None:
        return await PushHistoryReplayer(self).replay_push_history_group(
            group, records, targets
        )

    async def _commit_baseline_rebuild(
        self,
        *,
        group: ScheduleGroup,
        username: str,
        source_label: str,
        seen_map: dict[str, list[str]],
        baseline_ids: list[str],
        result: ScheduledCheckResult,
        outcome_note: str,
    ) -> bool:
        return await CandidateStage(self).commit_baseline_rebuild(
            group=group,
            username=username,
            source_label=source_label,
            seen_map=seen_map,
            baseline_ids=baseline_ids,
            result=result,
            outcome_note=outcome_note,
        )

    async def _limit_group_candidates(
        self,
        group: ScheduleGroup,
        batches: list[PendingTweetBatch],
        seen_map: dict[str, list[str]],
        result: ScheduledCheckResult,
    ) -> dict[str, str]:
        return await CandidateStage(self).limit_group_candidates(
            group, batches, seen_map, result
        )

    async def _run_check_unlocked(
        self,
        group: ScheduleGroup,
        reason: str,
        notify_no_updates: bool | None,
        result: ScheduledCheckResult,
    ) -> ScheduledCheckResult:
        self._consume_schedule_slots(group, reason)
        check_started = time.perf_counter()
        result.merge_tweet_threshold = self._merge_tweet_threshold()
        immediate_targets, buffered_targets = self._split_immediate_targets(
            result.targets, result.merge_tweet_threshold
        )
        if not result.users or not result.targets:
            if result.users:
                result.skipped_reason = "no_push_targets"
            elif group.is_tag_group:
                result.skipped_reason = "no_watch_queries"
            elif group.is_list_group:
                result.skipped_reason = "no_watch_lists"
            else:
                result.skipped_reason = "no_watch_users"
            duration_ms = (time.perf_counter() - check_started) * 1000
            self._log_check_result(result, duration_ms=duration_ms)
            return result

        # S2=A: RSS host skip only for this blogger check; end only if we began.
        run_host_skip_started = False
        if group.is_blogger_group and hasattr(self.nitter, "begin_run_host_skip"):
            self.nitter.begin_run_host_skip()
            run_host_skip_started = True
        self._target_blocked_users_cache = None
        try:
            candidates = await CandidateStage(self).collect(group, result)
            prepared = await PrepareStage(self).prepare(
                group, result, candidates, immediate_targets, buffered_targets
            )
            await DispatchStage(self).finish(
                group, result, candidates, prepared, notify_no_updates
            )
            duration_ms = (time.perf_counter() - check_started) * 1000
            self._log_check_result(result, duration_ms=duration_ms)
            return result
        finally:
            self._last_push_stats[group.group_id] = {
                "historical_skipped": result.historical_skipped,
                "recovery_observed": result.recovery_observed,
                "limit_skipped": result.limit_skipped_count,
                "sensitive_filtered": result.sensitive_filtered,
                "preparation_retries": result.media_only_retrying,
                "preparation_exhausted": result.prepare_exhausted,
                "delivery_attempts": result.pushed_target_attempts,
            }
            self._target_blocked_users_cache = None
            if run_host_skip_started and hasattr(self.nitter, "end_run_host_skip"):
                self.nitter.end_run_host_skip()

    def _watch_users(self) -> list[str]:
        return self.config_reader.watch_users()

    def _watch_users_info(self) -> WatchUsersInfo:
        return self.config_reader.watch_users_info()

    def _get_platform(self) -> str:
        return self.config_reader.platform()

    def _schedule_groups(self, log_invalid_targets: bool = True) -> list[ScheduleGroup]:
        return self.config_reader.schedule_groups(
            log_invalid_targets=log_invalid_targets
        )

    def _schedule_group(
        self, group_name: str = GLOBAL_GROUP_ID, log_invalid_targets: bool = True
    ) -> ScheduleGroup | None:
        return self.config_reader.schedule_group(
            group_name, log_invalid_targets=log_invalid_targets
        )
