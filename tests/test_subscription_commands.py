"""订阅展示与推送目标限制。"""

from __future__ import annotations

import asyncio
import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from astrbot.core.config.astrbot_config import AstrBotConfig

import tests.scheduler_test_helpers as base
from config import config_get, migrate_plugin_config
from plugin_api.api import NitterWebAPI
from plugin_api.target_blacklist import WebAPITargetBlacklistMixin
from rendering.tweets import TweetMessageRenderer
from scheduler import NitterTweetScheduler
from scheduler.config import SchedulerConfigReader
from scheduler.models import ScheduledCheckResult, ScheduledPushResult, SourceStatus
from scheduler.runner_send import SchedulerSendMixin
from scheduler.runner_status import SchedulerStatusMixin
from shared import TweetItem, format_subscription_count, format_subscription_source
from storage import PushHistoryRecord, SQLiteStorage, StorageAdapter

# 订阅展示


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "writable", [True, False], ids=["save-raises", "no-save-method"]
)
@pytest.mark.parametrize(
    "command,args",
    [
        ("_cmd_tweets_import_impl", "newuser"),
        ("_cmd_tweets_delete_subscriptions_impl", "nasa"),
        ("_cmd_tag_import_impl", "#moon tags"),
        ("_cmd_tag_delete_impl", "#space tags"),
    ],
)
async def test_command_subscription_save_failure_never_claims_or_syncs_changes(
    make_config, make_subscription_plugin, command_event, command, args, writable
):
    data = {
        "tweet_groups": [
            {"group_id": "default", "watch_users": ["NASA", "bad user"]},
            {
                "group_id": "tags",
                "group_type": "tag",
                "watch_queries": [{"query": "space", "type": "tag"}, {"bad": 1}],
            },
        ],
    }
    config = make_config(data, save_error=OSError("disk full")) if writable else data
    plugin = make_subscription_plugin(config)
    before = deepcopy(dict(config))
    await asyncio.wait_for(getattr(plugin, command)(command_event, args), timeout=1)
    command_event.stop_event.assert_called_once()
    command_event.send.assert_awaited_once()
    message = command_event.send.await_args.args[0]
    assert "保存失败" in message and "已回滚" in message
    assert "已写入" not in message and "已删除" not in message
    assert "已更新运行时配置" not in message
    assert config == before
    if writable:
        assert config.save_calls == 1 and config.saved == 0
    plugin.scheduler._ensure_storage_ready.assert_not_awaited()
    plugin.scheduler.storage.migrate_and_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_tag_commands_keep_invalid_queries_and_report_sync_failure(
    make_config, make_subscription_plugin, command_event
):
    invalid = {"missing_query": True}
    config = make_config(
        push={
            "tweet_groups": [
                {
                    "group_id": "tags",
                    "group_type": "tag",
                    "watch_queries": [{"query": "#literal", "type": "phrase"}, invalid],
                },
            ]
        }
    )
    plugin = make_subscription_plugin(config)
    sync = plugin.scheduler.storage.migrate_and_sync
    sync.side_effect = [RuntimeError("offline"), None]
    await plugin._cmd_tag_import_impl(command_event, "[object Object] tags")
    assert "无效: 1 个" in command_event.send.await_args.args[0]
    assert config.save_calls == 0
    sync.assert_not_awaited()
    await asyncio.wait_for(
        plugin._cmd_tag_import_impl(command_event, "#Moon,#moon tags"), timeout=1
    )
    message = command_event.send.await_args.args[0]
    assert "新增查询: #Moon (tag)" in message and "数据库同步失败" in message
    assert "已写入" in message and "保存失败" not in message
    assert config_get(config, "tweet_groups")[0]["watch_queries"] == [
        "nitter-query:phrase:#literal",
        "#Moon",
        invalid,
    ]
    await asyncio.wait_for(
        plugin._cmd_tag_delete_impl(command_event, "#moon tags"), timeout=1
    )
    assert "已删除查询: #Moon (tag)" in command_event.send.await_args.args[0]
    assert config_get(config, "tweet_groups")[0]["watch_queries"] == [
        "nitter-query:phrase:#literal",
        invalid,
    ]
    assert config.saved == sync.await_count == 2


def _tweet(status_id: str = "1") -> TweetItem:
    return TweetItem(
        text=f"tweet {status_id}",
        link=f"https://x.com/nasa/status/{status_id}",
        published="",
    )


