"""Host cleanup and plugin startup are separate stages of a configuration upgrade."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from astrbot.core.config.astrbot_config import AstrBotConfig

from config import CONFIG_VERSION_KEY, CURRENT_CONFIG_VERSION, migrate_plugin_config
from scheduler.config import SchedulerConfigReader
from shared import observability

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
        ("tag", {"watch_queries": ["#Space", "nitter-query:phrase:#literal"]}),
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
            group["interval_check_enabled"] = kind == "tag"
        else:
            group.update(
                enabled=kind != "list",
                check_interval_minutes=0 if kind == "blogger" else 17,
                notify_no_updates=kind == "tag",
                translate_enabled=kind == "blogger",
                filter_reposts_enabled=kind != "tag",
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
            "search_sort": "top",
            "search_max_limit": 12,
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


@pytest.mark.parametrize("version", VERSIONS)
def test_sample_group_types_agree_before_startup(version):
    from config import resolve_tweet_group_type
    from config.compat import resolve_tweet_group_template_key

    stored = sample_config(version)
    cleaned = simulate_host_cleanup(stored, SCHEMA)
    assert cleaned["push"] == stored["push"]
    for group, expected in zip(
        cleaned["push"]["tweet_groups"], ("blogger", "tag", "list"), strict=True
    ):
        assert resolve_tweet_group_type(group) == expected
        assert resolve_tweet_group_template_key(group) == expected
        assert (
            SchedulerConfigReader.parse_group_type(
                group.get("group_type"),
                group.get("watch_users"),
                group.get("watch_queries"),
                group.get("watch_lists"),
                group.get("__template_key"),
            )
            == expected
        )


@pytest.mark.parametrize("version", ["v2.5.0", "v2.6.1"])
def test_supported_settings_survive_cleanup_startup_and_reload(version, load_config):
    stored = sample_config(version)
    config = load_config(stored)
    expected = {
        key: copy.deepcopy(stored[key])
        for key in ("basic", "push", "media", "ai_translation")
    }
    expected[CONFIG_VERSION_KEY] = 0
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
    assert [group.enabled for group in groups] == [True, True, False]
    assert [group.check_interval_minutes for group in groups] == [0, 17, 17]
    assert [group.translate_enabled for group in groups] == [True, False, False]
    assert [group.notify_no_updates for group in groups] == [False, True, False]
    assert [group.filter_reposts_enabled for group in groups] == [True, False, True]
    assert [group.hide_original_when_translated for group in groups] == [
        False,
        False,
        True,
    ]
    assert all(
        not group.daily_check_enabled and not group.daily_check_times
        for group in groups
    )
    assert [group.account_keys for group in groups] == [
        ["alice"],
        ["q:#space", "q:#literal"],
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
    assert config["push"] == stored["push"]
    assert config[CONFIG_VERSION_KEY] == 0

    warnings = []
    monkeypatch.setattr(observability.logger, "warning", warnings.append)
    assert migrate_plugin_config(config) is True
    expected_push = copy.deepcopy(stored["push"])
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
    assert len(groups) == 3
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
