"""WebUI 侧订阅导入与删除。

`NitterWebAPI` 的 mixin：只通过 `self` 协作，不 import 宿主类。
"""

from __future__ import annotations

from typing import Any

try:
    from ..config.subscriptions import default_import_group
    from ..scheduler import ScheduleGroup
    from ..scheduler.subscriptions import change_subscriptions_locked
    from ..shared.scheduler_access import check_lock
except ImportError:
    from config.subscriptions import default_import_group
    from scheduler import ScheduleGroup
    from scheduler.subscriptions import change_subscriptions_locked
    from shared.scheduler_access import check_lock


class WebAPISubscriptionsMixin:
    """subscriptions 批量维护。"""

    async def import_subscriptions(self, data: dict[str, Any]) -> dict[str, Any]:
        return await self._change_subscriptions(data, delete=False)

    async def delete_subscriptions(self, data: dict[str, Any]) -> dict[str, Any]:
        return await self._change_subscriptions(data, delete=True)

    async def _change_subscriptions(
        self, data: dict[str, Any], *, delete: bool
    ) -> dict[str, Any]:
        action = "删除" if delete else "导入"
        entries = self._subscription_entries(data)
        if not entries:
            return self._error(f"请填写要{action}的关注账号")
        if delete and len(entries) > 50:
            return self._error(
                f"单次最多删除 50 个关注账号，本次输入 {len(entries)} 个"
            )

        async with check_lock(self.scheduler):
            group, error = self._subscription_group(data)
            if group is None:
                return self._error(error)
            if not group.is_blogger_group:
                return self._error("仅博主分组支持导入或删除关注账号")
            change = await change_subscriptions_locked(
                self.config, self.scheduler, group, entries, delete=delete
            )
            if change.saved:
                # The label includes the account count, even if SQLite sync failed.
                group = (
                    self.scheduler.config_reader.schedule_group(
                        group.group_id, log_invalid_targets=False
                    )
                    or group
                )

        summary = {
            "group": self._group_payload_label(group),
            "input_count": len(entries),
            "duplicates": change.duplicates,
            "invalid": change.invalid,
            "total_after": change.total_after,
            "saved": change.saved,
            "save_error": change.save_error,
            "sync_error": change.sync_error,
        }
        if delete:
            summary.update(removed=change.affected, missing=change.missing)
        else:
            summary["added"] = change.affected
        if change.save_error:
            message = f"配置保存失败，已回滚本次{action}：{change.save_error}"
            return {**self._error(message), "message": message, "summary": summary}
        if change.sync_error:
            message = f"{action}完成，配置已保存，但数据库同步失败：{change.sync_error}"
        elif change.saved:
            message = f"{action}完成"
        else:
            message = f"{action}完成，配置未改动"
        return self._ok(message=message, summary=summary)

    def _subscription_group(
        self, data: dict[str, Any]
    ) -> tuple[ScheduleGroup | None, str]:
        group_id = self._data_text(data, "group_id") or self._data_text(
            data, "group_name"
        )
        if group_id:
            return self._resolve_group(group_id)
        return default_import_group(self.scheduler.config_reader), ""

    def _subscription_entries(self, data: dict[str, Any]) -> list[str]:
        raw = data.get("entries", data.get("users", ""))
        if isinstance(raw, list):
            return [str(item).strip() for item in raw if str(item).strip()]
        return [item.strip() for item in str(raw or "").split(",") if item.strip()]
