"""历史重推的宿主委托、在途互斥与投递终态。"""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import copy
from inspect import iscoroutinefunction, signature
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scheduler.replay import PushHistoryReplayer
from scheduler.runner import NitterTweetScheduler
from storage import SQLiteStorage, StorageAdapter
from tests.scheduler_test_helpers import (
    _BlockingMedia,
    _RecordingMedia,
    _RecordingTranslator,
    _Sender,
    make_tweet,
)

DIRECT = "telegram:FriendMessage:1"
MERGED = "aiocqhttp:GroupMessage:2"


@pytest.fixture
def scheduler(make_scheduler, monkeypatch):
    config = {
        "send_target_interval": 0,
        "merge_tweet_threshold": 2,
        "tweet_groups": [
            {
                "group_id": "g1",
                "watch_users": ["alice", "bob"],
                "push_targets": [DIRECT],
                "translate_enabled": True,
                "media_only_enabled": True,
            },
            {
                "group_id": "g2",
                "watch_users": ["alice"],
                "push_targets": [DIRECT, MERGED],
            },
        ],
    }
    events = []
    host = make_scheduler(
        config,
        media=_RecordingMedia(events),
        translator=_RecordingTranslator(events),
        sender=_Sender(events=events, merge_targets={MERGED}),
    )
    monkeypatch.setattr(
        StorageAdapter, "_init_sqlite", lambda self: SQLiteStorage(Path(":memory:"))
    )
    with closing(StorageAdapter(host.owner, host.config, host.context)) as storage:
        host.storage = storage
        yield host


async def _store(host, sid="101", group="g1", user="alice"):
    return await host.storage.record_push_history(
        group,
        user,
        make_tweet(user, sid),
        DIRECT,
        "scheduled",
        delivery_status="failed",
    )


async def _replays(host):
    rows = await host.storage.get_push_history()
    return [
        (row.status_id, row.target_umo, row.delivery_status, row.delivery_error)
        for row in rows
        if row.source == "replay"
    ]


@pytest.mark.parametrize(
    "name",
    [
        "replay_push_history",
        "_replay_push_history_once",
        "replay_push_history_batch",
        "_run_replay_push_history_batch",
        "_replay_push_history_group",
    ],
)
def test_replay_delegate_signature(name):
    delegate = getattr(NitterTweetScheduler, name)
    direct = getattr(PushHistoryReplayer, name.removeprefix("_"))
    assert signature(delegate) == signature(direct)
    assert iscoroutinefunction(delegate) and iscoroutinefunction(direct)


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_single_replay_uses_current_host_and_records_outcome(scheduler, success):
    rid = await _store(scheduler)
    other = copy(scheduler)
    events = scheduler.media.events
    other.sender = _Sender(success=success, events=events)

    result = await other.replay_push_history(rid, [DIRECT, DIRECT])

    assert result == {
        "success": success,
        "error": "" if success else "重新推送失败",
        "record_id": rid,
        "target_count": 1,
        "success_targets": int(success),
        "total_targets": 1,
        "failed_targets": {} if success else {DIRECT: "direct send failed"},
    }
    assert events == [
        "translate:101",
        "media:101",
        f"send:{DIRECT}:alice",
        "cleanup:101",
    ]
    assert other.sender.media_only_flags == [False]
    assert not scheduler.sender.sent
    assert await _replays(other) == [
        ("101", DIRECT, "success", "")
        if success
        else ("101", DIRECT, "failed", "direct send failed")
    ]
    assert not other._replay_inflight_ids
    assert await other.storage.get_group_seen_map("g1") == {}


@pytest.mark.asyncio
async def test_batch_schedules_groups_and_preserves_target_selection(scheduler):
    first = await _store(scheduler)
    second = await _store(scheduler, "102", "g2")
    third = await _store(scheduler, "103", "g2")

    result = await PushHistoryReplayer(scheduler).replay_push_history_batch(
        [second, first, third, second], {"g2": [MERGED]}
    )
    await scheduler._replay_batch_task

    assert result == {
        "success": True,
        "error": "",
        "triggered": 3,
        "groups": [
            {"group_id": "g2", "record_count": 2, "target_count": 1},
            {"group_id": "g1", "record_count": 1, "target_count": 1},
        ],
        "skipped": [],
    }
    assert scheduler.sender.merged_sent == [(MERGED, [("alice", "", ["102", "103"])])]
    assert scheduler.sender.sent == [(DIRECT, "alice", "", ["101"])]
    assert sorted(await _replays(scheduler)) == [
        ("101", DIRECT, "success", ""),
        ("102", MERGED, "success", ""),
        ("103", MERGED, "success", ""),
    ]
    assert not scheduler._replay_inflight_ids


