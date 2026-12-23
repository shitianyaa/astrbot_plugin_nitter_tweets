"""Configuration schema, migration, defaults, and subscription parsing contracts."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest
from pathlib import Path

import config.compat as compat
from config.compat import (
    LEGACY_CONFIG_MIGRATION_KEY,
    MAX_VIDEO_DURATION_GROUP_MIGRATION_KEY,
    TARGET_BLOCKED_USERS_LIST_MIGRATION_KEY,
    migrate_legacy_grouped_config,
)
from config.subscriptions import ensure_default_import_group, set_import_group_queries
from main import NitterTweetsPlugin
from media_support.client import NitterClient
from media_support.html_backend.service import HtmlBackendConfig
from media_support.nitter import NitterService
from scheduler.config import (
    GROUP_TYPE_BLOGGER,
    GROUP_TYPE_LIST,
    GROUP_TYPE_TAG,
    SchedulerConfigReader,
)
from scheduler.runner import NitterTweetScheduler
from shared.utils import DEFAULT_INSTANCES

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "_conf_schema.json"


def test_media_limit_default_is_declared_in_media_group():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    field = schema["media"]["items"]["max_media_per_tweet"]
    assert field["default"] == 0
    assert "订阅推送" in field["hint"]
    assert "不限" in field["hint"]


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
            "tweet_groups": [{"group_id": "media", "media_only_enabled": old}],
            LEGACY_CONFIG_MIGRATION_KEY: True,
        }
        migrate_legacy_grouped_config(config)
        assert config["tweet_groups"][0]["media_only_enabled"] == expected
        assert migrate_legacy_grouped_config(config) is False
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
                LEGACY_CONFIG_MIGRATION_KEY: True,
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
    migrate_legacy_grouped_config(config)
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


def _migration_keys() -> set[str]:
    return {
        value
        for name, value in vars(compat).items()
        if name.endswith("MIGRATION_KEY") and isinstance(value, str)
    }


def test_every_migration_marker_is_declared_invisible():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    keys = _migration_keys()
    # Guard the guard: a renamed constant suffix would silently empty this set.
    assert len(keys) >= 7

    missing = sorted(key for key in keys if key not in schema)
    assert not missing, f"migration markers missing from _conf_schema.json: {missing}"

    visible = sorted(key for key in keys if not schema[key].get("invisible"))
    assert not visible, f"migration markers must be invisible in WebUI: {visible}"

    wrong_type = sorted(key for key in keys if schema[key].get("type") != "bool")
    assert not wrong_type, f"migration markers must be bool: {wrong_type}"


def test_schema_declares_only_config_groups_and_migration_fields():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    groups = {"basic", "schedule", "push", "media", "ai_translation"}
    legacy_fields = {"watch_users", "push_targets"}
    assert set(schema) == groups | _migration_keys() | legacy_fields
    for key in legacy_fields:
        assert schema[key]["invisible"] is True
        assert schema[key]["default"] == []


def test_grouped_config_survives_host_reload_after_flat_schema_retirement(tmp_path):
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from config import migrate_default_group_config

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    grouped = {
        "basic": {"instances": ["https://nitter.test"], "default_limit": 9},
        "schedule": {"schedule_enabled": True, "check_interval_minutes": 37},
        "push": {
            "tweet_groups": [
                {
                    "__template_key": "blogger",
                    "group_id": "personal",
                    "group_type": "blogger",
                    "name": "Photography",
                    "enabled": True,
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
            "target_blocked_users": [
                {"target": "telegram:FriendMessage:1", "users": ["OpenAI"]}
            ],
        },
        "media": {"send_image_attachments": False, "max_media_per_tweet": 4},
        "ai_translation": {"show_original_when_translated": False},
    }
    stored = {
        **grouped,
        **dict.fromkeys(_migration_keys(), True),
        "default_limit": 2,
        "max_media_per_tweet": 0,
        "watch_users": ["OldAccount"],
        "push_targets": ["telegram:FriendMessage:2"],
        "tweet_groups": [],
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(stored), encoding="utf-8")

    for _ in range(2):
        config = AstrBotConfig(str(path), schema=schema)
        migrate_legacy_grouped_config(config)
        migrate_default_group_config(config)
        config.save_config()
        saved = json.loads(path.read_text(encoding="utf-8-sig"))
        assert set(saved) == set(schema)
        assert all(saved[key] is True for key in _migration_keys())
        assert saved["watch_users"] == saved["push_targets"] == []
        for group, values in grouped.items():
            for key, expected in values.items():
                assert saved[group][key] == expected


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
    for migrated in (False, True):
        old = dict(zip(keys, (False, True, 8, True, 8)))
        config = {
            **old,
            "performance": {
                key: value for key, value in old.items() if key != "brief_log_enabled"
            },
            "logging": {"brief_log_enabled": False},
            "basic": {"instances": ["http://nitter:8080"]},
            "tweet_groups": [{"group_id": "kept", "watch_users": ["NASA"], **old}],
            LEGACY_CONFIG_MIGRATION_KEY: migrated,
        }
        assert migrate_legacy_grouped_config(config)
        assert not (set(keys) & config.keys())
        assert config["performance"] == {}
        assert config["logging"] == {}
        assert config["basic"]["instances"] == ["http://nitter:8080"]
        assert config["tweet_groups"] == [{"group_id": "kept", "watch_users": ["NASA"]}]
        assert config[LEGACY_CONFIG_MIGRATION_KEY] is True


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

    migrate_legacy_grouped_config(config)

    assert config["basic"] == before["basic"]


def test_schema_exposes_only_instances():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    basic = schema["basic"]["items"]
    assert basic["instances"]["default"] == []
    for key in (
        "storage_backend",
        "search_instances",
        "blogger_html_instances",
        "concurrent_fetch_instances",
        "user_html_fallback",
    ):
        assert key not in basic
    for key in (
        "search_cooldown_seconds",
        "search_default_limit",
        "html_request_timeout",
    ):
        assert key not in basic
    assert "storage_backend" not in basic
    assert basic["filter_reposts_enabled"]["default"] is True
    assert basic["filter_reposts_enabled"]["description"] == "手动查询过滤转推"


def test_removed_user_agent_config_is_persisted_by_startup_migration():
    class SavingConfig(dict):
        save_calls = 0

        def save_config(self):
            self.save_calls += 1

    config = SavingConfig(
        {
            "basic": {"user_agent": "legacy-rss", "request_timeout": 12.0},
            "media": {"media_user_agent": "legacy-media", "media_timeout": 25.0},
            "user_agent": "legacy-top-level-rss",
            "media_user_agent": "legacy-top-level-media",
            LEGACY_CONFIG_MIGRATION_KEY: True,
            MAX_VIDEO_DURATION_GROUP_MIGRATION_KEY: True,
            TARGET_BLOCKED_USERS_LIST_MIGRATION_KEY: True,
        }
    )

    assert migrate_legacy_grouped_config(config) is True
    assert config["basic"] == {"request_timeout": 12.0}
    assert config["media"] == {"media_timeout": 25.0}
    assert "user_agent" not in config
    assert "media_user_agent" not in config
    assert config.save_calls == 1


def test_unified_service_uses_instances_for_rss_and_html():
    service = NitterService(
        {
            "instances": ["http://nitter:8080"],
            "filter_reposts_enabled": "off",
            "html_max_pages": "4",
        }
    )

    assert service.instances == ["http://nitter:8080"]
    assert service.html.config.instances == service.instances
    assert service.html.config.filter_reposts is False
    assert service.html.config.max_pages == 4
    assert callable(service.html.log.debug_emit)


def test_legacy_instances_are_diagnostic_only():
    client = NitterClient(
        {
            "basic": {
                "instances": [],
                "search_instances": ["http://old-search:8080"],
                "blogger_html_instances": ["http://old-user:8080"],
            },
            "performance": {
                "concurrent_fetch_instances": ["http://old-concurrent:8080"],
            },
        }
    )

    assert client.instances == []
    assert client.ignored_legacy_instances == {
        "search_instances": ["http://old-search:8080"],
        "blogger_html_instances": ["http://old-user:8080"],
        "concurrent_fetch_instances": ["http://old-concurrent:8080"],
    }


def test_instance_log_label_omits_path_and_query():
    assert (
        NitterTweetsPlugin._instance_log_label("http://nitter:8080/private?q=1")
        == "http://nitter:8080"
    )


class _DummyConfig(dict):
    def save_config(self):
        return None


def test_parse_watch_queries_hash_and_phrase():
    reader = SchedulerConfigReader(_DummyConfig(), context=None)
    info = reader.parse_watch_queries(
        [
            {"query": "#圣娅", "type": "tag"},
            "python programming",
            {"query": "圣娅", "type": "tag"},  # normalizes to same as first
        ]
    )
    assert len(info.queries) == 2
    assert info.queries[0].type == "tag"
    assert info.queries[0].query == "#圣娅"
    assert info.queries[0].account_key.startswith("q:")
    assert info.queries[1].type == "phrase"
    assert info.queries[1].query == "python programming"
    assert not info.queries[1].query.startswith("#")
    assert info.duplicates  # second tag form is duplicate after normalize
    assert info.changed  # objects / non-canonical strings need string heal


def test_parse_watch_queries_drops_object_object_literal():
    reader = SchedulerConfigReader(_DummyConfig(), context=None)
    info = reader.parse_watch_queries(["#ok", "[object Object]", {"foo": 1}])
    assert [q.query for q in info.queries] == ["#ok"]
    assert info.invalid_entries
    assert info.changed


def test_parse_schedule_group_tag_ignores_users():
    reader = SchedulerConfigReader(_DummyConfig({"tweet_groups": []}), context=None)
    group = reader.parse_schedule_group(
        {
            "name": "tags",
            "group_id": "tags1",
            "group_type": "tag",
            "watch_users": ["nasa"],
            "watch_queries": ["#foo", "bar"],
            "push_targets": [],
            "enabled": True,
        },
        index=1,
        log_invalid_targets=False,
    )
    assert group is not None
    assert group.group_type == GROUP_TYPE_TAG
    assert group.is_tag_group
    assert group.users == []
    assert [q.query for q in group.queries] == ["#foo", "bar"]
    assert all(key.startswith("q:") for key in group.account_keys)


def test_subscription_content_policy_upgrade_is_one_time(tmp_path):
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from config import (
        migrate_group_content_policy,
        resolve_hide_original_when_translated,
    )

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "basic": {"filter_reposts_enabled": False},
                "ai_translation": {"show_original_when_translated": False},
                "push": {
                    "tweet_groups": [
                        {
                            "__template_key": "blogger",
                            "group_id": "g",
                            "watch_users": ["NASA"],
                            "filter_reposts_enabled": True,
                            "hide_original_when_translated": False,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    config = AstrBotConfig(str(path), schema=schema)
    assert migrate_group_content_policy(config)
    group = config["push"]["tweet_groups"][0]
    assert group["filter_reposts_enabled"] is False
    assert group["hide_original_when_translated"] is True
    assert resolve_hide_original_when_translated(config) is True
    group["filter_reposts_enabled"] = True
    group["hide_original_when_translated"] = False
    config.save_config()

    config = AstrBotConfig(str(path), schema=schema)
    assert not migrate_group_content_policy(config)
    group = SchedulerConfigReader(config, None).schedule_groups()[0]
    assert group.filter_reposts_enabled is True
    assert group.hide_original_when_translated is False
    assert resolve_hide_original_when_translated(config) is True


@pytest.mark.parametrize(
    ("group_type", "source_key", "source"),
    [
        (None, "", ""),
        (GROUP_TYPE_BLOGGER, "watch_users", "SpaceX"),
        (GROUP_TYPE_TAG, "watch_queries", "space"),
        (GROUP_TYPE_LIST, "watch_lists", "123456"),
    ],
)
def test_legacy_global_subscriptions_survive_host_migration(
    tmp_path, group_type, source_key, source
):
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from config import migrate_default_group_config

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "config.json"
    legacy_target = "telegram:FriendMessage:1"
    current_target = "telegram:FriendMessage:2"
    stored = {"watch_users": ["NASA"], "push_targets": [legacy_target]}
    if group_type:
        stored["push"] = {
            "tweet_groups": [
                {
                    "__template_key": group_type,
                    "group_id": "default",
                    "group_type": group_type,
                    "name": "现有分组",
                    source_key: [source],
                    "push_targets": [current_target],
                }
            ]
        }
    path.write_text(json.dumps(stored), encoding="utf-8")

    config = AstrBotConfig(str(path), schema=schema)
    migrate_legacy_grouped_config(config)
    assert migrate_default_group_config(config)
    saved = json.loads(path.read_text(encoding="utf-8-sig"))
    assert saved["watch_users"] == saved["push_targets"] == []
    assert saved[compat.DEFAULT_GROUP_CONFIG_MIGRATION_KEY] is True

    reloaded = AstrBotConfig(str(path), schema=schema)
    assert not migrate_legacy_grouped_config(reloaded)
    assert not migrate_default_group_config(reloaded)
    groups = SchedulerConfigReader(reloaded, None).schedule_groups()
    default = next(group for group in groups if group.group_id == "default")
    if group_type in (GROUP_TYPE_TAG, GROUP_TYPE_LIST):
        assert len(groups) == 2
        assert default.group_type == group_type
        assert default.targets == [current_target]
        assert saved["push"]["tweet_groups"][0][source_key] == [source]
        blogger = next(
            group for group in groups if group.group_type == GROUP_TYPE_BLOGGER
        )
        assert blogger.group_id != default.group_id
    else:
        assert len(groups) == 1
        blogger = default
        assert blogger.group_type == GROUP_TYPE_BLOGGER
    assert blogger.users == (
        [source, "NASA"] if group_type == GROUP_TYPE_BLOGGER else ["NASA"]
    )
    assert blogger.targets == (
        [current_target, legacy_target]
        if group_type == GROUP_TYPE_BLOGGER
        else [legacy_target]
    )


def test_group_send_intervals_only_use_global_config():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    push = schema["push"]["items"]
    assert push["send_target_interval"]["default"] == 1.5
    assert push["send_user_interval"]["default"] == 2.0
    for template in push["tweet_groups"]["templates"].values():
        assert (
            not {"send_target_interval", "send_user_interval"}
            & template["items"].keys()
        )

    config = _DummyConfig(
        {"push": {"send_target_interval": 0.5, "send_user_interval": 8.0}}
    )
    reader = SchedulerConfigReader(config, context=None)
    raw_group = {
        "group_id": "g",
        "watch_users": ["NASA"],
        "send_target_interval": 1.5,
        "send_user_interval": 2.0,
    }
    group = reader.parse_schedule_group(raw_group, index=1, log_invalid_targets=False)
    assert group is not None
    assert group.send_target_interval == 0.5
    assert group.send_user_interval == 8.0


def test_group_sensitive_filter_is_blogger_only():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    templates = schema["push"]["items"]["tweet_groups"]["templates"]
    reader = SchedulerConfigReader(_DummyConfig({"tweet_groups": []}), context=None)
    for group_type in (GROUP_TYPE_TAG, GROUP_TYPE_LIST):
        assert "filter_sensitive_enabled" not in templates[group_type]["items"]
    field = templates[GROUP_TYPE_BLOGGER]["items"]["filter_sensitive_enabled"]
    assert field["default"] is False
    assert field["type"] == "bool"

    for group_type, value, expected in (
        (GROUP_TYPE_BLOGGER, None, False),
        (GROUP_TYPE_BLOGGER, True, True),
        (GROUP_TYPE_BLOGGER, False, False),
        (GROUP_TYPE_BLOGGER, "false", False),
        (GROUP_TYPE_TAG, True, False),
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
        (GROUP_TYPE_TAG, {"watch_queries": ["#foo"]}),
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


def test_query_only_legacy_group_without_type_stays_tag():
    reader = SchedulerConfigReader(_DummyConfig({"tweet_groups": []}), context=None)
    group = reader.parse_schedule_group(
        {
            "name": "legacy tags",
            "group_id": "legacy_tags",
            "watch_queries": ["#foo"],
            "push_targets": [],
        },
        index=1,
        log_invalid_targets=False,
    )
    assert group is not None
    assert group.is_tag_group
    assert [item.query for item in group.queries] == ["#foo"]


def test_tag_template_key_is_respected_when_type_is_missing():
    reader = SchedulerConfigReader(_DummyConfig({"tweet_groups": []}), context=None)
    group = reader.parse_schedule_group(
        {
            "name": "empty tag",
            "group_id": "empty_tag",
            "__template_key": "tag",
            "watch_queries": [],
            "push_targets": [],
        },
        index=1,
        log_invalid_targets=False,
    )
    assert group is not None
    assert group.is_tag_group


def test_config_migration_preserves_query_only_group():
    cfg = _DummyConfig(
        {
            "tweet_groups": [
                {
                    "name": "legacy",
                    "group_id": "legacy",
                    "watch_queries": ["#foo"],
                    "push_targets": [],
                }
            ]
        }
    )
    SchedulerConfigReader(cfg, context=None)
    raw = cfg["tweet_groups"][0]
    assert raw["group_type"] == "tag"
    assert raw["__template_key"] == "tag"
    assert raw["watch_queries"] == ["#foo"]


def test_empty_tag_group_keeps_explicit_type():
    group = {
        "group_id": "g1",
        "group_type": "tag",
        "watch_users": [],
        "watch_queries": [],
    }
    assert compat.resolve_tweet_group_template_key(group) == GROUP_TYPE_TAG
    compat._ensure_tweet_group_template_key(group)
    assert group["group_type"] == GROUP_TYPE_TAG
    assert group[compat.TWEET_GROUP_TEMPLATE_KEY_FIELD] == GROUP_TYPE_TAG


def test_empty_blogger_group_keeps_explicit_type():
    group = {
        "group_id": "g1",
        "group_type": "blogger",
        "watch_users": [],
        "watch_queries": [],
    }
    assert compat.resolve_tweet_group_template_key(group) == GROUP_TYPE_BLOGGER


def test_explicit_tag_type_yields_to_existing_users():
    group = {
        "group_id": "g1",
        "group_type": "tag",
        "watch_users": ["nasa"],
        "watch_queries": [],
    }
    assert compat.resolve_tweet_group_template_key(group) == GROUP_TYPE_BLOGGER
    compat._ensure_tweet_group_template_key(group)
    assert group["watch_users"] == ["nasa"]


def test_explicit_blogger_type_yields_to_existing_queries():
    group = {
        "group_id": "g1",
        "group_type": "blogger",
        "watch_users": [],
        "watch_queries": ["#nasa"],
    }
    assert compat.resolve_tweet_group_template_key(group) == GROUP_TYPE_TAG
    compat._ensure_tweet_group_template_key(group)
    assert group["watch_queries"] == ["#nasa"]


def test_mixed_group_keeps_both_lists():
    group = {
        "group_id": "g1",
        "group_type": "tag",
        "watch_users": ["nasa"],
        "watch_queries": ["#nasa"],
    }
    assert compat.resolve_tweet_group_template_key(group) == GROUP_TYPE_TAG
    compat._ensure_tweet_group_template_key(group)
    assert group["watch_users"] == ["nasa"]
    assert group["watch_queries"] == ["#nasa"]


def test_missing_type_falls_back_to_template_key():
    group = {
        "group_id": "g1",
        compat.TWEET_GROUP_TEMPLATE_KEY_FIELD: "tag",
        "watch_users": [],
        "watch_queries": [],
    }
    assert compat.resolve_tweet_group_template_key(group) == GROUP_TYPE_TAG


def test_legacy_group_without_any_hint_is_blogger():
    group = {"group_id": "g1", "watch_users": [], "watch_queries": []}
    assert compat.resolve_tweet_group_template_key(group) == GROUP_TYPE_BLOGGER


def test_tag_import_persists_reversible_string_queries():
    config = _DummyConfig(
        {
            "tweet_groups": [
                {
                    "name": "t",
                    "group_id": "t1",
                    "group_type": "tag",
                    "watch_queries": [],
                    "enabled": True,
                }
            ]
        }
    )
    reader = SchedulerConfigReader(config, None)
    group = reader.schedule_groups(False)[0]
    set_import_group_queries(
        config,
        reader,
        group,
        [{"query": "#foo", "type": "tag"}, {"query": "#literal", "type": "phrase"}],
    )
    stored = config["tweet_groups"][0]["watch_queries"]
    assert stored == ["#foo", "nitter-query:phrase:#literal"]
    parsed = reader.parse_watch_queries(stored)
    assert [(item.query, item.type) for item in parsed.queries] == [
        ("#foo", "tag"),
        ("#literal", "phrase"),
    ]


def test_removed_tuning_and_group_overrides_are_cleaned_idempotently(tmp_path):
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from media_support.client import NitterClient
    from config import config_get, migrate_default_group_config

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                LEGACY_CONFIG_MIGRATION_KEY: True,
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
    migrate_legacy_grouped_config(config)
    migrate_default_group_config(config)
    removed_basic = {"retry_attempts", "retry_delay_seconds", "html_min_interval"}
    assert not removed_basic & config["basic"].keys()
    assert (
        not removed_basic
        & json.loads(path.read_text(encoding="utf-8-sig"))["basic"].keys()
    )
    compat.migrate_group_schedule(config)
    group = config_get(config, "tweet_groups")[0]
    assert group["check_interval_minutes"] == 30
    assert group["notify_no_updates"] is False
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
    migrate_legacy_grouped_config(config)
    migrate_default_group_config(config)
    assert config == before
    client = NitterClient(config)
    assert (client.retry_attempts, client.retry_delay_seconds) == (2, 5.0)


@pytest.mark.parametrize(
    "group_id, query",
    [("t1", "#foo"), ("T1", "#bar")],
    ids=["plain-id", "normalized-id"],
)
def test_watch_queries_heal_object_form(group_id, query, make_config):
    invalid = ["[object Object]", {"bad": [1]}, "x" * 201, {"query": "y" * 201}]
    raw_queries = [{"query": query, "type": "tag"}, *invalid]
    config = make_config(
        {
            "tweet_groups": [
                {
                    "name": "Tags",
                    "group_id": group_id,
                    "group_type": "tag",
                    "watch_queries": raw_queries,
                    "enabled": True,
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ]
        }
    )
    reader = SchedulerConfigReader(config, None)
    before = deepcopy(dict(config))
    groups = reader.schedule_groups(log_invalid_targets=False)
    assert len(groups) == 1
    assert groups[0].group_id == group_id.lower()
    assert [(item.query, item.type) for item in groups[0].queries] == [(query, "tag")]
    assert len(groups[0].queries_info.invalid_entries) == len(invalid)
    assert config == before
    assert config["tweet_groups"][0]["watch_queries"] is raw_queries
    assert config.saved == config.save_calls == 0

    assert reader.heal_watch_queries_config()
    assert config["tweet_groups"][0]["watch_queries"] == [query, *invalid]
    assert compat.config_get(config, "tweet_groups")[0]["watch_queries"] == [
        query,
        *invalid,
    ]
    assert not reader.heal_watch_queries_config()
    assert config.saved == config.save_calls == 1


@pytest.mark.parametrize("operation", ["heal", "deduplicate"])
@pytest.mark.parametrize(
    "writable", [True, False], ids=["save-raises", "no-save-method"]
)
def test_explicit_repairs_roll_back_nested_and_flat_config(
    make_config, operation, writable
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
        "push": {"tweet_groups": groups, "send_user_interval": 0},
    }
    config = make_config(data, save_error=OSError("disk full")) if writable else data
    reader = SchedulerConfigReader(config, None)
    before = deepcopy(dict(config))
    if operation == "heal":
        assert not reader.heal_watch_queries_config()
    else:
        scheduler = object.__new__(NitterTweetScheduler)
        scheduler.config = config
        scheduler.config_reader = reader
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
    config = {key: "VxTwitter"}
    assert migrate_legacy_grouped_config(config)
    assert config["basic"][key] == "VxTwitter"
    assert compat.config_get(config, key) == "VxTwitter"


def test_subscription_import_only_disables_new_default_group():
    config = {"push": {"tweet_groups": []}}
    reader = SchedulerConfigReader(config, None)
    assert not ensure_default_import_group(config, reader).enabled
    config["push"]["tweet_groups"][0]["enabled"] = True
    assert ensure_default_import_group(config, reader).enabled
