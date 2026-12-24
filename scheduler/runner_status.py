"""兼容旧的调度器状态与检查汇报入口。"""

from __future__ import annotations

from functools import cached_property

try:
    from .config import ScheduleGroup, WatchUsersInfo
    from .models import ScheduledCheckResult
    from .reporting import SchedulerReporter
except ImportError:
    from scheduler.config import ScheduleGroup, WatchUsersInfo
    from scheduler.models import ScheduledCheckResult
    from scheduler.reporting import SchedulerReporter


class SchedulerStatusMixin:
    @cached_property
    def _reporter(self) -> SchedulerReporter:
        # 单独使用 mixin 的宿主也能获得独立的启用状态记录。
        return SchedulerReporter(self)

    async def status_summary(self) -> str:
        return await self._reporter.status_summary()

    def deduplicate_watch_users(self) -> WatchUsersInfo:
        return self._reporter.deduplicate_watch_users()

    def watch_users_info(self) -> WatchUsersInfo:
        return self._reporter.watch_users_info()

    def _append_group_status(
        self, lines: list[str], group: ScheduleGroup, *, backend: str
    ) -> None:
        self._reporter.append_group_status(lines, group, backend=backend)

    def _new_check_result(
        self,
        reason: str,
        group: ScheduleGroup,
        target_override: list[str] | None = None,
    ) -> ScheduledCheckResult:
        return self._reporter.new_check_result(reason, group, target_override)

    def _unknown_group_result(
        self, reason: str, group_name: str
    ) -> ScheduledCheckResult:
        return self._reporter.unknown_group_result(reason, group_name)

    def _log_check_result(
        self, result: ScheduledCheckResult, duration_ms: float | None = None
    ) -> None:
        self._reporter.log_check_result(result, duration_ms)

    def _log_enabled_state(self, enabled: bool) -> None:
        self._reporter.log_enabled_state(enabled)

    _log_verbose_info = staticmethod(SchedulerReporter.log_verbose_info)
    _is_observable_check_reason = staticmethod(
        SchedulerReporter.is_observable_check_reason
    )
    _should_notify_no_updates = staticmethod(SchedulerReporter.should_notify_no_updates)
    _group_subscription_info = staticmethod(SchedulerReporter._group_subscription_info)
    _format_merge_threshold = staticmethod(SchedulerReporter._format_merge_threshold)
    _format_group_schedule = staticmethod(SchedulerReporter._format_group_schedule)
    _format_limited_values = staticmethod(SchedulerReporter._format_limited_values)
