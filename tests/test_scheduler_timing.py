"""调度时间槽、生命周期、推送控制与检查汇报。

每日检查以 `_last_daily_check` 为基准判断“是否跨过了配置时刻”。启动时必须
先锚定基准，否则基准为 None 会让所有已配置时刻在第一轮全部命中，在启动后立刻触发一批检查。
"""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

import scheduler as scheduler_module
from config import subscriptions
from delivery.outcomes import SendOutcome, send_chunk_with_receipts
from scheduler.config import SchedulerConfigReader
from scheduler.models import ScheduledCheckResult
from scheduler.reporting import SchedulerReporter
from scheduler.runner import CN_TZ
from scheduler.subscriptions import (
    change_subscriptions_locked,
    sync_import_config_groups,
)
from scheduler.timing import ScheduleTimingTracker
from shared import log_buffer, scheduler_access
from shared.delivery_trace import record_warning, trace_delivery_task
from shared.push_control import before_platform_send
from tests.conftest import make_scheduler
from tests.scheduler_test_helpers import (
    SQLiteSchedulerCase,
    _BlockingMedia,
    _MultiUserNitter,
    _RaisingSummarySender,
    _SchedulerNitter,
    _Sender,
    make_tweet,
)

# 定时检查槽位


def _group(
    *,
    interval: bool = False,
    daily_times: list[tuple[int, int]] | None = None,
) -> SimpleNamespace:
    times = daily_times if daily_times is not None else [(9, 0), (21, 0)]
    return SimpleNamespace(
        group_id="g1",
        check_interval_minutes=30 if interval else 0,
        daily_check_enabled=bool(times),
        daily_check_times=times,
    )


def _at(hour: int, minute: int, second: int = 0) -> dt.datetime:
    return dt.datetime(2026, 7, 26, hour, minute, second, tzinfo=CN_TZ)


def _storage_gate_scheduler():
    group_config = {
        "group_id": "g1",
        "name": "g1",
        "group_type": "blogger",
        "enabled": True,
        "watch_users": ["g1"],
        "push_targets": ["telegram:FriendMessage:1"],
    }
    scheduler = make_scheduler(config={"tweet_groups": [group_config]})
    group = scheduler.config_reader.schedule_group("g1")
    scheduler._run_check_unlocked = AsyncMock(
        return_value=scheduler._new_check_result("manual_command", group)
    )
    return scheduler, group


def test_daily_times_do_not_all_fire_after_startup():
    scheduler = make_scheduler()
    group = _group()

    assert scheduler._scheduled_reasons(group, _at(14, 0)) == []
    # 第二轮不再走启动分支，若基准未锚定这里会补出全部每日时刻。
    assert scheduler._scheduled_reasons(group, _at(14, 0, 30)) == []
    assert scheduler._scheduled_reasons(group, _at(20, 59)) == []


def test_daily_fires_once_when_configured_time_passes():
    scheduler = make_scheduler()
    group = _group(daily_times=[(21, 0)])

    assert scheduler._scheduled_reasons(group, _at(20, 59)) == []
    assert scheduler._scheduled_reasons(group, _at(21, 0)) == ["daily:21:00"]

    # 执行后记账（_consume_schedule_slots 的效果），不得重复触发。
    scheduler._last_daily_check[group.group_id] = _at(21, 0)
    assert scheduler._scheduled_reasons(group, _at(21, 0, 30)) == []
    assert scheduler._scheduled_reasons(group, _at(22, 0)) == []


def test_daily_catches_up_when_tick_is_late():
    scheduler = make_scheduler()
    group = _group(daily_times=[(21, 0)])

    assert scheduler._scheduled_reasons(group, _at(20, 59)) == []
    # 轮询被拖过整点，仍应补触发一次而不是整天跳过。
    assert scheduler._scheduled_reasons(group, _at(21, 3)) == ["daily:21:00"]


