"""配置升级与分组定时迁移。"""

from __future__ import annotations

import copy
import json
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from astrbot.core.config.astrbot_config import AstrBotConfig

import config.migrations as migrations
import main
from config import CONFIG_VERSION_KEY, CURRENT_CONFIG_VERSION, migrate_plugin_config
from scheduler.config import SchedulerConfigReader
from shared import observability
from storage import SQLiteStorage

# 宿主清理与插件升级矩阵

SCHEMA = json.loads(
    (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
        encoding="utf-8"
    )
)
VERSIONS = ("v2.4.0", "v2.5.0", "v2.6.1")
TARGET = "example:GroupMessage:10001"
HOST_DEFAULTS = {
    "int": 0,
    "float": 0.0,
    "bool": False,
    "string": "",
    "text": "",
    "list": [],
    "file": [],
    "template_list": [],
}


def simulate_host_cleanup(stored: dict, schema: dict) -> dict:
    """AstrBot 4.26.0/4.27.3 plugin schema whitelist, in schema order."""
    cleaned = {}
    for key, field in schema.items():
        value = stored.get(key)
        kind = field["type"]
        if kind == "object":
            child = value if isinstance(value, dict) else {}
            cleaned[key] = simulate_host_cleanup(child, field["items"])
        else:
            # Neither list nor template_list validates or backfills its entries.
            if value is None:
                value = field.get("default", HOST_DEFAULTS[kind])
            cleaned[key] = copy.deepcopy(value)
    return cleaned


def sample_config(version: str) -> dict:
    """Sanitized, already-in-use configs from the three released schema shapes."""
    assert version in VERSIONS
    groups = []
    for kind, subscriptions in (
        ("blogger", {"watch_users": ["alice"], "filter_sensitive_enabled": True}),
        ("list", {"watch_lists": ["123456"]}),
    ):
        group = {
            "__template_key": kind,
            "group_type": kind,
            "group_id": f"sample_{kind}",
            "name": f"Sample {kind}",
            "aliases": [f"old_{kind}"],
            "enabled": True,
            "push_targets": [TARGET],
            "daily_check_enabled": False,
            "daily_check_times": ["08:15", "20:45"],
            "filter_reposts_enabled": False,
            "filter_plain_text_enabled": True,
            "max_tweets_per_check": 7,
            "media_only_enabled": "仅媒体（保留作者）",
            "omit_status_url": False,
            "hide_original_when_translated": True,
            "_baseline_reset_token": f"sample-{kind}",
            **subscriptions,
        }
        if version == "v2.4.0":
            group["interval_check_enabled"] = kind == "list"
        else:
            group.update(
                enabled=kind != "list",
                check_interval_minutes=0 if kind == "blogger" else 17,
                notify_no_updates=kind == "list",
                translate_enabled=kind == "blogger",
                filter_reposts_enabled=kind != "list",
                hide_original_when_translated=kind == "list",
            )
        groups.append(group)

    stored = {
        "basic": {
            "fetch_backend": "nitter",
            "instances": ["https://nitter.example.invalid"],
            "filter_reposts_enabled": False,
            "default_limit": 8,
            "cooldown_seconds": 4.5,
            "filter_manual_and_preview_sensitive_enabled": False,
            "auto_parse_tweet_links_enabled": True,
            "link_preview_arbiter_enabled": False,
            "request_timeout": 21.0,
            "html_max_pages": 3,
            "http_proxy_scope": "api",
            "http_proxy_url": "https://proxy.example.invalid",
        },
        "schedule": {
            "schedule_enabled": False,
            "check_interval_minutes": 47,
            "notify_no_updates": True,
        },
        "push": {
            "tweet_groups": groups,
            "merge_tweet_threshold": 4,
            "forward_reject_plain_fallback_enabled": True,
            "send_batch_summary_enabled": False,
            "send_target_interval": 2.5,
            "send_user_interval": 3.5,
            "manual_send_interval": 1.25,
            "target_blocked_users": [
                {"target_umo": TARGET, "blocked_users": ["bob", "carol"]}
            ],
        },
        "media": {
            "send_image_attachments": False,
            "send_video_attachments": True,
            "media_quality": "medium",
            "max_video_duration_minutes": 3.0,
            "max_media_per_tweet": 4,
            "media_timeout": 35.0,
            "media_max_size_mb": 42.0,
        },
        "ai_translation": {
            "translate_enabled": True,
            "translation_provider_id": "example-translator",
            "translate_prompt": "Translate this tweet: {text}",
            "show_original_when_translated": False,
        },
        "watch_users": [],
        "push_targets": [],
        "_legacy_grouped_config_migrated": True,
        "_group_content_policy_migrated": True,
        "_default_group_config_migrated": True,
        "_media_cache_cleanup_v16_migrated": True,
        "_media_cache_send_delete_migrated": True,
        "_max_video_duration_grouped_config_migrated": True,
        "_video_resolution_preference_migrated": True,
        "_target_blocked_users_list_migrated": True,
    }
    if version == "v2.4.0":
        stored["schedule"]["check_on_startup"] = True
    else:
        stored["_group_schedule_migrated"] = True
        stored["basic"]["link_preview_preferred_source"] = "VxTwitter"
    if version == "v2.6.1":
        stored["basic"].update(
            link_preview_group_mode="白名单", link_preview_groups=[TARGET]
        )
        stored["ai_translation"].update(
            translate_thinking_mode="关闭思考",
            translate_batch_enabled=True,
            translate_batch_size=9,
        )
    else:
        stored["ai_translation"]["translate_max_chars"] = 1234
    return stored


