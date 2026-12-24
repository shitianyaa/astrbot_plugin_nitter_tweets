"""每日/间隔检查槽位的触发与记账。

每日检查以 `_last_daily_check` 为基准判断“是否跨过了配置时刻”。启动时必须
先锚定基准，否则基准为 None 会让所有已配置时刻在第一轮全部命中，在启动后立刻触发一批检查。
"""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

from scheduler.runner import CN_TZ
from scheduler.timing import ScheduleTimingTracker
from tests.conftest import make_scheduler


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
