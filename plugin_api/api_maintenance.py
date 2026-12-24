"""WebUI 推送控制、媒体缓存和推送记录维护。"""

from __future__ import annotations

import asyncio
from typing import Any

try:
    from ..scheduler import ScheduleGroup
    from ..shared.scheduler_access import try_acquire_check_lock
except ImportError:
    from scheduler import ScheduleGroup
    from shared.scheduler_access import try_acquire_check_lock


_CLEAR_SEEN_BUSY = "后台检查或分组操作正在进行，本次未清理推送记录，请稍后重试"


class WebAPIMaintenanceMixin:
    async def set_push_pause(self, data: dict[str, Any]) -> dict[str, Any]:
        paused = data.get("paused")
        if not isinstance(paused, bool):
            return self._error("paused 必须是布尔值")
        try:
            scope = await self.scheduler.set_push_paused(
                self._data_text(data, "group_id"), paused, origin="Dashboard"
            )
        except ValueError as exc:
            return self._error(str(exc))
        return self._ok(scope=scope, paused=paused)

    async def build_push_status(self) -> dict[str, Any]:
        return self._ok(push_control=await self.scheduler.push_control_snapshot())

    async def clear_seen_from_request(self, data: dict[str, Any]) -> dict[str, Any]:
        group_id = self._data_text(data, "group_id")
        confirm = self._data_text(data, "confirm")
        if not group_id and self._data_text(data, "group_name"):
            return self._error("WebUI API 仅支持使用 group_id 指定分组")
        return await self.clear_seen(group_id, confirm=confirm)

    async def clear_cache(self) -> dict[str, Any]:
        if self._cache_clear_task is None or self._cache_clear_task.done():
            self._cache_clear_task = asyncio.create_task(
                asyncio.to_thread(self.plugin.media.clear_cache)
            )
        result = await asyncio.shield(self._cache_clear_task)
        return self._ok(result=self._serialize_cache_result(result))

    async def clear_seen(self, group_id: str = "", confirm: str = "") -> dict[str, Any]:
        group_id = str(group_id or "").strip()
        confirm = str(confirm or "").strip()
        group: ScheduleGroup | None = None
        clear_all = not group_id or group_id.lower() in {"all", "全部"}
        if clear_all:
            if confirm != "CLEAR_ALL":
                return self._error("清理全部分组推送记录需要显式确认")
        else:
            group, error = self._resolve_group(group_id)
            if error:
                return self._error(error)

        async with try_acquire_check_lock(self.scheduler) as acquired:
            if not acquired:
                return self._error(_CLEAR_SEEN_BUSY)
            deleted = await self.storage.clear_seen_records(
                group.group_id if group else None
            )
            legacy_deleted = await self.storage.delete_legacy_seen_kv()
        return self._ok(
            scope=self._group_label(group) if group else "全部分组",
            deleted=deleted,
            legacy_deleted=bool(legacy_deleted),
            warning=("推送记录已清理；关注账号、推送目标和媒体文件不会被删除。"),
        )