def test_startup_seeding_suppresses_first_interval_round():
    scheduler = make_scheduler()
    group = _group(interval=True, daily_times=[])

    assert scheduler._scheduled_reasons(group, _at(14, 0)) == []
    assert scheduler._scheduled_reasons(group, _at(14, 0, 30)) == []
    assert scheduler._scheduled_reasons(group, _at(14, 31)) == ["interval:30m"]


def test_interval_reason_repeats_until_consumed():
    scheduler = make_scheduler()
    group = _group(interval=True, daily_times=[])

    assert scheduler._scheduled_reasons(group, _at(14, 0)) == []
    assert scheduler._scheduled_reasons(group, _at(14, 1)) == []

    scheduler._consume_schedule_slots(group, "interval:30m")
    assert scheduler._last_interval_slots[group.group_id] is not None


def test_zero_interval_allows_daily_or_manual_only():
    scheduler = make_scheduler()
    group = _group(daily_times=[])
    assert scheduler._scheduled_reasons(group, _at(12, 0)) == []
    assert scheduler._scheduled_reasons(group, _at(20, 0)) == []
    scheduler._consume_schedule_slots(group, "interval:30m")
    assert not scheduler._last_interval_slots


def test_distinct_group_intervals_and_daily_share_one_check():
    scheduler = make_scheduler()
    a = _group(interval=True, daily_times=[(14, 30)])
    b = _group(interval=True, daily_times=[])
    b.group_id = "g2"
    b.check_interval_minutes = 5
    for group in (a, b):
        assert not scheduler._scheduled_reasons(group, _at(14, 0))
    assert scheduler._scheduled_reasons(b, _at(14, 5)) == ["interval:5m"]
    assert not scheduler._scheduled_reasons(a, _at(14, 5))
    assert scheduler._scheduled_reasons(a, _at(14, 30)) == [
        "interval:30m",
        "daily:14:30",
    ]


def test_edit_interval_seeds_new_slots_without_immediate_check():
    scheduler = make_scheduler()
    group = _group(interval=True, daily_times=[])
    assert not scheduler._scheduled_reasons(group, _at(14, 0))
    group.check_interval_minutes = 5
    assert not scheduler._scheduled_reasons(group, _at(14, 1))
    assert scheduler._scheduled_reasons(group, _at(14, 5)) == ["interval:5m"]
    group.daily_check_times = [(12, 0)]
    group.daily_check_enabled = True
    assert not scheduler._scheduled_reasons(group, _at(14, 7))


def test_tracker_only_consumes_the_reasons_that_ran():
    tracker = ScheduleTimingTracker()
    group = _group(interval=True, daily_times=[(14, 30)])
    now = _at(14, 30)
    assert not tracker.scheduled_reasons(group, _at(14, 25))
    due = ["interval:30m", "daily:14:30"]
    assert tracker.scheduled_reasons(group, now) == due
    tracker.consume_schedule_slots(group, "manual_command", now)
    assert tracker.scheduled_reasons(group, now) == due
    tracker.consume_schedule_slots(group, due[0], now)
    assert tracker.scheduled_reasons(group, now) == [due[1]]
    tracker.consume_schedule_slots(group, due[1], now)
    assert not tracker.scheduled_reasons(group, _at(14, 30, 30))
    assert tracker.daily_slots["g1"] == {"2026-07-26:14:30"}


def test_daily_edit_reseeds_and_keeps_consumed_times_until_next_day():
    tracker = ScheduleTimingTracker()
    group = _group(daily_times=[(9, 0)])
    assert not tracker.scheduled_reasons(group, _at(9, 0))
    group.daily_check_times[:] = [(8, 0), (9, 0), (12, 0)]
    assert not tracker.scheduled_reasons(group, _at(8, 59))
    assert not tracker.scheduled_reasons(group, _at(9, 0))
    assert tracker.scheduled_reasons(group, _at(12, 3)) == ["daily:12:00"]
    tracker.consume_schedule_slots(group, "daily:12:00", _at(12, 3))
    assert not tracker.scheduled_reasons(group, _at(12, 4))
    tomorrow = _at(9, 0) + dt.timedelta(days=1)
    assert tracker.scheduled_reasons(group, tomorrow) == ["daily:08:00", "daily:09:00"]


