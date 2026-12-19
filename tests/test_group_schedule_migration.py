"""Host upgrade and one-time subscription schedule migration contracts."""

import json
from pathlib import Path

import pytest

import config.compat as compat
from scheduler.config import SchedulerConfigReader

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"


def test_group_schedule_upgrade_survives_host_reload(tmp_path):
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from config import migrate_default_group_config, migrate_group_schedule

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    for switch in (True, False, None):
        path = tmp_path / f"{switch}.json"
        schedule = {
            "check_interval_minutes": 37,
            "notify_no_updates": True,
            "check_on_startup": True,
        }
        if switch is not None:
            schedule["schedule_enabled"] = switch
        groups = [
            {
                "group_id": key,
                "__template_key": key,
                "group_type": key,
                "enabled": key != "list",
                "interval_check_enabled": key != "tag",
                "check_interval_minutes": 1,
                "daily_check_times": ["12:00"],
            }
            for key in ("blogger", "tag", "list")
        ]
        path.write_text(
            json.dumps(
                {
                    "schedule": schedule,
                    "ai_translation": {"translate_enabled": True},
                    "push": {"tweet_groups": groups},
                }
            ),
            encoding="utf8",
        )

        def load():
            config = AstrBotConfig(str(path), schema=schema)
            compat.migrate_legacy_grouped_config(config)
            migrate_default_group_config(config)
            migrate_group_schedule(config)
            return config

        config = load()
        stored = config["push"]["tweet_groups"]
        assert [g["enabled"] for g in stored] == [bool(switch), bool(switch), False]
        assert [g["check_interval_minutes"] for g in stored] == [37, 0, 37]
        assert all(g["translate_enabled"] and g["notify_no_updates"] for g in stored)
        assert all(
            "interval_check_enabled" not in g and g["daily_check_times"] == ["12:00"]
            for g in stored
        )
        stored[0].update(
            enabled=True,
            check_interval_minutes=0,
            translate_enabled=False,
            notify_no_updates=False,
        )
        config.save_config()
        assert load()["push"]["tweet_groups"] == stored
        assert load()["push"]["tweet_groups"] == stored
        assert config["ai_translation"]["translate_enabled"]


def test_schedule_migration_failure_keeps_old_settings_for_retry():
    class Config(dict):
        def save_config(self):
            raise OSError("disk full")

    config = Config(
        schedule={"schedule_enabled": True},
        push={"tweet_groups": [{"group_id": "a", "interval_check_enabled": False}]},
    )
    with pytest.raises(OSError):
        compat.migrate_group_schedule(config)
    assert not config[compat.GROUP_SCHEDULE_MIGRATION_KEY]
    assert config["push"]["tweet_groups"] == [
        {"group_id": "a", "interval_check_enabled": False}
    ]
    recovered = dict(config)
    assert compat.migrate_group_schedule(recovered)
    assert recovered["push"]["tweet_groups"][0]["check_interval_minutes"] == 0


def test_first_install_and_legacy_subscription_schedule():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf8"))
    assert schema["schedule"]["invisible"]
    for template in schema["push"]["items"]["tweet_groups"]["templates"].values():
        items = template["items"]
        assert "interval_check_enabled" not in items
        assert items["check_interval_minutes"]["default"] == 30
        assert all(
            items[key]["default"] is False
            for key in ("enabled", "translate_enabled", "notify_no_updates")
        )
    config = {
        "watch_users": ["NASA"],
        "push_targets": ["telegram:FriendMessage:1"],
        "schedule": {"schedule_enabled": True, "check_interval_minutes": 45},
    }
    compat.migrate_default_group_config(config)
    compat.migrate_group_schedule(config)
    group = SchedulerConfigReader(config, None).schedule_groups()[0]
    assert (
        group.enabled and group.check_interval_minutes == 45 and group.users == ["NASA"]
    )
    assert not group.translate_enabled and not group.notify_no_updates
