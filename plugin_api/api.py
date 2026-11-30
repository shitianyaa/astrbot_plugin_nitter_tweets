from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from astrbot.api import logger
from quart import jsonify, request

try:
    from ..config import (
        config_get,
        configured_merge_tweet_threshold,
        parse_config_bool,
    )
    from ..config.subscriptions import (
        save_subscription_config,
    )
    from ..scheduler import ScheduleGroup
    from .api_config import WebAPIConfigMixin
    from .api_history import WebAPIHistoryMixin
    from .api_logs import WebAPILogsMixin
    from .api_overview import WebAPIOverviewMixin
    from .api_probe import WebAPIProbeMixin
    from .api_serializers import WebAPISerializersMixin
    from .api_subscriptions import WebAPISubscriptionsMixin
    from .target_blacklist import WebAPITargetBlacklistMixin
    from .groups import WebUIGroupEditor
except ImportError:
    from config import (
        config_get,
        configured_merge_tweet_threshold,
        parse_config_bool,
    )
    from config.subscriptions import (
        save_subscription_config,
    )
    from plugin_api.api_config import WebAPIConfigMixin
    from plugin_api.api_history import WebAPIHistoryMixin
    from plugin_api.api_logs import WebAPILogsMixin
    from plugin_api.api_overview import WebAPIOverviewMixin
    from plugin_api.api_probe import WebAPIProbeMixin
    from plugin_api.api_serializers import WebAPISerializersMixin
    from plugin_api.api_subscriptions import WebAPISubscriptionsMixin
    from plugin_api.target_blacklist import WebAPITargetBlacklistMixin
    from plugin_api.groups import WebUIGroupEditor
    from scheduler import ScheduleGroup


PLUGIN_NAME = "astrbot_plugin_nitter_tweets"
_GROUP_WRITE_BUSY = "后台检查或分组操作正在进行，本次更改未保存，请稍后重试"


