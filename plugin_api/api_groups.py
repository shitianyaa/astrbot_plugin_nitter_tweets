"""WebUI 分组的解析、互斥写入和运行数据同步。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

try:
    from ..config.subscriptions import save_subscription_config
    from ..scheduler import ScheduleGroup
    from ..shared.observability import safe_block_log, sanitize_diagnostic
    from ..shared.scheduler_access import check_lock, ensure_storage_ready
    from .groups import WebUIGroupEditor
except ImportError:
    from config.subscriptions import save_subscription_config
    from plugin_api.groups import WebUIGroupEditor
    from scheduler import ScheduleGroup
    from shared.observability import safe_block_log, sanitize_diagnostic
    from shared.scheduler_access import check_lock, ensure_storage_ready


_GROUP_WRITE_BUSY = "后台检查或分组操作正在进行，本次更改未保存，请稍后重试"


class WebAPIGroupsMixin:
    @asynccontextmanager
    async def _try_group_write_lock(self) -> AsyncIterator[bool]:
        lock = check_lock(self.scheduler)
        try:
            # A free lock acquires inline. Never queue a write behind a check,
            # even during handoff to an already waiting check.
            async with asyncio.timeout(0):
                await lock.acquire()
        except TimeoutError:
            yield False
            return
        try:
            yield True
        finally:
            lock.release()

    async def create_group(self, data: dict[str, Any]) -> dict[str, Any]:
        return await self._write_group(data, create=True)

    async def update_group(self, data: dict[str, Any]) -> dict[str, Any]:
        return await self._write_group(data, create=False)

    async def _write_group(
        self, data: dict[str, Any], *, create: bool
    ) -> dict[str, Any]:
        async with self._try_group_write_lock() as acquired:
            if not acquired:
                return self._error(_GROUP_WRITE_BUSY)
            editor = self._group_editor()
            result = editor.create_group(data) if create else editor.update_group(data)
            if not result.get("success"):
                return result
            sync_error = await self._sync_groups()

        group, error = self._resolve_group(result["group_id"])
        if error:
            return self._error(error)
        payload = self._ok(group=self._serialize_group(group))
        if sync_error:
            payload["sync_error"] = sync_error
            action = "创建" if create else "保存"
            payload["message"] = f"分组已{action}，但数据库同步失败：{sync_error}"
        return payload

    async def delete_group(self, data: dict[str, Any]) -> dict[str, Any]:
        async with self._try_group_write_lock() as acquired:
            if not acquired:
                return self._error(_GROUP_WRITE_BUSY)
            result = self._group_editor().delete_group(data)
            if not result.get("success"):
                return result

            runtime_summary = None
            runtime_error = ""
            try:
                runtime_summary = await self.storage.delete_group_runtime_data(
                    result["group_id"]
                )
            except Exception as exc:
                runtime_error = str(exc)
                safe_block_log(
                    "warning",
                    "[NitterTweets] WebUI 删除分组运行数据清理失败: "
                    f"group={result['group_id']}, error={sanitize_diagnostic(exc)}",
                )
            sync_error = await self._sync_groups()
        payload = self._ok(
            group_id=result["group_id"],
            group_name=result["group_name"],
            runtime_summary=runtime_summary,
            cleanup_status=("partial_failure" if runtime_error else "ok"),
        )
        if runtime_error:
            payload["runtime_error"] = runtime_error
            payload["message"] = "分组已删除，但部分运行数据清理失败，请查看详情"
        if sync_error:
            payload["sync_error"] = sync_error
            if runtime_error:
                payload["message"] += f"；数据库同步失败：{sync_error}"
            else:
                payload["message"] = f"分组已删除，但数据库同步失败：{sync_error}"
        return payload

    def _schedule_groups(self) -> list[ScheduleGroup]:
        return self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)

    def _group_editor(self) -> WebUIGroupEditor:
        return WebUIGroupEditor(self.plugin)

    async def _sync_groups(self) -> str:
        try:
            if not await ensure_storage_ready(self.scheduler):
                return "调度存储初始化未完成，请稍后重试"
            await self.storage.migrate_and_sync(self._schedule_groups())
        except Exception as exc:
            error = sanitize_diagnostic(exc) or type(exc).__name__
            safe_block_log("warning", f"[NitterTweets] WebUI 分组同步失败: {error}")
            return error
        return ""

    def _select_groups(
        self, groups: list[ScheduleGroup], group_id: str
    ) -> list[ScheduleGroup]:
        group_id = str(group_id or "").strip()
        if not group_id:
            return groups
        group = self.scheduler.config_reader.schedule_group(
            group_id,
            log_invalid_targets=False,
        )
        return [group] if group is not None else []

    def _resolve_group(self, group_id: str) -> tuple[ScheduleGroup | None, str]:
        group_id = str(group_id or "").strip()
        if not group_id:
            return None, "请选择分组"
        group = self.scheduler.config_reader.schedule_group(
            group_id,
            log_invalid_targets=False,
        )
        if group is None:
            return None, f"未找到分组：{group_id}"
        return group, ""

    def _save_config(self) -> str:
        return save_subscription_config(self.config)
