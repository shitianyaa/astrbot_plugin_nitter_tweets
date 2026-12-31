"""AstrBot Plugin Pages 的路由注册和 JSON 请求、响应处理。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from astrbot.api import logger as logger
from quart import jsonify, request

try:
    from ..shared.observability import safe_block_log, sanitize_diagnostic
    from .api_config import WebAPIConfigMixin
    from .api_groups import WebAPIGroupsMixin
    from .api_history import WebAPIHistoryMixin
    from .api_logs import WebAPILogsMixin
    from .api_maintenance import WebAPIMaintenanceMixin
    from .api_overview import WebAPIOverviewMixin
    from .api_probe import WebAPIProbeMixin
    from .api_serializers import WebAPISerializersMixin
    from .api_subscriptions import WebAPISubscriptionsMixin
    from .target_blacklist import WebAPITargetBlacklistMixin
except ImportError:
    from plugin_api.api_config import WebAPIConfigMixin
    from plugin_api.api_groups import WebAPIGroupsMixin
    from plugin_api.api_history import WebAPIHistoryMixin
    from plugin_api.api_logs import WebAPILogsMixin
    from plugin_api.api_maintenance import WebAPIMaintenanceMixin
    from plugin_api.api_overview import WebAPIOverviewMixin
    from plugin_api.api_probe import WebAPIProbeMixin
    from plugin_api.api_serializers import WebAPISerializersMixin
    from plugin_api.api_subscriptions import WebAPISubscriptionsMixin
    from plugin_api.target_blacklist import WebAPITargetBlacklistMixin
    from shared.observability import safe_block_log, sanitize_diagnostic


PLUGIN_NAME = "astrbot_plugin_nitter_tweets"


class NitterWebAPI(
    WebAPIGroupsMixin,
    WebAPIMaintenanceMixin,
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
            ("web/targets/sessions", "handle_target_sessions", ["GET"]),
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
        return await self._json_body_response(self.set_push_pause)

    async def handle_push_status(self):
        return await self._json_response(self.build_push_status)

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
        return await self._json_body_response(self.delete_history_orphan)

    async def handle_group_create(self):
        return await self._json_body_response(self.create_group)

    async def handle_group_update(self):
        return await self._json_body_response(self.update_group)

    async def handle_group_delete(self):
        return await self._json_body_response(self.delete_group)

    async def handle_target_sessions(self):
        return await self._json_response(self.list_target_sessions)

    async def handle_targets_probe(self):
        return await self._json_body_response(self.probe_targets)

    async def handle_target_blacklists(self):
        return await self._json_response(self.build_target_blacklists)

    async def handle_target_blacklist_update(self):
        return await self._json_body_response(self.update_target_blacklist)

    async def handle_history_replay(self):
        return await self._json_body_response(self.replay_history)

    async def handle_cache_clear(self):
        return await self._json_response(self.clear_cache)

    async def handle_config_schema(self):
        return await self._json_response(self.build_config_schema)

    async def handle_config_update(self):
        return await self._json_body_response(self.update_config_item)

    async def handle_config_save(self):
        return await self._json_body_response(self.save_config_and_reload)

    async def handle_config_providers(self):
        return await self._json_response(self.list_providers)

    async def handle_seen_clear(self):
        return await self._json_body_response(self.clear_seen_from_request)

    async def handle_subscriptions_import(self):
        return await self._json_body_response(self.import_subscriptions)

    async def handle_subscriptions_delete(self):
        return await self._json_body_response(self.delete_subscriptions)

    async def handle_mirror_probe(self):
        return await self._json_body_response(self.probe_mirror)

    @property
    def config(self):
        return self.plugin.config

    @property
    def scheduler(self):
        return self.plugin.scheduler

    @property
    def storage(self):
        return self.scheduler.storage

    @staticmethod
    def _ok(**payload) -> dict[str, Any]:
        return {"success": True, "error": "", **payload}

    @staticmethod
    def _error(error: str) -> dict[str, Any]:
        return {"success": False, "error": str(error or "操作失败")}

    async def _json_body_response(
        self, action: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
    ) -> Any:
        async def dispatch():
            return await action(await self._request_json())

        return await self._json_response(dispatch)

    @staticmethod
    async def _json_response(
        action: Callable[[], Awaitable[dict[str, Any]]],
    ) -> Any:
        try:
            return jsonify(await action())
        except Exception as exc:
            safe_block_log(
                "warning",
                f"[NitterTweets] WebUI API 操作失败: {sanitize_diagnostic(exc)}",
            )
            return jsonify(NitterWebAPI._error("操作失败，请查看 AstrBot 日志"))

    @staticmethod
    async def _request_json() -> dict[str, Any]:
        data = request.get_json(silent=True)
        if isinstance(data, Awaitable) or inspect.isawaitable(data):
            data = await data
        return data if isinstance(data, dict) else {}