@pytest.mark.parametrize(
    ("group_type", "source", "count_label", "source_label"),
    [
        ("blogger", "nasa", "1 位博主", "@nasa"),
        ("tag", "q:#AI", "1 个搜索订阅", "搜索「#AI」"),
        ("list", "list:2081623084780671084", "1 个 List", "List 2081623084780671084"),
    ],
)
def test_type_aware_subscription_labels(
    group_type: str,
    source: str,
    count_label: str,
    source_label: str,
):
    assert format_subscription_count(1, group_type) == count_label
    assert format_subscription_source(source, group_type) == source_label
    summary = TweetMessageRenderer.format_batch_summary(
        [(source, "https://nitter.example", [_tweet()])],
        group_label="测试组",
        group_type=group_type,
    )
    assert count_label in summary


@pytest.mark.parametrize(
    ("group_type", "source", "source_label"),
    [
        ("tag", "q:#AI", "搜索「#AI」"),
        ("list", "list:2081623084780671084", "List 2081623084780671084"),
    ],
)
def test_check_messages_and_failure_summaries_hide_internal_prefixes(
    group_type: str,
    source: str,
    source_label: str,
):
    result = ScheduledCheckResult(
        reason="manual_command",
        group_id="g1",
        group_name="测试组",
        group_type=group_type,
        users=[source],
        targets=["telegram:FriendMessage:1"],
        initialized_users={source: 1},
        no_new_users=[source],
        empty_users=[source],
        failed_users={f"{source}:123": "boom"},
    )

    message = result.format_message()
    brief = result.format_structured_task_log()
    failure_summary = SchedulerSendMixin._append_fetch_failure_summary(
        "",
        {source: "boom"},
        group_type=group_type,
    )
    combined = f"{message}\n{brief}\n{failure_summary}"

    assert source_label in combined
    assert "订阅源返回空结果" in message
    assert "RSS 无有效推文 ID" not in combined
    assert "已记录索引" not in combined
    assert "@q:" not in combined
    assert "@list:" not in combined


def test_empty_html_result_is_not_reported_as_no_new_tweets():
    source = "q:#AI"
    result = ScheduledCheckResult(
        reason="interval:20m",
        group_id="g1",
        group_name="测试组",
        group_type="tag",
        users=[source],
        targets=["telegram:FriendMessage:1"],
        empty_users=[source],
        source_statuses={source: "empty"},
        source_attempts={
            source: [
                "nitter.top=登录/维护/错误页",
                "nitter.poast.org=HTTP 403",
            ]
        },
    )

    message = result.format_message()
    brief = result.format_structured_task_log()

    assert "抓取状态: 返回空结果 1 个" in message
    assert "水位状态: 未更新 1 个" in message
    assert "订阅源返回空结果" in message
    assert "实例结果" in message
    assert "本次没有发现需要推送的新推文。" not in message
    assert "抓取状态: 返回空结果 1 个" in brief


def test_structured_log_shows_effective_instance_from_single_success_attempt():
    result = ScheduledCheckResult(
        reason="interval:20m",
        group_id="g1",
        group_name="测试组",
        group_type="blogger",
        users=["nasa"],
        source_attempts={"nasa": ["nitter.example=成功"]},
    )

    structured = result.format_structured_task_log()

    assert "生效实例: nitter.example" in structured


def test_structured_log_keeps_all_operational_warnings_and_accurate_labels():
    source = "list:2081623084780671084"
    failed_source = "list:2081623084780671085"
    result = ScheduledCheckResult(
        reason="interval:20m",
        group_id="g1",
        group_name="测试组",
        group_type="list",
        users=[source, failed_source],
        targets=["telegram:FriendMessage:1", "telegram:FriendMessage:2"],
        invalid_targets=["bad-target"],
        source_statuses={
            source: SourceStatus.BASELINE_REBUILT,
            failed_source: SourceStatus.BASELINE_REBUILD_FAILED,
        },
        source_attempts={source: ["nitter.top=HTTP 403", "nitter.example=成功"]},
        baseline_rebuilt_users={source: 20},
        baseline_rebuild_failed_users={failed_source: "write token=secret failed"},
        pushes=[
            ScheduledPushResult(
                username=source,
                new_count=2,
                success_targets=1,
                total_targets=2,
            )
        ],
        delivery_warnings=["媒体部分失败", "媒体部分失败"],
        plain_text_filtered=3,
        target_blocked_filtered=1,
        media_only_skipped=2,
        media_only_retrying=1,
        max_tweets_per_check=5,
    )

    structured = result.format_structured_task_log(duration_ms=1250)
    detailed = result.format_structured_task_log()

    assert "生效实例: nitter.example" in structured
    assert "轮换轨迹: List 2081623084780671084" in structured
    assert "抓取状态: 已重建基准 1 个、基准未重建 1 个" in structured
    assert "水位状态: 已重建 1 个、未更新 1 个" in structured
    assert "过滤纯文本 3 条" in structured
    assert "过滤转发" not in structured
    assert "成功推送 1/2 个目标" in structured
    assert "目标黑名单过滤 1 条" in structured
    assert "仅媒体策略跳过 2 条" in structured
    assert "媒体待重试 1 条" in structured
    assert "扫描未完整，自动重建基准:" in structured
    assert "基准重建失败:" in structured
    assert "token=***" in structured
    assert "无效推送目标: bad-target" in structured
    assert structured.count("媒体部分失败") == 1
    assert "任务耗时: 1.2 秒" in structured
    assert "token=***" in detailed
    assert "token=secret" not in detailed
    assert result.needs_attention is True


