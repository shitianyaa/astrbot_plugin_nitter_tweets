from __future__ import annotations

import asyncio
import copy
import datetime as dt
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from astrbot.api import logger

try:
    from ..config import (
        config_get,
        migrate_default_group_config,
        parse_config_bool,
        resolve_hide_original_when_translated,
    )
    from ..shared import (
        TweetItem,
        format_subscription_source,
        redact_instance_urls,
        safe_block_log,
    )
    from ..shared.group_ids import GLOBAL_GROUP_ID
    from ..shared import normalize_seen_account_key
    from ..storage import PushHistoryRecord, StorageAdapter
    from .config import (
        PushTargetParseResult,
        ScheduleGroup,
        SchedulerConfigReader,
        WatchUsersInfo,
    )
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
    from .runner_fetch import SchedulerFetchMixin
    from .runner_control import SchedulerControlMixin
    from .runner_prepare import SchedulerPrepareMixin
    from .runner_seen import SchedulerSeenMixin
    from .runner_send import SchedulerSendMixin
    from .runner_status import SchedulerStatusMixin
except ImportError:
    from config import (
        config_get,
        migrate_default_group_config,
        parse_config_bool,
        resolve_hide_original_when_translated,
    )
    from scheduler.config import (
        PushTargetParseResult,
        ScheduleGroup,
        SchedulerConfigReader,
        WatchUsersInfo,
    )
    from scheduler.models import (
        BatchSummaryTracker,
        PendingBaselineRebuild,
        PendingTweetBatch,
        PreparedBatchResult,  # noqa: F401  拆分前定义于此，保留再导出
        ScheduledCheckResult,
        SchedulerTaskError,  # noqa: F401  拆分前定义于此，保留再导出
        SourceStatus,
        UserFetchResult,  # noqa: F401  拆分前定义于此，保留再导出
    )
    from scheduler.runner_fetch import SchedulerFetchMixin
    from scheduler.runner_control import SchedulerControlMixin
    from scheduler.runner_prepare import SchedulerPrepareMixin
    from scheduler.runner_seen import SchedulerSeenMixin
    from scheduler.runner_send import SchedulerSendMixin
    from scheduler.runner_status import SchedulerStatusMixin
    from shared import (
        TweetItem,
        format_subscription_source,
        normalize_seen_account_key,
        redact_instance_urls,
        safe_block_log,
    )
    from shared.group_ids import GLOBAL_GROUP_ID
    from storage import PushHistoryRecord, StorageAdapter


try:
    CN_TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    CN_TZ = dt.timezone(dt.timedelta(hours=8), name="Asia/Shanghai")


POLL_SECONDS = 30