@pytest.fixture(params=["simulated", "astrbot"])
def load_config(request, tmp_path):
    """Reload from the last persisted JSON, including real AstrBot save locks."""
    path = tmp_path / "plugin.json"

    class SimulatedConfig(dict):
        def save_config(self):
            path.write_text(json.dumps(self), encoding="utf-8")

    def load(stored=None):
        if stored is not None:
            path.write_text(json.dumps(stored), encoding="utf-8")
        if request.param == "astrbot":
            return AstrBotConfig(str(path), schema=SCHEMA)
        stored = json.loads(path.read_text(encoding="utf-8-sig"))
        return SimulatedConfig(simulate_host_cleanup(stored, SCHEMA))

    return load


def test_host_whitelist_only_descends_into_objects():
    stored = {
        "undeclared": True,
        "basic": {"undeclared": 1, "default_limit": None, "cooldown_seconds": 0},
        "media": "invalid object",
        "push": {
            "tweet_groups": [{"__template_key": "tag", "extra": {"keep": True}}],
            "target_blocked_users": [{"target": TARGET, "extra": [1]}],
        },
    }
    cleaned = simulate_host_cleanup(stored, SCHEMA)
    assert list(cleaned) == list(SCHEMA)
    assert list(cleaned["basic"]) == list(SCHEMA["basic"]["items"])
    assert cleaned["basic"]["default_limit"] == 5
    assert cleaned["basic"]["cooldown_seconds"] == 0
    assert cleaned["media"]["media_quality"] == "high"
    for key, items in stored["push"].items():
        assert cleaned["push"][key] == items
        assert cleaned["push"][key][0] is not items[0]


@pytest.mark.parametrize("version", VERSIONS)
def test_host_simulation_matches_astrbot_and_snapshot_is_independent(tmp_path, version):
    stored = sample_config(version)
    path = tmp_path / "plugin.json"
    path.write_text(json.dumps(stored), encoding="utf-8")
    cfg = AstrBotConfig(str(path), schema=SCHEMA)
    expected = simulate_host_cleanup(stored, SCHEMA)
    # Converting to dict first excludes the host's non-copyable save locks.
    snapshot = copy.deepcopy(dict(cfg))
    assert json.dumps(snapshot) == json.dumps(expected)
    assert json.loads(path.read_text(encoding="utf-8-sig")) == expected
    snapshot["push"]["tweet_groups"][0]["watch_users"].clear()
    assert cfg == expected