def test_brief_scheduler_log_uses_warning_for_partial_delivery(
    monkeypatch, make_scheduler
):
    scheduler = make_scheduler()
    result = ScheduledCheckResult(
        reason="interval:20m",
        pushes=[
            ScheduledPushResult(
                username="nasa",
                new_count=1,
                success_targets=0,
                total_targets=1,
            )
        ],
    )
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    scheduler._log_check_result(result, duration_ms=20)

    mock_logger.warning.assert_called_once()
    assert "成功推送 0/1 个目标" in mock_logger.warning.call_args.args[0]
    mock_logger.info.assert_not_called()


def test_structured_log_all_success_needs_no_attention_and_logs_info_only(
    monkeypatch, make_scheduler
):
    scheduler = make_scheduler()
    source = "list:2081623084780671084"
    result = ScheduledCheckResult(
        reason="interval:20m",
        group_id="g-success",
        group_name="全部成功组",
        group_type="list",
        users=[source],
        targets=["telegram:FriendMessage:1"],
        invalid_targets=[],
        pushes=[
            ScheduledPushResult(
                username=source,
                new_count=1,
                success_targets=1,
                total_targets=1,
            )
        ],
    )

    assert result.needs_attention is False

    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    scheduler._log_check_result(result, duration_ms=100)

    mock_logger.info.assert_called_once()
    mock_logger.warning.assert_not_called()
    assert "成功推送 1/1 个目标" in mock_logger.info.call_args.args[0]


def test_plain_list_fetch_failure_keeps_the_list_id_as_the_source():
    source = "list:2081623084780671084"
    result = ScheduledCheckResult(
        reason="manual_command",
        group_type="list",
        users=[source],
        failed_users={source: "boom"},
    )

    message = result.format_message()

    assert "List 2081623084780671084: boom" in message
    assert "推文 2081623084780671084" not in message


def test_tag_query_ending_in_numeric_segment_is_not_treated_as_tweet_suffix():
    source = "q:release:2026"
    result = ScheduledCheckResult(
        reason="manual_command",
        group_type="tag",
        users=[source],
        failed_users={source: "boom"},
    )

    assert "搜索「release:2026」: boom" in result.format_message()


def test_history_serialization_uses_list_subscription_source():
    record = PushHistoryRecord(
        id=1,
        group_id="lists1",
        username="list:2081623084780671084",
        status_id="123",
        original_link="https://x.com/nasa/status/123",
        target_umo="telegram:FriendMessage:1",
        source="scheduled",
        instance="https://nitter.example",
        pushed_at=1,
        tweet=_tweet("123"),
        delivery_status="success",
        delivery_error="",
    )

    rows = NitterWebAPI._group_history_records(
        [record],
        {"lists1": "列表"},
        {
            "lists1": SimpleNamespace(
                group_type="list",
                targets=["telegram:FriendMessage:1"],
            )
        },
    )

    assert rows[0]["group_type"] == "list"
    assert rows[0]["author_username"] == "nasa"
    assert rows[0]["subscription_source"] == "List 2081623084780671084"
    assert "@list:" not in rows[0]["subscription_source"]


def test_status_summary_does_not_read_or_display_seen_indexes():
    config = {
        "schedule_enabled": True,
        "tweet_groups": [
            {
                "name": "列表",
                "group_id": "lists1",
                "group_type": "list",
                "watch_lists": ["2081623084780671084"],
                "push_targets": ["telegram:FriendMessage:1"],
            }
        ],
    }
    groups = SchedulerConfigReader(config, context=None).schedule_groups()
    status = SchedulerStatusMixin.__new__(SchedulerStatusMixin)
    status.config = config
    status.is_running = True
    status.schedule_enabled = True
    status._schedule_groups = lambda **_kwargs: groups
    status._merge_tweet_threshold = lambda: 2
    status._get_seen_map = AsyncMock(side_effect=AssertionError("must not read seen"))

    summary = __import__("asyncio").run(status.status_summary())

    assert "1 个 List" in summary
    assert "已记录索引" not in summary
    status._get_seen_map.assert_not_awaited()


