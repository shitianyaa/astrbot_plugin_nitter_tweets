"""在调度检查锁内保存订阅变更并同步存储。"""

from __future__ import annotations

from typing import Any

try:
    from ..config.subscriptions import SubscriptionChange, apply_subscription_change
    from ..shared.observability import safe_log, sanitize_diagnostic
    from ..shared.scheduler_access import check_lock, ensure_storage_ready
    from .config import ScheduleGroup
except ImportError:
    from config.subscriptions import SubscriptionChange, apply_subscription_change
    from scheduler.config import ScheduleGroup
    from shared.observability import safe_log, sanitize_diagnostic
    from shared.scheduler_access import check_lock, ensure_storage_ready


async def sync_import_config_groups(scheduler: Any) -> str:
    async with check_lock(scheduler):
        return await _sync_import_config_groups_locked(scheduler)


async def _sync_import_config_groups_locked(scheduler: Any) -> str:
    try:
        if not await ensure_storage_ready(scheduler):
            return "调度存储初始化未完成，请稍后重试"
        schedule_groups = scheduler.config_reader.schedule_groups(
            log_invalid_targets=False
        )
        await scheduler.storage.migrate_and_sync(schedule_groups)
    except Exception as exc:
        error = sanitize_diagnostic(exc) or type(exc).__name__
        safe_log("warning", "subscription_sync_failed", error=error)
        return error
    return ""


async def change_subscriptions_locked(
    config, scheduler, group: ScheduleGroup, entries: list[str], *, delete: bool
) -> SubscriptionChange:
    """调用方从解析分组开始持有检查锁，保存后在同一把锁内同步。"""
    result = apply_subscription_change(
        config, scheduler.config_reader, group, entries, delete=delete
    )
    if result.saved:
        result.sync_error = await _sync_import_config_groups_locked(scheduler)
    return result