# One batched replay limited to one page of the history view (same cap as
# build_history's per-page limit).
REPLAY_BATCH_MAX_RECORDS = 50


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
    ):
        self.owner = owner
        self.context = context
        self.config = config
        self.nitter = nitter
        self.media = media
        self.sender = sender
        self.translator = translator
        migrate_default_group_config(config)
        self.config_reader = SchedulerConfigReader(config, context)
        self.storage = StorageAdapter(owner, config, context)
        self._task: asyncio.Task | None = None
        self._replay_batch_task: asyncio.Task | None = None
        self._replay_batch_stopping = False
        # 单条与批量重推共享的在途记录集合：登记与检查之间不得有挂起点，
        # 防止同一记录同时走两条路径重复发送。
        self._replay_inflight_ids: set[int] = set()
        self._last_interval_slots: dict[str, int] = {}
        self._daily_slots: dict[str, set[str]] = {}
        self._last_daily_check: dict[str, dt.datetime] = {}
        self._startup_schedule_seeded: set[str] = set()
        self._last_enabled_state: bool | None = None
        # 最近一次检查完成的 Unix 时间戳（含手动与定时）；未执行过为 None。
        # 仅供 WebUI 总览展示，进程重启后重置。
        self._last_check_at: float | None = None
        self._check_lock = asyncio.Lock()
        self._storage_init_lock = asyncio.Lock()
        self._target_blacklist_lock = asyncio.Lock()
        self._storage_ready = asyncio.Event()
        self._storage_init_error = ""
        self._migration_done = False
        self._startup_checks_done = False
        self._plugin_reenabled = plugin_reenabled
        self._init_push_control()

    def start(self, reason: str = "") -> None:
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
            logger.warning(f"[NitterTweets] 调度器停止时任务异常: {exc}")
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
            logger.warning(f"[NitterTweets] 批量重推任务停止时异常: {exc}")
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
                await self._sync_push_switch()
                if self.schedule_enabled:
                    if not self._startup_checks_done:
                        await self._run_startup_checks()
                        self._startup_checks_done = True
                    self._log_enabled_state(True)
                    await self._tick()
                else:
                    self._log_enabled_state(False)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"[NitterTweets] 调度器异常: {exc}", exc_info=True)
                await asyncio.sleep(60)
                continue
            await asyncio.sleep(POLL_SECONDS)

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def schedule_enabled(self) -> bool:
        config_enabled = parse_config_bool(
            config_get(self.config, "schedule_enabled", False), False
        )
        return config_enabled and any(
            group.enabled for group in self._schedule_groups(log_invalid_targets=False)
        )

    def _log_verbose_info(self, message: str) -> None:
        safe_block_log("debug", message)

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
                logger.error(
                    "[NitterTweets] 调度存储初始化失败: "
                    f"duration_ms={duration_ms:.1f}, error={exc}",
                    exc_info=True,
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

    def _log_check_result(
        self, result: ScheduledCheckResult, duration_ms: float | None = None
    ) -> None:
        recovered_sources = 0
        for source, attempts in result.source_attempts.items():
            if len(attempts) > 1:
                if any(
                    item.partition("=")[2].startswith(("失败", "跳过"))
                    for item in attempts
                ) and any(item.endswith("=成功") for item in attempts):
                    recovered_sources += 1
                safe_block_log(
                    "debug",
                    f"[NitterTweets] 抓取完整轨迹: group={result.group_id}, "
                    f"source={source}, attempts={' ➔ '.join(attempts)}",
                )
        if recovered_sources and not result.needs_attention:
            safe_block_log(
                "warning",
                f"[NitterTweets] 抓取来源异常，后备已恢复: group={result.group_id}, "
                f"恢复源数={recovered_sources}，原因见本轮任务摘要",
            )
        safe_block_log(
            "warning" if result.needs_attention else "info",
            result.format_structured_task_log(duration_ms=duration_ms),
        )

    def _log_enabled_state(self, enabled: bool) -> None:
        if self._last_enabled_state is enabled:
            return
        self._last_enabled_state = enabled
        if enabled:
            self._log_verbose_info("[NitterTweets] 调度器已启用: schedule_enabled=true")
        else:
            self._log_verbose_info(
                "[NitterTweets] 调度器已闲置: schedule_enabled=false"
            )

    async def _tick(self) -> None:
        for group in self._schedule_groups(log_invalid_targets=False):
            if not group.enabled:
                continue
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

    async def _run_startup_checks(self, now: dt.datetime | None = None) -> None:
        """Run one serialized startup check for each eligible enabled group."""
        groups = self._schedule_groups(log_invalid_targets=False)
        anchor_now = now if now is not None else dt.datetime.now(CN_TZ)
        for group in groups:
            if not group.enabled:
                continue

            group_now = anchor_now
            self._startup_schedule_seeded.add(group.group_id)
            if not group.check_on_startup:
                self._seed_schedule_slots(group, group_now)
                continue

            source_count = len(group.account_keys)
            target_count = len(group.targets)
            if not source_count or not target_count:
                missing = "订阅源" if not source_count else "有效推送目标"
                logger.info(
                    "[NitterTweets] 启动首检跳过: "
                    f"group_id={group.group_id}, group_type={group.group_type}, "
                    f"sources={source_count}, targets={target_count}, "
                    f"reason=startup, missing={missing}"
                )
                self._seed_schedule_slots(group, group_now)
                continue

            try:
                await self.run_check(reason="startup", group_name=group.group_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "[NitterTweets] 启动首检异常: "
                    f"group_id={group.group_id}, group_type={group.group_type}, "
                    f"sources={source_count}, targets={target_count}, "
                    f"reason=startup, error={exc}",
                    exc_info=True,
                )
            finally:
                # Anchor after the check so a long startup fetch cannot cause the
                # same interval/daily slot to fire again on the first tick.
                self._seed_schedule_slots(
                    group,
                    anchor_now if now is not None else dt.datetime.now(CN_TZ),
                )

    def _scheduled_reasons(self, group: ScheduleGroup, now: dt.datetime) -> list[str]:
        reasons: list[str] = []
        group_id = group.group_id

        if group_id not in self._startup_schedule_seeded:
            self._startup_schedule_seeded.add(group_id)
            self._seed_schedule_slots(group, now)
            return reasons

        if group.interval_check_enabled:
            interval_minutes = group.check_interval_minutes
            slot = int(now.timestamp() // (interval_minutes * 60))
            if slot != self._last_interval_slots.get(group_id):
                reasons.append(f"interval:{interval_minutes}m")

        if group.daily_check_enabled:
            daily_slots = self._daily_slots.setdefault(group_id, set())
            last_check = self._last_daily_check.get(group_id)
            for hour, minute in group.daily_check_times:
                target_time = now.replace(
                    hour=hour, minute=minute, second=0, microsecond=0
                )
                if last_check is None or now >= target_time > last_check:
                    slot_key = f"{now.date().isoformat()}:{hour:02d}:{minute:02d}"
                    if slot_key not in daily_slots:
                        reasons.append(f"daily:{hour:02d}:{minute:02d}")

            if len(daily_slots) > 256:
                today = now.date().isoformat()
                self._daily_slots[group_id] = {
                    slot for slot in daily_slots if slot.startswith(today)
                }

        return reasons

    def _seed_schedule_slots(self, group: ScheduleGroup, now: dt.datetime) -> None:
        group_id = group.group_id
        if group.interval_check_enabled:
            interval_minutes = group.check_interval_minutes
            self._last_interval_slots[group_id] = int(
                now.timestamp() // (interval_minutes * 60)
            )

        if group.daily_check_enabled:
            self._last_daily_check[group_id] = now
            daily_slots = self._daily_slots.setdefault(group_id, set())
            for hour, minute in group.daily_check_times:
                if now.hour == hour and now.minute == minute:
                    daily_slots.add(f"{now.date().isoformat()}:{hour:02d}:{minute:02d}")

    def _consume_schedule_slots(self, group: ScheduleGroup, reason: str) -> None:
        group_id = group.group_id
        now = dt.datetime.now(CN_TZ)

        if group.interval_check_enabled and "interval:" in reason:
            interval_minutes = group.check_interval_minutes
            slot = int(now.timestamp() // (interval_minutes * 60))
            self._last_interval_slots[group_id] = slot

        if group.daily_check_enabled and "daily:" in reason:
            daily_slots = self._daily_slots.setdefault(group_id, set())
            for hour, minute in group.daily_check_times:
                if now.hour == hour and now.minute == minute:
                    slot_key = f"{now.date().isoformat()}:{hour:02d}:{minute:02d}"
                    daily_slots.add(slot_key)
            self._last_daily_check[group_id] = now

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
            safe_block_log("warning", result.format_log_summary())
            return result

        observable = self._is_observable_check_reason(reason)
        started = time.perf_counter() if observable else 0.0
        if observable:
            type_map = {
                "blogger": "博主",
                "tag": "标签",
                "list": "List",
            }
            type_cn = type_map.get(group.group_type, group.group_type)
            safe_block_log(
                "info",
                f"[NitterTweets] 开始检查: {group.name}({group.group_id}) · "
                f"{len(group.account_keys)} 个{type_cn}",
            )

        try:
            if not await self._ensure_storage_ready():
                result = self._new_check_result(reason, group, target_override)
                result.skipped_reason = "storage_not_ready"
                safe_block_log(
                    "warning",
                    "[NitterTweets] 检查因存储未就绪跳过: "
                    f"group_id={group.group_id}, group_type={group.group_type}, "
                    f"reason={reason}, error={self._storage_init_error or 'unknown'}",
                )
            elif not observable and self._check_lock.locked():
                result = self._new_check_result(reason, group, target_override)
                result.skipped_reason = "check_already_running"
                safe_block_log("warning", result.format_log_summary())
            else:
                async with self._check_lock:
                    current_group = self._schedule_group(group.group_id)
                    await self._sync_push_switch()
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
                safe_block_log(
                    "error",
                    "[NitterTweets] 检查异常: "
                    f"group_id={group.group_id}, group_type={group.group_type}, "
                    f"sources={len(group.account_keys)}, targets={len(group.targets)}, "
                    f"reason={reason}, duration_ms={duration_ms:.1f}, error={exc}",
                    exc_info=True,
                )
            raise

        self._last_check_at = time.time()
        return result

    @property
    def last_check_at(self) -> float | None:
        """最近一次检查完成时间（Unix 时间戳）；从未执行过返回 None。"""
        return self._last_check_at

    @staticmethod
    def _is_observable_check_reason(reason: str) -> bool:
        normalized = str(reason or "").strip().lower()
        return normalized == "startup" or normalized.startswith("manual")

    async def replay_push_history(
        self,
        record_id: int,
        target_umos: list[str] | None = None,
    ) -> dict[str, object]:
        """Replay one stored delivery to current targets in its group."""
        if record_id <= 0:
            return {"success": False, "error": "未找到推送记录"}
        # 检查与登记之间无挂起点：与批量重推共享在途集合，避免同一记录
        # 同时走单条与批量两条路径重复发送。
        if record_id in self._replay_inflight_ids:
            return {"success": False, "error": "该记录正在重推中，请稍后再试"}
        self._replay_inflight_ids.add(record_id)
        try:
            return await self._replay_push_history_once(record_id, target_umos)
        finally:
            self._replay_inflight_ids.discard(record_id)

    async def _replay_push_history_once(
        self,
        record_id: int,
        target_umos: list[str] | None = None,
    ) -> dict[str, object]:
        record = await self.storage.get_push_history_record(record_id)
        if record is None:
            return {"success": False, "error": "未找到推送记录"}

        group = self._schedule_group(record.group_id)
        if group is None:
            return {
                "success": False,
                "error": f"未找到分组：{record.group_id}",
            }
        if not group.enabled:
            return {
                "success": False,
                "error": f"分组已停用：{self._push_group_label(group)}",
            }
        if not group.targets:
            return {
                "success": False,
                "error": "当前分组没有有效推送目标，请先维护推送目标",
            }

        selected_targets = self._dedupe_targets(
            [str(target or "").strip() for target in (target_umos or [])]
        )
        if selected_targets:
            current_targets = set(group.targets)
            invalid_targets = [
                target for target in selected_targets if target not in current_targets
            ]
            if invalid_targets:
                return {
                    "success": False,
                    "error": "只能选择当前分组当前配置中的推送目标",
                    "invalid_targets": invalid_targets,
                }
            targets = selected_targets
        else:
            targets = list(group.targets)
        if not targets:
            return {
                "success": False,
                "error": "请选择要重新推送的推送目标",
            }

        replay_tweet = copy.deepcopy(record.tweet)
        translator_enabled = bool(getattr(self.translator, "enabled", False))
        if not translator_enabled:
            replay_tweet.translation = ""
            replay_tweet.ai_warnings = [
                warning
                for warning in replay_tweet.ai_warnings
                if "翻译" not in str(warning)
            ]

        batch = PendingTweetBatch(
            username=record.username,
            instance=record.instance,
            tweets=[replay_tweet],
            fetched_ids=[record.status_id] if record.status_id else [],
            seen_ids=[],
            account_index=1,
            account_total=1,
            tweet_index=1,
            tweet_total=1,
            # History replay is an explicit recovery action and always sends
            # the complete tweet, regardless of the current group mode.
            media_only=False,
            omit_status_url=bool(getattr(group, "omit_status_url", True)),
            hide_original_when_translated=resolve_hide_original_when_translated(
                self.config,
                group_hide=bool(getattr(group, "hide_original_when_translated", False)),
            ),
        )
        try:
            if translator_enabled:
                await self.translator.attach_translations(
                    batch.tweets, targets[0] if targets else None
                )
            await self.media.attach_media(batch.tweets)
        except Exception as exc:
            logger.warning(
                "[NitterTweets] 重新推送媒体准备失败，继续发送文本: "
                f"record={record_id}, error={exc}"
            )
        except BaseException:
            await self._cleanup_batch_media(batch)
            raise

        success_targets = 0
        failed_targets: dict[str, str] = {}
        group_label = self._push_group_label(group)
        try:
            for target_index, target in enumerate(targets):
                try:
                    outcome = await self.sender.send_to_umo_with_outcome(
                        self.context,
                        target,
                        record.username,
                        record.instance,
                        batch.tweets,
                        group_label=group_label,
                        batch_summary="",
                        tweet_start_index=1,
                        media_only=False,
                        omit_status_url=batch.omit_status_url,
                        hide_original_when_translated=(
                            batch.hide_original_when_translated
                        ),
                    )
                    delivery_complete = self._delivery_is_complete(outcome)
                    history_status_ids = self._delivery_history_status_ids(
                        outcome, batch.tweets
                    )
                    if history_status_ids:
                        await self._record_batch_push_history(
                            group.group_id,
                            batch,
                            target,
                            "replay",
                            delivery_status=self._delivery_history_status(outcome),
                            delivery_error=self._delivery_history_error(outcome),
                            status_ids=history_status_ids,
                        )
                    if delivery_complete:
                        success_targets += 1
                    else:
                        failed_targets[target] = (
                            getattr(outcome, "error", "")
                            or getattr(outcome, "delivery_error", "")
                            or "send failed"
                        )
                except Exception as exc:
                    failed_targets[target] = str(exc)
                    logger.warning(
                        "[NitterTweets] 重新推送失败: "
                        f"record={record_id}, target={target}, error={exc}"
                    )
                if target_index < len(targets) - 1 and group.send_target_interval > 0:
                    await asyncio.sleep(group.send_target_interval)
        finally:
            await self._cleanup_batch_media(batch)

        return {
            "success": success_targets > 0,
            "error": "" if success_targets > 0 else "重新推送失败",
            "record_id": record_id,
            "target_count": len(targets),
            "success_targets": success_targets,
            "total_targets": len(targets),
            "failed_targets": failed_targets,
        }

    async def replay_push_history_batch(
        self,
        record_ids: list[int],
        targets_by_group: dict[str, list[str]] | None = None,
    ) -> dict[str, object]:
        """Queue a background batch replay of stored deliveries per group.

        Records are grouped by their original ``group_id``; each group is
        aggregated per subscription source and sent through
        ``send_merged_to_umo`` so QQ targets get merged forward whenever the
        configured ``merge_tweet_threshold`` is reached.
        """
        ids: list[int] = []
        seen_ids: set[int] = set()
        for raw in record_ids or []:
            # 布尔与非整数浮点会被 int() 静默转义（True→1、12.7→12），
            # 会指向错误的记录，直接丢弃。
            if isinstance(raw, bool) or (
                isinstance(raw, float) and not raw.is_integer()
            ):
                continue
            try:
                record_id = int(raw)
            except (TypeError, ValueError):
                continue
            if record_id > 0 and record_id not in seen_ids:
                seen_ids.add(record_id)
                ids.append(record_id)
        if not ids:
            return {"success": False, "error": "请选择要重新推送的记录"}
        if len(ids) > REPLAY_BATCH_MAX_RECORDS:
            return {
                "success": False,
                "error": f"单次批量重推最多 {REPLAY_BATCH_MAX_RECORDS} 条记录",
            }
        # Fast pre-check only; the authoritative re-entry check runs right
        # before create_task with no await in between (see below).
        if self._replay_batch_task is not None and not self._replay_batch_task.done():
            return {"success": False, "error": "已有批量重推正在进行，请稍后再试"}

        records_by_group: dict[str, list[PushHistoryRecord]] = {}
        skipped: list[dict[str, str]] = []
        for record_id in ids:
            if record_id in self._replay_inflight_ids:
                skipped.append(
                    {"record_id": str(record_id), "reason": "记录正在重推中"}
                )
                continue
            record = await self.storage.get_push_history_record(record_id)
            if record is None:
                skipped.append(
                    {"record_id": str(record_id), "reason": "未找到推送记录"}
                )
                continue
            group_id = str(record.group_id or "").strip()
            if not group_id:
                skipped.append(
                    {"record_id": str(record_id), "reason": "未找到推送记录"}
                )
                continue
            if not str(record.username or "").strip():
                skipped.append(
                    {
                        "record_id": str(record_id),
                        "reason": "记录缺少订阅源用户名",
                    }
                )
                continue
            records_by_group.setdefault(group_id, []).append(record)

        group_plans: list[tuple[ScheduleGroup, list[PushHistoryRecord], list[str]]] = []
        for group_id, records in records_by_group.items():
            group = self._schedule_group(group_id, log_invalid_targets=False)
            if group is None:
                skipped.append({"group_id": group_id, "reason": "未找到分组"})
                continue
            if not group.enabled:
                skipped.append(
                    {
                        "group_id": group_id,
                        "reason": f"分组已停用：{self._push_group_label(group)}",
                    }
                )
                continue
            if not group.targets:
                skipped.append(
                    {"group_id": group_id, "reason": "当前分组没有有效推送目标"}
                )
                continue
            # 显式空选择（API 传 `{"g": []}`）与未传该组是两回事：
            # 前者按「未选择推送目标」跳过，后者才回退全部分组目标。
            requested_raw = (targets_by_group or {}).get(group_id)
            if requested_raw is None:
                targets = list(group.targets)
            else:
                requested = self._dedupe_targets(
                    [str(target or "").strip() for target in requested_raw]
                )
                if not requested:
                    skipped.append({"group_id": group_id, "reason": "未选择推送目标"})
                    continue
                current_targets = set(group.targets)
                valid_targets = [
                    target for target in requested if target in current_targets
                ]
                for target in requested:
                    if target not in current_targets:
                        skipped.append(
                            {
                                "group_id": group_id,
                                "target": target,
                                "reason": "推送目标已不在当前分组配置中",
                            }
                        )
                if not valid_targets:
                    continue
                targets = valid_targets
            group_plans.append((group, records, targets))

        if not group_plans:
            return {"success": False, "error": "没有可重推的记录", "skipped": skipped}

        # Authoritative re-entry check: from here to create_task there is no
        # await, so two concurrent triggers cannot both claim the slot and a
        # task handle can never be overwritten (which would orphan it beyond
        # stop()'s reach).
        if self._replay_batch_task is not None and not self._replay_batch_task.done():
            return {"success": False, "error": "已有批量重推正在进行，请稍后再试"}
        if self._replay_batch_stopping:
            return {"success": False, "error": "调度器正在停止，批量重推已取消"}

        # 在途冲突过滤同样无挂起点：规划期间被单条重推抢先登记的记录在此
        # 剔除，随后一次性登记本批记录，两条路径不会并发发送同一记录。
        if self._replay_inflight_ids:
            filtered_plans: list[
                tuple[ScheduleGroup, list[PushHistoryRecord], list[str]]
            ] = []
            for group, records, targets in group_plans:
                kept_records = []
                for record in records:
                    if record.id in self._replay_inflight_ids:
                        skipped.append(
                            {
                                "record_id": str(record.id),
                                "reason": "记录正在重推中",
                            }
                        )
                    else:
                        kept_records.append(record)
                if kept_records:
                    filtered_plans.append((group, kept_records, targets))
            group_plans = filtered_plans
        planned_ids = [
            record.id for _group, records, _targets in group_plans for record in records
        ]
        if not planned_ids:
            return {"success": False, "error": "没有可重推的记录", "skipped": skipped}
        self._replay_inflight_ids.update(planned_ids)

        triggered = sum(len(records) for _group, records, _targets in group_plans)
        self._replay_batch_task = asyncio.create_task(
            self._run_replay_push_history_batch(group_plans, planned_ids)
        )
        return {
            "success": True,
            "error": "",
            "triggered": triggered,
            "groups": [
                {
                    "group_id": group.group_id,
                    "record_count": len(records),
                    "target_count": len(targets),
                }
                for group, records, targets in group_plans
            ],
            "skipped": skipped,
        }

    async def _run_replay_push_history_batch(
        self,
        group_plans: list[tuple[ScheduleGroup, list[PushHistoryRecord], list[str]]],
        inflight_ids: list[int],
    ) -> None:
        started = time.perf_counter()
        total_records = sum(len(records) for _group, records, _targets in group_plans)
        logger.info(
            "[NitterTweets] 批量重推开始: "
            f"groups={len(group_plans)}, records={total_records}"
        )
        try:
            for group, records, targets in group_plans:
                try:
                    await self._replay_push_history_group(group, records, targets)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(
                        "[NitterTweets] 批量重推分组异常，继续其余分组: "
                        f"group_id={group.group_id}, error={exc}",
                        exc_info=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"[NitterTweets] 批量重推异常终止: error={exc}", exc_info=True)
        finally:
            self._replay_inflight_ids.difference_update(inflight_ids)
            duration_ms = (time.perf_counter() - started) * 1000
            logger.info(
                "[NitterTweets] 批量重推结束: "
                f"groups={len(group_plans)}, records={total_records}, "
                f"duration_ms={duration_ms:.1f}"
            )

    async def _replay_push_history_group(
        self,
        group: ScheduleGroup,
        records: list[PushHistoryRecord],
        targets: list[str],
    ) -> None:
        started = time.perf_counter()
        # Oldest first so the merged forward reads as a conversation.
        ordered = sorted(records, key=lambda record: int(record.pushed_at or 0))
        # 按（订阅源, 来源实例）分桶：同一订阅源的记录可能来自不同实例，
        # 混在一个批次里会拿第一条的实例剥离消息中的实例链接，漏掉其余。
        batches_by_source: dict[tuple[str, str], PendingTweetBatch] = {}
        source_order: list[tuple[str, str]] = []
        for record in ordered:
            username = str(record.username or "").strip()
            if not username:
                continue
            instance = str(record.instance or "").strip()
            source_key = (username, instance)
            batch = batches_by_source.get(source_key)
            if batch is None:
                batch = PendingTweetBatch(
                    username=username,
                    instance=instance,
                    tweets=[],
                    fetched_ids=[],
                    seen_ids=[],
                )
                batches_by_source[source_key] = batch
                source_order.append(source_key)
            batch.tweets.append(copy.deepcopy(record.tweet))
        batches = [batches_by_source[source_key] for source_key in source_order]
        if not batches:
            return

        # Replay is an explicit recovery action: always send the complete
        # tweet regardless of the current group mode (same as single replay).
        translator_enabled = bool(getattr(self.translator, "enabled", False))
        if not translator_enabled:
            for batch in batches:
                for tweet in batch.tweets:
                    tweet.translation = ""
                    tweet.ai_warnings = [
                        warning
                        for warning in tweet.ai_warnings
                        if "翻译" not in str(warning)
                    ]
        group_label = self._push_group_label(group)
        omit_status_url = bool(getattr(group, "omit_status_url", True))
        hide_original_when_translated = resolve_hide_original_when_translated(
            self.config,
            group_hide=bool(getattr(group, "hide_original_when_translated", False)),
        )
        all_tweets = [tweet for batch in batches for tweet in batch.tweets]

        success_targets = 0
        failed_targets: dict[str, str] = {}
        try:
            try:
                if translator_enabled:
                    await self.translator.attach_translations(
                        all_tweets, targets[0] if targets else None
                    )
                await self.media.attach_media(all_tweets)
            except Exception as exc:
                logger.warning(
                    "[NitterTweets] 批量重推媒体准备失败，继续发送文本: "
                    f"group={group.group_id}, records={len(all_tweets)}, error={exc}"
                )
            except BaseException:
                await self._cleanup_batch_media_many(batches)
                raise

            for target_index, target in enumerate(targets):
                try:
                    outcome = await self._send_replay_to_umo(
                        target,
                        batches,
                        group_label=group_label,
                        omit_status_url=omit_status_url,
                        hide_original_when_translated=hide_original_when_translated,
                    )
                    history_status_ids = self._delivery_history_status_ids(
                        outcome, all_tweets
                    )
                    delivery_status = self._delivery_history_status(outcome)
                    delivery_error = self._delivery_history_error(outcome)
                    for batch in batches:
                        await self._record_batch_push_history(
                            group.group_id,
                            batch,
                            target,
                            "replay",
                            delivery_status=delivery_status,
                            delivery_error=delivery_error,
                            status_ids=history_status_ids,
                        )
                    if self._delivery_is_complete(outcome):
                        success_targets += 1
                    else:
                        failed_targets[target] = (
                            str(getattr(outcome, "error", "") or "")
                            or delivery_error
                            or "send failed"
                        )
                except Exception as exc:
                    failed_targets[target] = str(exc)
                    logger.warning(
                        "[NitterTweets] 批量重推失败: "
                        f"group={group.group_id}, target={target}, error={exc}"
                    )
                    for batch in batches:
                        await self._record_failed_batch_push_history(
                            group.group_id,
                            batch,
                            target,
                            "replay",
                            batch.tweets,
                            exc,
                        )
                if target_index < len(targets) - 1 and group.send_target_interval > 0:
                    await asyncio.sleep(group.send_target_interval)
        finally:
            await self._cleanup_batch_media_many(batches)

        duration_ms = (time.perf_counter() - started) * 1000
        logger.info(
            "[NitterTweets] 批量重推分组完成: "
            f"group_id={group.group_id}, group_type={group.group_type}, "
            f"sources={len(batches)}, records={len(all_tweets)}, "
            f"targets={len(targets)}, success_targets={success_targets}, "
            f"failed_targets={len(failed_targets)}, duration_ms={duration_ms:.1f}"
        )

    def _new_check_result(
        self,
        reason: str,
        group: ScheduleGroup,
        target_override: list[str] | None = None,
    ) -> ScheduledCheckResult:
        targets = (
            list(target_override) if target_override is not None else group.targets
        )
        targets = self._order_targets_for_push(targets)
        invalid_targets = [] if target_override is not None else group.invalid_targets
        return ScheduledCheckResult(
            reason=reason,
            group_id=group.group_id,
            group_name=group.name,
            group_type=group.group_type,
            users=list(group.account_keys),
            targets=targets,
            invalid_targets=invalid_targets,
            max_tweets_per_check=group.max_tweets_per_check,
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
        """Rewrite the scan baseline of a source that never reached its old
        watermark, recording the outcome on `result`.

        Shared by the two rebuild points — before delivery when no per-check
        limit is set, and after delivery when one is — so both report failures
        the same way.  Returns False when the write failed, in which case the
        old watermark is left in place for the next round to retry.
        """
        try:
            rebuilt_count = await self._rebuild_scan_baseline(
                group.group_id,
                username,
                seen_map,
                baseline_ids,
            )
        except Exception as exc:
            result.source_statuses[username] = SourceStatus.BASELINE_REBUILD_FAILED
            result.baseline_rebuild_failed_users[username] = (
                f"写入新基准失败，保留旧水位: {exc}"
            )
            logger.warning(
                f"[NitterTweets] 定时抓取 {source_label} 扫描未完整，"
                f"自动重建基准未完成: {exc}"
            )
            return False
        result.baseline_rebuilt_users[username] = rebuilt_count
        result.source_statuses[username] = SourceStatus.BASELINE_REBUILT
        logger.warning(
            f"[NitterTweets] 定时抓取 {source_label} 扫描未完整，{outcome_note}"
        )
        return True

    async def _limit_group_candidates(
        self,
        group: ScheduleGroup,
        batches: list[PendingTweetBatch],
        seen_map: dict[str, list[str]],
        result: ScheduledCheckResult,
    ) -> dict[str, str]:
        # Baselines stay source-scoped. Terminal handling can repair copies
        # left by an interrupted check without delivering the post again.
        handled_getter = getattr(self.storage, "get_group_handled_seen_map", None)
        handled_map = (
            await handled_getter(group.group_id) if callable(handled_getter) else {}
        )
        handled_ids = {
            status_id
            for username in group.account_keys
            for status_id in handled_map.get(username, [])
        }
        for batch in batches:
            durable = await self.storage.get_schedule_tweet_states(
                group.group_id, [tweet.status_id for tweet in batch.tweets]
            )
            handled_copies = [
                tweet.status_id
                for tweet in batch.tweets
                if tweet.status_id in handled_ids
                or durable.get(tweet.status_id, "retry") != "retry"
            ]
            await self._store_incremental_seen_ids(
                group.group_id, batch.username, handled_copies, seen_map, handled=True
            )
            handled_set = set(handled_copies)
            batch.tweets = [
                tweet for tweet in batch.tweets if tweet.status_id not in handled_set
            ]
        # The first source owns delivery. Other sources commit their copy only
        # after the owner's selected tweet reaches a terminal send outcome.
        candidates: dict[str, tuple[PendingTweetBatch, int, TweetItem]] = {}
        for batch in batches:
            for index, tweet in enumerate(batch.tweets):
                candidates.setdefault(tweet.status_id, (batch, index, tweet))
        ranked = sorted(
            candidates.values(),
            key=lambda item: self._parse_numeric_status_id(item[2].status_id) or 0,
            reverse=True,
        )
        limit = group.max_tweets_per_check
        selected_entries = ranked[:limit] if limit > 0 else ranked
        owners = {
            tweet.status_id: batch.username for batch, _, tweet in selected_entries
        }
        selected = {(id(batch), index) for batch, index, _ in selected_entries}
        for batch in batches:
            dropped = [
                tweet.status_id
                for tweet in batch.tweets
                if tweet.status_id not in owners
            ]
            if dropped:
                await self.storage.mark_schedule_tweets(
                    group.group_id, batch.username, dropped, "limit_skipped"
                )
            await self._store_incremental_seen_ids(
                group.group_id, batch.username, dropped, seen_map, handled=True
            )
            batch.tweets = [
                tweet
                for index, tweet in enumerate(batch.tweets)
                if (id(batch), index) in selected
            ]
        batches[:] = [batch for batch in batches if batch.tweets]
        result.selected_tweet_count = len(owners)
        result.limit_skipped_count = len(candidates) - len(owners)
        return owners

    async def _run_check_unlocked(
        self,
        group: ScheduleGroup,
        reason: str,
        notify_no_updates: bool | None,
        result: ScheduledCheckResult,
    ) -> ScheduledCheckResult:
        self._consume_schedule_slots(group, reason)
        users = result.users
        targets = result.targets
        check_started = time.perf_counter()
        merge_threshold = self._merge_tweet_threshold()
        result.merge_tweet_threshold = merge_threshold
        pending_batches = []
        immediate_targets, buffered_targets = self._split_immediate_targets(
            targets, merge_threshold
        )
        immediate_batches_sent = 0
        if not users:
            if group.is_tag_group:
                result.skipped_reason = "no_watch_queries"
            elif group.is_list_group:
                result.skipped_reason = "no_watch_lists"
            else:
                result.skipped_reason = "no_watch_users"
            duration_ms = (time.perf_counter() - check_started) * 1000
            self._log_check_result(result, duration_ms=duration_ms)
            return result
        if not targets:
            result.skipped_reason = "no_push_targets"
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
            seen_map = await self._get_seen_map(group.group_id)
            group_id = group.group_id
            checked_at = int(time.time())
            source_states = await self.storage.get_schedule_sources(group_id)
            stale_threshold = self._source_interruption_threshold(group)
            for key in users:
                username = normalize_seen_account_key(key)
                last_success, _ = source_states.get(username, (0, 0))
                if last_success and checked_at - last_success > stale_threshold:
                    await self.storage.expire_source_baseline(group_id, username)
            scan_watermarks = await self._get_scan_watermarks(group.group_id, seen_map)
            recovering = await self.storage.get_pending_baselines(group_id)
            retries = await self.storage.get_prepare_retries(group_id)
            fetch_limit = 20
            result.fetch_limit = fetch_limit
            target_interval = group.send_target_interval
            user_interval = group.send_user_interval
            group_label = self._push_group_label(group)
            filter_plain_text_enabled = bool(group.filter_plain_text_enabled)
            media_only_effective = self._media_only_effective(group)
            if group.media_only_enabled and not media_only_effective:
                reason_text = self._media_only_unavailable_reason(group)
                logger.info(
                    "[NitterTweets] 分组仅媒体未生效，已回退完整内容: "
                    f"group={group.group_id}, reason={reason_text or 'unknown'}"
                )
            skip_plain_text = filter_plain_text_enabled or media_only_effective
            self._log_verbose_info(
                "[NitterTweets] 定时检查开始: "
                f"group={group.group_id}, reason={reason}, "
                f"users={len(users)}, targets={len(targets)}, "
                f"invalid_targets={len(result.invalid_targets)}, "
                f"首屏扫描={fetch_limit}, qq_merge_threshold={merge_threshold}, "
                f"skip_plain_text={skip_plain_text}, "
                f"实例数={len(getattr(self.nitter, 'instances', []))}"
            )
            discovered_batches: list[PendingTweetBatch] = []
            group_plain_text_filtered_total = 0
            fetch_results = await self._interruptible_push_step(
                lambda: self._fetch_group_users(
                    group, fetch_limit, skip_plain_text, scan_watermarks
                )
            )
            watermark_candidates: dict[str, tuple[list[str], set[str]]] = {}
            incomplete_baseline_candidates: dict[str, PendingBaselineRebuild] = {}
            for fetch_result in fetch_results:
                self._push_checkpoint()
                username = fetch_result.username
                source_key = normalize_seen_account_key(username)
                source_label = format_subscription_source(username, group.group_type)
                if fetch_result.host_attempts:
                    result.source_attempts[username] = list(fetch_result.host_attempts)
                elif fetch_result.instance:
                    result.source_attempts[username] = ["Nitter=成功"]
                if fetch_result.error:
                    result.source_statuses[username] = SourceStatus.FAILED
                    result.failed_users[username] = redact_instance_urls(
                        fetch_result.error.message
                    )
                    safe_block_log(
                        "debug",
                        f"[NitterTweets] 定时抓取 {source_label} 失败: "
                        f"group={group.group_id}, {fetch_result.error.message}",
                    )
                    continue

                instance = fetch_result.instance
                tweets = fetch_result.tweets
                result.retweet_filtered += fetch_result.retweet_filtered
                result.source_statuses[username] = fetch_result.fetch_status or (
                    SourceStatus.SUCCESS if tweets else SourceStatus.EMPTY
                )
                scanned_status_ids = list(
                    dict.fromkeys(
                        str(item)
                        for item in fetch_result.scanned_status_ids
                        if str(item)
                    )
                )
                full_scanned_status_ids = (
                    fetch_result.anchor_status_ids
                    if fetch_result.anchor_status_ids
                    else scanned_status_ids
                )
                if source_key in recovering:
                    await self._recover_source(
                        group,
                        fetch_result,
                        seen_map,
                        result,
                        full_scanned_status_ids,
                        checked_at,
                    )
                    continue
                if fetch_result.scan_complete:
                    await self.storage.record_source_success(
                        group_id, source_key, checked_at
                    )
                watermark = scan_watermarks.get(username)
                source_retries = retries.get(source_key, [])
                # Checked before the incomplete-scan branch below on purpose: a
                # mirror that parsed nothing at all cannot supply first-page IDs
                # to rebuild a baseline from, so reporting "empty" and keeping
                # the current watermark beats a rebuild failure it could never
                # satisfy.  `fetch_status` already folds scan_complete in.
                if (
                    fetch_result.fetch_status == SourceStatus.EMPTY
                    and username in scan_watermarks
                    and not source_retries
                ):
                    result.empty_users.append(username)
                    result.source_statuses[username] = SourceStatus.EMPTY
                    self._log_verbose_info(
                        f"[NitterTweets] 定时检查 {source_label} 返回空结果，保留当前水位"
                    )
                    continue
                if watermark and scanned_status_ids:
                    boundary_ids = set(watermark)
                    boundary_index = next(
                        (
                            index
                            for index, status_id in enumerate(scanned_status_ids)
                            if status_id in boundary_ids
                        ),
                        None,
                    )
                    if boundary_index is not None:
                        scanned_status_ids = scanned_status_ids[: boundary_index + 1]
                        allowed_status_ids = set(scanned_status_ids)
                        tweets = [
                            tweet
                            for tweet in tweets
                            if str(tweet.status_id or "") in allowed_status_ids
                        ]
                incomplete_scan = not fetch_result.scan_complete
                if incomplete_scan:
                    if (
                        not (group.is_tag_group or group.is_list_group)
                        or username not in scan_watermarks
                    ):
                        result.source_statuses[username] = SourceStatus.INCOMPLETE
                        rebuild_error = "扫描未完整且没有可用旧扫描基准，保留旧水位"
                        result.baseline_rebuild_failed_users[username] = rebuild_error
                        logger.warning(
                            f"[NitterTweets] 定时抓取 {source_label} {rebuild_error}"
                        )
                        continue

                    baseline_ids = self._normalize_scan_baseline_ids(
                        fetch_result.anchor_status_ids
                    )
                    if not baseline_ids:
                        result.source_statuses[username] = (
                            SourceStatus.BASELINE_REBUILD_FAILED
                        )
                        rebuild_error = (
                            "扫描未完整且当前第一页没有有效状态 ID，保留旧水位"
                        )
                        result.baseline_rebuild_failed_users[username] = rebuild_error
                        logger.warning(
                            f"[NitterTweets] 定时抓取 {source_label} {rebuild_error}"
                        )
                        continue

                    if group.max_tweets_per_check == 0:
                        await self._commit_baseline_rebuild(
                            group=group,
                            username=username,
                            source_label=source_label,
                            seen_map=seen_map,
                            baseline_ids=baseline_ids,
                            result=result,
                            outcome_note=(
                                "未配置单轮推送上限，已自动重建基准并跳过本轮推送，"
                                "旧积压可能被跳过"
                            ),
                        )
                        continue

                    incomplete_baseline_candidates[username] = PendingBaselineRebuild(
                        baseline_ids
                    )
                plain_text_filtered = fetch_result.plain_text_filtered
                if skip_plain_text and plain_text_filtered > 0:
                    group_plain_text_filtered_total += plain_text_filtered
                    self._log_verbose_info(
                        f"[NitterTweets] 定时检查 {source_label}: "
                        f"已过滤 {plain_text_filtered} 条纯文本推文（无作者上传媒体）"
                    )

                tweets = [tweet for tweet in tweets if tweet.status_id]
                seen_ids = seen_map.get(username)

                if username not in scan_watermarks:
                    seed_ids = scanned_status_ids or [
                        tweet.status_id for tweet in tweets if tweet.status_id
                    ]
                    # Tag/search HTML is single-page.  A result that contained
                    # rows but had every row filtered (pure RT/text/media-only)
                    # must be marked initialized with an explicit empty
                    # watermark: leaving it uninitialized would make the next
                    # eligible tweet look like historical seed data and drop
                    # the notification.  A genuinely empty response remains
                    # uninitialized so a transient empty search does not seal
                    # a whole page as history.
                    if not seed_ids and (group.is_tag_group or group.is_list_group):
                        source_kind_label = (
                            "搜索订阅" if group.is_tag_group else "List 订阅"
                        )
                        if (
                            fetch_result.plain_text_filtered > 0
                            or fetch_result.retweet_filtered > 0
                            or fetch_result.html_raw_item_count > 0
                        ):
                            await self._set_scan_watermark(
                                group.group_id,
                                username,
                                [],
                            )
                            result.initialized_users[username] = 0
                            result.source_statuses[username] = (
                                SourceStatus.FILTERED_EMPTY
                            )
                            self._log_verbose_info(
                                f"[NitterTweets] {source_kind_label}首轮结果全部被过滤，"
                                "已记录空扫描水位: "
                                f"group={group.group_id}, source={source_label}"
                            )
                            continue
                        result.empty_users.append(username)
                        result.source_statuses[username] = SourceStatus.EMPTY
                        logger.warning(
                            f"[NitterTweets] {source_kind_label}首次抓取为空，未建立订阅源基线: "
                            f"group={group.group_id}, source={source_label}"
                        )
                        continue
                    await self._rebuild_scan_baseline(
                        group.group_id,
                        username,
                        seen_map,
                        self._normalize_scan_baseline_ids(full_scanned_status_ids),
                    )
                    result.initialized_users[username] = len(seed_ids)
                    result.source_statuses[username] = SourceStatus.INITIALIZED
                    self._log_verbose_info(
                        "[NitterTweets] 首次订阅源已初始化: "
                        f"group={group.group_id}, source={source_label}, "
                        f"seen={len(seed_ids)}"
                    )
                    continue

                if not isinstance(seen_ids, list):
                    seen_ids = []
                retry_ids = {tweet.status_id for _, tweet in source_retries}
                tweet_ids = {tweet.status_id for tweet in tweets}
                tweets = [
                    *tweets,
                    *(
                        tweet
                        for _, tweet in source_retries
                        if tweet.status_id not in tweet_ids
                    ),
                ]
                history_cutoff = source_states.get(source_key, (0, 0))[1]
                recovery_ids = (
                    await self.storage.get_source_recovery_ids(
                        group_id, source_key, [tweet.status_id for tweet in tweets]
                    )
                    if history_cutoff
                    else set()
                )
                new_tweets, historical_unseen_ids = (
                    self._select_new_tweets_after_scan_watermark(
                        tweets,
                        [*seen_ids, *recovery_ids],
                        watermark,
                        history_cutoff=history_cutoff,
                        retry_ids=retry_ids,
                    )
                )
                if historical_unseen_ids:
                    result.historical_skipped += len(historical_unseen_ids)
                    seen_ids = self._merge_seen_ids(historical_unseen_ids, seen_ids)
                    seen_map[username] = seen_ids
                    await self.storage.add_seen_ids(
                        group_id, username, historical_unseen_ids
                    )
                    self._log_verbose_info(
                        "[NitterTweets] 定时检查忽略基准前历史推文: "
                        f"group={group.group_id}, source={source_label}, "
                        f"ignored={len(historical_unseen_ids)}"
                    )

                if new_tweets:
                    selected_ids = {
                        tweet.status_id for tweet in new_tweets if tweet.status_id
                    }
                    if incomplete_scan:
                        incomplete_baseline_candidates[username].selected_ids.update(
                            selected_ids
                        )
                    else:
                        result.source_statuses[username] = SourceStatus.UPDATED
                        watermark_candidates[username] = (
                            full_scanned_status_ids,
                            selected_ids,
                        )
                    discovered_batches.append(
                        PendingTweetBatch(
                            username=username,
                            instance=instance,
                            tweets=new_tweets,
                            fetched_ids=scanned_status_ids,
                            seen_ids=seen_ids,
                            media_only=media_only_effective,
                            hide_media_text=group.hide_media_text,
                            omit_status_url=bool(
                                getattr(group, "omit_status_url", True)
                            ),
                            hide_original_when_translated=resolve_hide_original_when_translated(
                                self.config,
                                group_hide=bool(
                                    getattr(
                                        group, "hide_original_when_translated", False
                                    )
                                ),
                            ),
                            tweet_index=len(new_tweets),
                            tweet_total=len(new_tweets),
                        )
                    )
                else:
                    if incomplete_scan:
                        result.source_statuses[username] = SourceStatus.INCOMPLETE
                        self._log_verbose_info(
                            f"[NitterTweets] 定时检查 {source_label} 扫描未完整，"
                            "本轮没有可推送候选，等待基准重建"
                        )
                        continue
                    if fetch_result.fetch_status == SourceStatus.EMPTY:
                        result.empty_users.append(username)
                        result.source_statuses[username] = SourceStatus.EMPTY
                        self._log_verbose_info(
                            f"[NitterTweets] 定时检查 {source_label} 返回空结果，保留当前水位"
                        )
                        continue
                    if fetch_result.fetch_status == SourceStatus.FILTERED_EMPTY:
                        result.filtered_empty_users.append(username)
                        result.source_statuses[username] = SourceStatus.FILTERED_EMPTY
                        self._log_verbose_info(
                            f"[NitterTweets] 定时检查 {source_label} 的结果全部被过滤，"
                            "保留当前水位"
                        )
                        continue
                    result.no_new_users.append(username)
                    result.source_statuses[username] = SourceStatus.NO_NEW
                    self._log_verbose_info(
                        f"[NitterTweets] 定时检查无新推文: group={group.group_id}, "
                        f"source={source_label}"
                    )
                    seen_map[username] = self._merge_seen_ids(
                        scanned_status_ids, seen_ids
                    )
                    await self._put_seen_map(group.group_id, seen_map)
                    if scanned_status_ids:
                        await self._set_scan_watermark(
                            group.group_id, username, full_scanned_status_ids
                        )

            if skip_plain_text and group_plain_text_filtered_total > 0:
                result.plain_text_filtered = group_plain_text_filtered_total
                self._log_verbose_info(
                    "[NitterTweets] 定时检查已过滤纯文本推文: "
                    f"group={group.group_id}, "
                    f"filtered={group_plain_text_filtered_total}"
                )

            candidate_sources = {
                batch.username: {tweet.status_id for tweet in batch.tweets}
                for batch in discovered_batches
            }
            selected_owners = await self._limit_group_candidates(
                group, discovered_batches, seen_map, result
            )

            fetch_failures = dict(result.failed_users)
            check_batch_summary = self._format_push_batch_summary(
                discovered_batches,
                group_label,
                action_text="本次检查发现",
                group_type=group.group_type,
            )
            check_batch_summary = self._append_fetch_failure_summary(
                check_batch_summary,
                fetch_failures,
                group_type=group.group_type,
            )
            if group.hide_media_text:
                check_batch_summary = ""
            immediate_batch_summary_tracker = BatchSummaryTracker(check_batch_summary)
            self._set_discovered_batch_progress(discovered_batches)
            (
                pending_batches,
                immediate_batches_sent,
            ) = await self._prepare_discovered_batches_serial(
                group,
                discovered_batches,
                result,
                targets[0],
                seen_map,
                immediate_targets,
                buffered_targets,
                target_interval,
                user_interval,
                group_label,
                immediate_batch_summary_tracker,
                immediate_batches_sent,
            )

            if pending_batches:
                try:
                    await self._send_prepared_batches(
                        pending_batches,
                        result,
                        buffered_targets,
                        target_interval,
                        user_interval,
                        record_merge_placeholders=not bool(immediate_targets),
                        merge_existing_stats=bool(immediate_targets),
                        group_label=group_label,
                        batch_summary=check_batch_summary,
                        history_group_id=group.group_id,
                        history_source="scheduled",
                    )
                    # Buffered/merge targets are not marked as seen during prepare.
                    # Write seen after every target reaches a terminal outcome.
                    # Explicitly handled send failures also mark seen; preparation
                    # failures and cancellation paths do not.
                    for batch in pending_batches:
                        # A group-level seen key is shared by all push targets.
                        # Preparation/cancellation paths may still leave this
                        # guard false even though ordinary send outcomes mark
                        # every target terminally handled.
                        if not self._all_targets_delivered(targets, batch):
                            continue
                        status_ids = [
                            tweet.status_id for tweet in batch.tweets if tweet.status_id
                        ]
                        if status_ids:
                            await self._store_incremental_seen_ids(
                                group.group_id,
                                batch.username,
                                status_ids,
                                seen_map,
                                handled=True,
                            )
                finally:
                    for batch in pending_batches:
                        await self._cleanup_batch_media(batch)

            for username, status_ids in candidate_sources.items():
                handled_duplicates = [
                    status_id
                    for status_id in status_ids
                    if status_id in selected_owners
                    and selected_owners[status_id] != username
                    and status_id in seen_map.get(selected_owners[status_id], [])
                ]
                await self._store_incremental_seen_ids(
                    group.group_id, username, handled_duplicates, seen_map, handled=True
                )

            for username, rebuild in incomplete_baseline_candidates.items():
                source_label = format_subscription_source(username, group.group_type)
                current_seen = set(seen_map.get(username, []))
                if not rebuild.selected_ids.issubset(current_seen):
                    result.source_statuses[username] = (
                        SourceStatus.BASELINE_REBUILD_FAILED
                    )
                    rebuild_error = "本轮推送仍有内容未处理，保留旧水位"
                    result.baseline_rebuild_failed_users[username] = rebuild_error
                    logger.warning(
                        f"[NitterTweets] 定时抓取 {source_label} "
                        f"扫描未完整，{rebuild_error}"
                    )
                    continue
                await self._commit_baseline_rebuild(
                    group=group,
                    username=username,
                    source_label=source_label,
                    seen_map=seen_map,
                    baseline_ids=rebuild.baseline_ids,
                    result=result,
                    outcome_note=(
                        f"已按单轮推送上限 {group.max_tweets_per_check} 条处理"
                        "并自动重建基准，旧积压可能被跳过"
                    ),
                )

            for username, (
                anchor_status_ids,
                selected_ids,
            ) in watermark_candidates.items():
                current_seen = set(seen_map.get(username, []))
                if selected_ids and not selected_ids.issubset(current_seen):
                    result.source_statuses[username] = SourceStatus.DELIVERY_FAILED
                    continue
                await self._set_scan_watermark(
                    group.group_id, username, anchor_status_ids
                )
                result.source_statuses[username] = SourceStatus.UPDATED

            if (
                not recovering
                and not group.hide_media_text
                and self._should_notify_no_updates(result, notify_no_updates, group)
            ):
                self._push_stage("send")
                await self._send_no_update_notice(result, target_interval)
            duration_ms = (time.perf_counter() - check_started) * 1000
            self._log_check_result(result, duration_ms=duration_ms)
            return result
        finally:
            self._last_push_stats[group.group_id] = {
                "historical_skipped": result.historical_skipped,
                "recovery_observed": result.recovery_observed,
                "limit_skipped": result.limit_skipped_count,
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

    def _push_targets(self) -> list[str]:
        return self.config_reader.push_targets()

    def _parse_push_targets(self, log_invalid: bool = True) -> PushTargetParseResult:
        return self.config_reader.parse_push_targets(log_invalid=log_invalid)

    def _get_platform(self) -> str:
        return self.config_reader.platform()

    def _parse_daily_times(self) -> list[tuple[int, int]]:
        return self.config_reader.parse_daily_times()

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

    def _unknown_group_result(
        self, reason: str, group_name: str
    ) -> ScheduledCheckResult:
        requested = str(group_name or "").strip() or GLOBAL_GROUP_ID
        return ScheduledCheckResult(
            reason=reason,
            group_id=requested,
            group_name=requested,
            group_type="blogger",
            skipped_reason="unknown_group",
            available_groups=[
                f"{group.name} ({group.group_id})"
                for group in self._schedule_groups(log_invalid_targets=False)
            ],
            merge_tweet_threshold=self._merge_tweet_threshold(),
        )