def test_real_config_can_retry_failed_save_without_advancing_disk_version(
    tmp_path, monkeypatch
):
    path = tmp_path / "plugin.json"
    path.write_text(json.dumps(sample_config("v2.6.1")), encoding="utf-8")
    cfg = AstrBotConfig(str(path), schema=SCHEMA)
    original = copy.deepcopy(dict(cfg))
    original_file = path.read_bytes()
    attempts = []

    def fail_save(self):
        attempts.append(self[CONFIG_VERSION_KEY])
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(AstrBotConfig, "save_config", fail_save)
        assert migrate_plugin_config(cfg) is False
    assert attempts == [CURRENT_CONFIG_VERSION]
    assert cfg == original and path.read_bytes() == original_file
    assert migrate_plugin_config(cfg)
    reloaded = AstrBotConfig(str(path), schema=SCHEMA)
    assert reloaded == cfg and reloaded[CONFIG_VERSION_KEY] == CURRENT_CONFIG_VERSION
    assert not migrate_plugin_config(reloaded)


def expected_push_after_cleanup(stored):
    push = copy.deepcopy(stored["push"])
    for key in ("send_target_interval", "send_user_interval", "manual_send_interval"):
        del push[key]
    return push


@pytest.mark.parametrize("version", VERSIONS)
def test_sample_group_types_agree_before_startup(version):
    from config import resolve_tweet_group_type
    from config.compat import resolve_tweet_group_template_key

    stored = sample_config(version)
    cleaned = simulate_host_cleanup(stored, SCHEMA)
    assert cleaned["push"] == expected_push_after_cleanup(stored)
    for group, expected in zip(
        cleaned["push"]["tweet_groups"], ("blogger", "list"), strict=True
    ):
        assert resolve_tweet_group_type(group) == expected
        assert resolve_tweet_group_template_key(group) == expected
        parsed = SchedulerConfigReader({}, None).parse_schedule_group(group, 1)
        assert parsed.group_type == expected


@pytest.mark.parametrize("version", ["v2.5.0", "v2.6.1"])
def test_supported_settings_survive_cleanup_startup_and_reload(version, load_config):
    stored = sample_config(version)
    config = load_config(stored)
    expected = {
        key: copy.deepcopy(stored[key]) for key in ("basic", "media", "ai_translation")
    }
    expected[CONFIG_VERSION_KEY] = 0
    expected["basic"]["fxtwitter_base_url"] = ""
    expected["basic"].pop("request_timeout")
    expected["media"].pop("media_timeout")
    expected["push"] = expected_push_after_cleanup(stored)
    if version == "v2.5.0":
        assert expected["ai_translation"].pop("translate_max_chars") == 1234
        assert "translate_max_chars" not in config["ai_translation"]
        expected["basic"].update(
            link_preview_group_mode="不限制", link_preview_groups=[]
        )
        expected["ai_translation"].update(
            translate_thinking_mode="默认",
            translate_batch_enabled=False,
            translate_batch_size=20,
        )
    assert config == expected
    assert migrate_plugin_config(config) is True
    expected[CONFIG_VERSION_KEY] = CURRENT_CONFIG_VERSION
    for group in expected["push"]["tweet_groups"]:
        group.update(daily_check_enabled=True, daily_check_times=[])
    assert config == expected

    reloaded = load_config()
    assert reloaded == expected
    assert migrate_plugin_config(reloaded) is False
    reader = SchedulerConfigReader(reloaded, None)
    groups = reader.schedule_groups()
    assert [group.enabled for group in groups] == [True, False]
    assert [group.check_interval_minutes for group in groups] == [0, 17]
    assert [group.translate_enabled for group in groups] == [True, False]
    assert [group.notify_no_updates for group in groups] == [False, True]
    assert [group.filter_reposts_enabled for group in groups] == [True, False]
    assert [group.hide_original_when_translated for group in groups] == [
        False,
        True,
    ]
    assert all(
        not group.daily_check_enabled and not group.daily_check_times
        for group in groups
    )
    assert [group.account_keys for group in groups] == [
        ["alice"],
        ["list:123456"],
    ]
    assert reader.target_blocked_users() == {TARGET: ["bob", "carol"]}
    assert reloaded == expected

    reloaded["push"]["tweet_groups"][0]["daily_check_times"] = ["11:30"]
    reloaded.save_config()
    updated = load_config()
    assert migrate_plugin_config(updated) is False
    assert updated == reloaded
    group = SchedulerConfigReader(updated, None).schedule_group("sample_blogger")
    assert group.daily_check_enabled and group.daily_check_times == [(11, 30)]