def test_daily_slot_pruning_keeps_today_and_does_not_affect_other_groups():
    tracker = ScheduleTimingTracker()
    group = _group(daily_times=[(9, 0)])
    tracker.scheduled_reasons(group, _at(9, 0))
    tracker.daily_slots["g1"].update(
        f"{(_at(9, 0) - dt.timedelta(days=days)).date()}:09:00"
        for days in range(1, 257)
    )
    tracker.daily_slots["g2"] = {"2026-07-25:09:00"}
    assert not tracker.scheduled_reasons(group, _at(9, 1))
    assert tracker.daily_slots == {
        "g1": {"2026-07-26:09:00"},
        "g2": {"2026-07-25:09:00"},
    }


def test_timing_compatibility_dicts_follow_tracker_and_disabled_groups_are_forgotten():
    scheduler = make_scheduler(run_check=AsyncMock())
    group = _group(interval=True, daily_times=[(9, 0)])
    for name in (
        "last_interval_slots",
        "daily_slots",
        "last_daily_check",
        "schedule_plans",
    ):
        slots = {}
        setattr(scheduler, "_" + name, slots)
        assert (
            getattr(scheduler._timing, name) is getattr(scheduler, "_" + name) is slots
        )
    scheduler._seed_schedule_slots(group, _at(9, 0))
    assert scheduler._daily_slots["g1"] == {"2026-07-26:09:00"}
    assert not scheduler._scheduled_reasons(group, _at(9, 0))
    assert scheduler._scheduled_reasons(group, _at(9, 30)) == ["interval:30m"]

    asyncio.run(scheduler._tick())
    assert not scheduler._schedule_plans
    assert not scheduler._last_interval_slots
    assert not scheduler._last_daily_check
    assert not scheduler._daily_slots
    assert not scheduler._scheduled_reasons(group, _at(9, 30))
    scheduler.run_check.assert_not_awaited()


def test_storage_initialization_is_shared_by_concurrent_waiters():
    async def scenario():
        scheduler, _group = _storage_gate_scheduler()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def migrate(_groups):
            entered.set()
            await release.wait()

        scheduler.storage.migrate_and_sync.side_effect = migrate
        first = asyncio.create_task(scheduler._ensure_storage_ready())
        await entered.wait()
        second = asyncio.create_task(scheduler._ensure_storage_ready())
        await asyncio.sleep(0)
        assert not second.done()
        release.set()

        assert await asyncio.gather(first, second) == [True, True]
        scheduler.storage.migrate_and_sync.assert_awaited_once()

    asyncio.run(scenario())


def test_manual_check_waits_for_shared_storage_initialization():
    async def scenario():
        scheduler, group = _storage_gate_scheduler()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def migrate(_groups):
            entered.set()
            await release.wait()

        scheduler.storage.migrate_and_sync.side_effect = migrate
        initializer = asyncio.create_task(scheduler._ensure_storage_ready())
        await entered.wait()
        manual = asyncio.create_task(
            scheduler.run_check(reason="manual_command", group_name=group.group_id)
        )
        await asyncio.sleep(0)
        assert not manual.done()
        release.set()

        assert await initializer is True
        result = await manual
        assert result.skipped_reason == ""
        scheduler.storage.migrate_and_sync.assert_awaited_once()
        scheduler._run_check_unlocked.assert_awaited_once()

    asyncio.run(scenario())