def test_format_message_redacts_instance_urls_and_sanitizes_failed_and_rebuild():
    """Verify format_message applies sanitize_diagnostic and redact_instance_urls to failed/rebuild users."""
    result = ScheduledCheckResult(
        reason="scheduled",
        group_type="blogger",
        users=["nasa", "spacex"],
        failed_users={
            "nasa": "fetch failed at http://192.168.1.50:8080/timeline?token=secret123"
        },
        baseline_rebuild_failed_users={
            "spacex": "rebuild failed at https://nitter.internal/rebuild?key=supersecret"
        },
    )
    msg = result.format_message()
    assert "http://192.168.1.50:8080" not in msg
    assert "https://nitter.internal" not in msg
    assert "secret123" not in msg
    assert "supersecret" not in msg
    assert "实例地址" in msg


def test_status_summary_displays_fetch_backend():
    """Verify /推文状态 summary outputs the configured fetch_backend mode."""

    class _DummyStatus(SchedulerStatusMixin):
        def __init__(self, config: dict):
            self.config = config
            self.is_running = True
            self.schedule_enabled = True

        def _schedule_groups(self, **kwargs):
            return SchedulerConfigReader(self.config, context=None).schedule_groups()

        def _merge_tweet_threshold(self) -> int:
            return 2

    config_mix = {
        "schedule_enabled": True,
        "fetch_backend": "mix",
        "tweet_groups": [
            {
                "name": "博主组",
                "group_id": "bloggers",
                "group_type": "blogger",
                "watch_users": ["alice"],
            }
        ],
    }
    summary_mix = __import__("asyncio").run(_DummyStatus(config_mix).status_summary())
    assert "抓取策略: mix (FxTwitter 优先 + 自建 Nitter 容灾)" in summary_mix
    assert "敏感推文过滤: 关闭" in summary_mix

    summary_fx = __import__("asyncio").run(
        _DummyStatus(dict(config_mix, fetch_backend="fx")).status_summary()
    )
    assert "抓取策略: fx (纯 FxTwitter API 抓取)" in summary_fx

    summary_nitter = __import__("asyncio").run(
        _DummyStatus(dict(config_mix, fetch_backend="nitter")).status_summary()
    )
    assert "抓取策略: nitter (纯自建 Nitter 实例抓取)" in summary_nitter
    assert "敏感推文过滤: 仅 Nitter 对新推文不生效" in summary_nitter


# 推送目标黑名单

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,username,expected",
    [("add", "SpaceX", ["NASA", "SpaceX"]), ("remove", "nasa", [])],
)
@pytest.mark.parametrize("fail", [False, True])
async def test_blacklist_command_preserves_unrelated_raw_entries_and_rolls_back(
    make_config,
    make_subscription_plugin,
    command_event,
    action,
    username,
    expected,
    fail,
):
    target = "telegram:FriendMessage:1"
    other = "telegram:FriendMessage:2"
    entries = [
        {"target_umo": other, "blocked_users": ["@user", "user", "bad name"]},
        {"target_umo": "not-a-target", "blocked_users": ["broken user"]},
        {"target_umo": target, "blocked_users": ["@NASA"]},
        {"target_umo": other, "blocked_users": ["other"]},
        {"target_umo": target, "blocked_users": ["nasa"]},
    ]
    config = make_config(
        push={"target_blocked_users": entries, "send_target_interval": 2},
        save_error=OSError("disk full") if fail else None,
    )
    plugin = make_subscription_plugin(config)
    before = deepcopy(dict(config))
    command = getattr(plugin, f"_cmd_target_blacklist_{action}_impl")
    await command(command_event, f"{target} {username}")
    command_event.stop_event.assert_called_once()
    message = command_event.send.await_args.args[0]
    assert config.save_calls == 1
    if fail:
        assert "保存失败" in message
        assert config == before and config["push"]["target_blocked_users"] is entries
        return
    assert "保存失败" not in message
    stored = config["push"]["target_blocked_users"]
    assert [item for item in stored if item["target_umo"] != target] == [
        entries[1],
        entries[0],
        entries[3],
    ]
    assert [
        item["blocked_users"] for item in stored if item["target_umo"] == target
    ] == ([expected] if expected else [])


class _WebAPITargetBlacklist(WebAPITargetBlacklistMixin):
    """Minimal mixin host with the scheduler/config wiring the real API uses."""

    def __init__(self, scheduler, config):
        self.scheduler = scheduler
        self.config = config

    @staticmethod
    def _ok(**payload):
        return {"success": True, "error": "", **payload}

    @staticmethod
    def _error(error):
        return {"success": False, "error": str(error or "操作失败")}


class TargetBlacklistTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = TemporaryDirectory()
        self.schedulers = []
        db_path = Path(self.temp_dir.name) / "nitter_tweets.db"
        self.storage_patch = patch.object(
            StorageAdapter,
            "_init_sqlite",
            return_value=SQLiteStorage(db_path),
        )
        self.storage_patch.start()

    async def asyncTearDown(self):
        for scheduler in self.schedulers:
            scheduler.storage.close()
        self.storage_patch.stop()
        self.temp_dir.cleanup()

    def _create_scheduler(self, config, nitter, sender):
        config.setdefault("send_target_interval", 0)
        config.setdefault("send_user_interval", 0)
        scheduler = NitterTweetScheduler(
            base._Owner(),
            context=None,
            config=config,
            nitter=nitter,
            media=base._Media(),
            sender=sender,
            translator=base._Translator(),
        )
        self.schedulers.append(scheduler)
        return scheduler

    def test_target_blacklist_parser_normalizes_and_deduplicates(self):
        config = {
            "target_blocked_users": {
                "group:123": ["@NASA", "nasa", "bad-name"],
                "telegram:FriendMessage:9": ["OpenAI"],
            }
        }
        info = SchedulerConfigReader(config, context=None).parse_target_blocked_users()

        self.assertEqual(info.blocked_users["aiocqhttp:GroupMessage:123"], ["NASA"])
        self.assertEqual(info.blocked_users["telegram:FriendMessage:9"], ["OpenAI"])
        self.assertEqual(info.invalid_users["aiocqhttp:GroupMessage:123"], ["bad-name"])
        self.assertEqual(info.duplicate_users["aiocqhttp:GroupMessage:123"], ["nasa"])

    def test_raw_entries_preserves_invalid_and_duplicate_items(self):
        config = {
            "target_blocked_users": {
                "group:123": ["@NASA", "nasa", "bad-name"],
                "not-a-target": ["user_ok"],
                "telegram:FriendMessage:9": ["OpenAI"],
            }
        }
        reader = SchedulerConfigReader(config, context=None)
        info = reader.parse_target_blocked_users()

        # raw_entries keeps every entry, including the invalid target.
        self.assertEqual(len(info.raw_entries), 3)
        raw_by_target = {
            persist_text: (normalized, raw_users)
            for normalized, persist_text, raw_users in info.raw_entries
        }
        self.assertEqual(
            raw_by_target["aiocqhttp:GroupMessage:123"],
            ("aiocqhttp:GroupMessage:123", ["@NASA", "nasa", "bad-name"]),
        )
        # Invalid target: normalized is None, raw users preserved verbatim.
        self.assertIn("not-a-target", raw_by_target)
        self.assertEqual(
            raw_by_target["not-a-target"],
            (None, ["user_ok"]),
        )
        self.assertEqual(
            raw_by_target["telegram:FriendMessage:9"],
            ("telegram:FriendMessage:9", ["OpenAI"]),
        )

        # Serializing raw_entries rebuilds the full configuration (sorting by
        # target text), including the invalid target and duplicate users.
        serialized = reader.serialize_target_blocked_users(
            [
                (persist_text, raw_users)
                for _, persist_text, raw_users in info.raw_entries
            ]
        )
        self.assertEqual(
            serialized,
            [
                {
                    "target_umo": "aiocqhttp:GroupMessage:123",
                    "blocked_users": ["@NASA", "nasa", "bad-name"],
                },
                {"target_umo": "not-a-target", "blocked_users": ["user_ok"]},
                {"target_umo": "telegram:FriendMessage:9", "blocked_users": ["OpenAI"]},
            ],
        )
        # Round-trips back through the parser, still preserving the invalid
        # target and the duplicate/invalid usernames.
        reparsed = reader.parse_target_blocked_users(serialized)
        self.assertEqual(reparsed.invalid_targets, ["not-a-target"])
        self.assertEqual(
            reparsed.invalid_users["aiocqhttp:GroupMessage:123"], ["bad-name"]
        )
        self.assertEqual(
            reparsed.duplicate_users["aiocqhttp:GroupMessage:123"], ["nasa"]
        )

    def test_plugin_schema_defines_items_for_object_nodes(self):
        schema_path = _ROOT / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))

        def assert_object_items(node, path="schema"):
            if not isinstance(node, dict):
                return
            if node.get("type") == "object":
                self.assertIn("items", node, path)
                assert_object_items(node["items"], f"{path}.items")
            for key, value in node.items():
                if key != "items":
                    assert_object_items(value, f"{path}.{key}")

        assert_object_items(schema)

    def test_plugin_schema_declares_target_blacklist_as_list(self):
        schema = json.loads((_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(
            schema["push"]["items"]["target_blocked_users"]["type"], "list"
        )
        self.assertNotIn("target_blocked_users", schema)
        self.assertTrue(schema["push"]["items"]["target_blocked_users"]["invisible"])

    def test_serialize_target_blocked_users_round_trips_through_parser(self):
        reader = SchedulerConfigReader({}, context=None)
        blocked = {
            "aiocqhttp:GroupMessage:123": ["NASA", "OpenAI"],
            "telegram:FriendMessage:9": ["OpenAI"],
        }
        serialized = reader.serialize_target_blocked_users(blocked)
        self.assertEqual(
            serialized,
            [
                {
                    "target_umo": "aiocqhttp:GroupMessage:123",
                    "blocked_users": ["NASA", "OpenAI"],
                },
                {"target_umo": "telegram:FriendMessage:9", "blocked_users": ["OpenAI"]},
            ],
        )
        parsed = reader.parse_target_blocked_users(serialized).blocked_users
        self.assertEqual(parsed, blocked)

    def test_astrbot_config_integrity_keeps_list_blacklist(self):
        """Real AstrBotConfig integrity check preserves list-shaped target blacklist."""
        reader = SchedulerConfigReader({}, context=None)
        stored = reader.serialize_target_blocked_users(
            {
                "aiocqhttp:GroupMessage:123": ["NASA"],
                "telegram:FriendMessage:9": ["OpenAI"],
            }
        )
        schema = json.loads((_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "list_blacklist.json"
            path.write_text(
                json.dumps({"push": {"target_blocked_users": stored}}),
                encoding="utf-8",
            )
            config = AstrBotConfig(str(path), schema=schema)
            self.assertEqual(config["push"]["target_blocked_users"], stored)

    def test_legacy_dict_blacklist_survives_host_upgrade_and_reload(self):
        stored = {
            "aiocqhttp:GroupMessage:123": ["NASA"],
            "telegram:FriendMessage:9": ["OpenAI"],
        }
        schema = json.loads((_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "dict_blacklist.json"
            path.write_text(
                json.dumps({"push": {"target_blocked_users": stored}}),
                encoding="utf-8",
            )
            config = AstrBotConfig(str(path), schema=schema)
            self.assertEqual(config["push"]["target_blocked_users"], stored)
            self.assertTrue(migrate_plugin_config(config))
            reloaded = AstrBotConfig(str(path), schema=schema)
            self.assertFalse(migrate_plugin_config(reloaded))
            self.assertEqual(reloaded, config)
            self.assertIsInstance(reloaded["push"]["target_blocked_users"], list)
            self.assertEqual(
                SchedulerConfigReader(reloaded, None).target_blocked_users(), stored
            )

    def test_migrate_target_blocked_users_converts_dict_to_list(self):
        config = {
            "push": {
                "target_blocked_users": {
                    "aiocqhttp:GroupMessage:123": ["NASA"],
                }
            }
        }
        changed = migrate_plugin_config(config)
        self.assertTrue(changed)
        self.assertEqual(
            config["push"]["target_blocked_users"],
            [{"target_umo": "aiocqhttp:GroupMessage:123", "blocked_users": ["NASA"]}],
        )
        # Second call is a no-op.
        self.assertFalse(migrate_plugin_config(config))

    def test_migrate_target_blocked_users_normalizes_raw_values(self):
        config = {
            "push": {
                "target_blocked_users": {
                    "aiocqhttp:GroupMessage:123": "NASA\nOpenAI，SpaceX",
                    "telegram:FriendMessage:9": None,
                    "lark:GroupMessage:chat-1": "NASA",
                    "weixin_oc:FriendMessage:8": ["A", "B"],
                }
            }
        }
        changed = migrate_plugin_config(config)
        self.assertTrue(changed)
        self.assertEqual(
            config["push"]["target_blocked_users"],
            [
                {
                    "target_umo": "aiocqhttp:GroupMessage:123",
                    "blocked_users": ["NASA", "OpenAI", "SpaceX"],
                },
                {
                    "target_umo": "telegram:FriendMessage:9",
                    "blocked_users": [],
                },
                {
                    "target_umo": "lark:GroupMessage:chat-1",
                    "blocked_users": ["NASA"],
                },
                {
                    "target_umo": "weixin_oc:FriendMessage:8",
                    "blocked_users": ["A", "B"],
                },
            ],
        )

    def test_host_drops_flat_blacklist_without_overriding_grouped_data(self):
        schema = json.loads((_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        target = "aiocqhttp:GroupMessage:123"
        canonical = [{"target_umo": target, "blocked_users": ["NASA"]}]
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "blacklist.json"
            for current in ([], canonical):
                stored = {
                    "push": {"target_blocked_users": current},
                    "target_blocked_users": {target: ["OpenAI"]},
                }
                path.write_text(json.dumps(stored), encoding="utf-8")
                config = AstrBotConfig(str(path), schema=schema)
                self.assertNotIn("target_blocked_users", config)
                self.assertTrue(migrate_plugin_config(config))
                reloaded = AstrBotConfig(str(path), schema=schema)
                self.assertFalse(migrate_plugin_config(reloaded))
                self.assertEqual(reloaded["push"]["target_blocked_users"], current)

    def test_bare_digit_is_not_treated_as_target_umo(self):
        """Bare digits stay usernames, not group targets (no ambiguity)."""
        from command_handlers.target_blacklist import TargetBlacklistCommandMixin

        self.assertFalse(TargetBlacklistCommandMixin._looks_like_target_umo("123"))
        self.assertTrue(TargetBlacklistCommandMixin._looks_like_target_umo("group:123"))
        self.assertTrue(
            TargetBlacklistCommandMixin._looks_like_target_umo(
                "aiocqhttp:GroupMessage:123"
            )
        )

    async def test_dashboard_update_preserves_unrelated_invalid_entries(self):
        class SavingConfig(dict):
            def save_config(self):
                pass

        config = SavingConfig(
            {
                "push": {
                    "target_blocked_users": [
                        {
                            "target_umo": "telegram:FriendMessage:1",
                            "blocked_users": ["user1"],
                        },
                        {
                            "target_umo": "not-a-target",
                            "blocked_users": ["user_ok"],
                        },
                        {
                            "target_umo": "telegram:FriendMessage:2",
                            "blocked_users": ["bad user", "user2"],
                        },
                    ]
                }
            }
        )
        scheduler = self._create_scheduler(
            config, base._SchedulerNitter({}), base._Sender()
        )
        api = _WebAPITargetBlacklist(scheduler, config)

        result = await api.update_target_blacklist(
            {
                "target_umo": "telegram:FriendMessage:1",
                "blocked_users": ["user1", "user3"],
            }
        )
        self.assertTrue(result["success"])

        stored = config["push"]["target_blocked_users"]
        by_target = {item["target_umo"]: item["blocked_users"] for item in stored}
        # Updated target keeps its new normalized users.
        self.assertEqual(by_target["telegram:FriendMessage:1"], ["user1", "user3"])
        # Unrelated invalid target and invalid usernames survive.
        self.assertIn("not-a-target", by_target)
        self.assertEqual(by_target["not-a-target"], ["user_ok"])
        self.assertEqual(by_target["telegram:FriendMessage:2"], ["bad user", "user2"])

    async def test_dashboard_update_adds_new_target(self):
        class SavingConfig(dict):
            def save_config(self):
                pass

        config = SavingConfig(
            {
                "push": {
                    "target_blocked_users": [
                        {
                            "target_umo": "telegram:FriendMessage:1",
                            "blocked_users": ["user1"],
                        },
                    ]
                }
            }
        )
        scheduler = self._create_scheduler(
            config, base._SchedulerNitter({}), base._Sender()
        )
        api = _WebAPITargetBlacklist(scheduler, config)

        result = await api.update_target_blacklist(
            {
                "target_umo": "telegram:FriendMessage:9",
                "blocked_users": ["newuser"],
            }
        )
        self.assertTrue(result["success"])

        stored = config["push"]["target_blocked_users"]
        by_target = {item["target_umo"]: item["blocked_users"] for item in stored}
        self.assertIn("telegram:FriendMessage:9", by_target)
        self.assertEqual(by_target["telegram:FriendMessage:9"], ["newuser"])
        self.assertEqual(by_target["telegram:FriendMessage:1"], ["user1"])

    async def test_dashboard_update_collapses_duplicate_target_entries(self):
        class SavingConfig(dict):
            def save_config(self):
                pass

        config = SavingConfig(
            {
                "push": {
                    "target_blocked_users": [
                        {
                            "target_umo": "telegram:FriendMessage:1",
                            "blocked_users": ["user1"],
                        },
                        {
                            "target_umo": "telegram:FriendMessage:1",
                            "blocked_users": ["user2"],
                        },
                    ]
                }
            }
        )
        scheduler = self._create_scheduler(
            config, base._SchedulerNitter({}), base._Sender()
        )
        api = _WebAPITargetBlacklist(scheduler, config)

        result = await api.update_target_blacklist(
            {
                "target_umo": "telegram:FriendMessage:1",
                "blocked_users": ["user1", "user3"],
            }
        )
        self.assertTrue(result["success"])

        stored = config["push"]["target_blocked_users"]
        matches = [
            item for item in stored if item["target_umo"] == "telegram:FriendMessage:1"
        ]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["blocked_users"], ["user1", "user3"])

    async def test_dashboard_update_rollback_restores_original_config(self):
        class FailingConfig(dict):
            def save_config(self):
                raise RuntimeError("disk full")

        config = FailingConfig(
            {
                "push": {
                    "target_blocked_users": [
                        {
                            "target_umo": "telegram:FriendMessage:1",
                            "blocked_users": ["user1"],
                        },
                        {
                            "target_umo": "not-a-target",
                            "blocked_users": ["user_ok"],
                        },
                    ]
                },
            }
        )
        scheduler = self._create_scheduler(
            config, base._SchedulerNitter({}), base._Sender()
        )
        api = _WebAPITargetBlacklist(scheduler, config)

        result = await api.update_target_blacklist(
            {
                "target_umo": "telegram:FriendMessage:1",
                "blocked_users": ["user1", "user3"],
            }
        )
        self.assertFalse(result["success"])
        self.assertIn("保存失败", result["error"])

        # Rollback restores the original full configuration, invalid entries
        # included.
        stored = config["push"]["target_blocked_users"]
        by_target = {item["target_umo"]: item["blocked_users"] for item in stored}
        self.assertEqual(by_target["telegram:FriendMessage:1"], ["user1"])
        self.assertIn("not-a-target", by_target)

    async def test_scheduler_filters_per_target_and_keeps_seen_shared(self):
        target_one = "telegram:FriendMessage:1"
        target_two = "telegram:FriendMessage:2"
        config = {
            "schedule_enabled": True,
            "target_blocked_users": {target_one: ["blocked"]},
            "tweet_groups": [
                {
                    "name": "目标黑名单",
                    "group_id": "target_blacklist",
                    "group_type": "blogger",
                    "watch_users": ["source"],
                    "push_targets": [target_one, target_two],
                    "filter_reposts_enabled": False,
                    "enabled": True,
                }
            ],
            "send_target_interval": 0,
            "send_user_interval": 0,
        }
        scans = base._SchedulerNitter(
            {
                "source": [
                    {
                        "tweets": [
                            base.TweetItem(
                                "seed", "https://x.com/source/status/100", ""
                            )
                        ],
                        "scanned_status_ids": ["100"],
                    },
                    {
                        "tweets": [
                            base.TweetItem(
                                "allowed", "https://x.com/source/status/102", ""
                            ),
                            base.TweetItem(
                                "blocked",
                                "https://x.com/blocked/status/101",
                                "",
                                is_retweet=True,
                                reposted_by="source",
                            ),
                            base.TweetItem(
                                "seed", "https://x.com/source/status/100", ""
                            ),
                        ],
                        "scanned_status_ids": ["102", "101", "100"],
                    },
                ]
            }
        )
        sender = base._Sender()
        scheduler = self._create_scheduler(config, scans, sender)
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )

        await scheduler.run_check(
            reason="blacklist_init", group_name="target_blacklist"
        )
        result = await scheduler.run_check(
            reason="blacklist_new", group_name="target_blacklist"
        )

        sent_by_target = {
            target: [
                status_id
                for umo, _, _, status_ids in sender.sent
                if umo == target
                for status_id in status_ids
            ]
            for target in (target_one, target_two)
        }
        self.assertEqual(sent_by_target[target_one], ["102"])
        self.assertEqual(sent_by_target[target_two], ["102", "101"])
        self.assertEqual(result.target_blocked_filtered, 1)
        seen = await scheduler.storage.get_seen_ids("target_blacklist", "source")
        self.assertIn("101", seen)
        self.assertIn("102", seen)

    async def test_blacklist_parse_failure_does_not_abort_delivery(self):
        target = "telegram:FriendMessage:3"
        scheduler = self._create_scheduler(
            {"target_blocked_users": {}},
            base._SchedulerNitter({}),
            base._Sender(),
        )
        scheduler.config_reader.target_blocked_users = lambda: (_ for _ in ()).throw(
            RuntimeError("invalid blacklist")
        )
        batch = SimpleNamespace(
            username="source",
            tweets=[base.TweetItem("source", "https://x.com/source/status/1", "")],
        )
        result = SimpleNamespace(target_blocked_filtered=0)

        allowed, filtered = scheduler._tweets_for_target(batch, target, result)

        self.assertEqual(allowed, batch.tweets)
        self.assertEqual(filtered, 0)
        self.assertEqual(result.target_blocked_filtered, 0)

    async def test_status_reports_blacklist_parse_failure(self):
        config = {
            "tweet_groups": [
                {
                    "name": "状态黑名单",
                    "group_id": "blacklist_status",
                    "group_type": "blogger",
                    "watch_users": ["source"],
                    "push_targets": ["telegram:FriendMessage:3"],
                    "enabled": True,
                }
            ]
        }
        scheduler = self._create_scheduler(
            config,
            base._SchedulerNitter({}),
            base._Sender(),
        )
        scheduler.config_reader.parse_target_blocked_users = lambda: (
            _ for _ in ()
        ).throw(RuntimeError("invalid blacklist"))

        summary = await scheduler.status_summary()

        self.assertIn("目标作者黑名单: 读取失败", summary)