class NitterWebAPI(
    WebAPIOverviewMixin,
    WebAPIHistoryMixin,
    WebAPILogsMixin,
    WebAPIProbeMixin,
    WebAPISubscriptionsMixin,
    WebAPITargetBlacklistMixin,
    WebAPISerializersMixin,
    WebAPIConfigMixin,
):
    """Backend API provider for the AstrBot Plugin Pages dashboard."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._cache_clear_task: asyncio.Task | None = None

    def register(self, context) -> None:
        routes: list[tuple[str, str, list[str]]] = [
            ("web/overview", "handle_overview", ["GET"]),
            ("web/groups", "handle_groups", ["GET"]),
            ("web/push/pause", "handle_push_pause", ["POST"]),
            ("web/push/status", "handle_push_status", ["GET"]),
            ("web/groups/create", "handle_group_create", ["POST"]),
            ("web/groups/update", "handle_group_update", ["POST"]),
            ("web/groups/delete", "handle_group_delete", ["POST"]),
            ("web/targets/probe", "handle_targets_probe", ["POST"]),
            ("web/target-blacklists", "handle_target_blacklists", ["GET"]),
            (
                "web/target-blacklists/update",
                "handle_target_blacklist_update",
                ["POST"],
            ),
            ("web/history", "handle_history", ["GET"]),
            ("web/history/orphans", "handle_history_orphans", ["GET"]),
            ("web/history/orphans/delete", "handle_history_orphan_delete", ["POST"]),
            ("web/history/replay", "handle_history_replay", ["POST"]),
            ("web/cache/clear", "handle_cache_clear", ["POST"]),
            ("web/seen/clear", "handle_seen_clear", ["POST"]),
            ("web/subscriptions/import", "handle_subscriptions_import", ["POST"]),
            ("web/subscriptions/delete", "handle_subscriptions_delete", ["POST"]),
            ("web/mirror/probe", "handle_mirror_probe", ["POST"]),
            ("web/config/schema", "handle_config_schema", ["GET"]),
            ("web/config/update", "handle_config_update", ["POST"]),
            ("web/config/save", "handle_config_save", ["POST"]),
            ("web/config/providers", "handle_config_providers", ["GET"]),
            ("web/logs", "handle_logs", ["GET"]),
        ]
        for route, handler_name, methods in routes:
            context.register_web_api(
                f"/{PLUGIN_NAME}/{route}",
                getattr(self, handler_name),
                methods,
                f"Nitter WebUI: {route}",
            )

    async def handle_overview(self):
        return await self._json_response(self.build_overview)

    async def handle_groups(self):
        return await self._json_response(self.build_groups)

    async def handle_push_pause(self):
        async def action():
            data = await self._request_json()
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

        return await self._json_response(action)

    async def handle_push_status(self):
        async def action():
            return self._ok(push_control=await self.scheduler.push_control_snapshot())

        return await self._json_response(action)

    async def handle_history(self):
        async def action():
            group_id = str(request.args.get("group_id", "") or "").strip()
            username = str(request.args.get("username", "") or "").strip()
            status = str(request.args.get("status", "") or "").strip()
            limit = self._parse_int(
                request.args.get("limit"), 10, minimum=1, maximum=150
            )
            offset = self._parse_int(
                request.args.get("offset"), 0, minimum=0, maximum=10_000_000
            )
            return await self.build_history(group_id, username, limit, offset, status)

        return await self._json_response(action)

    async def handle_history_orphans(self):
        return await self._json_response(self.build_history_orphans)

    async def handle_logs(self):
        async def action():
            after_seq = self._parse_int(
                request.args.get("after_seq"), 0, minimum=0, maximum=10_000_000
            )
            return await self.build_logs(after_seq, request.args.get("level", "main"))

        return await self._json_response(action)

    async def handle_history_orphan_delete(self):
        async def action():
            data = await self._request_json()
            return await self.delete_history_orphan(data)

        return await self._json_response(action)

    async def handle_group_create(self):
        async def action():
            data = await self._request_json()
            return await self.create_group(data)

        return await self._json_response(action)

    async def handle_group_update(self):
        async def action():
            data = await self._request_json()
            return await self.update_group(data)

        return await self._json_response(action)

    async def handle_group_delete(self):
        async def action():
            data = await self._request_json()
            return await self.delete_group(data)

        return await self._json_response(action)

    async def handle_targets_probe(self):
        async def action():
            data = await self._request_json()
            return await self.probe_targets(data)

        return await self._json_response(action)

    async def handle_target_blacklists(self):
        return await self._json_response(self.build_target_blacklists)

    async def handle_target_blacklist_update(self):
        async def action():
            data = await self._request_json()
            return await self.update_target_blacklist(data)

        return await self._json_response(action)

    async def handle_history_replay(self):
        async def action():
            data = await self._request_json()
            return await self.replay_history(data)

        return await self._json_response(action)

    async def handle_cache_clear(self):
        return await self._json_response(self.clear_cache)

    async def handle_config_schema(self):
        return await self._json_response(self.build_config_schema)

    async def handle_config_update(self):
        async def action():
            data = await self._request_json()
            return await self.update_config_item(data)

        return await self._json_response(action)

    async def handle_config_save(self):
        async def action():
            data = await self._request_json()
            return await self.save_config_and_reload(data)

        return await self._json_response(action)

    async def handle_config_providers(self):
        return await self._json_response(self.list_providers)

    async def handle_seen_clear(self):
        async def action():
            data = await self._request_json()
            group_id = self._data_text(data, "group_id")
            confirm = self._data_text(data, "confirm")
            if not group_id and self._data_text(data, "group_name"):
                return self._error("WebUI API 仅支持使用 group_id 指定分组")
            return await self.clear_seen(group_id, confirm=confirm)

        return await self._json_response(action)

    async def handle_subscriptions_import(self):
        async def action():
            data = await self._request_json()
            return await self.import_subscriptions(data)

        return await self._json_response(action)

    async def handle_subscriptions_delete(self):
        async def action():
            data = await self._request_json()
            return await self.delete_subscriptions(data)

        return await self._json_response(action)

    async def handle_mirror_probe(self):
        async def action():
            data = await self._request_json()
            return await self.probe_mirror(data)

        return await self._json_response(action)

    @asynccontextmanager
    async def _try_group_write_lock(self) -> AsyncIterator[bool]:
        lock = self.scheduler._check_lock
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
        async with self._try_group_write_lock() as acquired:
            if not acquired:
                return self._error(_GROUP_WRITE_BUSY)
            result = self._group_editor().create_group(data)
            if not result.get("success"):
                return result

            sync_error = await self._sync_groups()
        group, error = self._resolve_group(result["group_id"])
        if error:
            return self._error(error)
        payload = self._ok(
            group=self._serialize_group(group),
        )
        if sync_error:
            payload["sync_error"] = sync_error
            payload["message"] = f"分组已创建，但数据库同步失败：{sync_error}"
        return payload

    async def update_group(self, data: dict[str, Any]) -> dict[str, Any]:
        async with self._try_group_write_lock() as acquired:
            if not acquired:
                return self._error(_GROUP_WRITE_BUSY)
            result = self._group_editor().update_group(data)
            if not result.get("success"):
                return result

            sync_error = await self._sync_groups()
        group, error = self._resolve_group(result["group_id"])
        if error:
            return self._error(error)
        payload = self._ok(
            group=self._serialize_group(group),
        )
        if sync_error:
            payload["sync_error"] = sync_error
            payload["message"] = f"分组已保存，但数据库同步失败：{sync_error}"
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
                logger.warning(
                    "[NitterTweets] WebUI 删除分组运行数据清理失败: "
                    f"group={result['group_id']}, error={runtime_error}"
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

    @property
    def config(self):
        return self.plugin.config

    @property
    def scheduler(self):
        return self.plugin.scheduler

    @property
    def storage(self):
        return self.scheduler.storage

    def _schedule_groups(self) -> list[ScheduleGroup]:
        return self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)

    def _group_editor(self) -> WebUIGroupEditor:
        return WebUIGroupEditor(self.plugin)

    async def _sync_groups(self) -> str:
        try:
            if not await self.scheduler._ensure_storage_ready():
                return "调度存储初始化未完成，请稍后重试"
            await self.storage.migrate_and_sync(self._schedule_groups())
        except Exception as exc:
            error = str(exc)
            logger.warning(f"[NitterTweets] WebUI 分组同步失败: {error}")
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

    def _config_summary(
        self,
        instances: list[str],
        groups: list[ScheduleGroup] | None = None,
        instance_lists: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        effective_group = self._effective_config_group(groups or [])
        return {
            "nitter_instance_count": len(instances),
            "default_limit": self._default_limit(),
            "check_interval_minutes": self._group_value(
                effective_group, "check_interval_minutes", 30
            ),
            "merge_tweet_threshold": configured_merge_tweet_threshold(self.config),
            "send_target_interval": self._group_value(
                effective_group, "send_target_interval", 1.5
            ),
            "filter_reposts_enabled": self._global_filter_reposts_enabled(),
        }

    def _global_filter_reposts_enabled(self) -> bool:
        """全局转推过滤总开关；读取失败按开启处理（与调度侧默认一致）。"""
        try:
            return parse_config_bool(
                config_get(self.config, "filter_reposts_enabled", True), True
            )
        except Exception:
            return True

    def _effective_config_group(
        self, groups: list[ScheduleGroup]
    ) -> ScheduleGroup | None:
        if groups:
            return groups[0]
        reader = getattr(self.scheduler, "config_reader", None)
        parse_group = getattr(reader, "parse_schedule_group", None)
        if callable(parse_group):
            return parse_group(
                {"name": "WebUI", "group_id": "webui"},
                1,
                log_invalid_targets=False,
            )
        return None

    def _default_limit(self) -> int:
        parser = getattr(self.plugin, "_parse_positive_limit", None)
        raw_value = config_get(self.config, "default_limit", 5)
        if callable(parser):
            return int(parser(raw_value, 5))
        try:
            number = int(raw_value)
        except (TypeError, ValueError):
            return 5
        return number if number > 0 else 5

    @staticmethod
    def _group_value(
        group: ScheduleGroup | None,
        name: str,
        fallback: Any,
    ) -> Any:
        if group is None:
            return fallback
        return getattr(group, name, fallback)

    @staticmethod
    def _ok(**payload) -> dict[str, Any]:
        return {"success": True, "error": "", **payload}

    @staticmethod
    def _error(error: str) -> dict[str, Any]:
        return {"success": False, "error": str(error or "操作失败")}

    @staticmethod
    async def _json_response(
        action: Callable[[], Awaitable[dict[str, Any]]],
    ) -> Any:
        try:
            return jsonify(await action())
        except Exception as exc:
            logger.warning(f"[NitterTweets] WebUI API 操作失败: {exc}")
            return jsonify(NitterWebAPI._error("操作失败，请查看 AstrBot 日志"))

    @staticmethod
    async def _request_json() -> dict[str, Any]:
        data = request.get_json(silent=True)
        if isinstance(data, Awaitable) or inspect.isawaitable(data):
            data = await data
        return data if isinstance(data, dict) else {}