@pytest.mark.asyncio
async def test_batch_rechecks_ids_claimed_during_lookup(scheduler):
    first = await _store(scheduler)
    second = await _store(scheduler, "102")
    lookup = scheduler.storage.get_push_history_record
    reading_second = asyncio.Event()
    media = scheduler.media = _BlockingMedia("101", expected_attached=1)

    async def pause_lookup(rid):
        if rid == second:
            reading_second.set()
            await media.all_attached.wait()
        return await lookup(rid)

    scheduler.storage.get_push_history_record = pause_lookup
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        planning = tasks.create_task(
            scheduler.replay_push_history_batch([first, second])
        )
        await reading_second.wait()
        single = tasks.create_task(
            PushHistoryReplayer(scheduler).replay_push_history(first)
        )
        batch = await planning
        assert batch["triggered"] == 1
        assert batch["skipped"] == [
            {"record_id": str(first), "reason": "记录正在重推中"}
        ]
        await scheduler._replay_batch_task
        assert scheduler._replay_inflight_ids == {first}
        media.release.set()

    assert single.result()["success"]
    assert [sent[-1] for sent in scheduler.sender.sent] == [["102"], ["101"]]
    assert not scheduler._replay_inflight_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
async def test_media_failure_still_sends_text_and_cleans_up(scheduler, batch):
    rid = await _store(scheduler)
    attach = scheduler.media.attach_media

    async def fail_after_attach(tweets):
        await attach(tweets)
        raise OSError("download failed")

    scheduler.media.attach_media = fail_after_attach
    if batch:
        assert (await scheduler.replay_push_history_batch([rid]))["success"]
        await scheduler._replay_batch_task
    else:
        assert (await scheduler.replay_push_history(rid))["success"]

    assert scheduler.media.events == [
        "translate:101",
        "media:101",
        f"send:{DIRECT}:alice",
        "cleanup:101",
    ]
    assert await _replays(scheduler) == [("101", DIRECT, "success", "")]
    assert await scheduler.storage.get_group_seen_map("g1") == {}
    assert not scheduler._replay_inflight_ids


@pytest.mark.asyncio
async def test_cancel_single_during_prepare_releases_record(scheduler):
    rid = await _store(scheduler)
    media = scheduler.media = _BlockingMedia("101", expected_attached=1)
    task = asyncio.create_task(scheduler.replay_push_history(rid))
    await asyncio.wait_for(media.all_attached.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert media.cleaned_ids == ["101"]
    assert not scheduler.sender.sent and not scheduler._replay_inflight_ids
    assert await _replays(scheduler) == []
    assert await scheduler.storage.get_group_seen_map("g1") == {}


@pytest.mark.asyncio
async def test_stop_during_batch_lookup_prevents_late_task_creation(scheduler):
    rid = await _store(scheduler)
    lookup = scheduler.storage.get_push_history_record
    loaded = asyncio.Event()
    resume = asyncio.Event()

    async def pause_after_read(record_id):
        record = await lookup(record_id)
        loaded.set()
        await resume.wait()
        return record

    scheduler.storage.get_push_history_record = pause_after_read
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        planning = tasks.create_task(scheduler.replay_push_history_batch([rid]))
        await loaded.wait()
        await scheduler.stop()
        resume.set()

    assert planning.result() == {
        "success": False,
        "error": "调度器正在停止，批量重推已取消",
    }
    assert scheduler._replay_batch_task is None
    assert not scheduler._replay_inflight_ids
    assert scheduler.media.events == []


@pytest.mark.asyncio
async def test_batch_blocks_single_and_stop_cleans_all_sources(scheduler):
    first = await _store(scheduler)
    second = await _store(scheduler, "102", user="bob")
    media = scheduler.media = _BlockingMedia("101")
    scheduler.storage.record_push_history = AsyncMock()

    assert (await scheduler.replay_push_history_batch([first, second]))["success"]
    task = scheduler._replay_batch_task
    try:
        assert scheduler._replay_inflight_ids == {first, second}
        assert await scheduler.replay_push_history(first) == {
            "success": False,
            "error": "该记录正在重推中，请稍后再试",
        }
        await asyncio.wait_for(media.all_attached.wait(), timeout=5)
    finally:
        await scheduler.stop()

    assert task.cancelled() and scheduler._replay_batch_task is None
    assert scheduler._replay_batch_stopping and not scheduler._replay_inflight_ids
    assert media.cleaned_ids == ["101", "102"]
    assert not scheduler.sender.sent and not scheduler.sender.merged_sent
    scheduler.storage.record_push_history.assert_not_awaited()
