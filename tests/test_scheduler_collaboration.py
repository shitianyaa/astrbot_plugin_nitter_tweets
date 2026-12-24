"""调度器检查汇报、订阅协作入口与构造约束。"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config import subscriptions
from scheduler.config import SchedulerConfigReader
from scheduler.models import ScheduledCheckResult
from scheduler.reporting import SchedulerReporter
from scheduler.subscriptions import (
    change_subscriptions_locked,
    sync_import_config_groups,
)
from shared import scheduler_access
from shared.delivery_trace import record_warning, trace_delivery_task


def test_scheduler_tests_always_run_the_constructor():
    violations = []
    root = Path(__file__).parent
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        if "__new__" not in source:
            continue
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            if node.func.attr != "__new__":
                continue
            owner = ast.unparse(node.func.value).split(".")[-1]
            target = ast.unparse(node.args[0]).split(".")[-1] if node.args else ""
            if owner == "NitterTweetScheduler" or (
                owner == "object" and target == "NitterTweetScheduler"
            ):
                violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, f"Use make_scheduler() at {violations}"


def test_reporter_builds_ordered_targets_and_respects_empty_override(make_scheduler):
    scheduler = make_scheduler()
    reporter = SchedulerReporter(scheduler)
    group = scheduler.config_reader.global_group()
    group.users_info.users = ["nasa"]
    group.max_tweets_per_check = 3
    group.target_info.targets = ["merged", "ordinary"]
    group.target_info.invalid_targets = ["invalid"]
    scheduler.sender.merge_targets.add("merged")
    result = reporter.new_check_result("manual", group)
    assert result.users == ["nasa"]
    assert result.max_tweets_per_check == 3
    assert result.targets == ["ordinary", "merged"]
    assert result.invalid_targets == ["invalid"]
    override = reporter.new_check_result("manual", group, [])
    assert override.targets == override.invalid_targets == []
    assert group.targets == ["merged", "ordinary"]


def test_reporter_unknown_group_and_manual_reasons(make_scheduler):
    scheduler = make_scheduler(
        {"tweet_groups": [{"name": "列表", "group_id": "lists"}]},
        _merge_tweet_threshold=lambda: 4,
    )
    reporter = scheduler._reporter
    result = reporter.unknown_group_result("manual_command", "  missing  ")
    assert result.group_id == result.group_name == "missing"
    assert result.skipped_reason == "unknown_group"
    assert result.available_groups == ["列表 (lists)"]
    assert result.merge_tweet_threshold == 4
    assert reporter.unknown_group_result("manual", " ").group_id == "default"
    assert reporter.is_observable_check_reason(" MANUAL_command ")
    assert not reporter.is_observable_check_reason("interval:30m, daily:08:00")


def test_enabled_state_is_reported_once_per_transition_and_scheduler(
    make_scheduler, monkeypatch
):
    host = Mock()
    monkeypatch.setattr("shared.observability.logger", host)
    scheduler = make_scheduler()
    for enabled in (False, False, True, True):
        scheduler._log_enabled_state(enabled)
    make_scheduler()._log_enabled_state(True)
    assert host.debug.call_count == 3
    assert "闲置" in host.debug.call_args_list[0].args[0]
    assert "已启用" in host.debug.call_args_list[1].args[0]


@pytest.mark.asyncio
async def test_reporter_consumes_delivery_warning_once_and_redacts_both_outputs(
    make_scheduler, monkeypatch
):
    host, ring = Mock(), Mock()
    monkeypatch.setattr("shared.observability.logger", host)
    monkeypatch.setattr("shared.observability.log_buffer.append", ring)
    reporter = make_scheduler()._reporter
    result = ScheduledCheckResult(
        reason="interval:30m",
        users=["alice"],
        source_attempts={
            "alice": ["RSS=失败: https://private.invalid/rss", "HTML=成功"]
        },
    )

    @trace_delivery_task
    async def report_twice():
        record_warning("token=do-not-emit")
        reporter.log_check_result(result)
        reporter.log_check_result(result)

    await report_twice()
    host.warning.assert_called_once()
    host.info.assert_called_once()
    for output in (str(host.mock_calls), str(ring.mock_calls)):
        assert "抓取完整轨迹" in output and "投递提示" in output
        assert "private.invalid" not in output
        assert "do-not-emit" not in output


@pytest.mark.asyncio
async def test_summary_keeps_push_state_and_redacts_blacklist_errors(
    make_scheduler, monkeypatch
):
    host, ring = Mock(), Mock()
    monkeypatch.setattr("shared.observability.logger", host)
    monkeypatch.setattr("shared.observability.log_buffer.append", ring)
    scheduler = make_scheduler(
        {
            "tweet_groups": [
                {"name": "新闻", "group_id": "news", "watch_users": ["alice"]}
            ]
        },
        push_control_snapshot=AsyncMock(
            return_value={
                "paused": True,
                "active": {
                    "group_id": "news",
                    "stage": "prepare",
                    "current": 1,
                    "total": 2,
                },
                "groups": {"news": {"group_paused": True, "pending": ["alice"]}},
            }
        ),
    )
    scheduler.config_reader.parse_target_blocked_users = Mock(
        side_effect=RuntimeError("https://private.invalid/ Cookie: session=do-not-emit")
    )
    summary = await scheduler.status_summary()
    assert "目标作者黑名单: 读取失败" in summary
    assert "全局暂停：已生效" in summary
    assert "当前任务：新闻 · 准备媒体或翻译 1/2" in summary
    assert "新闻：已暂停，1 个源待重建基线" in summary
    host.warning.assert_called_once()
    ring.assert_called_once()
    for output in (summary, str(host.mock_calls), str(ring.mock_calls)):
        assert "private.invalid" not in output
        assert "do-not-emit" not in output


@pytest.mark.asyncio
async def test_public_locks_and_storage_keep_the_scheduler_state(make_scheduler):
    initialize = AsyncMock(side_effect=[False, True])
    scheduler = make_scheduler(_ensure_storage_ready=initialize)
    assert scheduler.check_lock is scheduler._check_lock
    assert scheduler.target_blacklist_lock is scheduler._target_blacklist_lock
    assert scheduler.check_lock is not scheduler.target_blacklist_lock
    assert not await scheduler.ensure_storage_ready()
    assert await scheduler.ensure_storage_ready()
    assert initialize.await_count == 2


@pytest.mark.asyncio
async def test_subscription_access_prefers_public_members_and_supports_legacy_fakes():
    scheduler = SimpleNamespace(
        check_lock=asyncio.Lock(),
        target_blacklist_lock=asyncio.Lock(),
        ensure_storage_ready=AsyncMock(return_value=True),
        _check_lock=asyncio.Lock(),
        _target_blacklist_lock=asyncio.Lock(),
        _ensure_storage_ready=AsyncMock(return_value=False),
        config_reader=SimpleNamespace(schedule_groups=Mock(return_value=[])),
        storage=SimpleNamespace(migrate_and_sync=AsyncMock()),
    )
    assert scheduler_access.check_lock(scheduler) is scheduler.check_lock
    assert (
        scheduler_access.target_blacklist_lock(scheduler)
        is scheduler.target_blacklist_lock
    )
    assert await sync_import_config_groups(scheduler) == ""
    scheduler.ensure_storage_ready.assert_awaited_once()
    scheduler.storage.migrate_and_sync.assert_awaited_once_with([])
    scheduler.ensure_storage_ready.side_effect = AttributeError("storage failure")
    with pytest.raises(AttributeError, match="storage failure"):
        await scheduler_access.ensure_storage_ready(scheduler)
    scheduler._ensure_storage_ready.assert_not_awaited()

    del (
        scheduler.check_lock,
        scheduler.target_blacklist_lock,
        scheduler.ensure_storage_ready,
    )
    assert scheduler_access.check_lock(scheduler) is scheduler._check_lock
    assert (
        scheduler_access.target_blacklist_lock(scheduler)
        is scheduler._target_blacklist_lock
    )
    assert not await scheduler_access.ensure_storage_ready(scheduler)
    scheduler._ensure_storage_ready.assert_awaited_once()


def test_subscription_config_edit_needs_only_a_reader(make_config):
    assert not hasattr(subscriptions, "change_subscriptions_locked")
    assert not hasattr(subscriptions, "sync_import_config_groups")
    config = make_config()
    reader = SchedulerConfigReader(config, context=None)
    result = subscriptions.apply_subscription_change(
        config,
        reader,
        subscriptions.default_import_group(reader),
        ["@NASA", "nasa", "invalid-user"],
        delete=False,
    )
    assert result.saved and config.saved == 1
    assert result.duplicates == ["nasa"]
    assert result.invalid == ["invalid-user"]
    assert result.affected == reader.schedule_group("default").users
    assert result.sync_error == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False])
async def test_subscription_sync_uses_callers_lock_after_save(make_config, ready):
    config = make_config()
    reader = SchedulerConfigReader(config, context=None)
    lock = asyncio.Lock()
    steps = []

    async def ensure_ready():
        steps.append(("ready", lock.locked(), config.saved))
        return ready

    async def sync(groups):
        steps.append(("sync", lock.locked(), groups[0].users))

    scheduler = SimpleNamespace(
        config_reader=reader,
        check_lock=lock,
        ensure_storage_ready=ensure_ready,
        storage=SimpleNamespace(migrate_and_sync=sync),
    )
    async with asyncio.timeout(2), lock:
        change = await change_subscriptions_locked(
            config,
            scheduler,
            subscriptions.default_import_group(reader),
            ["nasa"],
            delete=False,
        )
        assert lock.locked()
        expected = [("ready", True, 1)]
        if ready:
            expected.append(("sync", True, ["nasa"]))
        assert steps == expected
        duplicate = await change_subscriptions_locked(
            config, scheduler, reader.schedule_group("default"), ["NASA"], delete=False
        )
    assert change.saved and not duplicate.saved
    assert config.saved == 1
    assert change.sync_error == ("" if ready else "调度存储初始化未完成，请稍后重试")
    assert steps == expected
