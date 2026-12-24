"""Versioned startup migration and derived daily schedules."""

from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import config.migrations as migrations
import main
from config import CONFIG_VERSION_KEY, CURRENT_CONFIG_VERSION, migrate_plugin_config
from scheduler.config import SchedulerConfigReader
from storage import SQLiteStorage


@pytest.fixture
def warnings(monkeypatch):
    messages = []
    monkeypatch.setattr("shared.observability.logger.warning", messages.append)
    return messages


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
        (None, True),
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
        "daily_check_enabled": switch,
        "daily_check_times": times,
    }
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
        "FxTwitterClient",
        "TweetSender",
        "TweetTranslator",
        "NitterWebAPI",
    ):
        monkeypatch.setattr(main, service, Mock())
    monkeypatch.setattr("scheduler.runner.StorageAdapter", Mock())
    loop = AsyncMock()
    monkeypatch.setattr(main.NitterTweetScheduler, "_loop", loop)

    plugin = main.NitterTweetsPlugin(SimpleNamespace(), config)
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