@pytest.mark.parametrize("old_enabled", [False, True])
def test_v240_jump_disables_old_groups_only_once(load_config, old_enabled, monkeypatch):
    stored = sample_config("v2.4.0")
    stored["schedule"]["schedule_enabled"] = old_enabled
    stored["push"]["tweet_groups"][0]["daily_check_enabled"] = True
    config = load_config(stored)
    assert "schedule" not in config
    assert "translate_max_chars" not in config["ai_translation"]
    expected_push = expected_push_after_cleanup(stored)
    assert config["push"] == expected_push
    assert config[CONFIG_VERSION_KEY] == 0

    warnings = []
    monkeypatch.setattr(observability.logger, "warning", warnings.append)
    assert migrate_plugin_config(config) is True
    for group in expected_push["tweet_groups"]:
        del group["interval_check_enabled"]
        group.update(
            enabled=False,
            check_interval_minutes=0,
            daily_check_times=[],
            daily_check_enabled=True,
        )
        assert any(
            group["group_id"] in message
            and "v2.4" in message
            and "防误推" in message
            and "v2.6.1" in message
            for message in warnings
        )
    assert config["push"] == expected_push
    assert config[CONFIG_VERSION_KEY] == CURRENT_CONFIG_VERSION
    groups = SchedulerConfigReader(config, None).schedule_groups()
    assert len(groups) == 2
    assert all(not group.enabled and not group.has_schedule for group in groups)
    warnings.clear()
    reloaded = load_config()
    assert reloaded == config
    assert migrate_plugin_config(reloaded) is False
    reloaded["push"]["tweet_groups"][0].update(
        enabled=True, check_interval_minutes=12, daily_check_times=["13:45"]
    )
    reloaded.save_config()
    updated = load_config()
    assert migrate_plugin_config(updated) is False
    assert updated == reloaded
    group = SchedulerConfigReader(updated, None).schedule_group("sample_blogger")
    assert group.enabled and group.check_interval_minutes == 12
    assert group.daily_check_enabled and group.daily_check_times == [(13, 45)]
    assert not warnings


def test_v240_minimal_default_group_direct_upgrade_disables_push(
    load_config, monkeypatch
):
    """v2.4.0 auto-migrated default group lacks enabled/interval_check_enabled."""
    stored = {
        "schedule": {"schedule_enabled": False},
        "push": {
            "tweet_groups": [
                {
                    "__template_key": "blogger",
                    "group_type": "blogger",
                    "name": "默认分组",
                    "group_id": "default",
                    "aliases": ["global", "全局", "默认分组"],
                    "watch_users": ["alice"],
                    "push_targets": [TARGET],
                }
            ]
        },
    }
    config = load_config(stored)
    warnings = []
    monkeypatch.setattr(observability.logger, "warning", warnings.append)

    assert migrate_plugin_config(config) is True
    saved = config["push"]["tweet_groups"][0]
    assert saved["enabled"] is False
    assert saved["check_interval_minutes"] == 0
    assert saved["daily_check_times"] == []
    parsed = SchedulerConfigReader(config, None).schedule_group("default")
    assert parsed is not None
    assert parsed.enabled is False
    assert parsed.check_interval_minutes == 0
    assert not parsed.has_schedule
    assert any("v2.4" in msg and "防误推" in msg for msg in warnings)


