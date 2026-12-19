"""每日/间隔检查槽位的触发与记账。

每日检查以 `_last_daily_check` 为基准判断“是否跨过了配置时刻”。启动时必须
先锚定基准，否则基准为 None 会让所有已配置时刻在第一轮全部命中，在启动后立刻触发一批检查。
"""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

from scheduler.models import ScheduledCheckResult
from scheduler.runner import CN_TZ, NitterTweetScheduler


def _scheduler() -> NitterTweetScheduler:
    scheduler = NitterTweetScheduler.__new__(NitterTweetScheduler)
    scheduler._schedule_plans = {}
    scheduler._last_interval_slots = {}
    scheduler._daily_slots = {}
    scheduler._last_daily_check = {}
    scheduler._log_verbose_info = lambda *_args, **_kwargs: None
    return scheduler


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
    scheduler = NitterTweetScheduler.__new__(NitterTweetScheduler)
    group = SimpleNamespace(
        group_id="g1",
        name="g1",
        group_type="blogger",
        enabled=True,
        account_keys=["g1"],
        targets=["telegram:FriendMessage:1"],
    )
    scheduler._migration_done = False
    scheduler._storage_init_lock = asyncio.Lock()
    scheduler._storage_ready = asyncio.Event()
    scheduler._storage_init_error = ""
    scheduler._check_lock = asyncio.Lock()
    scheduler._schedule_groups = lambda **_kwargs: [group]
    scheduler._schedule_group = lambda _name, **_kwargs: group
    scheduler.config = {}
    scheduler._plugin_reenabled = False
    scheduler._init_push_control()
    scheduler.storage = SimpleNamespace(
        migrate_and_sync=AsyncMock(),
        recover_schedule_deliveries=AsyncMock(return_value={}),
        get_push_pauses=AsyncMock(return_value=(False, set())),
    )
    scheduler._new_check_result = lambda reason, selected, _target=None: (
        ScheduledCheckResult(
            reason=reason,
            group_id=selected.group_id,
            group_name=selected.name,
            group_type=selected.group_type,
            users=list(selected.account_keys),
            targets=list(selected.targets),
        )
    )
    scheduler._run_check_unlocked = AsyncMock(
        return_value=ScheduledCheckResult(
            reason="manual_command",
            group_id=group.group_id,
            group_name=group.name,
            group_type=group.group_type,
            users=list(group.account_keys),
            targets=list(group.targets),
        )
    )
    return scheduler, group


def test_daily_times_do_not_all_fire_after_startup():
    scheduler = _scheduler()
    group = _group()

    assert scheduler._scheduled_reasons(group, _at(14, 0)) == []
    # 第二轮不再走启动分支，若基准未锚定这里会补出全部每日时刻。
    assert scheduler._scheduled_reasons(group, _at(14, 0, 30)) == []
    assert scheduler._scheduled_reasons(group, _at(20, 59)) == []


def test_daily_fires_once_when_configured_time_passes():
    scheduler = _scheduler()
    group = _group(daily_times=[(21, 0)])

    assert scheduler._scheduled_reasons(group, _at(20, 59)) == []
    assert scheduler._scheduled_reasons(group, _at(21, 0)) == ["daily:21:00"]

    # 执行后记账（_consume_schedule_slots 的效果），不得重复触发。
    scheduler._last_daily_check[group.group_id] = _at(21, 0)
    assert scheduler._scheduled_reasons(group, _at(21, 0, 30)) == []
    assert scheduler._scheduled_reasons(group, _at(22, 0)) == []


def test_daily_catches_up_when_tick_is_late():
    scheduler = _scheduler()
    group = _group(daily_times=[(21, 0)])

    assert scheduler._scheduled_reasons(group, _at(20, 59)) == []
    # 轮询被拖过整点，仍应补触发一次而不是整天跳过。
    assert scheduler._scheduled_reasons(group, _at(21, 3)) == ["daily:21:00"]


def test_startup_seeding_suppresses_first_interval_round():
    scheduler = _scheduler()
    group = _group(interval=True, daily_times=[])

    assert scheduler._scheduled_reasons(group, _at(14, 0)) == []
    assert scheduler._scheduled_reasons(group, _at(14, 0, 30)) == []
    assert scheduler._scheduled_reasons(group, _at(14, 31)) == ["interval:30m"]


def test_interval_reason_repeats_until_consumed():
    scheduler = _scheduler()
    group = _group(interval=True, daily_times=[])

    assert scheduler._scheduled_reasons(group, _at(14, 0)) == []
    assert scheduler._scheduled_reasons(group, _at(14, 1)) == []

    scheduler._consume_schedule_slots(group, "interval:30m")
    assert scheduler._last_interval_slots[group.group_id] is not None


def test_zero_interval_allows_daily_or_manual_only():
    scheduler = _scheduler()
    group = _group(daily_times=[])
    assert scheduler._scheduled_reasons(group, _at(12, 0)) == []
    assert scheduler._scheduled_reasons(group, _at(20, 0)) == []
    scheduler._consume_schedule_slots(group, "interval:30m")
    assert not scheduler._last_interval_slots


def test_distinct_group_intervals_and_daily_share_one_check():
    scheduler = _scheduler()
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
    scheduler = _scheduler()
    group = _group(interval=True, daily_times=[])
    assert not scheduler._scheduled_reasons(group, _at(14, 0))
    group.check_interval_minutes = 5
    assert not scheduler._scheduled_reasons(group, _at(14, 1))
    assert scheduler._scheduled_reasons(group, _at(14, 5)) == ["interval:5m"]
    group.daily_check_times = [(12, 0)]
    group.daily_check_enabled = True
    assert not scheduler._scheduled_reasons(group, _at(14, 7))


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
