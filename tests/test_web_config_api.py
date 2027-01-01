"""WebUI 配置序列化与 Dashboard 路由契约。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from quart import Quart

from plugin_api.api import NitterWebAPI
from plugin_api.api_config import WebAPIConfigMixin
from shared.utils import TweetItem

# WebUI 配置序列化


class _FakeConfig(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saved = 0

    def save_config(self):
        self.saved += 1


class _Host(WebAPIConfigMixin):
    def __init__(self, config):
        self.config = config

    def _ok(self, **kwargs):
        return {"success": True, **kwargs}

    def _error(self, message):
        return {"success": False, "error": message}

    def _data_text(self, data, key):
        return str(data.get(key) or "")


def _schema_default(group: str, key: str):
    schema = json.load(open("_conf_schema.json", encoding="utf-8"))
    return schema[group]["items"][key].get("default")


def test_schema_renders_groups_only_with_values():
    config = _FakeConfig({"basic": {"default_limit": 7}})
    result = asyncio.run(_Host(config).build_config_schema())
    assert result["success"] is True
    group_keys = [g["key"] for g in result["groups"]]
    assert group_keys == [
        "basic",
        "push",
        "media",
        "ai_translation",
    ]
    basic = result["groups"][0]
    assert basic["name"] == "抓取与查询"
    assert [item["key"] for item in basic["items"][:3]] == [
        "fetch_backend",
        "instances",
        "fxtwitter_base_url",
    ]
    by_key = {i["key"]: i for i in basic["items"]}
    # 值:分组值优先于 schema default
    assert by_key["default_limit"]["value"] == 7
    sensitive = by_key["filter_manual_and_preview_sensitive_enabled"]
    assert sensitive["type"] == "bool"
    assert sensitive["value"] is True
    # 未配置项回落到 schema default
    assert by_key["cooldown_seconds"]["value"] == _schema_default(
        "basic", "cooldown_seconds"
    )
    # 分组内不允许出现顶层 legacy 键
    assert "storage_backend" not in by_key


def test_schema_marks_template_list_not_editable():
    config = _FakeConfig()
    result = asyncio.run(_Host(config).build_config_schema())
    push = next(g for g in result["groups"] if g["key"] == "push")
    assert push["name"] == "订阅与发送"
    tg = push["items"][0]
    assert tg["key"] == "tweet_groups"
    assert tg["editable"] is False
    assert tg["type"] == "template_list"


def test_schema_value_falls_back_to_flat_then_default():
    config = _FakeConfig({"default_limit": 99})
    result = asyncio.run(_Host(config).build_config_schema())
    basic = next(g for g in result["groups"] if g["key"] == "basic")
    by_key = {i["key"]: i for i in basic["items"]}
    assert by_key["default_limit"]["value"] == 99


def test_schema_skips_invisible_items():
    config = _FakeConfig({"push": {"target_blocked_users": ["12345"]}})
    result = asyncio.run(_Host(config).build_config_schema())
    push = next(g for g in result["groups"] if g["key"] == "push")
    assert "target_blocked_users" not in {i["key"] for i in push["items"]}


@pytest.mark.asyncio
async def test_hidden_blacklist_cannot_be_overwritten_by_generic_config(make_config):
    entries = [{"target_umo": "group:123", "blocked_users": ["@NASA", "bad name"]}]
    config = make_config(push={"target_blocked_users": entries})
    result = await _Host(config).update_config_items(
        {"changes": {"default_limit": 7, "target_blocked_users": ["override"]}}
    )
    assert not result["success"]
    assert config["push"]["target_blocked_users"] is entries
    assert entries == [
        {"target_umo": "group:123", "blocked_users": ["@NASA", "bad name"]}
    ]
    assert "basic" not in config
    assert config.save_calls == 0


@pytest.mark.asyncio
async def test_writable_policy_matches_schema_even_if_dedicated_fields_become_visible(
    make_config,
):
    schema = {
        "private": {
            "type": "object",
            "invisible": True,
            "items": {"secret": {"type": "text"}},
        },
        "push": {
            "type": "object",
            "items": {
                "internal": {"type": "list", "invisible": True},
                "tweet_groups": {"type": "list"},
                "target_blocked_users": {"type": "list"},
                "future": {"type": "file"},
                "merge_tweet_threshold": {"type": "int"},
            },
        },
    }
    config = make_config()
    host = _Host(config)
    with patch("plugin_api.api_config._load_schema", return_value=schema):
        panel = await host.build_config_schema()
        assert panel["total"] == 1
        assert [g["key"] for g in panel["groups"]] == ["push"]
        assert {i["key"]: i["editable"] for i in panel["groups"][0]["items"]} == {
            "tweet_groups": False,
            "target_blocked_users": False,
            "future": False,
            "merge_tweet_threshold": True,
        }
        for key in (
            "secret",
            "internal",
            "tweet_groups",
            "target_blocked_users",
            "future",
        ):
            assert not (await host.update_config_item({"key": key, "value": "x"}))[
                "success"
            ]
        assert config.save_calls == 0
        assert (
            await host.update_config_item({"key": "merge_tweet_threshold", "value": 0})
        )["success"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,value",
    [
        ("fxtwitter_base_url", None),
        ("fxtwitter_base_url", False),
        ("fxtwitter_base_url", "/"),
        ("fxtwitter_base_url", "https://example.org/api?"),
        ("fxtwitter_base_url", "https://example.org/#"),
        ("fxtwitter_base_url", "http://a:b@example.org/api"),
        ("fxtwitter_base_url", "ftp://example.org"),
        ("instances", ["ok", {"url": "invalid"}]),
        ("instances", [["nested"]]),
        ("link_preview_groups", [True]),
        ("link_preview_groups", [1]),
        ("translation_provider_id", {}),
        ("translate_prompt", ["text"]),
        ("default_limit", True),
        ("default_limit", 1.2),
        ("default_limit", 0),
        ("cooldown_seconds", False),
        ("cooldown_seconds", -0.1),
        ("cooldown_seconds", "nan"),
        ("media_max_size_mb", -0.1),
        ("media_max_size_mb", 200.1),
        ("html_max_pages", 0),
        ("send_target_interval", 1.5),
        ("send_user_interval", 2.0),
        ("manual_send_interval", 0),
        ("request_timeout", 12),
        ("media_timeout", 25),
        ("translate_batch_size", 0),
        ("merge_tweet_threshold", 21),
        ("max_media_per_tweet", 13),
        ("max_video_duration_minutes", 8.1),
    ],
)
async def test_invalid_field_rejects_whole_batch(make_config, key, value):
    config = make_config()
    result = await _Host(config).update_config_items(
        {"changes": {"send_image_attachments": False, key: value}}
    )
    assert not result["success"] and key in result["error"]
    assert config == {}
    assert config.save_calls == 0


@pytest.mark.asyncio
async def test_config_round_trips_numeric_boundaries_and_multiline_list(make_config):
    config = make_config()
    changes = {
        "default_limit": 15,
        "cooldown_seconds": 0,
        "html_max_pages": 10,
        "merge_tweet_threshold": 0,
        "max_video_duration_minutes": 1,
        "max_media_per_tweet": 0,
        "media_max_size_mb": 200,
        "translate_batch_size": 100,
    }
    result = await _Host(config).update_config_items(
        {"changes": {**changes, "link_preview_groups": " 12 \n\n 34 "}}
    )
    assert result["values"] == {**changes, "link_preview_groups": ["12", "34"]}
    assert config.saved == 1
    unlimited = await _Host(config).update_config_item(
        {"key": "media_max_size_mb", "value": 0}
    )
    assert unlimited["success"] and unlimited["value"] == 0.0
    assert config["media"]["media_max_size_mb"] == 0.0


@pytest.mark.asyncio
async def test_fx_api_prefix_can_be_saved_displayed_and_cleared(make_config):
    config = make_config()
    host = _Host(config)
    key = "fxtwitter_base_url"
    for value, expected in [
        (" http://fxembed:8787/p/api/ ", "http://fxembed:8787/p/api"),
        ("", ""),
    ]:
        result = await host.update_config_item({"key": key, "value": value})
        assert result["value"] == config["basic"][key] == expected
        items = (await host.build_config_schema())["groups"][0]["items"]
        assert next(i for i in items if i["key"] == key)["value"] == expected
    assert config.save_calls == 2


def test_missing_save_config_never_reports_success_or_leaves_new_groups():
    basic = {"default_limit": 5}
    config = {"basic": basic}
    result = asyncio.run(
        _Host(config).save_config_and_reload(
            {"changes": {"default_limit": 10, "send_image_attachments": False}}
        )
    )
    assert not result["success"] and "save_config" in result["error"]
    assert config == {"basic": {"default_limit": 5}}
    assert config["basic"] is basic


def test_update_coerces_and_writes_grouped_location():
    config = _FakeConfig()
    host = _Host(config)
    result = asyncio.run(
        host.update_config_item({"key": "default_limit", "value": "15"})
    )
    assert result["success"] is True
    assert result["value"] == 15
    assert config["basic"]["default_limit"] == 15
    assert config.saved == 1


def test_legacy_schedule_is_not_editable():
    config = _FakeConfig()
    for key in (
        "schedule_enabled",
        "check_on_startup",
        "notify_no_updates",
        "check_interval_minutes",
    ):
        result = asyncio.run(
            _Host(config).update_config_item({"key": key, "value": False})
        )
        assert not result["success"]
    assert not config.saved


def test_batch_update_is_atomic_and_saves_once():
    config = _FakeConfig()
    host = _Host(config)
    result = asyncio.run(
        host.update_config_items(
            {
                "changes": {
                    "default_limit": "15",
                    "send_image_attachments": False,
                }
            }
        )
    )
    assert result["success"] is True
    assert result["count"] == 2
    assert config["basic"]["default_limit"] == 15
    assert config["media"]["send_image_attachments"] is False
    assert config.saved == 1

    invalid_config = _FakeConfig()
    invalid_host = _Host(invalid_config)
    invalid = asyncio.run(
        invalid_host.update_config_items(
            {"changes": {"default_limit": "15", "cooldown_seconds": "bad"}}
        )
    )
    assert invalid["success"] is False
    assert invalid_config == {}
    assert invalid_config.saved == 0


def test_batch_update_restores_config_when_save_fails():
    class _FailingConfig(_FakeConfig):
        def save_config(self):
            self.saved += 1
            raise OSError("save failed")

    original_basic = {"default_limit": 7, "cooldown_seconds": 12}
    config = _FailingConfig({"basic": original_basic})
    host = _Host(config)

    with pytest.raises(OSError, match="save failed"):
        asyncio.run(
            host.update_config_items(
                {
                    "changes": {
                        "default_limit": "15",
                        "send_image_attachments": False,
                    }
                }
            )
        )

    assert config == {"basic": original_basic}
    assert config["basic"] is original_basic
    assert config.saved == 1


def test_save_config_reloads_exact_current_plugin_once():
    config = _FakeConfig()
    calls = []

    class _Manager:
        async def reload(self, plugin_name):
            calls.append(plugin_name)
            return True, None

    plugin = SimpleNamespace()
    metadata = SimpleNamespace(name="astrbot_plugin_nitter_tweets", star_cls=plugin)
    plugin.context = SimpleNamespace(
        _star_manager=_Manager(), get_all_stars=lambda: [metadata]
    )
    host = _Host(config)
    host.plugin = plugin

    result = asyncio.run(
        host.save_config_and_reload({"changes": {"default_limit": "9"}})
    )

    assert result["success"] is True
    assert result["reloaded"] is True
    assert config.saved == 1
    assert calls == ["astrbot_plugin_nitter_tweets"]


def test_save_config_does_not_reload_when_validation_fails():
    config = _FakeConfig()
    calls = []

    class _Manager:
        async def reload(self, plugin_name):
            calls.append(plugin_name)
            return True, None

    plugin = SimpleNamespace()
    metadata = SimpleNamespace(name="astrbot_plugin_nitter_tweets", star_cls=plugin)
    plugin.context = SimpleNamespace(
        _star_manager=_Manager(), get_all_stars=lambda: [metadata]
    )
    host = _Host(config)
    host.plugin = plugin

    result = asyncio.run(
        host.save_config_and_reload({"changes": {"cooldown_seconds": "bad"}})
    )

    assert result["success"] is False
    assert config.saved == 0
    assert calls == []


def test_save_config_reports_saved_when_reload_fails(monkeypatch):
    config = _FakeConfig()
    log_events = []
    monkeypatch.setattr(
        "plugin_api.api_config.safe_log",
        lambda level, event_name, **fields: log_events.append(
            (level, event_name, fields)
        ),
    )

    class _Manager:
        async def reload(self, plugin_name):
            return False, "reload failed"

    plugin = SimpleNamespace()
    metadata = SimpleNamespace(name="astrbot_plugin_nitter_tweets", star_cls=plugin)
    plugin.context = SimpleNamespace(
        _star_manager=_Manager(), get_all_stars=lambda: [metadata]
    )
    host = _Host(config)
    host.plugin = plugin

    result = asyncio.run(
        host.save_config_and_reload({"changes": {"default_limit": "11"}})
    )

    assert result["success"] is True
    assert result["saved"] is True
    assert result["reloaded"] is False
    assert config.saved == 1
    assert log_events == [
        (
            "warning",
            "config_reload_failed",
            {"status": "saved", "error": "RuntimeError: reload failed"},
        )
    ]


def test_update_rejects_bad_number_and_option():
    config = _FakeConfig()
    host = _Host(config)
    bad_number = asyncio.run(
        host.update_config_item({"key": "cooldown_seconds", "value": "abc"})
    )
    assert bad_number["success"] is False
    bad_option = asyncio.run(
        host.update_config_item({"key": "media_quality", "value": "ultra"})
    )
    assert bad_option["success"] is False
    assert config.saved == 0


def test_update_bool_and_list():
    config = _FakeConfig()
    host = _Host(config)
    ok_bool = asyncio.run(
        host.update_config_item({"key": "filter_reposts_enabled", "value": False})
    )
    assert ok_bool["success"] is True and ok_bool["value"] is False
    ok_list = asyncio.run(
        host.update_config_item(
            {"key": "instances", "value": [" http://a:8080 ", "", "http://b:8080"]}
        )
    )
    assert ok_list["value"] == ["http://a:8080", "http://b:8080"]


def test_update_rejects_non_finite_number():
    config = _FakeConfig()
    host = _Host(config)
    result = asyncio.run(
        host.update_config_item({"key": "cooldown_seconds", "value": "inf"})
    )
    assert result["success"] is False
    assert config.saved == 0


def test_update_rejects_unknown_and_template_list():
    config = _FakeConfig()
    host = _Host(config)
    unknown = asyncio.run(host.update_config_item({"key": "nope", "value": 1}))
    assert unknown["success"] is False
    template = asyncio.run(
        host.update_config_item({"key": "tweet_groups", "value": []})
    )
    assert template["success"] is False
    assert "分组订阅管理" in template["error"]
    assert config.saved == 0


class _FakeProviderType:
    value = "chat_completion"


class _Provider:
    def __init__(self, pid, name, model="", ptype="openai_compatible"):
        self._meta = SimpleNamespace(
            id=pid, name=name, model=model, provider_type=ptype
        )

    def meta(self):
        return self._meta


def test_schema_items_carry_default():
    config = _FakeConfig()
    result = asyncio.run(_Host(config).build_config_schema())
    basic = next(g for g in result["groups"] if g["key"] == "basic")
    by_key = {i["key"]: i for i in basic["items"]}
    assert by_key["default_limit"]["default"] == _schema_default(
        "basic", "default_limit"
    )


def test_list_providers_handles_list_and_dict_shapes():
    providers_obj = SimpleNamespace(
        provider_manager=SimpleNamespace(
            get_all_providers=lambda: [
                _Provider(
                    "p1", "OpenAI 主力", model="gpt-4o", ptype=_FakeProviderType()
                ),
                _Provider("p1", "重复应去重"),
                _Provider("p2", "Gemini", ptype="gemini"),
            ]
        )
    )
    host = _Host(_FakeConfig())
    host.plugin = SimpleNamespace(context=providers_obj)
    result = asyncio.run(host.list_providers())
    ids = [p["id"] for p in result["providers"]]
    assert ids == ["p1", "p2"]
    assert result["providers"][0]["label"] == "OpenAI 主力 [p1]"
    assert result["providers"][0]["type"] == "chat_completion"

    dict_shape = SimpleNamespace(
        provider_manager=SimpleNamespace(
            get_all_providers=lambda: {"dk": SimpleNamespace(id="dk", name="字典形")}
        )
    )
    host2 = _Host(_FakeConfig())
    host2.plugin = SimpleNamespace(context=dict_shape)
    result2 = asyncio.run(host2.list_providers())
    assert [p["id"] for p in result2["providers"]] == ["dk"]


def _probe_tweet(status_id: str = "1") -> TweetItem:
    return TweetItem(
        text=f"tweet {status_id}",
        link=f"https://x.com/nasa/status/{status_id}",
        published="",
    )


def test_web_probe_all_rss_instances_is_serial_and_keeps_partial_failures():
    first = "https://rss-a.example"
    second = "https://rss-b.example"
    nitter = SimpleNamespace(
        instances=[first, second, first],
        fetch_tweets_from_instance=AsyncMock(
            side_effect=[
                (first, [_probe_tweet("1")]),
                RuntimeError("temporarily unavailable"),
            ]
        ),
        fetch_user_html=MagicMock(
            side_effect=[
                (first, [_probe_tweet("1")]),
                (second, [_probe_tweet("2")]),
            ]
        ),
    )
    plugin = SimpleNamespace(config={}, default_limit=5, nitter=nitter)
    api = NitterWebAPI(plugin)
    probe_instance = api._probe_instance_capabilities
    events = []

    async def track_probe(instance, **kwargs):
        events.append(("start", instance))
        await asyncio.sleep(0)
        result = await probe_instance(instance, **kwargs)
        events.append(("finish", instance))
        return result

    with patch.object(api, "_probe_instance_capabilities", side_effect=track_probe):
        result = asyncio.run(api.probe_mirror({"username": "nasa", "instance": ""}))

    assert result["success"] is True
    assert [item["instance"] for item in result["results"]] == [first, second]
    assert result["summary"] == {"total": 2, "succeeded": 1, "failed": 1}
    assert result["results"][0]["checks"]["rss_user"]["tweet_count"] == 1
    assert result["results"][1]["success"] is False
    assert events == [
        ("start", first),
        ("finish", first),
        ("start", second),
        ("finish", second),
    ]


def test_web_probe_all_instances_returns_all_failed_rows():
    nitter = SimpleNamespace(
        instances=["https://mirror-a.example"],
        fetch_tweets_from_instance=AsyncMock(side_effect=RuntimeError("rss")),
        fetch_user_html=MagicMock(side_effect=RuntimeError("html")),
    )
    plugin = SimpleNamespace(config={}, default_limit=5, nitter=nitter)

    result = asyncio.run(
        NitterWebAPI(plugin).probe_mirror({"username": "nasa", "instance": ""})
    )

    assert result["success"] is True
    assert result["summary"] == {"total": 1, "succeeded": 0, "failed": 1}
    assert result["results"][0]["success"] is False
    assert set(result["results"][0]["checks"]) == {"rss_user", "html_user"}
    nitter.fetch_tweets_from_instance.assert_awaited_once()
    nitter.fetch_user_html.assert_called_once()


def test_web_probe_requires_at_least_one_target():
    plugin = SimpleNamespace(
        config={},
        default_limit=5,
        nitter=SimpleNamespace(instances=["https://mirror.example"]),
    )
    res = asyncio.run(
        NitterWebAPI(plugin).probe_mirror({"instance": "https://mirror.example"})
    )
    assert res["success"] is False
    assert "请至少填写一项测试目标" in res["error"]


def test_web_probe_list_only():
    nitter = SimpleNamespace(
        instances=["https://mirror.example"],
        fetch_tweets_from_instance=AsyncMock(),
        fetch_user_html=MagicMock(),
        fetch_list=MagicMock(
            return_value=("https://mirror.example", [_probe_tweet("10")])
        ),
    )
    plugin = SimpleNamespace(config={}, default_limit=5, nitter=nitter)
    res = asyncio.run(
        NitterWebAPI(plugin).probe_mirror(
            {"list_id": "12345678", "instance": "https://mirror.example"}
        )
    )
    assert res["success"] is True
    assert res["results"][0]["success"] is True
    assert "list" in res["results"][0]["checks"]
    assert "rss_user" not in res["results"][0]["checks"]
    assert "html_user" not in res["results"][0]["checks"]
    nitter.fetch_list.assert_called_once_with(
        "12345678", 5, instance="https://mirror.example"
    )
    nitter.fetch_tweets_from_instance.assert_not_called()
    nitter.fetch_user_html.assert_not_called()


def test_web_probe_invalid_list_id_rejects():
    plugin = SimpleNamespace(
        config={},
        default_limit=5,
        nitter=SimpleNamespace(instances=["https://mirror.example"]),
    )
    res = asyncio.run(
        NitterWebAPI(plugin).probe_mirror(
            {"list_id": "not-digits", "instance": "https://mirror.example"}
        )
    )
    assert res["success"] is False
    assert "List ID 必须为纯数字" in res["error"]


def test_web_probe_all_requires_configured_instances_but_single_url_stays_compatible():
    plugin = SimpleNamespace(
        config={},
        default_limit=5,
        nitter=SimpleNamespace(instances=[]),
    )
    api = NitterWebAPI(plugin)

    empty = asyncio.run(api.probe_mirror({"username": "nasa"}))
    assert empty["success"] is False
    assert "未配置自建 Nitter 实例" in empty["error"]

    plugin.nitter.fetch_tweets_from_instance = AsyncMock(
        return_value=("https://single.example", [_probe_tweet("2")])
    )
    plugin.nitter.fetch_user_html = MagicMock(
        return_value=("https://single.example", [_probe_tweet("2")])
    )
    single = asyncio.run(
        api.probe_mirror({"username": "nasa", "instance": "https://single.example"})
    )
    assert single["success"] is True
    assert len(single["results"]) == 1
    assert single["results"][0]["instance"] == "https://single.example"
    assert single["results"][0]["success"] is True


def test_batch_and_preview_settings_round_trip_and_reject_invalid_values():
    config = _FakeConfig({"ai_translation": {"translate_prompt": "Custom {text}"}})
    api = _Host(config)
    changes = {
        "translate_batch_enabled": True,
        "translate_batch_size": 5,
        "translate_thinking_mode": "关闭思考",
        "link_preview_group_mode": "白名单",
        "link_preview_groups": ["123", "qq:GroupMessage:456"],
    }
    assert _schema_default("ai_translation", "translate_batch_enabled") is False
    assert _schema_default("ai_translation", "translate_batch_size") == 20
    assert _schema_default("basic", "link_preview_group_mode") == "不限制"
    assert asyncio.run(api.update_config_items({"changes": changes}))["success"]
    assert config["ai_translation"]["translate_prompt"] == "Custom {text}"
    for key, value in changes.items():
        assert (
            config["basic" if key.startswith("link_") else "ai_translation"][key]
            == value
        )
    for key, value in [
        ("translate_batch_size", True),
        ("translate_batch_size", 101),
        ("translate_batch_max_tokens", 8000),
        ("translate_max_chars", 2000),
        ("translate_thinking_mode", "unknown"),
        ("link_preview_group_mode", "bad"),
    ]:
        assert not asyncio.run(
            api.update_config_items(
                {"changes": {"translate_batch_enabled": False, key: value}}
            )
        )["success"]
        assert config["ai_translation"]["translate_batch_enabled"] is True


# Dashboard 路由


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
async def test_target_sessions_returns_only_selectable_umos_and_names(
    dashboard, tmp_path
):
    from astrbot.core.db.sqlite import SQLiteDatabase

    api, client = dashboard
    path = PREFIX + "targets/sessions"
    unavailable = await (await client.get(path)).get_json()
    assert not unavailable["success"] and "已知会话" in unavailable["error"]
    db = SQLiteDatabase(str(tmp_path / "sessions.db"))
    api.plugin.context = SimpleNamespace(get_db=lambda: db)
    try:
        await db.initialize()
        assert (await (await client.get(path)).get_json())["sessions"] == []
        group = "bot:GroupMessage:123"
        private = "other:FriendMessage:room:server"
        await db.upsert_umo_alias(group, "owner", "航天群", "工作群")
        await db.upsert_umo_sender(group, "sender", "敏感昵称")
        await db.upsert_umo_sender(private, "sender", "敏感昵称")
        for invalid in ("bad", "bot:OtherMessage:123", "bot:GroupMessage:"):
            await db.upsert_umo_alias(invalid, "owner", "无效", None)
        result = await (await client.get(path)).get_json()
        assert result["success"]
        assert sorted(result["sessions"], key=lambda row: row["umo"]) == [
            {"umo": group, "alias": "工作群", "name": "航天群"},
            {"umo": private, "alias": "", "name": ""},
        ]
    finally:
        await db.engine.dispose()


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
