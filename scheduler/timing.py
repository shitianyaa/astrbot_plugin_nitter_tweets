"""按分组跟踪计划与时间槽。检查真正开始后才消费触发原因。"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

try:
    from .config import ScheduleGroup
except ImportError:
    from scheduler.config import ScheduleGroup


SchedulePlan = tuple[int, tuple[tuple[int, int], ...]]


@dataclass(slots=True)
class ScheduleTimingTracker:
    last_interval_slots: dict[str, int] = field(default_factory=dict)
    daily_slots: dict[str, set[str]] = field(default_factory=dict)
    last_daily_check: dict[str, dt.datetime] = field(default_factory=dict)
    schedule_plans: dict[str, SchedulePlan] = field(default_factory=dict)

    def retain_groups(self, active_ids: set[str]) -> None:
        """移除停用或已删除分组的记录，再次启用时按新计划初始化。"""
        for group_id in self.schedule_plans.keys() - active_ids:
            del self.schedule_plans[group_id]
            self.last_interval_slots.pop(group_id, None)
            self.last_daily_check.pop(group_id, None)
            self.daily_slots.pop(group_id, None)

    def scheduled_reasons(self, group: ScheduleGroup, now: dt.datetime) -> list[str]:
        group_id = group.group_id
        interval = group.check_interval_minutes
        plan = (interval, tuple(group.daily_check_times))
        if self.schedule_plans.get(group_id) != plan:
            self.schedule_plans[group_id] = plan
            self.seed_schedule_slots(group, now)
            return []

        reasons = []
        if interval > 0:
            slot = self._interval_slot(now, interval)
            if slot != self.last_interval_slots.get(group_id):
                reasons.append(f"interval:{interval}m")

        if group.daily_check_enabled:
            daily_slots = self.daily_slots.setdefault(group_id, set())
            last_check = self.last_daily_check.get(group_id)
            today = now.date().isoformat()
            for hour, minute in group.daily_check_times:
                target_time = now.replace(
                    hour=hour, minute=minute, second=0, microsecond=0
                )
                crossed = last_check is None or last_check < target_time <= now
                if crossed and f"{today}:{hour:02d}:{minute:02d}" not in daily_slots:
                    reasons.append(f"daily:{hour:02d}:{minute:02d}")

            if len(daily_slots) > 256:
                self.daily_slots[group_id] = {
                    slot for slot in daily_slots if slot.startswith(today)
                }

        return reasons

    def seed_schedule_slots(self, group: ScheduleGroup, now: dt.datetime) -> None:
        """启动或修改计划时以当前时刻为基准，不补推已过的时间槽。"""
        if group.check_interval_minutes > 0:
            self.last_interval_slots[group.group_id] = self._interval_slot(
                now, group.check_interval_minutes
            )
        if group.daily_check_enabled:
            self._record_daily_check(group, now)

    def consume_schedule_slots(
        self, group: ScheduleGroup, reason: str, now: dt.datetime
    ) -> None:
        if group.check_interval_minutes > 0 and "interval:" in reason:
            self.last_interval_slots[group.group_id] = self._interval_slot(
                now, group.check_interval_minutes
            )
        if group.daily_check_enabled and "daily:" in reason:
            self._record_daily_check(group, now)

    @staticmethod
    def _interval_slot(now: dt.datetime, minutes: int) -> int:
        return int(now.timestamp() // (minutes * 60))

    def _record_daily_check(self, group: ScheduleGroup, now: dt.datetime) -> None:
        self.last_daily_check[group.group_id] = now
        slots = self.daily_slots.setdefault(group.group_id, set())
        if (now.hour, now.minute) in group.daily_check_times:
            slots.add(f"{now.date().isoformat()}:{now.hour:02d}:{now.minute:02d}")