# 分组定时配置迁移


@pytest.fixture
def warnings(monkeypatch):
    messages = []
    monkeypatch.setattr("shared.observability.logger.warning", messages.append)
    return messages


_MISSING = object()


@pytest.mark.parametrize(
    "switch,keep_times",
    [
        (False, False),
        ("false", False),
        ("False", False),
        (0, False),
        ("0", False),
        ("off", False),
        ("no", False),
        (None, False),
        ("maybe", False),
        pytest.param(_MISSING, True, id="missing"),
        (True, True),
        ("true", True),
        ("1", True),
        (1, True),
    ],
)
def test_daily_switch_is_consumed_once(switch, keep_times, make_config):
    times = ["09:30", "bad", "26:00", "18：05"]
    group = {
        "group_id": "daily",
        "enabled": True,
        "check_interval_minutes": 0,
        "daily_check_times": times,
    }
    if switch is not _MISSING:
        group["daily_check_enabled"] = switch
    config = make_config(push={"tweet_groups": [group]})
    assert migrate_plugin_config(config)
    saved = config["push"]["tweet_groups"][0]
    assert saved["daily_check_enabled"] is True
    assert saved["daily_check_times"] == (times if keep_times else [])
    parsed = SchedulerConfigReader(config, None).schedule_group("daily")
    assert parsed.daily_check_times == ([(9, 30), (18, 5)] if keep_times else [])
    assert parsed.daily_check_enabled is parsed.has_schedule is keep_times

    saved["daily_check_times"] = ["11:40"]
    before = deepcopy(dict(config))
    assert migrate_plugin_config(config) is False
    assert config == before and config.save_calls == 1
    parsed = SchedulerConfigReader(config, None).schedule_group("daily")
    assert parsed.daily_check_enabled and parsed.daily_check_times == [(11, 40)]


@pytest.mark.parametrize(
    "times,parsed",
    [
        ([], []),
        (["bad", "24:00", "10:60"], []),
        (["00:00", "23:59"], [(0, 0), (23, 59)]),
        (["07:08", "bad"], [(7, 8)]),
    ],
)
def test_missing_switch_preserves_raw_times_and_runtime_ignores_old_flags(
    times, parsed
):
    config = {
        "schedule": {"daily_check_enabled": False},
        "daily_check_enabled": False,
        "daily_check_times": ["01:02"],
        "push": {"tweet_groups": [{"group_id": "default", "daily_check_times": times}]},
    }
    assert migrate_plugin_config(config)
    raw = config["push"]["tweet_groups"][0]
    assert raw["daily_check_enabled"] is True and raw["daily_check_times"] == times
    raw["daily_check_enabled"] = False
    assert migrate_plugin_config(config) is False
    reader = SchedulerConfigReader(config, None)
    group = reader.schedule_group()
    assert group.daily_check_enabled is bool(parsed)
    assert group.daily_check_times == parsed
    assert raw["daily_check_enabled"] is False and raw["daily_check_times"] == times
    del raw["daily_check_enabled"]
    assert reader.schedule_group().daily_check_times == parsed
    del raw["daily_check_times"]
    assert not reader.schedule_group().daily_check_enabled


