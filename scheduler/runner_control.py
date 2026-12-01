"""Controls for scheduled and administrator-triggered subscription checks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import perf_counter

try:
    from ..config import config_get, parse_config_bool
    from ..shared import safe_block_log
    from ..shared.push_control import (
        PushStopped,
        platform_checkpoint,
        platform_tweet_ids,
        platform_wait,
    )
except ImportError:
    from config import config_get, parse_config_bool
    from shared import safe_block_log
    from shared.push_control import (
        PushStopped,
        platform_checkpoint,
        platform_tweet_ids,
        platform_wait,
    )


from .models import ScheduledCheckResult


@dataclass
class ActivePushCheck:
    group_id: str
    reason: str
    result: ScheduledCheckResult
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    stage: str = "fetch"
    current: int = 0
    total: int = 0
    submitted: int = 0
    pending_submission_ids: set[str] = field(default_factory=set)


class SchedulerControlMixin:
    def _init_push_control(self) -> None:
        self._push_control_lock = asyncio.Lock()
        self._push_paused = False
        self._paused_groups: set[str] = set()
        self._active_push: ActivePushCheck | None = None
        self._push_switch_snapshot: bool | None = None
        self._push_switch_off_pending = False
        self._last_push_stats: dict[str, dict] = {}
        self._push_stopping = False

    def _push_config_enabled(self) -> bool:
        return parse_config_bool(
            config_get(self.config, "schedule_enabled", False), False
        )

    def _push_block_reason(self, group_id: str) -> str:
        if self._push_paused or group_id in self._paused_groups:
            return "push_paused"
        group = self._schedule_group(group_id, log_invalid_targets=False)
        if group is None or not group.enabled:
            return "group_disabled"
        if (
            config_get(self.config, "schedule_enabled", None) is not None
            and not self._push_config_enabled()
        ):
            return "push_disabled"
        return ""

    async def _sync_push_switch(self) -> None:
        enabled = self._push_config_enabled()
        if not enabled and self._active_push is not None:
            self._active_push.stop.set()
        if not enabled and self._push_switch_snapshot is not False:
            self._push_switch_off_pending = True
        if enabled == self._push_switch_snapshot and not self._push_switch_off_pending:
            return
        async with self._push_control_lock:
            if self._push_switch_off_pending:
                await self.storage.sync_push_switch(False, [])
                self._push_switch_snapshot = False
                self._push_switch_off_pending = False
            enabled = self._push_config_enabled()
            if enabled == self._push_switch_snapshot:
                return
            groups = [
                group.group_id
                for group in self._schedule_groups(log_invalid_targets=False)
                if group.enabled
            ]
            await self.storage.sync_push_switch(enabled, groups)
            self._push_switch_snapshot = enabled

    async def set_push_paused(
        self, group_name: str, paused: bool, *, origin: str = "调度器"
    ) -> str:
        """Durably pause or resume subscription pushes, without the check lock."""
        group = (
            self._schedule_group(group_name, log_invalid_targets=False)
            if group_name
            else None
        )
        if group_name and group is None:
            raise ValueError("未找到指定分组")
        group_id = group.group_id if group else ""
        if not await self._ensure_storage_ready():
            raise RuntimeError("调度存储尚未就绪")

        reset_groups = []
        async with self._push_control_lock:
            if paused:
                await self.storage.set_push_pause(group_id, True, [])
                if group_id:
                    self._paused_groups.add(group_id)
                else:
                    self._push_paused = True
                check = self._active_push
                if check and (not group_id or check.group_id == group_id):
                    check.stop.set()
            else:
                if (
                    group_id
                    and group_id in self._paused_groups
                    and not self._push_paused
                ):
                    reset_groups = [group_id]
                elif not group_id:
                    reset_groups = [
                        item.group_id
                        for item in self._schedule_groups(log_invalid_targets=False)
                        if self._push_paused or item.group_id in self._paused_groups
                    ]
                await self.storage.set_push_pause(group_id, False, reset_groups)
                if group_id:
                    self._paused_groups.discard(group_id)
                else:
                    self._push_paused = False
                    self._paused_groups.clear()
            scope = f"{group.name} ({group_id})" if group else "全部分组"
            details = "" if paused else f"，待重建分组 {len(reset_groups)} 个"
            safe_block_log(
                "info",
                f"[NitterTweets] {origin}{'暂停推送' if paused else '解除推送暂停'}，"
                f"范围 {scope}{details}",
            )
        return group.name if group else "全部分组"

    async def push_control_snapshot(self) -> dict:
        check = self._active_push
        active = None
        if check:
            active = {
                "group_id": check.group_id,
                "stage": "stopping" if check.stop.is_set() else check.stage,
                "current": check.current,
                "total": check.total,
                "submitted": check.submitted,
            }
        groups = {}
        if await self._ensure_storage_ready():
            for group in self._schedule_groups(log_invalid_targets=False):
                group_id = group.group_id
                pending = await self.storage.get_pending_baselines(group_id)
                sources = await self.storage.get_schedule_sources(group_id)
                groups[group_id] = {
                    "paused": self._push_paused or group_id in self._paused_groups,
                    "group_paused": group_id in self._paused_groups,
                    "pending": sorted(pending.intersection(group.account_keys)),
                    "last_success": {
                        key: sources[key][0]
                        for key in group.account_keys
                        if key in sources and sources[key][0]
                    },
                    **self._last_push_stats.get(group_id, {}),
                }
        return {"paused": self._push_paused, "groups": groups, "active": active}

    def _push_checkpoint(self, *, submission: bool = False) -> None:
        check = self._active_push
        if check is None:
            return
        blocked = self._push_block_reason(check.group_id)
        if blocked:
            check.stop.set()
        if check.stop.is_set():
            raise PushStopped(blocked or "push_stopped")
        if submission:
            check.submitted += 1
            check.pending_submission_ids.update(platform_tweet_ids.get())

    async def _interruptible_push_step(self, action):
        check = self._active_push
        if check is None:
            return await action()
        self._push_checkpoint()
        work = asyncio.create_task(action())
        signal = asyncio.create_task(check.stop.wait())
        try:
            while True:
                done, _ = await asyncio.wait(
                    (work, signal), timeout=0.25, return_when=asyncio.FIRST_COMPLETED
                )
                self._push_checkpoint()
                if work in done:
                    return work.result()
        finally:
            signal.cancel()
            if not work.done():
                work.cancel()
            await asyncio.gather(work, signal, return_exceptions=True)

    def _push_stage(self, stage: str, current: int = 0, total: int = 0) -> None:
        if check := self._active_push:
            check.stage, check.current, check.total = stage, current, total

    async def _push_delay(self, seconds: float) -> None:
        await self._interruptible_push_step(lambda: asyncio.sleep(seconds))

    async def _run_controlled_push(
        self, group, reason, notify_no_updates, target_override
    ):
        result = self._new_check_result(reason, group, target_override)
        check = ActivePushCheck(group.group_id, reason, result)
        started = perf_counter()
        self._active_push = check
        token = platform_checkpoint.set(lambda: self._push_checkpoint(submission=True))
        wait_token = platform_wait.set(self._push_delay)
        try:
            return await self._run_check_unlocked(
                group, reason, notify_no_updates, result
            )
        except PushStopped as exc:
            result.skipped_reason = str(exc)
            result.stopped_stage = check.stage
            result.platform_submissions = check.submitted
            self._log_check_result(
                result, duration_ms=(perf_counter() - started) * 1000
            )
            return result
        finally:
            platform_wait.reset(wait_token)
            platform_checkpoint.reset(token)
            self._active_push = None
            check.finished.set()

    @staticmethod
    def _source_interruption_threshold(group) -> int:
        periods = []
        if group.interval_check_enabled:
            periods.append(group.check_interval_minutes * 60)
        if group.daily_check_enabled and group.daily_check_times:
            slots = sorted(
                {hour * 60 + minute for hour, minute in group.daily_check_times}
            )
            periods.append(
                60
                * max(
                    end - start
                    for start, end in zip(slots, [*slots[1:], slots[0] + 1440])
                )
            )
        return max(86400, 2 * min(periods, default=0))
