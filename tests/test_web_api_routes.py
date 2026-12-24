"""通过 Quart 请求上下文核对 Dashboard 路由与 JSON 契约。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from quart import Quart

from plugin_api.api import NitterWebAPI


@pytest.fixture
def dashboard():
    app = Quart(__name__)
    api = NitterWebAPI(SimpleNamespace(scheduler=SimpleNamespace()))

    def register(path, handler, methods, description):
        app.add_url_rule(path, view_func=handler, methods=methods)

    api.register(SimpleNamespace(register_web_api=register))
    return api, app.test_client()


PREFIX = "/astrbot_plugin_nitter_tweets/web/"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,action",
    [
        ("groups/create", "create_group"),
        ("groups/update", "update_group"),
        ("groups/delete", "delete_group"),
        ("targets/probe", "probe_targets"),
        ("target-blacklists/update", "update_target_blacklist"),
        ("history/orphans/delete", "delete_history_orphan"),
        ("history/replay", "replay_history"),
        ("subscriptions/import", "import_subscriptions"),
        ("subscriptions/delete", "delete_subscriptions"),
        ("mirror/probe", "probe_mirror"),
        ("config/update", "update_config_item"),
        ("config/save", "save_config_and_reload"),
    ],
)
async def test_json_post_forwards_body_and_preserves_result(dashboard, path, action):
    api, client = dashboard
    data = {"group_id": "g", "entries": ["nasa"]}
    payload = {"success": True, "error": "", "summary": {"saved": False}}
    handler = AsyncMock(return_value=payload)
    setattr(api, action, handler)
    response = await client.post(PREFIX + path, json=data)
    handler.assert_awaited_once_with(data)
    assert response.status_code == 200
    assert await response.get_json() == payload


@pytest.mark.asyncio
async def test_push_routes_preserve_validation_and_status(dashboard):
    api, client = dashboard
    api.scheduler.set_push_paused = AsyncMock(return_value="g")
    api.scheduler.push_control_snapshot = AsyncMock(return_value={"paused": False})
    for data in ([], {"paused": 0}, {"paused": "false"}):
        response = await client.post(PREFIX + "push/pause", json=data)
        assert response.status_code == 200
        assert await response.get_json() == {
            "success": False,
            "error": "paused 必须是布尔值",
        }
    api.scheduler.set_push_paused.assert_not_awaited()

    response = await client.post(
        PREFIX + "push/pause", json={"group_id": " g ", "paused": False}
    )
    api.scheduler.set_push_paused.assert_awaited_once_with(
        "g", False, origin="Dashboard"
    )
    assert await response.get_json() == {
        "success": True,
        "error": "",
        "scope": "g",
        "paused": False,
    }
    response = await client.get(PREFIX + "push/status")
    assert await response.get_json() == {
        "success": True,
        "error": "",
        "push_control": {"paused": False},
    }


@pytest.mark.asyncio
async def test_seen_clear_validates_group_and_wraps_errors(dashboard):
    api, client = dashboard
    api.clear_seen = AsyncMock(side_effect=RuntimeError("storage unavailable"))
    response = await client.post(PREFIX + "seen/clear", json={"group_name": "G"})
    assert await response.get_json() == {
        "success": False,
        "error": "WebUI API 仅支持使用 group_id 指定分组",
    }
    api.clear_seen.assert_not_awaited()
    response = await client.post(PREFIX + "seen/clear", json={"confirm": " CLEAR_ALL "})
    api.clear_seen.assert_awaited_once_with("", confirm="CLEAR_ALL")
    assert response.status_code == 200
    assert await response.get_json() == {
        "success": False,
        "error": "操作失败，请查看 AstrBot 日志",
    }