def test_legacy_evidence_is_required_for_disabling_sparse_groups(warnings):
    config = {
        "push": {
            "tweet_groups": [
                {"name": "legacy", "enabled": True, "check_on_startup": False},
                {"name": "partial", "enabled": True, "daily_check_times": ["11:00"]},
                {
                    "name": "mixed",
                    "interval_check_enabled": False,
                    "check_interval_minutes": 42,
                },
            ]
        }
    }
    assert migrate_plugin_config(config)
    legacy, partial, mixed = SchedulerConfigReader(config, None).schedule_groups()
    assert not legacy.enabled and not legacy.has_schedule
    assert not mixed.enabled and not mixed.has_schedule
    assert partial.enabled and partial.daily_check_times == [(11, 0)]
    assert len(warnings) == 2
    assert "legacy" in warnings[0] and "mixed" in warnings[1]


def test_compatibility_lookup_never_promotes_an_active_legacy_timer():
    config = {"tweet_groups": {"enabled": True, "interval_check_enabled": False}}
    assert migrate_plugin_config(config)
    group = SchedulerConfigReader(config, None).schedule_groups()[0]
    assert not group.enabled and not group.has_schedule
    assert not migrate_plugin_config(config)


@pytest.mark.asyncio
async def test_sqlite_sync_uses_valid_daily_times_even_when_raw_switch_disagrees(
    tmp_path,
):
    raw = {
        "group_id": "daily",
        "enabled": True,
        "check_interval_minutes": 0,
        "daily_check_enabled": False,
        "daily_check_times": ["08:30"],
    }
    config = {"push": {"tweet_groups": [raw]}}
    assert migrate_plugin_config(config)
    reader = SchedulerConfigReader(config, None)
    with closing(SQLiteStorage(tmp_path / "groups.db")) as storage:
        await storage.connect()
        storage.sync_config_groups(reader.schedule_groups())
        stored = storage.get_all_groups()[0]
        assert stored["daily_check_enabled"] is False
        assert stored["daily_check_times"] == []

        group = config["push"]["tweet_groups"][0]
        group.update(daily_check_enabled=False, daily_check_times=["invalid", "17:45"])
        assert not migrate_plugin_config(config)
        storage.sync_config_groups(reader.schedule_groups())
        stored = storage.get_all_groups()[0]
        assert stored["daily_check_enabled"] is True
        assert stored["daily_check_times"] == [[17, 45]]


@pytest.mark.parametrize("value", [True, False, "bad", None, [], {}, 1.5])
def test_invalid_version_is_not_mistaken_for_current(value, warnings, make_config):
    config = make_config(_config_version=value)
    assert migrate_plugin_config(config)
    assert type(config[CONFIG_VERSION_KEY]) is int
    assert config[CONFIG_VERSION_KEY] == CURRENT_CONFIG_VERSION
    assert len(warnings) == 1 and "_config_version" in warnings[0]
    assert not migrate_plugin_config(config)
    assert config.save_calls == 1


@pytest.mark.parametrize("version", [-1, "-2", "0"])
def test_old_version_runs_upgrade(version, make_config):
    config = make_config(
        _config_version=version,
        push={
            "tweet_groups": [
                {"daily_check_enabled": "off", "daily_check_times": ["10:20"]}
            ]
        },
    )
    assert migrate_plugin_config(config)
    assert config[CONFIG_VERSION_KEY] == CURRENT_CONFIG_VERSION
    assert config["push"]["tweet_groups"][0]["daily_check_times"] == []


@pytest.mark.parametrize("version", [CURRENT_CONFIG_VERSION + 1, "99"])
def test_future_version_skips_all_writes_including_cleanup(
    version, warnings, make_config
):
    push = {
        "tweet_groups": [{"interval_check_enabled": True, "media_only_enabled": True}]
    }
    config = make_config(
        _config_version=version, push=push, retry_attempts=6, unknown=True
    )
    before = deepcopy(dict(config))
    assert migrate_plugin_config(config) is False
    assert config == before and config["push"] is push and config.save_calls == 0
    assert len(warnings) == 1
    assert all(
        word in warnings[0] for word in ("更高版本", "跳过自动改写", "宿主", "未知键")
    )