def test_storage_initialization_failure_skips_fetch_and_send():
    async def scenario():
        scheduler, group = _storage_gate_scheduler()
        scheduler.storage.migrate_and_sync.side_effect = RuntimeError("db unavailable")

        result = await scheduler.run_check(
            reason="manual_command",
            group_name=group.group_id,
        )

        assert result.skipped_reason == "storage_not_ready"
        assert "存储" in result.format_message()
        scheduler._run_check_unlocked.assert_not_awaited()

    asyncio.run(scenario())


def test_manual_check_waits_for_existing_manual_check_lock():
    async def scenario():
        scheduler, group = _storage_gate_scheduler()
        scheduler._migration_done = True
        scheduler._storage_ready.set()
        await scheduler._check_lock.acquire()
        manual = asyncio.create_task(
            scheduler.run_check(reason="manual_command", group_name=group.group_id)
        )
        await asyncio.sleep(0)
        assert not manual.done()
        scheduler._check_lock.release()

        result = await manual
        assert result.skipped_reason == ""
        scheduler._run_check_unlocked.assert_awaited_once()

    asyncio.run(scenario())


# 汇报、订阅协作与构造约束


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


class SchedulerControlTest(SQLiteSchedulerCase):
    async def test_stop_consumes_exception_from_completed_task(self):
        scheduler = self._create_scheduler({})

        async def fail_task():
            raise RuntimeError("completed task failed")

        task = asyncio.create_task(fail_task())
        await asyncio.sleep(0)
        self.assertTrue(task.done())
        scheduler._task = task

        with (
            patch.object(scheduler.storage, "close") as close_mock,
            patch.object(scheduler_module.logger, "warning") as warning_mock,
        ):
            await scheduler.stop()

        self.assertIsNone(scheduler._task)
        close_mock.assert_called_once_with()
        self.assertTrue(
            any(
                "completed task failed" in str(call.args[0])
                for call in warning_mock.call_args_list
            )
        )

    async def test_notice_is_scoped_and_manual_check_can_suppress_it(self):
        groups = [
            {
                "group_id": key,
                "enabled": True,
                "watch_users": ["NASA"],
                "notify_no_updates": key == "on",
                "push_targets": ["telegram:FriendMessage:1"],
            }
            for key in ("on", "off")
        ]
        scheduler = self._create_scheduler(
            {"tweet_groups": groups},
            nitter=_MultiUserNitter({"NASA": [make_tweet("NASA", "100")]}),
        )
        scheduler._send_no_update_notice = AsyncMock()
        for key in ("on", "off"):
            await scheduler.run_check(reason="interval:30m", group_name=key)
            await scheduler.run_check(reason="interval:30m", group_name=key)
        await scheduler.run_check(
            reason="manual_command", group_name="on", notify_no_updates=False
        )
        results = [
            call.args[0] for call in scheduler._send_no_update_notice.await_args_list
        ]
        self.assertEqual([r.group_id for r in results], ["on", "on"])
        self.assertTrue(results[0].initialized_users)
        self.assertTrue(results[1].no_new_users)
        results[1].failed_users["unavailable"] = "fetch failed"
        self.assertFalse(results[1].has_visible_no_update())

    async def test_resume_never_enables_a_disabled_group(self):
        scheduler = self._create_scheduler(
            {
                "tweet_groups": [
                    {
                        "group_id": "disabled",
                        "enabled": False,
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ]
            }
        )
        await scheduler.set_push_paused("disabled", True)
        await scheduler.set_push_paused("", True)
        await scheduler.set_push_paused("disabled", False)
        self.assertEqual(await scheduler.storage.get_push_pauses(), (True, set()))
        await scheduler.set_push_paused("disabled", True)
        await scheduler.set_push_paused("", False)
        self.assertEqual(await scheduler.storage.get_push_pauses(), (False, set()))
        self.assertEqual(
            (await scheduler.run_check(group_name="disabled")).skipped_reason,
            "group_disabled",
        )

    async def test_pause_cancels_media_and_survives_scheduler_restart(self):
        target = "telegram:FriendMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "send_target_interval": 0,
            "send_user_interval": 0,
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        media = _BlockingMedia("101", expected_attached=1)
        sender = _Sender()
        scheduler = self._create_scheduler(
            config, nitter=nitter, media=media, sender=sender
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        media.block_status_id = "102"
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(media.all_attached.wait(), 3)
        await asyncio.wait_for(scheduler.set_push_paused("", True), 3)
        result = await asyncio.wait_for(checking, 3)
        self.assertEqual(result.skipped_reason, "push_paused")
        self.assertEqual(media.cleaned_ids, ["102"])
        self.assertEqual(sender.sent, [])
        scheduler.storage.close()

        restored = self._create_scheduler(config, nitter=nitter, sender=sender)
        self.assertEqual((await restored.run_check()).skipped_reason, "push_paused")
        await restored.set_push_paused("", False)
        resumed = await restored.run_check()
        self.assertIn("NASA", resumed.baseline_rebuilt_users)
        self.assertEqual(sender.sent, [])
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "103"))
        await restored.run_check()
        self.assertEqual([item[3] for item in sender.sent], [["103"]])

    async def test_pause_coincident_with_media_completion_cleans_without_sending(self):
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        media = _BlockingMedia("", expected_attached=1)
        sender = _Sender()
        scheduler = self._create_scheduler(
            config, nitter=nitter, media=media, sender=sender
        )
        await scheduler.run_check()
        seen_before = await scheduler.storage.get_seen_ids("default", "NASA")
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))

        original_prepare = scheduler._prepare_immediate_batch
        prepared_ids = []

        async def prepare_and_pause(batch, target, **kwargs):
            prepared = await original_prepare(batch, target, **kwargs)
            prepared_ids.extend(tweet.status_id for tweet in prepared.batch.tweets)
            await scheduler.set_push_paused("", True)
            return prepared

        with patch.object(scheduler, "_prepare_immediate_batch", prepare_and_pause):
            result = await asyncio.wait_for(scheduler.run_check(), 3)

        self.assertEqual(prepared_ids, ["102"])
        self.assertEqual(result.skipped_reason, "push_paused")
        self.assertEqual(result.platform_submissions, 0)
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("default", "NASA"), seen_before
        )
        self.assertEqual(media.cleaned_ids, ["102"])

    async def test_pause_write_failure_leaves_active_check_running(self):
        target = "telegram:FriendMessage:1"
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        media = _BlockingMedia("102", expected_attached=1)
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        checking = asyncio.create_task(scheduler.run_check())
        try:
            await asyncio.wait_for(media.all_attached.wait(), 3)
            with patch.object(
                scheduler.storage, "set_push_pause", side_effect=OSError("disk full")
            ):
                for scope in ("", "default"):
                    with (
                        self.subTest(scope=scope),
                        self.assertRaisesRegex(OSError, "disk full"),
                    ):
                        await scheduler.set_push_paused(scope, True)
            snapshot = await scheduler.push_control_snapshot()
            self.assertFalse(snapshot["paused"])
            self.assertFalse(snapshot["groups"]["default"]["paused"])
            self.assertEqual(snapshot["active"]["stage"], "prepare")
            self.assertEqual(await scheduler.storage.get_push_pauses(), (False, set()))
        finally:
            media.release.set()
            result = await asyncio.wait_for(checking, 3)

        self.assertFalse(result.skipped_reason)
        self.assertEqual([item[3] for item in sender.sent], [["102"]])

    async def test_group_disable_stops_next_target_and_reenable_skips_backlog(self):
        first = "telegram:FriendMessage:1"
        second = "telegram:FriendMessage:2"
        entered = asyncio.Event()
        release = asyncio.Event()

        class BlockingSender(_Sender):
            async def send_to_umo_with_outcome(self, context, umo, *args, **kwargs):
                if umo == first and not entered.is_set():
                    entered.set()
                    await release.wait()
                return await super().send_to_umo_with_outcome(
                    context, umo, *args, **kwargs
                )

        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [first, second],
                }
            ],
            "send_target_interval": 0,
            "send_user_interval": 0,
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        sender = BlockingSender()
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(entered.wait(), 3)
        config["tweet_groups"][0]["enabled"] = False
        await scheduler.storage.migrate_and_sync(scheduler._schedule_groups())
        release.set()
        await asyncio.wait_for(checking, 3)
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent], [(first, ["102"])]
        )
        rows = await scheduler.storage.get_push_history(group_id="global")
        self.assertEqual(
            [(row.target_umo, row.delivery_status) for row in rows],
            [(first, "success")],
        )
        config["tweet_groups"][0]["enabled"] = True
        await scheduler.storage.migrate_and_sync(scheduler._schedule_groups())
        rebuilt = await scheduler.run_check()
        self.assertIn("NASA", rebuilt.baseline_rebuilt_users)
        self.assertEqual(len(sender.sent), 1)
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "103"))
        await scheduler.run_check()
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent[1:]],
            [(first, ["103"]), (second, ["103"])],
        )

    async def test_pause_during_merge_stops_next_chunk_and_next_target(self):
        targets = ["aiocqhttp:GroupMessage:1", "aiocqhttp:GroupMessage:2"]
        submitted = []
        first_request = asyncio.Event()
        release = asyncio.Event()

        class ChunkedSender(_Sender):
            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                for _, _, tweets in batches:
                    for tweet in tweets:

                        async def submit():
                            await before_platform_send()
                            submitted.append((umo, tweet.status_id))
                            first_request.set()
                            await release.wait()
                            return SendOutcome(success=True)

                        await send_chunk_with_receipts((tweet.status_id,), submit)
                return SendOutcome(success=True, mode="full_forward")

        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": targets,
                    }
                ],
                "merge_tweet_threshold": 1,
            },
            nitter=nitter,
            sender=ChunkedSender(merge_targets=set(targets)),
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            make_tweet("NASA", sid) for sid in ("103", "102")
        ]
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(first_request.wait(), 3)
        cursor = log_buffer.next_seq() - 1
        await asyncio.wait_for(scheduler.set_push_paused("", True), 3)
        self.assertFalse(checking.done())
        release.set()
        result = await asyncio.wait_for(checking, 3)
        self.assertEqual(result.skipped_reason, "push_paused")
        logs = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn("推文检查中止", logs)
        self.assertIn("停止阶段: 发送，已提交平台请求 1 次", logs)
        self.assertIn("已记录投递: 成功 1 条", logs)
        self.assertIn("入选 2", logs)
        self.assertNotIn("无新推文", logs)
        self.assertIn("本批未提交 1 条", logs)
        self.assertNotIn("推文检查任务完成", logs)
        self.assertEqual(len(submitted), 1)
        history = await scheduler.storage.get_push_history("global")
        self.assertEqual(
            [(row.target_umo, row.status_id, row.delivery_status) for row in history],
            [
                (*submitted[0], "success"),
            ],
        )
        await scheduler.set_push_paused("", False)
        await scheduler.run_check()
        self.assertEqual(len(submitted), 1)

    async def test_summary_send_exception_keeps_batch_unhandled(self):
        target = "telegram:FriendMessage:1"
        sender = _RaisingSummarySender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
            },
            nitter=_MultiUserNitter({"NASA": []}),
            sender=sender,
        )
        batch = scheduler_module.PendingTweetBatch(
            username="NASA",
            instance="https://nitter.test",
            tweets=[make_tweet("NASA", "203")],
            fetched_ids=["203"],
            seen_ids=["100"],
        )
        result = scheduler_module.ScheduledCheckResult(
            reason="summary_exception",
            group_id="global",
            group_type="blogger",
            targets=[target],
        )

        await scheduler._send_per_user_updates(
            [batch],
            result,
            [target],
            target_interval=0,
            user_interval=0,
            batch_summary="summary",
            history_group_id="global",
            history_source="scheduled",
        )

        self.assertNotIn(target, batch.delivered_targets)
        self.assertEqual(sender.sent, [])

    async def test_per_user_updates_respects_summary_switch(self):
        target = "telegram:FriendMessage:1"
        summary = "📬 默认分组 · 1 位博主 · 1 条新推文"
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                sender = _Sender()
                scheduler = self._create_scheduler(
                    {
                        "schedule_enabled": True,
                        "push": {"send_batch_summary_enabled": enabled},
                    },
                    sender=sender,
                )
                self.assertIs(scheduler.send_batch_summary_enabled, enabled)
                batch = scheduler_module.PendingTweetBatch(
                    username="NASA",
                    instance="https://nitter.test",
                    tweets=[make_tweet("NASA", "203")],
                    fetched_ids=["203"],
                    seen_ids=["100"],
                )
                result = scheduler_module.ScheduledCheckResult(
                    reason="summary_switch",
                    group_id="global",
                    group_type="blogger",
                    targets=[target],
                )
                await scheduler._send_per_user_updates(
                    [batch],
                    result,
                    [target],
                    target_interval=0,
                    user_interval=0,
                    batch_summary=summary,
                    history_group_id="global",
                    history_source="scheduled",
                )
                self.assertEqual(
                    sender.summary_sends, [(target, summary)] if enabled else []
                )
                self.assertEqual(len(sender.sent), 1)

    def test_send_batch_summary_enabled_property_parsing(self):
        cases = [
            ({}, True),
            ({"send_batch_summary_enabled": True}, True),
            ({"send_batch_summary_enabled": False}, False),
            ({"push": {"send_batch_summary_enabled": True}}, True),
            ({"push": {"send_batch_summary_enabled": False}}, False),
            ({"push": {"send_batch_summary_enabled": "false"}}, False),
            ({"push": {"send_batch_summary_enabled": "0"}}, False),
            ({"push": {"send_batch_summary_enabled": "off"}}, False),
            ({"push": {"send_batch_summary_enabled": "true"}}, True),
        ]
        for cfg, expected in cases:
            with self.subTest(cfg=cfg, expected=expected):
                scheduler = self._create_scheduler(cfg)
                self.assertIs(scheduler.send_batch_summary_enabled, expected)

    async def test_run_check_respects_summary_switch(self):
        target = "telegram:FriendMessage:1"
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                nitter = _SchedulerNitter(
                    {
                        "NASA": [
                            {
                                "tweets": [make_tweet("NASA", "101")],
                                "scanned_status_ids": ["101", "100"],
                                "anchor_status_ids": ["101", "100"],
                            }
                        ]
                    }
                )
                sender = _Sender()
                scheduler = self._create_scheduler(
                    {
                        "schedule_enabled": True,
                        "push": {"send_batch_summary_enabled": enabled},
                        "tweet_groups": [
                            {
                                "group_id": "default",
                                "name": "默认分组",
                                "enabled": True,
                                "watch_users": ["NASA"],
                                "push_targets": [target],
                            }
                        ],
                    },
                    nitter=nitter,
                    sender=sender,
                )
                await scheduler.storage.migrate_and_sync(
                    scheduler._schedule_groups(log_invalid_targets=False)
                )
                await scheduler.storage.clear_seen_records("default")
                await scheduler.storage.add_seen_ids("default", "NASA", ["100"])
                await scheduler.storage.set_scan_watermark("default", "NASA", ["100"])
                result = await scheduler.run_check(
                    reason="test_summary_switch_run_check", group_name="default"
                )
                self.assertEqual(result.new_tweet_count, 1)
                self.assertEqual(len(sender.sent), 1)
                self.assertEqual(len(sender.summary_sends), int(enabled))
                if enabled:
                    self.assertEqual(sender.summary_sends[0][0], target)
                    self.assertIn("1 位博主", sender.summary_sends[0][1])
