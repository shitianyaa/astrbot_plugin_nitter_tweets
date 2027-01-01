"""配置结构、默认值与订阅分组的解析契约。"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

import config as config_api
import config.compat as compat
import config.groups as groups
from config import (
    CONFIG_VERSION_KEY,
    CURRENT_CONFIG_VERSION,
    migrate_plugin_config,
    resolve_tweet_group_type,
)
from config.subscriptions import (
    apply_subscription_change,
    ensure_default_import_group,
)
from main import NitterTweetsPlugin
from media_support.client import NitterClient
from media_support.html_backend.service import HtmlBackendConfig
from media_support.nitter import NitterService
from scheduler.config import (
    GROUP_TYPE_BLOGGER,
    GROUP_TYPE_LIST,
    SchedulerConfigReader,
)
from shared.utils import DEFAULT_INSTANCES

# 配置结构、默认值和订阅解析

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "_conf_schema.json"


def test_compat_exports_the_public_config_api():
    assert set(compat.__all__) == set(config_api.__all__)
    for name in config_api.__all__:
        assert getattr(compat, name) is getattr(config_api, name)


def test_retired_reader_keys_are_unmapped_but_platform_id_still_round_trips():
    retired = {
        "send_target_interval",
        "send_user_interval",
        "manual_send_interval",
        "request_timeout",
        "media_timeout",
        "html_request_timeout",
        "search_cooldown_seconds",
        "search_default_limit",
        "translate_system_prompt",
        "translate_prompt_template",
        "merge_scheduled_updates",
    }
    assert retired.isdisjoint(config_api.CONFIG_GROUP_BY_KEY)
    config = {}
    config_api.config_set(config, "platform_id", "example")
    assert config == {"basic": {"platform_id": "example"}}
    assert config_api.config_get(config, "platform_id") == "example"


@pytest.mark.parametrize("key", ["download_media", "download_images"])
def test_image_delivery_ignores_retired_download_flags(key):
    config = {key: False}
    assert config_api.resolve_send_image_attachments(config) is True
    config["media"] = {"send_image_attachments": "off"}
    assert config_api.resolve_send_image_attachments(config) is False


@pytest.mark.parametrize(
    ("value", "expected"), [(None, 2), (-1, 0), (0, 0), ("7", 7), (21, 20)]
)
def test_merge_threshold_ignores_retired_switch_and_clamps(value, expected):
    config = {
        "merge_scheduled_updates": True,
        "push": {"merge_scheduled_updates": True},
    }
    assert config_api.configured_merge_tweet_threshold(config) == 2
    config["push"]["merge_tweet_threshold"] = value
    assert config_api.configured_merge_tweet_threshold(config) == expected


def test_media_limit_default_is_declared_in_media_group():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    field = schema["media"]["items"]["max_media_per_tweet"]
    assert field["default"] == 0
    assert "订阅推送" in field["hint"]
    assert "不限" in field["hint"]
    size_field = schema["media"]["items"]["media_max_size_mb"]
    assert size_field["default"] == 25.0
    assert "0–200" in size_field["hint"]
    assert "不限" in size_field["hint"]


def test_media_content_modes_preserve_legacy_values_and_survive_repeat_migration():
    modes = compat.MEDIA_ONLY_MODES
    for old, expected in (
        (False, modes[0]),
        (True, modes[1]),
        (modes[2], modes[2]),
        (f" \t{modes[1]}\n", modes[1]),
        (f" \t{modes[2]}\n", modes[2]),
    ):
        config = {
            "push": {
                "tweet_groups": [{"group_id": "media", "media_only_enabled": old}]
            },
            CONFIG_VERSION_KEY: CURRENT_CONFIG_VERSION,
        }
        assert migrate_plugin_config(config)
        assert config["push"]["tweet_groups"][0]["media_only_enabled"] == expected
        assert migrate_plugin_config(config) is False
        group = SchedulerConfigReader(config, None).schedule_groups()[0]
        assert group.media_only_mode == expected
        assert group.media_only_enabled == (expected != modes[0])
        assert group.hide_media_text == (expected == modes[2])


def test_media_content_mode_dropdown_matches_all_group_templates():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    templates = schema["push"]["items"]["tweet_groups"]["templates"]
    for template in templates.values():
        field = template["items"]["media_only_enabled"]
        assert field["type"] == "string"
        assert field["options"] == list(compat.MEDIA_ONLY_MODES)
        assert field["default"] == compat.MEDIA_ONLY_MODES[0]


def test_legacy_media_bool_survives_host_schema_upgrade(tmp_path):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    from config import config_get

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "push": {
                    "tweet_groups": [{"group_id": "media", "media_only_enabled": True}]
                },
            }
        ),
        encoding="utf-8",
    )
    config = AstrBotConfig(
        str(path), schema=json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    )
    assert config_get(config, "tweet_groups")[0]["media_only_enabled"] is True
    migrate_plugin_config(config)
    assert (
        config_get(config, "tweet_groups")[0]["media_only_enabled"]
        == compat.MEDIA_ONLY_MODES[1]
    )
    assert (
        json.loads(path.read_text(encoding="utf-8-sig"))["push"]["tweet_groups"][0][
            "media_only_enabled"
        ]
        == compat.MEDIA_ONLY_MODES[1]
    )


def test_pure_media_never_falls_back_to_full_content_when_media_disabled():
    from scheduler.runner_prepare import SchedulerPrepareMixin

    group = SchedulerConfigReader(
        {
            "send_image_attachments": False,
            "send_video_attachments": False,
            "tweet_groups": [
                {"group_id": "pure", "media_only_enabled": compat.MEDIA_ONLY_MODES[2]}
            ],
        },
        None,
    ).schedule_groups()[0]
    assert SchedulerPrepareMixin._media_only_effective(None, group) is True


def test_schema_only_exposes_current_sections_and_one_hidden_version():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    sections = {"basic", "push", "media", "ai_translation"}
    assert CONFIG_VERSION_KEY == "_config_version" and CURRENT_CONFIG_VERSION == 1
    # An exact allowlist excludes schedule, flat subscriptions and all nine markers.
    assert set(schema) == sections | {CONFIG_VERSION_KEY}
    assert all(not schema[key].get("invisible") for key in sections)
    version = schema[CONFIG_VERSION_KEY]
    assert version == {
        "description": "配置结构版本",
        "type": "int",
        "default": 0,
        "invisible": True,
        "hint": "内部配置迁移版本号，请勿手动修改。",
    }
    assert type(version["default"]) is int
    assert schema["push"]["items"]["target_blocked_users"]["invisible"] is True


GROUP_SOURCES = {
    "blogger": "watch_users",
    "list": "watch_lists",
}


def test_group_templates_share_field_order_and_complete_definitions():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    templates = schema["push"]["items"]["tweet_groups"]["templates"]
    assert templates.keys() == GROUP_SOURCES.keys()
    baseline = templates["blogger"]["items"]
    hidden = {
        "group_id",
        "group_type",
        "aliases",
        "daily_check_enabled",
        "_baseline_reset_token",
    }
    for kind, source in GROUP_SOURCES.items():
        items = templates[kind]["items"]
        assert items["push_targets"]["type"] == "list"
        assert items["push_targets"]["_special"] == "umo"
        assert {"send_target_interval", "send_user_interval"}.isdisjoint(items)
        assert set(items) & set(GROUP_SOURCES.values()) == {source}
        assert ("filter_sensitive_enabled" in items) == (kind == "blogger")
        assert {
            key for key, field in items.items() if field.get("invisible") is True
        } == hidden
        assert items["daily_check_enabled"]["type"] == "bool"
        assert items["daily_check_enabled"]["default"] is True
        assert items["group_type"]["default"] == kind
        expected_order = [
            source if key == "watch_users" else key
            for key in baseline
            if kind == "blogger" or key != "filter_sensitive_enabled"
        ]
        assert list(items) == expected_order
        for key, field in items.items():
            if key == source or key == "filter_sensitive_enabled":
                continue
            expected = dict(baseline[key])
            if key == "group_type":
                expected["default"] = kind
            # JSON distinguishes boolean and numeric defaults, unlike dict equality.
            assert json.dumps(field, sort_keys=True) == json.dumps(
                expected, sort_keys=True
            ), (kind, key)
    preview_groups = schema["basic"]["items"]["link_preview_groups"]
    assert preview_groups["type"] == "list"
    assert preview_groups["_special"] == "umo"


@pytest.mark.parametrize("kind", GROUP_SOURCES)
def test_new_template_defaults_and_missing_stored_fields_are_distinct(kind):
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    items = schema["push"]["items"]["tweet_groups"]["templates"][kind]["items"]
    defaults = {key: field["default"] for key, field in items.items()}
    assert defaults["enabled"] is False
    assert defaults["max_tweets_per_check"] == 20
    assert defaults["daily_check_enabled"] is True
    assert defaults["daily_check_times"] == []
    assert "interval_check_enabled" not in defaults
    reader = SchedulerConfigReader({}, None)
    new = reader.parse_schedule_group(defaults, 1)
    old = reader.parse_schedule_group({"group_type": kind}, 2)
    assert new.enabled is False and old.enabled is True
    assert new.max_tweets_per_check == 20 and old.max_tweets_per_check == 0
    assert new.daily_check_enabled is old.daily_check_enabled is False
    for key, value in {
        "check_interval_minutes": 30,
        "notify_no_updates": False,
        "translate_enabled": False,
        "filter_reposts_enabled": True,
        "filter_plain_text_enabled": False,
        "omit_status_url": True,
        "hide_original_when_translated": False,
    }.items():
        assert defaults[key] == getattr(new, key) == getattr(old, key) == value


def test_reader_construction_and_lookups_never_repair_or_save_config(make_config):
    config = make_config(
        push={
            "tweet_groups": [
                {
                    "name": "默认分组",
                    "watch_users": ["@NASA", "nasa"],
                    "media_only_enabled": True,
                    "check_on_startup": True,
                    "daily_check_times": ["09:00", "bad"],
                    "daily_check_enabled": "false",
                },
                {
                    "group_id": "tags",
                    "__template_key": "blogger",
                    "watch_queries": [{"q": "space", "type": "tag"}],
                },
                {"group_id": "lists", "watch_lists": ["123"], "aliases": ["News"]},
            ]
        }
    )
    before = deepcopy(dict(config))
    reader = SchedulerConfigReader(config, None)
    assert config == before
    groups = reader.schedule_groups()
    assert [g.group_type for g in groups] == ["blogger", "list"]
    assert reader.schedule_group("tags") is None
    assert config == before
    for identifier, group in zip(("default", "News"), groups, strict=True):
        assert reader.schedule_group(identifier) == group
        assert config == before
    assert config.save_calls == 0


@pytest.mark.parametrize(
    "legacy",
    [
        {"group_type": "tag", "watch_users": ["alice"]},
        {"__template_key": " TAG ", "group_type": "blogger", "watch_users": ["bob"]},
        {"watch_queries": ["#space"]},
        {"watch_queries": []},
        {"group_type": "search", "watch_lists": ["123"]},
    ],
)
def test_retired_groups_stay_inert_without_config_writes(make_config, legacy):
    raw = dict(
        legacy,
        enabled=True,
        scheduled_fetch_limit=20,
        push_targets=["telegram:FriendMessage:1"],
    )
    config = make_config(
        _config_version=CURRENT_CONFIG_VERSION, push={"tweet_groups": [raw]}
    )
    before = deepcopy(dict(config))
    assert not migrate_plugin_config(config)
    assert not SchedulerConfigReader(config, None).schedule_groups()
    assert config == before and config.save_calls == 0


@pytest.mark.parametrize("version", [0, 1])
def test_migration_repairs_duplicate_ids_and_structure_only_once(
    make_config, monkeypatch, version
):
    warnings = []
    monkeypatch.setattr("shared.observability.logger.warning", warnings.append)
    mixed = {"watch_users": ["a"], "watch_queries": ["#b"], "watch_lists": ["123"]}
    config = make_config(
        _config_version=version,
        push={
            "tweet_groups": [
                {"name": "group_1", "watch_lists": ["123"]},
                {
                    "group_id": "Kept",
                    "enabled": True,
                    "group_type": " LIST ",
                    "__template_key": "blogger",
                    **mixed,
                },
                {
                    "group_id": "kept",
                    "name": "recovered",
                    "watch_users": ["bob"],
                    "enabled": True,
                    "media_only_enabled": True,
                },
                {"group_id": "group_1", "send_user_interval": 9, "watch_users": ["a"]},
                {"group_id": "global"},
                {"group_id": "default", "enabled": True},
                "invalid",
            ]
        },
    )
    assert migrate_plugin_config(config)
    groups = config["push"]["tweet_groups"]
    assert [g["group_id"] for g in groups[:-1]] == [
        "group_2",
        "Kept",
        "recovered",
        "group_1",
        "global",
        "group_3",
    ]
    assert groups[-1] == "invalid"
    assert groups[0]["group_type"] == groups[0]["__template_key"] == "list"
    assert groups[1]["group_type"] == groups[1]["__template_key"] == "list"
    assert all(groups[1][key] == value for key, value in mixed.items())
    assert groups[2]["media_only_enabled"] == compat.MEDIA_ONLY_MODES[1]
    assert groups[2]["enabled"] is False
    assert groups[5]["enabled"] is False
    conflicts = [message for message in warnings if "重复分组 ID" in message]
    assert len(conflicts) == 2
    assert all("默认停用" in message for message in conflicts)
    assert "send_user_interval" not in groups[3]
    parsed = SchedulerConfigReader(config, None).schedule_groups()
    assert len(parsed) == 6
    assert parsed[1].enabled and parsed[1].list_ids == ["123"]
    assert parsed[2].enabled is False and parsed[2].users == ["bob"]
    assert parsed[5].enabled is False
    assert migrate_plugin_config(config) is False
    assert config["push"]["tweet_groups"] is groups
    assert config.save_calls == 1


# 允许不入映射的 schema 分组键。tweet_groups 由「分组订阅管理」专用路径读写，
# 但当前仍保留 push 分组映射供面板展示，因此初始为空集合；出现新的例外时在此
# 如实登记。
_UNMAPPED_ALLOWED: frozenset[str] = frozenset()


def _schema_object_group_item_groups() -> dict[str, str]:
    """返回 schema 中 type=object 分组的 {item_key: group_key}。"""
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    item_groups: dict[str, str] = {}
    for group_key, group_schema in schema.items():
        if not isinstance(group_schema, dict):
            continue
        if group_schema.get("type") != "object":
            continue
        for item_key in group_schema.get("items", {}):
            item_groups[item_key] = group_key
    return item_groups


def test_every_schema_group_item_key_is_mapped():
    item_groups = _schema_object_group_item_groups()
    assert item_groups, "未能从 _conf_schema.json 解析出 object 分组的 items"

    unmapped = set(item_groups) - set(compat.CONFIG_GROUP_BY_KEY)
    assert unmapped == _UNMAPPED_ALLOWED, (
        "以下 _conf_schema.json 分组键缺少 CONFIG_GROUP_BY_KEY 映射，"
        f"保存后面板会显示旧值: {sorted(unmapped - _UNMAPPED_ALLOWED)}；"
        f"例外清单中已失效的键: {sorted(_UNMAPPED_ALLOWED - unmapped)}"
    )

    mismatched = {
        key: (group, compat.CONFIG_GROUP_BY_KEY.get(key))
        for key, group in item_groups.items()
        if compat.CONFIG_GROUP_BY_KEY.get(key) not in (None, group)
    }
    assert not mismatched, (
        "以下键的 CONFIG_GROUP_BY_KEY 分组与 schema 声明分组不一致，"
        f"单键更新会写错分组: {mismatched}"
    )


def test_retired_configuration_is_removed_without_losing_other_config():
    keys = (
        "brief_log_enabled",
        "concurrent_fetch_enabled",
        "fetch_concurrency",
        "concurrent_prepare_enabled",
        "prepare_concurrency",
    )
    for version in (0, CURRENT_CONFIG_VERSION):
        old = dict(zip(keys, (False, True, 8, True, 8)))
        config = {
            **old,
            "performance": {
                key: value for key, value in old.items() if key != "brief_log_enabled"
            },
            "logging": {"brief_log_enabled": False},
            "basic": {"instances": ["http://nitter:8080"]},
            "push": {
                "tweet_groups": [{"group_id": "kept", "watch_users": ["NASA"], **old}]
            },
            CONFIG_VERSION_KEY: version,
        }
        assert migrate_plugin_config(config)
        assert not (set(keys) & config.keys())
        assert config["performance"] == {}
        assert config["logging"] == {}
        assert config["basic"]["instances"] == ["http://nitter:8080"]
        group = config["push"]["tweet_groups"][0]
        assert group["group_id"] == "kept" and group["watch_users"] == ["NASA"]
        assert not set(keys) & group.keys()
        assert config[CONFIG_VERSION_KEY] == CURRENT_CONFIG_VERSION
        assert not migrate_plugin_config(config)


def test_code_defaults_are_empty_for_self_hosted_only():
    assert DEFAULT_INSTANCES == []
    assert HtmlBackendConfig().instances == []


def test_deleted_instance_fields_are_not_migrated_or_removed():
    config = {
        "basic": {
            "instances": ["http://nitter:8080"],
            "search_instances": ["http://old-search:8080"],
            "blogger_html_instances": ["http://old-user:8080"],
        }
    }
    before = json.loads(json.dumps(config))

    migrate_plugin_config(config)

    assert config["basic"] == before["basic"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("   ", ""),
        ("https://api.example.org/", "https://api.example.org"),
        (" http://fxembed:8787/api/ ", "http://fxembed:8787/api"),
        ("https://[::1]:8080/Key%2FAb/api///", "https://[::1]:8080/Key%2FAb/api"),
    ],
)
def test_fx_base_url_preserves_prefix_without_writing_config(
    make_config, raw, expected
):
    config = make_config(
        _config_version=CURRENT_CONFIG_VERSION, basic={"fxtwitter_base_url": raw}
    )
    before = deepcopy(dict(config))
    assert config_api.normalize_fxtwitter_base_url(raw) == expected
    client = NitterClient(config).fxtwitter
    assert client.base_url == (expected or config_api.DEFAULT_FXTWITTER_BASE_URL)
    assert config == before and config.save_calls == 0


def test_schema_exposes_only_instances():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    basic = schema["basic"]["items"]
    assert basic["instances"]["default"] == []
    assert basic["fxtwitter_base_url"]["default"] == ""
    for key in (
        "storage_backend",
        "search_instances",
        "blogger_html_instances",
        "concurrent_fetch_instances",
        "user_html_fallback",
        "search_cooldown_seconds",
        "search_default_limit",
        "html_request_timeout",
    ):
        assert key not in basic
    assert basic["filter_reposts_enabled"]["default"] is True
    assert basic["filter_reposts_enabled"]["description"] == "手动查询过滤转推"


def test_startup_only_cleans_retired_user_agents_from_raw_config(make_config):
    intervals = {
        "send_target_interval": 3,
        "send_user_interval": 4,
        "manual_send_interval": 5,
    }
    config = make_config(
        _config_version=CURRENT_CONFIG_VERSION,
        basic={"request_timeout": 21},
        push=intervals,
        media={"media_timeout": 35},
        ai_translation={"translate_batch_size": 9},
        request_timeout=21,
        media_timeout=35,
        **intervals,
    )
    # 绕过宿主的 Schema 清理时，废弃的调参值也不应触发插件写回。
    before = deepcopy(dict(config))
    assert not migrate_plugin_config(config)
    assert config == before and config.save_calls == 0

    config["basic"]["user_agent"] = "legacy-rss"
    config["media"]["media_user_agent"] = "legacy-media"
    config.update(
        user_agent="legacy-top-level-rss", media_user_agent="legacy-top-level-media"
    )
    assert migrate_plugin_config(config)
    assert config == before
    assert not migrate_plugin_config(config)
    assert config.save_calls == 1


def test_unified_service_uses_instances_for_rss_and_html():
    service = NitterService(
        {
            "instances": ["http://nitter:8080"],
            "filter_reposts_enabled": "off",
            "request_timeout": 31,
            "html_max_pages": "4",
        }
    )

    assert service.instances == ["http://nitter:8080"]
    assert service.html.config.instances == service.instances
    assert (
        service.timeout
        == service.html.config.timeout
        == service.fxtwitter.timeout
        == 12.0
    )
    assert service.html.config.filter_reposts is False
    assert service.html.config.max_pages == 4
    assert callable(service.html.log.debug_emit)


def test_legacy_instances_are_diagnostic_only():
    client = NitterClient(
        {
            "basic": {
                "instances": [],
                "blogger_html_instances": ["http://old-user:8080"],
            },
            "performance": {
                "concurrent_fetch_instances": ["http://old-concurrent:8080"],
            },
        }
    )

    assert client.instances == []
    assert client.ignored_legacy_instances == {
        "blogger_html_instances": ["http://old-user:8080"],
        "concurrent_fetch_instances": ["http://old-concurrent:8080"],
    }


def test_instance_log_label_omits_path_and_query():
    label = NitterTweetsPlugin._instance_log_label("http://nitter:8080/private?q=1")
    same_origin = NitterTweetsPlugin._instance_log_label(
        "http://nitter:8080/other?token=secret"
    )
    assert label.startswith("实例#")
    assert label == same_origin
    assert "nitter" not in label
    assert "8080" not in label
    assert "private" not in label
    for address in ("", "http://nitter:badport", "http://nitter:99999"):
        assert NitterTweetsPlugin._instance_log_label(address) == "<invalid>"


class _DummyConfig(dict):
    def save_config(self):
        return None


def test_host_drops_flat_subscriptions_without_changing_existing_groups(tmp_path):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "config.json"
    group = {
        "group_id": "default",
        "group_type": "tag",
        "__template_key": "tag",
        "watch_queries": ["#space"],
        "push_targets": ["telegram:FriendMessage:2"],
        "daily_check_enabled": True,
    }
    stored = {
        "watch_users": ["NASA"],
        "push_targets": ["telegram:FriendMessage:1"],
        "push": {"tweet_groups": [group]},
    }
    path.write_text(json.dumps(stored), encoding="utf-8")
    config = AstrBotConfig(str(path), schema=schema)
    assert not {"watch_users", "push_targets"} & config.keys()
    assert migrate_plugin_config(config)
    reloaded = AstrBotConfig(str(path), schema=schema)
    assert not migrate_plugin_config(reloaded)
    assert reloaded["push"]["tweet_groups"] == [group]


def test_group_send_intervals_ignore_legacy_global_and_per_group_settings(make_config):
    old = {"send_target_interval": 0.5, "send_user_interval": 8.0}
    config = make_config(
        push={
            **old,
            "tweet_groups": [{"group_id": "g", "watch_users": ["NASA"], **old}],
        },
        **old,
    )
    before = deepcopy(dict(config))
    reader = SchedulerConfigReader(config, context=None)
    (group,) = reader.schedule_groups()
    for parsed in (reader.global_group(), group):
        assert (parsed.send_target_interval, parsed.send_user_interval) == (1.5, 2.0)
    assert config == before and config.save_calls == 0


def test_group_sensitive_filter_is_blogger_only():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    templates = schema["push"]["items"]["tweet_groups"]["templates"]
    reader = SchedulerConfigReader(_DummyConfig({"tweet_groups": []}), context=None)
    assert "filter_sensitive_enabled" not in templates[GROUP_TYPE_LIST]["items"]
    field = templates[GROUP_TYPE_BLOGGER]["items"]["filter_sensitive_enabled"]
    assert field["default"] is False
    assert field["type"] == "bool"

    for group_type, value, expected in (
        (GROUP_TYPE_BLOGGER, None, False),
        (GROUP_TYPE_BLOGGER, True, True),
        (GROUP_TYPE_BLOGGER, False, False),
        (GROUP_TYPE_BLOGGER, "false", False),
        (GROUP_TYPE_LIST, True, False),
    ):
        raw = {"group_id": "sensitive", "group_type": group_type}
        if value is not None:
            raw["filter_sensitive_enabled"] = value
        group = reader.parse_schedule_group(raw, index=1, log_invalid_targets=False)
        assert group is not None
        assert group.group_type == group_type
        assert group.filter_sensitive_enabled is expected
    assert (
        reader.global_group(log_invalid_targets=False).filter_sensitive_enabled is False
    )


def test_group_repost_filter_defaults_true_and_accepts_explicit_false():
    reader = SchedulerConfigReader(_DummyConfig({"tweet_groups": []}), context=None)
    group_inputs = (
        (GROUP_TYPE_BLOGGER, {"watch_users": ["NASA"]}),
        (GROUP_TYPE_LIST, {"watch_lists": ["12345"]}),
    )

    for index, (group_type, subscriptions) in enumerate(group_inputs, 1):
        base = {
            "name": f"group-{index}",
            "group_id": f"group_{index}",
            "group_type": group_type,
            "push_targets": [],
            **subscriptions,
        }
        default_group = reader.parse_schedule_group(
            base,
            index=index,
            log_invalid_targets=False,
        )
        disabled_group = reader.parse_schedule_group(
            {**base, "filter_reposts_enabled": False},
            index=index,
            log_invalid_targets=False,
        )

        assert default_group is not None
        assert default_group.filter_reposts_enabled is True
        assert disabled_group is not None
        assert disabled_group.filter_reposts_enabled is False

    assert reader.global_group(log_invalid_targets=False).filter_reposts_enabled is True


def test_removed_tuning_and_group_overrides_are_cleaned_idempotently(tmp_path):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    from config import config_get
    from media_support.client import NitterClient

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "basic": {
                    "retry_attempts": 5,
                    "retry_delay_seconds": 0,
                    "html_min_interval": 0,
                },
                "push": {
                    "tweet_groups": [
                        {
                            "group_id": "g",
                            "check_on_startup": True,
                            "notify_no_updates": True,
                            "check_interval_minutes": 1,
                            "send_target_interval": 5,
                            "send_user_interval": 6,
                            "max_tweets_per_check": 7,
                            "_baseline_reset_token": "persisted-request",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    config = AstrBotConfig(
        str(path), schema=json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    )
    migrate_plugin_config(config)
    removed_basic = {"retry_attempts", "retry_delay_seconds", "html_min_interval"}
    assert not removed_basic & config["basic"].keys()
    assert (
        not removed_basic
        & json.loads(path.read_text(encoding="utf-8-sig"))["basic"].keys()
    )
    group = config_get(config, "tweet_groups")[0]
    assert group["check_interval_minutes"] == 1
    assert group["notify_no_updates"] is True
    assert group["max_tweets_per_check"] == 7
    assert group["_baseline_reset_token"] == "persisted-request"
    assert (
        not {
            "check_on_startup",
            "interval_check_enabled",
            "send_target_interval",
            "send_user_interval",
        }
        & group.keys()
    )
    before = json.loads(json.dumps(config))
    assert not migrate_plugin_config(config)
    assert config == before
    client = NitterClient(config)
    assert (client.retry_attempts, client.retry_delay_seconds) == (2, 5.0)


@pytest.mark.parametrize(
    "writable", [True, False], ids=["save-raises", "no-save-method"]
)
def test_explicit_repairs_roll_back_nested_and_flat_config(
    make_config, make_scheduler, writable
):
    groups = [
        {"group_id": "default", "watch_users": ["@NASA", "nasa", "bad name"]},
        {
            "group_id": "tags",
            "group_type": "tag",
            "watch_queries": [{"q": "news", "type": "tag"}],
        },
    ]
    data = {
        "tweet_groups": groups,
        "push": {"tweet_groups": groups, "merge_tweet_threshold": 3},
    }
    config = make_config(data, save_error=OSError("disk full")) if writable else data
    reader = SchedulerConfigReader(config, None)
    before = deepcopy(dict(config))
    scheduler = make_scheduler(config=config, config_reader=reader)
    info = scheduler.deduplicate_watch_users()
    assert info.changed and not info.saved
    assert info.save_error == (
        "disk full" if writable else "当前配置对象不支持 save_config()"
    )
    assert config == before
    assert config["push"]["tweet_groups"] is config["tweet_groups"] is groups
    if writable:
        assert config.save_calls == 1 and config.saved == 0


def test_retired_retry_values_are_ignored_without_migration():
    client = NitterClient(
        {
            "instances": ["https://a.example"],
            "retry_attempts": 4,
            "retry_delay_seconds": 1.5,
        }
    )
    assert (client.retry_attempts, client.retry_delay_seconds) == (2, 5.0)


def test_link_preview_source_schema_and_migration():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    key = "link_preview_preferred_source"
    item = schema["basic"]["items"][key]
    assert item["default"] == "FxTwitter"
    assert item["options"] == ["FxTwitter", "VxTwitter"]
    config = {"basic": {key: "VxTwitter"}}
    assert migrate_plugin_config(config)
    assert config["basic"][key] == "VxTwitter"
    assert compat.config_get(config, key) == "VxTwitter"


def test_subscription_import_only_disables_new_default_group():
    config = {"push": {"tweet_groups": []}}
    reader = SchedulerConfigReader(config, None)
    assert not ensure_default_import_group(config, reader).enabled
    config["push"]["tweet_groups"][0]["enabled"] = True
    assert ensure_default_import_group(config, reader).enabled

    legacy = {"group_id": "default", "__template_key": "tag"}
    config["push"]["tweet_groups"] = [legacy.copy()]
    with pytest.raises(RuntimeError, match="默认分组 ID"):
        ensure_default_import_group(config, reader)
    assert config["push"]["tweet_groups"] == [legacy]


# 分组类型推断


_USERS = {"watch_users": ["alice"]}
_LISTS = {"watch_lists": ["123"]}


@pytest.mark.parametrize(
    "raw_type,template,subscriptions,expected",
    [
        ("blogger", "list", _LISTS, "blogger"),
        ("user", "list", _LISTS, "blogger"),
        (" USERS ", "list", _USERS | _LISTS, "blogger"),
        (" LISTS ", "blogger", _USERS, "list"),
        (None, "list", _USERS, "blogger"),
        (None, "list", {}, "list"),
        ("unknown", "group", _LISTS, "list"),
        (None, "unknown", _USERS | _LISTS, "blogger"),
        (None, None, {}, "blogger"),
    ],
)
def test_group_type_before_migration(raw_type, template, subscriptions, expected):
    group = deepcopy(subscriptions)
    if raw_type is not None:
        group["group_type"] = raw_type
    if template is not None:
        group["__template_key"] = template
    before = deepcopy(group)
    assert resolve_tweet_group_type(group) == expected
    assert compat.resolve_tweet_group_template_key(group) == expected
    assert (
        SchedulerConfigReader({}, None).parse_schedule_group(group, 1).group_type
        == expected
    )
    assert group == before

    groups._ensure_tweet_group_template_key(group)
    assert group["group_type"] == group["__template_key"] == expected
    assert all(group[key] == value for key, value in subscriptions.items())


@pytest.mark.parametrize(
    "empty,explicit,expected,value,account",
    [
        (None, "list", "blogger", "alice", "alice"),
        ("  ", "blogger", "list", ["123"], "list:123"),
        ([], "list", "blogger", ["alice"], "alice"),
        ([None, "", " \t"], "blogger", "list", [None, " ", "123"], "list:123"),
    ],
)
def test_group_type_ignores_empty_entries(empty, explicit, expected, value, account):
    group = dict.fromkeys(GROUP_SOURCES.values(), empty)
    group.update(group_type=explicit, __template_key="blogger")
    assert resolve_tweet_group_type(group) == explicit
    group[GROUP_SOURCES[expected]] = value
    assert resolve_tweet_group_type(group) == explicit

    group["group_type"] = ""
    assert resolve_tweet_group_type(group) == expected
    parsed = SchedulerConfigReader({}, None).parse_schedule_group(group, 1)
    assert parsed.group_type == expected
    assert parsed.account_keys == [account]
    assert group["group_type"] == ""


def test_mixed_legacy_edit_keeps_type_and_inactive_sources(make_config):
    raw = {
        "group_id": "mixed",
        "group_type": "blogger",
        "__template_key": "blogger",
        "watch_users": ["alice"],
        "watch_queries": ["#old"],
        "push_targets": ["telegram:FriendMessage:1"],
    }
    config = make_config(push={"tweet_groups": [deepcopy(raw)]})
    reader = SchedulerConfigReader(config, None)
    group = reader.schedule_group("mixed")
    assert group.is_blogger_group
    change = apply_subscription_change(config, reader, group, ["alice"], delete=True)
    assert change.saved and change.total_after == 0
    reloaded = reader.schedule_group("mixed")
    assert reloaded.is_blogger_group and reloaded.account_keys == []
    assert config["push"]["tweet_groups"][0]["watch_queries"] == raw["watch_queries"]


def test_numeric_target_requires_ascii_digits():
    reader = SchedulerConfigReader({}, None)
    assert reader.parse_target_to_umo("²", "aiocqhttp") is None
    assert (
        reader.parse_target_to_umo("12345", "aiocqhttp")
        == "aiocqhttp:GroupMessage:12345"
    )