@pytest.mark.parametrize("failure", ["draft", "save"])
def test_failed_migration_rolls_back_and_can_retry(
    failure, make_config, warnings, monkeypatch
):
    config = make_config(
        _config_version=0,
        basic={"user_agent": "retired"},
        push={
            "target_blocked_users": {"example:GroupMessage:1": ["alice"]},
            "tweet_groups": [
                {"name": "legacy", "enabled": True, "interval_check_enabled": True},
                {"daily_check_enabled": False, "daily_check_times": ["08:30"]},
            ],
        },
    )
    before = deepcopy(dict(config))
    error = OSError("disk full https://private.invalid/ token=secret-value")
    with monkeypatch.context() as patch:
        if failure == "draft":
            patch.setattr(
                migrations, "ensure_tweet_group_template_keys", Mock(side_effect=error)
            )
        else:
            patch.setattr(config, "save_error", error)
        assert migrate_plugin_config(config) is False
    assert config == before
    assert config.save_calls == int(failure == "save") and config.saved == 0
    assert len(warnings) == 1 and "回滚" in warnings[0] and "disk full" in warnings[0]
    assert "private.invalid" not in warnings[0] and "secret-value" not in warnings[0]

    assert migrate_plugin_config(config)
    assert config[CONFIG_VERSION_KEY] == CURRENT_CONFIG_VERSION
    first, second = config["push"]["tweet_groups"]
    assert not first["enabled"] and first["check_interval_minutes"] == 0
    assert second["daily_check_times"] == [] and second["daily_check_enabled"] is True
    assert not migrate_plugin_config(config)
    assert config.saved == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_save", [False, True])
async def test_plugin_startup_migrates_once_without_clearing_media_cache(
    monkeypatch, make_config, fail_save
):
    config = make_config(
        basic={"fxtwitter_base_url": "https://private.example/key?bad"},
        push={"tweet_groups": [{"enabled": True, "interval_check_enabled": True}]},
        save_error=OSError("disk full") if fail_save else None,
    )
    before = deepcopy(dict(config))
    migrate = Mock(wraps=migrate_plugin_config)
    monkeypatch.setattr(main, "migrate_plugin_config", migrate)
    monkeypatch.setattr(main.NitterTweetsPlugin, "_html_session_dir", lambda self: None)
    monkeypatch.setattr(
        main,
        "NitterService",
        Mock(return_value=SimpleNamespace(ignored_legacy_instances={}, instances=[])),
    )
    media = Mock()
    monkeypatch.setattr(main, "MediaService", Mock(return_value=media))
    for service in (
        "TweetSender",
        "TweetTranslator",
        "NitterWebAPI",
    ):
        monkeypatch.setattr(main, service, Mock())
    monkeypatch.setattr("scheduler.runner.StorageAdapter", Mock())
    loop = AsyncMock()
    monkeypatch.setattr(main.NitterTweetScheduler, "_loop", loop)

    with patch.object(main, "safe_block_log") as log:
        plugin = main.NitterTweetsPlugin(SimpleNamespace(), config)
    assert plugin.fxtwitter.base_url is None
    warnings = [
        str(call) for call in log.call_args_list if "fxtwitter_base_url" in str(call)
    ]
    assert len(warnings) == 1 and "private.example" not in warnings[0]
    migrate.assert_called_once_with(config)
    media.clear_cache.assert_not_called()
    assert config.save_calls == 1
    if fail_save:
        assert config == before
        plugin.scheduler.start(reason="retry")
        assert not plugin.scheduler.schedule_enabled
        assert not plugin.scheduler.is_running
        loop.assert_not_called()
    else:
        assert config[CONFIG_VERSION_KEY] == CURRENT_CONFIG_VERSION
        assert config["push"]["tweet_groups"][0]["enabled"] is False
        await plugin.scheduler._task
        loop.assert_awaited_once()
    await plugin.scheduler.stop()
