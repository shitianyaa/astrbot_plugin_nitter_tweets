"""WebUI 分组保存对无效推送目标 / 无效订阅源的回写契约。

前端只提交改过的字段。目标和博主列表变更时合并仍保留的无效项；
`update_group` 不做 UMO 校验、原样落盘：
- 提交里包含无效条目 = 显式保留（原文不动，去重/去空仍生效）；
- 提交里缺失无效条目 = 显式删除。

回归背景：旧前端 draft 只含有效列表，保存任意字段都会把配置里的
无效条目静默清除，且这些条目在 WebUI 无任何查看/删除出口。
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.compat import config_get
from config.subscriptions import set_import_group_users
from plugin_api.api import NitterWebAPI
from plugin_api.groups import WebUIGroupEditor
from scheduler.config import SchedulerConfigReader
from scheduler.subscriptions import sync_import_config_groups

from tests.dashboard_node import run_node


def test_content_mode_survives_partial_updates_and_can_switch_back():
    from config import MEDIA_ONLY_MODES

    config = _FakeConfig(
        {
            "tweet_groups": [
                {"group_id": "media", "name": "media", "media_only_enabled": True}
            ]
        }
    )
    editor = _make_editor(config)
    assert editor.update_group(
        {"group_id": "media", "media_only_enabled": MEDIA_ONLY_MODES[2]}
    )["success"]
    assert _group_raw(config)["media_only_enabled"] == MEDIA_ONLY_MODES[2]
    assert editor.update_group({"group_id": "media", "enabled": False})["success"]
    assert _group_raw(config)["media_only_enabled"] == MEDIA_ONLY_MODES[2]
    assert editor.update_group(
        {"group_id": "media", "media_only_enabled": MEDIA_ONLY_MODES[0]}
    )["success"]
    assert _group_raw(config)["media_only_enabled"] == MEDIA_ONLY_MODES[0]


class _FakeConfig(dict):
    def save_config(self) -> None:
        return None


def _make_editor(config: _FakeConfig) -> WebUIGroupEditor:
    plugin = MagicMock()
    plugin.config = config
    plugin.scheduler.config_reader = SchedulerConfigReader(config, context=None)
    return WebUIGroupEditor(plugin)


def _group_raw(config: _FakeConfig) -> dict:
    # update_group 经 config_set 写入配置分组层（push.tweet_groups），
    # 用 config_get 读取与生产一致的解析顺序
    groups = config_get(config, "tweet_groups")
    return groups[0]


@pytest.mark.parametrize("group_type", ["blogger", "tag", "list"])
def test_sensitive_filter_create_update_and_partial_save(group_type):
    is_blogger = group_type == "blogger"
    config = _FakeConfig({"tweet_groups": []})
    editor = _make_editor(config)
    created = editor.create_group({"name": "sensitive", "group_type": group_type})
    assert created["success"] is True
    gid = created["group_id"]
    raw = _group_raw(config)
    assert raw["check_interval_minutes"] == 30
    assert raw["daily_check_enabled"] is True and raw["daily_check_times"] == []
    assert (
        not raw["enabled"]
        and not raw["translate_enabled"]
        and not raw["notify_no_updates"]
    )
    assert raw["filter_sensitive_enabled"] is False
    for payload, expected in (
        ({"filter_sensitive_enabled": True}, is_blogger),
        ({"name": "renamed"}, is_blogger),
        ({"filter_sensitive_enabled": False}, False),
    ):
        assert editor.update_group({"group_id": gid, **payload})["success"] is True
        assert _group_raw(config)["filter_sensitive_enabled"] is expected
        group = SchedulerConfigReader(config, None).schedule_groups()[0]
        api = NitterWebAPI(editor.plugin)
        for backend in ("mix", "fx", "nitter"):
            editor.plugin.scheduler.fetch_backend = backend
            serialized = api._serialize_group(group)
            assert serialized["filter_sensitive_enabled"] is expected
            assert serialized["filter_sensitive_available"] is (
                is_blogger and backend != "nitter"
            )


def test_update_group_preserves_invalid_targets_verbatim():
    config = _FakeConfig(
        {
            "tweet_groups": [
                {
                    "name": "默认分组",
                    "group_id": "default",
                    "group_type": "blogger",
                    "watch_users": ["nasa"],
                    "push_targets": [
                        "aiocqhttp:GroupMessage:1",
                        "not-a-target",
                    ],
                }
            ]
        }
    )
    editor = _make_editor(config)
    result = editor.update_group(
        {
            "group_id": "default",
            "name": "默认分组",
            "push_targets": [
                "aiocqhttp:GroupMessage:1",
                "not-a-target",
                "aiocqhttp:GroupMessage:2",
            ],
        }
    )
    assert result["success"] is True
    stored = _group_raw(config)["push_targets"]
    # 无效条目按原文保留，新有效条目照常写入
    assert "not-a-target" in stored
    assert "aiocqhttp:GroupMessage:2" in stored
    assert stored.count("not-a-target") == 1


def test_update_group_drops_invalid_target_when_absent():
    config = _FakeConfig(
        {
            "tweet_groups": [
                {
                    "name": "默认分组",
                    "group_id": "default",
                    "group_type": "blogger",
                    "watch_users": ["nasa"],
                    "push_targets": [
                        "aiocqhttp:GroupMessage:1",
                        "not-a-target",
                    ],
                }
            ]
        }
    )
    editor = _make_editor(config)
    result = editor.update_group(
        {
            "group_id": "default",
            "name": "默认分组",
            "push_targets": ["aiocqhttp:GroupMessage:1"],
        }
    )
    assert result["success"] is True
    stored = _group_raw(config)["push_targets"]
    assert stored == ["aiocqhttp:GroupMessage:1"]


def test_update_group_preserves_and_drops_invalid_watch_users():
    config = _FakeConfig(
        {
            "tweet_groups": [
                {
                    "name": "默认分组",
                    "group_id": "default",
                    "group_type": "blogger",
                    "watch_users": ["nasa", "!!bad!!"],
                    "push_targets": ["aiocqhttp:GroupMessage:1"],
                }
            ]
        }
    )
    editor = _make_editor(config)
    result = editor.update_group(
        {
            "group_id": "default",
            "name": "默认分组",
            "watch_users": ["nasa", "!!bad!!", "spacex"],
        }
    )
    assert result["success"] is True
    assert _group_raw(config)["watch_users"] == ["nasa", "!!bad!!", "spacex"]

    result = editor.update_group(
        {"group_id": "default", "name": "默认分组", "watch_users": ["nasa"]}
    )
    assert result["success"] is True
    assert _group_raw(config)["watch_users"] == ["nasa"]


def test_set_import_group_users_preserves_invalid_watch_users():
    """批量导入/移除只应改动有效列表，不得静默清除隔离的无效条目。"""
    config = _FakeConfig(
        {
            "tweet_groups": [
                {
                    "name": "默认分组",
                    "group_id": "default",
                    "group_type": "blogger",
                    "watch_users": ["nasa", "!!bad!!"],
                    "push_targets": ["aiocqhttp:GroupMessage:1"],
                }
            ]
        }
    )
    reader = SchedulerConfigReader(config, None)
    group = reader.schedule_groups()[0]
    set_import_group_users(config, reader, group, ["nasa", "spacex"])
    assert config_get(config, "tweet_groups")[0]["watch_users"] == [
        "nasa",
        "spacex",
        "!!bad!!",
    ]


def test_update_group_partial_payload_preserves_untouched_fields():
    """缺省字段保留原值：卡片启停只提交 {group_id, enabled}。

    回归背景：卡片上的启用开关曾用整份分组快照拼 payload，于是
    - 别处刚改过的 push_targets / watch_* 会被本页旧值写回；
    - tag/list 分组里通不过校验的无效订阅条目被整段抹掉（这些条目
      无法原样回写：_normalized_watch_queries / _normalized_watch_lists
      遇到无效条目直接抛错）。
    """
    config = _FakeConfig(
        {
            "tweet_groups": [
                {
                    "name": "列表组",
                    "group_id": "lists",
                    "group_type": "list",
                    "watch_lists": ["12345", "not-a-list"],
                    "push_targets": ["aiocqhttp:GroupMessage:1"],
                    "enabled": True,
                }
            ]
        }
    )
    plugin = MagicMock()
    plugin.config = config
    plugin.scheduler.config_reader = SchedulerConfigReader(config, context=None)
    editor = WebUIGroupEditor(plugin)

    result = editor.update_group({"group_id": "lists", "enabled": False})

    assert result["success"] is True
    raw = _group_raw(config)
    assert raw["enabled"] is False
    assert raw["name"] == "列表组"
    assert raw["watch_lists"] == ["12345", "not-a-list"]
    assert raw["push_targets"] == ["aiocqhttp:GroupMessage:1"]
    assert {"interval_check_enabled", "filter_plain_text_enabled"}.isdisjoint(raw)


def _partial_update_editor(groups: list[dict]) -> tuple[WebUIGroupEditor, _FakeConfig]:
    config = _FakeConfig({"tweet_groups": groups})
    plugin = MagicMock()
    plugin.config = config
    plugin.scheduler.config_reader = SchedulerConfigReader(config, context=None)
    return WebUIGroupEditor(plugin), config


def test_update_group_still_rejects_blank_name():
    """缺省 name 才保留原值；显式提交空名必须照旧报错。

    回归背景：缺省回退曾用真值判断（`self._text(data,"name") or 旧名`），
    于是 {"name": "   "} 被当成「未提交」静默回退，用户在抽屉里清空名字
    点保存会收到「分组已保存」但名字没变。
    """
    editor, _ = _partial_update_editor(
        [
            {
                "name": "G",
                "group_id": "g",
                "group_type": "blogger",
                "watch_users": ["nasa"],
            }
        ]
    )

    result = editor.update_group({"group_id": "g", "name": "   "})

    assert result["success"] is False
    assert "分组名称不能为空" in result["error"]


def test_update_group_partial_skips_stale_daily_check_times_validation():
    """缺省 daily_check_times 不回写也不校验：存量脏值不该挡住启停。

    回归背景：运行期 parse_daily_times 对越界/非法时间只 warning 跳过，
    AstrBot 设置页可手填出这种值。部分更新若把存量原值拿回来重跑校验，
    这类分组连启停都点不动。显式提交脏时间仍然要报错。
    """
    editor, config = _partial_update_editor(
        [
            {
                "name": "G",
                "group_id": "g",
                "group_type": "blogger",
                "watch_users": ["nasa"],
                "daily_check_times": ["09:00", "not-a-time"],
                "daily_check_enabled": False,
            }
        ]
    )

    toggled = editor.update_group({"group_id": "g", "enabled": False})
    assert toggled["success"] is True
    raw = _group_raw(config)
    assert raw["enabled"] is False
    # 脏值原样留着，等用户在抽屉里自己修
    assert raw["daily_check_times"] == ["09:00", "not-a-time"]
    assert raw["daily_check_enabled"] is False

    rejected = editor.update_group({"group_id": "g", "daily_check_times": ["25:00"]})
    assert rejected["success"] is False
    assert "每日检查时间格式无效" in rejected["error"]


@pytest.mark.parametrize("times", [[], ["10:20"]])
def test_explicit_daily_times_reset_stale_switch_and_overview_uses_valid_times(times):
    editor, config = _partial_update_editor(
        [
            {
                "group_id": "daily",
                "daily_check_enabled": False,
                "daily_check_times": ["09:30"],
            }
        ]
    )
    result = editor.update_group({"group_id": "daily", "daily_check_times": times})
    assert result["success"] is True
    raw = _group_raw(config)
    assert raw["daily_check_enabled"] is True and raw["daily_check_times"] == times
    group = editor.scheduler.config_reader.schedule_group("daily")
    overview = NitterWebAPI(editor.plugin)._serialize_group(group)
    assert overview["daily_check_enabled"] is bool(times)
    assert overview["daily_check_times"] == times


def test_update_group_partial_enabled_works_without_stored_name():
    """存量无 name 的分组也要能启停。

    回归背景：解析器会用 group_id 兜底展示这类分组，但缺省回退读的是
    raw_group 里的空 name，交给 _validated_name 会直接报「名称不能为空」，
    于是卡片开关对这类分组整体不可用。
    """
    editor, config = _partial_update_editor(
        [{"group_id": "noname", "group_type": "blogger", "watch_users": ["nasa"]}]
    )

    result = editor.update_group({"group_id": "noname", "enabled": False})

    assert result["success"] is True
    assert _group_raw(config)["enabled"] is False
    # 显式提交空名仍然要报错
    assert editor.update_group({"group_id": "noname", "name": "  "})["success"] is False


def test_update_group_partial_enabled_survives_dirty_stored_name():
    """存量脏名（重名/与标识冲突）也不能卡住启停。

    调用方没提交 name，就没有可校验的东西；重跑 _validated_name 会让这类
    分组在卡片上点不动。与 daily_check_times 的「缺省 = 不校验也不回写」
    同一契约。
    """
    editor, config = _partial_update_editor(
        [
            {
                "name": "同名",
                "group_id": "a",
                "group_type": "blogger",
                "watch_users": ["nasa"],
            },
            {
                "name": "同名",
                "group_id": "b",
                "group_type": "blogger",
                "watch_users": ["spacex"],
            },
        ]
    )

    for gid in ("a", "b"):
        result = editor.update_group({"group_id": gid, "enabled": False})
        assert result["success"] is True, result

    groups = config_get(config, "tweet_groups")
    assert [g["name"] for g in groups] == ["同名", "同名"]
    assert [g["enabled"] for g in groups] == [False, False]


def _make_group_api(group_type: str = "blogger"):
    config = _FakeConfig(
        tweet_groups=[
            {
                "name": "G",
                "group_id": "g",
                "enabled": True,
                "group_type": group_type,
                "watch_users": ["nasa"] if group_type == "blogger" else [],
                "watch_queries": ["#space"] if group_type == "tag" else [],
                "watch_lists": ["12345"] if group_type == "list" else [],
            }
        ]
    )
    storage = SimpleNamespace(migrate_and_sync=AsyncMock())
    plugin = SimpleNamespace(
        config=config,
        scheduler=SimpleNamespace(
            fetch_backend="mix",
            config_reader=SchedulerConfigReader(config, context=None),
            storage=storage,
            _check_lock=asyncio.Lock(),
            _ensure_storage_ready=AsyncMock(return_value=True),
        ),
    )
    return NitterWebAPI(plugin), config, storage


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,entry", [("delete", "missing"), ("import", "not-a-user")]
)
async def test_noop_subscription_does_not_create_default_group(
    make_config, make_subscription_plugin, command_event, operation, entry
):
    config = make_config()
    plugin = make_subscription_plugin(config)
    api = NitterWebAPI(plugin)
    result = await getattr(api, f"{operation}_subscriptions")({"entries": [entry]})
    assert result["success"] and not result["summary"]["saved"]
    assert result["summary"]["total_after"] == 0
    command = (
        plugin._cmd_tweets_import_impl
        if operation == "import"
        else plugin._cmd_tweets_delete_subscriptions_impl
    )
    await command(command_event, entry)
    assert "未改动配置" in command_event.send.await_args.args[0]
    assert config == {}
    assert config.save_calls == 0
    api.scheduler._ensure_storage_ready.assert_not_awaited()
    api.storage.migrate_and_sync.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("group_type", ["tag", "list"])
@pytest.mark.parametrize("operation", ["import", "delete"])
async def test_blogger_api_rejects_empty_non_blogger_groups(
    make_config, make_subscription_plugin, group_type, operation
):
    config = make_config(
        push={"tweet_groups": [{"group_id": "default", "group_type": group_type}]}
    )
    api = NitterWebAPI(make_subscription_plugin(config))
    before = deepcopy(dict(config))
    for group_id in ("default", ""):
        result = await getattr(api, f"{operation}_subscriptions")(
            {"group_id": group_id, "entries": ["NASA"]}
        )
        assert not result["success"] and "博主分组" in result["error"]
    assert config == before and config.save_calls == 0
    api.storage.migrate_and_sync.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "writable", [True, False], ids=["save-raises", "no-save-method"]
)
@pytest.mark.parametrize(
    "operation,entry,field",
    [("import", "spacex", "added"), ("delete", "nasa", "removed")],
)
async def test_web_subscription_save_failure_restores_snapshot_and_skips_sync(
    make_config, make_subscription_plugin, writable, operation, entry, field
):
    group = {
        "group_id": "g",
        "watch_users": ["@NASA", "bad name"],
        "push_targets": ["group:9"],
    }
    data = {"push": {"tweet_groups": [group], "send_user_interval": 0}}
    config = make_config(data, save_error=OSError("disk full")) if writable else data
    api = NitterWebAPI(make_subscription_plugin(config))
    before = deepcopy(dict(config))
    result = await getattr(api, f"{operation}_subscriptions")(
        {"group_id": "g", "entries": [entry, "bad name"]}
    )
    assert not result["success"] and "已回滚" in result["message"]
    summary = result["summary"]
    assert summary["saved"] is False and summary["save_error"]
    assert summary["sync_error"] == ""
    assert summary["total_after"] == 1 and summary[field] == []
    assert summary["input_count"] == 2 and summary["invalid"] == ["bad name"]
    assert config == before and _group_raw(config) is group
    api.scheduler._ensure_storage_ready.assert_not_awaited()
    api.storage.migrate_and_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_first_import_removes_new_push_container(
    make_config, make_subscription_plugin
):
    config = make_config(save_error=OSError())
    api = NitterWebAPI(make_subscription_plugin(config))
    result = await api.import_subscriptions({"entries": ["NASA"]})
    assert config == {} and config.save_calls == 1
    assert result["summary"]["saved"] is False and result["summary"]["save_error"]
    api.storage.migrate_and_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_sync_failure_keeps_saved_config_and_can_retry(
    make_config, make_subscription_plugin
):
    config = make_config()
    api = NitterWebAPI(make_subscription_plugin(config))
    sync = api.storage.migrate_and_sync
    sync.side_effect = [RuntimeError("database unavailable"), None]
    result = await asyncio.wait_for(
        api.import_subscriptions({"entries": ["NASA", "@nasa", "bad name"]}), timeout=1
    )
    summary = result["summary"]
    assert result["success"] and summary["saved"] is True
    assert (
        summary["save_error"] == "" and summary["sync_error"] == "database unavailable"
    )
    assert summary["added"] == ["NASA"] and summary["duplicates"] == ["@nasa"]
    assert summary["total_after"] == 1
    assert summary["group"]["subscription_label"] == "1 位博主"
    assert _group_raw(config)["watch_users"] == ["NASA"]
    assert _group_raw(config)["enabled"] is False
    assert (
        await asyncio.wait_for(sync_import_config_groups(api.scheduler), timeout=1)
        == ""
    )
    assert config.saved == 1 and sync.await_count == 2
    assert sync.await_args.args[0][0].users == ["NASA"]


@pytest.mark.asyncio
async def test_deleting_last_blogger_preserves_invalid_entries_and_reports_empty_group():
    api, config, storage = _make_group_api()
    _group_raw(config)["watch_users"].append("bad name")
    result = await api.delete_subscriptions(
        {"group_id": "g", "entries": ["@NASA", "nasa", "missing", "bad name"]}
    )
    summary = result["summary"]
    assert result["success"] and summary["saved"]
    assert summary["removed"] == ["nasa"] and summary["missing"] == ["missing"]
    assert summary["duplicates"] == ["nasa"] and summary["invalid"] == ["bad name"]
    assert (
        summary["total_after"] == 0
        and summary["group"]["subscription_label"] == "0 位博主"
    )
    assert _group_raw(config)["watch_users"] == ["bad name"]
    storage.migrate_and_sync.assert_awaited_once()
    assert storage.migrate_and_sync.await_args.args[0][0].users == []


@pytest.mark.asyncio
async def test_concurrent_web_and_command_writes_read_latest_group_under_check_lock(
    make_config, make_subscription_plugin, command_event
):
    config = make_config()
    plugin = make_subscription_plugin(config)
    api = NitterWebAPI(plugin)
    lock = api.scheduler._check_lock
    snapshots = []

    async def sync(groups):
        assert lock.locked()
        snapshots.append(groups[0].users)
        await asyncio.sleep(0)
        assert groups[0].users == _group_raw(config)["watch_users"]

    api.storage.migrate_and_sync.side_effect = sync
    async with lock:
        first = asyncio.create_task(api.import_subscriptions({"entries": "NASA"}))
        second = asyncio.create_task(
            plugin._cmd_tweets_import_impl(command_event, "SpaceX")
        )
        await asyncio.sleep(0)
        assert config == {} and config.save_calls == 0
    result, _ = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
    assert result["summary"]["saved"] and not result["summary"]["sync_error"]
    assert "已写入" in command_event.send.await_args.args[0]
    assert snapshots == [["NASA"], ["NASA", "SpaceX"]]
    assert config.saved == 2
    assert not lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("group_type", ["blogger", "tag", "list"])
async def test_update_group_response_carries_serialized_group_without_warning(
    group_type,
):
    """真实 API 保存后返回查询接口的完整分组，不给编辑器补序列化桩。"""
    api, config, storage = _make_group_api(group_type)
    del _group_raw(config)["group_type"]
    with (
        patch.object(config, "save_config", wraps=config.save_config) as save,
        patch("plugin_api.groups.safe_block_log") as warning,
    ):
        result = await api.update_group({"group_id": "g", "enabled": False})

    assert result["success"] is True
    assert result["group"] == (await api.build_groups())["groups"][0]
    assert result["group"]["group_id"] == "g"
    assert result["group"]["group_type"] == group_type
    assert result["group"]["enabled"] is False
    assert "attention_items" in result["group"]
    assert _group_raw(config)["enabled"] is False
    save.assert_called_once_with()
    storage.migrate_and_sync.assert_awaited_once()
    assert storage.migrate_and_sync.await_args.args[0][0].enabled is False
    warning.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_enabled", ["disabled", "disable", "关"])
async def test_group_reenable_recognizes_legacy_false_value(stored_enabled):
    api, config, storage = _make_group_api("list")
    _group_raw(config)["enabled"] = stored_enabled
    assert not api.scheduler.config_reader.schedule_groups()[0].enabled

    assert (await api.update_group({"group_id": "g", "name": "改名"}))["success"]
    assert _group_raw(config)["enabled"] is False
    assert not _group_raw(config).get("_baseline_reset_token")

    _group_raw(config)["enabled"] = stored_enabled
    assert (await api.update_group({"group_id": "g", "enabled": True}))["success"]
    assert _group_raw(config)["enabled"] is True
    token = _group_raw(config)["_baseline_reset_token"]
    assert token
    assert storage.migrate_and_sync.await_args.args[0][0].baseline_reset_token == token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,payload,error,expected",
    [
        ("update_group", {"enabled": False}, OSError("write failed"), "write failed"),
        ("delete_group", {"force": True, "confirm": "DELETE"}, OSError(), "OSError"),
    ],
)
async def test_failed_save_keeps_config_and_skips_runtime_changes(
    operation, payload, error, expected
):
    api, config, storage = _make_group_api()
    storage.delete_group_runtime_data = AsyncMock()
    previous = deepcopy(config_get(config, "tweet_groups"))
    with (
        patch.object(config, "save_config", side_effect=error),
        patch("plugin_api.groups.safe_block_log"),
    ):
        result = await getattr(api, operation)({"group_id": "g", **payload})

    assert result["success"] is False and expected in result["error"]
    assert config_get(config, "tweet_groups") == previous
    storage.delete_group_runtime_data.assert_not_awaited()
    storage.migrate_and_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_group_sync_failure_keeps_saved_group_and_reports_error():
    api, config, storage = _make_group_api()
    storage.migrate_and_sync.side_effect = RuntimeError("database unavailable")
    with patch("plugin_api.api.logger.warning") as warning:
        result = await api.update_group({"group_id": "g", "enabled": False})

    assert result["success"] is True
    assert result["sync_error"] == "database unavailable"
    assert "数据库同步失败" in result["message"]
    assert result["group"] == (await api.build_groups())["groups"][0]
    assert _group_raw(config)["enabled"] is False
    storage.migrate_and_sync.assert_awaited_once()
    warning.assert_called_once()
    assert "WebUI 分组同步失败" in warning.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 1, 200, -1, 201, True, 1.5, "5", None])
async def test_group_limit_validation_and_partial_save(limit):
    api, config, _ = _make_group_api("list")
    result = await api.update_group({"group_id": "g", "max_tweets_per_check": limit})
    valid = type(limit) is int and 0 <= limit <= 200
    assert result["success"] is valid
    if valid:
        assert result["group"]["max_tweets_per_check"] == limit
        result = await api.update_group({"group_id": "g", "enabled": False})
        assert result["group"]["max_tweets_per_check"] == limit


@pytest.mark.asyncio
async def test_group_sync_waits_for_storage_initialization():
    api, config, storage = _make_group_api("list")
    entered, release = asyncio.Event(), asyncio.Event()

    async def initialize():
        entered.set()
        await release.wait()
        return True

    api.scheduler._ensure_storage_ready.side_effect = initialize
    task = asyncio.create_task(api.update_group({"group_id": "g", "enabled": False}))
    await entered.wait()
    storage.migrate_and_sync.assert_not_awaited()
    release.set()
    assert (await task)["success"] is True
    storage.migrate_and_sync.assert_awaited_once()


@pytest.mark.asyncio
async def test_group_sync_reports_storage_initialization_failure():
    api, config, storage = _make_group_api("list")
    api.scheduler._ensure_storage_ready.return_value = False
    result = await api.update_group({"group_id": "g", "enabled": False})
    assert result["success"] is True
    assert result["sync_error"]
    storage.migrate_and_sync.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "payload"),
    [
        ("create", {"name": "new", "group_type": "tag"}),
        ("update", {"group_id": "g", "enabled": False}),
        ("delete", {"group_id": "g", "force": True, "confirm": "DELETE"}),
    ],
)
async def test_group_write_reports_busy_without_mutation_and_can_retry(
    operation, payload
):
    api, config, storage = _make_group_api("list")
    storage.delete_group_runtime_data = AsyncMock(return_value={})
    write = getattr(api, f"{operation}_group")
    async with api.scheduler._check_lock:
        with patch.object(config, "save_config") as save:
            result = await asyncio.wait_for(write(payload), timeout=0.5)
        assert result["success"] is False
        assert "稍后重试" in result["error"]
        save.assert_not_called()
        assert [g["group_id"] for g in config_get(config, "tweet_groups")] == ["g"]
        assert _group_raw(config)["enabled"] is True
        storage.migrate_and_sync.assert_not_awaited()
        storage.delete_group_runtime_data.assert_not_awaited()
    assert (await write(payload))["success"] is True
    storage.migrate_and_sync.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_group_preserves_and_parses_boolean_flags():
    api, config, _ = _make_group_api()
    flags = {
        "notify_no_updates": "disabled",
        "translate_enabled": "关",
        "filter_reposts_enabled": "关",
        "filter_sensitive_enabled": "disabled",
        "filter_plain_text_enabled": "disable",
        "omit_status_url": "关",
        "hide_original_when_translated": "disabled",
    }
    _group_raw(config).update(flags)

    toggled = await api.update_group({"group_id": "g", "enabled": False})
    assert toggled["success"] is True
    assert {key: _group_raw(config)[key] for key in flags} == flags
    assert all(toggled["group"][key] is False for key in flags)

    edited = await api.update_group({"group_id": "g", **flags})
    assert edited["success"] is True
    assert all(_group_raw(config)[key] is False for key in flags)

    edited = await api.update_group(
        {
            "group_id": "g",
            "omit_status_url": False,
            "hide_original_when_translated": True,
        }
    )
    assert edited["success"] is True
    saved = _group_raw(config)
    assert saved["omit_status_url"] is False
    assert saved["hide_original_when_translated"] is True


def test_webui_update_finds_explicit_legacy_global_group_id():
    editor, config = _partial_update_editor(
        [
            {
                "name": "默认分组",
                "group_id": "global",
                "enabled": True,
                "group_type": "blogger",
                "watch_users": ["nasa"],
                "watch_queries": [],
                "push_targets": [],
                "check_interval_minutes": 30,
                "daily_check_times": [],
            }
        ]
    )

    result = editor.update_group(
        {"group_id": "global", "name": "默认分组", "enabled": False}
    )

    assert result.get("success") is True, result
    saved = config_get(config, "tweet_groups", [])[0]
    assert saved["group_id"] == "global"
    assert saved["enabled"] is False


def test_webui_update_by_alias_preserves_stable_group_id():
    editor, config = _partial_update_editor(
        [
            {
                "name": "Current name",
                "group_id": "stable_id",
                "aliases": ["old_alias"],
                "group_type": "blogger",
                "watch_users": ["nasa"],
                "push_targets": [],
            }
        ]
    )

    result = editor.update_group(
        {
            "group_id": "old_alias",
            "name": "Updated name",
            "enabled": False,
        }
    )

    # group_id 仍用稳定标识；group 为 None（本测试的编辑器无序列化能力，
    # 前端据 presence 走原位替换或整组重拉）
    assert result["success"] is True
    assert result["group_id"] == "stable_id"
    assert result["group"] is None
    saved = config_get(config, "tweet_groups", [])[0]
    assert saved["group_id"] == "stable_id"
    assert saved["name"] == "Updated name"


def test_webui_delete_by_alias_returns_stable_group_id():
    editor, config = _partial_update_editor(
        [
            {
                "name": "Disposable group",
                "group_id": "stable_id",
                "aliases": ["old_alias"],
                "group_type": "blogger",
                "watch_users": ["nasa"],
                "push_targets": [],
            }
        ]
    )

    refused = editor.delete_group(
        {"group_id": "old_alias", "force": "disabled", "confirm": "DELETE"}
    )
    assert refused["success"] is False

    result = editor.delete_group(
        {"group_id": "old_alias", "force": True, "confirm": "DELETE"}
    )

    assert result["success"] is True
    assert result["group_id"] == "stable_id"
    assert config_get(config, "tweet_groups", []) == []


def test_webui_default_group_alias_cannot_bypass_delete_protection():
    editor, config = _partial_update_editor(
        [
            {
                "name": "Default group",
                "group_id": "default",
                "aliases": ["legacy_default_alias"],
                "group_type": "blogger",
                "watch_users": ["nasa"],
                "push_targets": [],
            }
        ]
    )

    result = editor.delete_group(
        {
            "group_id": "legacy_default_alias",
            "force": True,
            "confirm": "DELETE",
        }
    )

    assert result == {"success": False, "error": "默认分组不能在 WebUI 中删除"}
    assert config_get(config, "tweet_groups", [])[0]["group_id"] == "default"


def test_dashboard_update_preserves_inactive_mixed_legacy_watch_lists():
    config = _FakeConfig(
        {
            "push": {
                "tweet_groups": [
                    {
                        "name": "mixed blogger",
                        "group_id": "mixed_blogger",
                        "group_type": "blogger",
                        "watch_users": ["nasa"],
                        "watch_queries": ["#space"],
                        "push_targets": [],
                    },
                    {
                        "name": "mixed tag",
                        "group_id": "mixed_tag",
                        "group_type": "tag",
                        "watch_users": ["legacy_user"],
                        "watch_queries": ["#space"],
                        "push_targets": [],
                    },
                ]
            },
        }
    )
    editor = _make_editor(config)
    editor.scheduler.config_reader = SchedulerConfigReader(config, context=None)

    blogger_result = editor.update_group(
        {
            "group_id": "mixed_blogger",
            "name": "mixed blogger",
            "enabled": False,
        }
    )
    tag_result = editor.update_group(
        {
            "group_id": "mixed_tag",
            "name": "mixed tag",
            "enabled": False,
        }
    )

    assert blogger_result.get("success") is True, blogger_result
    assert tag_result.get("success") is True, tag_result
    groups = {
        group["group_id"]: group for group in config_get(config, "tweet_groups", [])
    }
    assert groups["mixed_blogger"]["watch_queries"] == ["#space"]
    assert groups["mixed_tag"]["watch_users"] == ["legacy_user"]


@pytest.mark.parametrize(
    "group_type, field, invalid",
    [("tag", "watch_queries", "[object Object]"), ("list", "watch_lists", "bad-id")],
)
@pytest.mark.asyncio
async def test_dashboard_preserves_invalid_entries_until_sources_are_edited(
    group_type, field, invalid
):
    api, config, _ = _make_group_api(group_type)
    raw = _group_raw(config)
    raw[field].append(invalid)
    raw["push_targets"] = [12345]
    raw["daily_check_times"] = ["08:00", "25:00"]
    original = deepcopy(raw)
    group = api._serialize_group(api.scheduler.config_reader.schedule_groups()[0])
    assert group[f"invalid_{field}"]
    assert group["omit_status_url"] is True
    payload = json.loads(
        run_node(
            "const group = "
            + json.dumps(group)
            + """
        const draft = snapshotGroup(group);
        draft.name = 'renamed';
        console.log(JSON.stringify(buildGroupPayload(draft, group)));
        """
        )
    )
    assert payload == {"group_id": "g", "name": "renamed"}
    response = await api.update_group(payload)
    assert response["success"], response
    assert response["group"]["name"] == "renamed"
    assert _group_raw(config)[field] == original[field]
    assert _group_raw(config)["daily_check_times"] == original["daily_check_times"]
    assert _group_raw(config)["push_targets"] == [12345]
    assert response["group"]["push_targets"] == []
    assert response["group"]["invalid_push_targets"] == ["12345"]

    rejected = await api.update_group({"group_id": "g", field: [invalid]})
    assert not rejected["success"]
    assert _group_raw(config)[field] == original[field]
    clean = ["space telescope"] if group_type == "tag" else ["67890"]
    assert (await api.update_group({"group_id": "g", field: clean}))["success"]
    assert _group_raw(config)[field] == clean


def test_dashboard_group_serialization_preserves_hide_original_toggle():
    config = {
        "tweet_groups": [
            {
                "name": "默认分组",
                "group_id": "default",
                "group_type": "blogger",
                "watch_users": ["nasa"],
                "push_targets": ["aiocqhttp:GroupMessage:1"],
                "hide_original_when_translated": True,
            }
        ]
    }
    group = SchedulerConfigReader(config, context=None).schedule_groups()[0]
    plugin = MagicMock()
    plugin.config = config

    payload = NitterWebAPI(plugin)._serialize_group(group)

    assert payload["hide_original_when_translated"] is True


def test_dashboard_query_editor_preserves_explicit_phrase_type():
    config = {"tweet_groups": []}
    editor = _make_editor(config)
    editor.scheduler.config_reader = SchedulerConfigReader(config, context=None)

    stored = editor._normalized_watch_queries([{"query": "#literal", "type": "phrase"}])

    assert stored == ["nitter-query:phrase:#literal"]


@pytest.mark.asyncio
async def test_group_interval_validation_and_partial_save():
    api, config, _ = _make_group_api()
    for minutes in (1, 1440, 0):
        result = await api.update_group(
            {"group_id": "g", "check_interval_minutes": minutes}
        )
        assert result["group"]["check_interval_minutes"] == minutes
    for minutes in (-1, 1441, True, 1.5, "", None):
        result = await api.update_group(
            {"group_id": "g", "check_interval_minutes": minutes}
        )
        assert not result["success"]
    await api.update_group({"group_id": "g", "enabled": False})
    assert _group_raw(config)["check_interval_minutes"] == 0


@pytest.mark.asyncio
async def test_clear_seen_web_and_command_reject_when_check_lock_busy(
    make_config, make_subscription_plugin, command_event
):
    plugin = make_subscription_plugin(make_config(tweet_groups=[{"group_id": "g"}]))
    api = NitterWebAPI(plugin)
    storage = plugin.scheduler.storage
    storage.clear_seen_records = AsyncMock(return_value=5)
    storage.delete_legacy_seen_kv = AsyncMock(return_value=False)
    async with plugin.scheduler.check_lock:
        busy = await api.clear_seen("g")
        await plugin._cmd_tweets_clear_seen_impl(command_event, "g")

    assert not busy["success"] and "正在进行" in busy["error"]
    assert "正在进行" in command_event.send.await_args.args[0]
    storage.clear_seen_records.assert_not_awaited()
    storage.delete_legacy_seen_kv.assert_not_awaited()

    result = await api.clear_seen("g")
    assert result["success"] and result["deleted"] == 5
    storage.clear_seen_records.assert_awaited_once_with("g")
