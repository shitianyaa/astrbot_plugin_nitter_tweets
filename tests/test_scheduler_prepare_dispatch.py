"""调度准备、平台回执与来源进度的提交边界。"""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import copy
from inspect import iscoroutinefunction, signature
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from config import MEDIA_ONLY_MODES
from delivery.outcomes import SendOutcome, send_chunk_with_receipts
from scheduler.candidates import CandidateCollectionResult
from scheduler.dispatch import DispatchStage
from scheduler.models import PendingBaselineRebuild, PendingTweetBatch, SourceStatus
from scheduler.prepare import PrepareStage
from scheduler.runner_control import ActivePushCheck
from scheduler.runner_prepare import SchedulerPrepareMixin
from scheduler.runner_send import SchedulerSendMixin
from shared.media_status import (
    MEDIA_STATUS_POLICY_SKIPPED,
    MEDIA_STATUS_TRANSIENT_FAILURE,
)
from shared.push_control import (
    before_platform_send,
    platform_checkpoint,
    platform_chunk_completed,
    platform_submitting,
    platform_tweet_ids,
)
from storage import SQLiteStorage, StorageAdapter
from tests.scheduler_test_helpers import (
    _RaisingSummarySender,
    _RecordingMedia,
    _RecordingTranslator,
    _Sender,
    _StatusMedia,
    make_tweet,
)

DIRECT = "telegram:FriendMessage:1"
MERGED = "aiocqhttp:GroupMessage:2"
OWNER = "list:12345"
COPY = "list:67890"


@pytest.fixture
def scheduler(make_scheduler, monkeypatch):
    config = {
        "send_target_interval": 0,
        "send_user_interval": 0,
        "merge_tweet_threshold": 1,
        "tweet_groups": [
            {
                "group_id": "test",
                "group_type": "list",
                "watch_lists": ["12345", "67890"],
                "push_targets": [DIRECT, MERGED],
                "max_tweets_per_check": 3,
                "translate_enabled": True,
            }
        ],
    }
    host = make_scheduler(config, sender=_Sender(merge_targets={MERGED}))
    monkeypatch.setattr(
        StorageAdapter, "_init_sqlite", lambda self: SQLiteStorage(Path(":memory:"))
    )
    with closing(StorageAdapter(host.owner, host.config, host.context)) as storage:
        host.storage = storage
        yield host


@pytest.fixture
def group(scheduler):
    return scheduler._schedule_group("test")


def _start(host, group, targets=None):
    result = host._new_check_result("manual", group, targets)
    result.merge_tweet_threshold = host._merge_tweet_threshold()
    host._active_push = ActivePushCheck(group.group_id, result.reason, result)
    return result


def _batch(*ids, media_only=False):
    return PendingTweetBatch(
        OWNER,
        "",
        [make_tweet("alice", sid) for sid in ids],
        list(ids),
        [],
        media_only=media_only,
    )


def _candidates(*ids, media_only=False):
    return CandidateCollectionResult(
        seen_map={},
        recovering=set(),
        batches=[_batch(*ids, media_only=media_only)] if ids else [],
        candidate_sources={OWNER: set(ids)},
        owners={sid: OWNER for sid in ids},
        watermark_candidates={OWNER: (list(ids), set(ids))} if ids else {},
    )


async def _prepare(host, group, result, candidates):
    immediate, buffered = DispatchStage(host).split_immediate_targets(
        result.targets, result.merge_tweet_threshold
    )
    return await PrepareStage(host).prepare(
        group, result, candidates, immediate, buffered
    )


@pytest.mark.parametrize(
    "mixin, stage",
    [(SchedulerPrepareMixin, PrepareStage), (SchedulerSendMixin, DispatchStage)],
)
def test_mixin_signatures_match_stage(mixin, stage):
    for name, entry in vars(mixin).items():
        if name.startswith("__") or isinstance(entry, property):
            continue
        original = getattr(mixin, name)
        direct = getattr(stage, name.removeprefix("_"))
        assert signature(original) == signature(direct), name
        assert iscoroutinefunction(original) == iscoroutinefunction(direct), name


@pytest.mark.asyncio
async def test_delegates_follow_current_host_and_translate_before_media(scheduler):
    await scheduler._prepare_immediate_batch(_batch("100"), DIRECT)
    assert scheduler._split_immediate_targets([DIRECT, MERGED], 1) == (
        [DIRECT],
        [MERGED],
    )
    other = copy(scheduler)
    events = []
    other.translator = _RecordingTranslator(events)
    other.media = _RecordingMedia(events)
    other.sender = _Sender()
    other.config = {"send_batch_summary_enabled": False}
    delegated = await other._prepare_immediate_batch(
        _batch("101"), DIRECT, translate_enabled=True
    )
    direct = await PrepareStage(other).prepare_immediate_batch(
        _batch("101"), DIRECT, translate_enabled=True
    )
    assert delegated == direct
    assert events == ["translate:101", "media:101"] * 2
    assert scheduler.media.attached == 1
    dispatch = DispatchStage(other)
    args = ([DIRECT, MERGED], 1)
    assert other._split_immediate_targets(*args) == dispatch.split_immediate_targets(
        *args
    )
    assert dispatch.split_immediate_targets(*args) == ([DIRECT, MERGED], [])
    assert (
        other.send_batch_summary_enabled is dispatch.send_batch_summary_enabled is False
    )
    assert scheduler.send_batch_summary_enabled is True


@pytest.mark.asyncio
async def test_policy_skip_is_terminal_without_retry_or_history(scheduler, group):
    scheduler.media = _StatusMedia({"101": (MEDIA_STATUS_POLICY_SKIPPED, None)})
    result = _start(scheduler, group)
    candidates = _candidates("101", media_only=True)
    prepared = await _prepare(scheduler, group, result, candidates)
    storage = scheduler.storage

    assert result.media_only_skipped == 1
    assert not prepared.pending_batches
    assert scheduler.media.cleaned == 1
    assert not scheduler.sender.sent and not scheduler.sender.merged_sent
    assert await storage.get_prepare_retries("test") == {}
    assert await storage.get_push_history("test") == []
    assert await storage.get_schedule_tweet_states("test", ["101"]) == {
        "101": "media_policy_skipped"
    }
    assert await storage.get_group_handled_seen_map("test") == {OWNER: ["101"]}
    assert candidates.seen_map == {OWNER: ["101"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True], ids=["status", "exception"])
async def test_prepare_retry_exhausts_only_on_third_failure(scheduler, group, raises):
    storage = scheduler.storage
    scheduler.media = _StatusMedia({"101": (MEDIA_STATUS_TRANSIENT_FAILURE, None)})
    if raises:
        scheduler.media.attach_media = AsyncMock(side_effect=OSError("download failed"))
    for attempt in range(1, 4):
        result = _start(scheduler, group)
        candidates = _candidates("101", media_only=not raises)
        prepared = await _prepare(scheduler, group, result, candidates)
        assert scheduler.media.cleaned == attempt
        assert not prepared.pending_batches
        await DispatchStage(scheduler).finish(
            group, result, candidates, prepared, False
        )
        assert not scheduler.sender.sent and not scheduler.sender.merged_sent
        states = await storage.get_schedule_tweet_states("test", ["101"])
        history = await storage.get_push_history("test")
        if attempt < 3:
            assert (result.media_only_retrying, result.prepare_exhausted) == (1, 0)
            assert states == {"101": "retry"}
            assert history == []
            assert candidates.seen_map == await storage.get_group_seen_map("test") == {}
            assert await storage.get_group_scan_watermarks("test") == {}
            assert result.source_statuses[OWNER] == SourceStatus.DELIVERY_FAILED
        else:
            assert (result.media_only_retrying, result.prepare_exhausted) == (0, 1)
            assert states == {"101": "prepare_exhausted"}
            assert await storage.get_prepare_retries("test") == {}
            assert await storage.get_group_handled_seen_map("test") == {OWNER: ["101"]}
            assert await storage.get_group_scan_watermarks("test") == {OWNER: ["101"]}
            assert sorted((r.target_umo, r.delivery_status) for r in history) == [
                (MERGED, "failed"),
                (DIRECT, "failed"),
            ]
            assert all("媒体准备重试耗尽" in r.delivery_error for r in history)


@pytest.mark.asyncio
async def test_cancel_prepare_releases_buffered_and_current_media(scheduler, group):
    events = []
    scheduler.media = _RecordingMedia(events)
    attach = scheduler.media.attach_media

    async def cancel_second(tweets, **kwargs):
        await attach(tweets, **kwargs)
        if tweets[0].status_id == "102":
            raise asyncio.CancelledError

    scheduler.media.attach_media = cancel_second
    result = _start(scheduler, group, [MERGED])
    candidates = _candidates("101", "102")
    with pytest.raises(asyncio.CancelledError):
        await _prepare(scheduler, group, result, candidates)

    assert events == ["media:101", "media:102", "cleanup:101", "cleanup:102"]
    assert (
        await scheduler.storage.get_schedule_tweet_states("test", ["101", "102"]) == {}
    )
    assert await scheduler.storage.get_group_seen_map("test") == {}
    assert await scheduler.storage.get_push_history("test") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failed", "not_attempted"])
async def test_mixed_targets_commit_only_after_every_target_is_handled(
    scheduler, group, outcome
):
    if outcome == "not_attempted":
        scheduler.sender = _RaisingSummarySender(merge_targets={MERGED})
    elif outcome == "failed":
        scheduler.sender.failed_targets.add(MERGED)
    storage = scheduler.storage
    result = _start(scheduler, group)
    candidates = _candidates("101")
    candidates.candidate_sources[COPY] = {"101"}
    candidates.incomplete_baseline_candidates[COPY] = PendingBaselineRebuild(
        ["103", "101"], {"101"}
    )
    candidates.watermark_candidates[OWNER] = (["105", "101"], {"101"})
    for key in (OWNER, COPY):
        await storage.put_scan_baseline("test", key, ["100"])
    candidates.seen_map = await storage.get_group_seen_map("test")

    prepared = await _prepare(scheduler, group, result, candidates)
    (batch,) = prepared.pending_batches
    attempted = outcome != "not_attempted"
    assert batch.delivered_targets == ({DIRECT} if attempted else set())
    assert scheduler.media.cleaned == 0
    assert await storage.get_group_handled_seen_map("test") == {}
    assert await storage.get_group_scan_watermarks("test") == {
        OWNER: ["100"],
        COPY: ["100"],
    }

    await DispatchStage(scheduler).finish(group, result, candidates, prepared, False)

    assert scheduler.media.cleaned == 1
    assert MERGED in batch.delivered_targets
    history = await storage.get_push_history("test")
    assert [(r.target_umo, r.delivery_status) for r in history] == (
        [(MERGED, outcome), (DIRECT, "success")] if attempted else [(MERGED, "success")]
    )
    if attempted:
        assert await storage.get_group_handled_seen_map("test") == {
            OWNER: ["101"],
            COPY: ["101"],
        }
        assert result.source_statuses == {
            OWNER: SourceStatus.UPDATED,
            COPY: SourceStatus.BASELINE_REBUILT,
        }
        assert await storage.get_group_scan_watermarks("test") == {
            OWNER: ["105", "101"],
            COPY: ["103", "101"],
        }
    else:
        assert await storage.get_group_handled_seen_map("test") == {}
        assert result.source_statuses == {
            OWNER: SourceStatus.DELIVERY_FAILED,
            COPY: SourceStatus.BASELINE_REBUILD_FAILED,
        }
        assert await storage.get_group_scan_watermarks("test") == {
            OWNER: ["100"],
            COPY: ["100"],
        }


@pytest.mark.asyncio
async def test_retry_blocks_both_watermarks_but_not_the_completed_copy(
    scheduler, group
):
    storage = scheduler.storage
    scheduler.media = _StatusMedia({"102": (MEDIA_STATUS_TRANSIENT_FAILURE, None)})
    result = _start(scheduler, group, [MERGED])
    candidates = _candidates("101", "102", media_only=True)
    candidates.candidate_sources[COPY] = {"101", "102"}
    candidates.incomplete_baseline_candidates[COPY] = PendingBaselineRebuild(
        ["103"], {"101", "102"}
    )
    prepared = await _prepare(scheduler, group, result, candidates)
    assert scheduler.media.cleaned == 1
    assert [b.fetched_ids for b in prepared.pending_batches] == [["101"]]

    await DispatchStage(scheduler).finish(group, result, candidates, prepared, False)

    assert scheduler.media.cleaned == 2
    assert await storage.get_group_handled_seen_map("test") == {
        OWNER: ["101"],
        COPY: ["101"],
    }
    assert await storage.get_schedule_tweet_states("test", ["101", "102"]) == {
        "101": "handled",
        "102": "retry",
    }
    assert await storage.get_group_scan_watermarks("test") == {}
    assert result.source_statuses == {
        OWNER: SourceStatus.DELIVERY_FAILED,
        COPY: SourceStatus.BASELINE_REBUILD_FAILED,
    }


@pytest.mark.asyncio
async def test_owner_seen_write_failure_stops_copy_and_anchor_commit(scheduler, group):
    result = _start(scheduler, group, [MERGED])
    candidates = _candidates("101")
    candidates.candidate_sources[COPY] = {"101"}
    prepared = await _prepare(scheduler, group, result, candidates)
    storage = scheduler.storage
    storage.add_seen_ids = AsyncMock(side_effect=OSError("seen unavailable"))
    with pytest.raises(OSError, match="seen unavailable"):
        await DispatchStage(scheduler).finish(
            group, result, candidates, prepared, False
        )

    storage.add_seen_ids.assert_awaited_once_with("test", OWNER, ["101"], handled=True)
    assert scheduler.media.cleaned == 1
    assert candidates.seen_map == await storage.get_group_seen_map("test") == {}
    assert await storage.get_group_scan_watermarks("test") == {}
    assert await storage.get_schedule_deliveries("test", MERGED, ["101"]) == {"101"}


@pytest.mark.asyncio
async def test_cancel_merge_keeps_receipts_and_resumes_only_unsubmitted(
    scheduler, group
):
    storage = scheduler.storage
    result = _start(scheduler, group, [MERGED])
    candidates = _candidates("101", "102", "103")
    prepared = await _prepare(scheduler, group, result, candidates)
    calls = []

    async def submit():
        await before_platform_send()
        calls.append(platform_tweet_ids.get())
        if platform_tweet_ids.get() == ("102",):
            raise asyncio.CancelledError
        return SendOutcome(success=True)

    async def interrupt_merge(*args, **kwargs):
        for sid in platform_tweet_ids.get():
            await send_chunk_with_receipts((sid,), submit)

    original = scheduler.sender.send_merged_to_umo
    scheduler.sender.send_merged_to_umo = interrupt_merge
    token = platform_checkpoint.set(scheduler._push_checkpoint)
    try:
        with pytest.raises(asyncio.CancelledError):
            await DispatchStage(scheduler).finish(
                group, result, candidates, prepared, False
            )
    finally:
        platform_checkpoint.reset(token)

    assert calls == [("101",), ("102",)]
    assert platform_tweet_ids.get() == ()
    assert platform_submitting.get() is platform_chunk_completed.get() is None
    assert result.cleared_delivery_intents == 1
    assert result.delivery_outcomes == {"success": 1, "uncertain": 1}
    assert scheduler.media.cleaned == 3
    assert candidates.seen_map == await storage.get_group_seen_map("test") == {}
    assert await storage.get_group_scan_watermarks("test") == {}
    history = await storage.get_push_history("test")
    assert [(r.status_id, r.delivery_status) for r in history] == [
        ("102", "uncertain"),
        ("101", "success"),
    ]

    scheduler.sender.send_merged_to_umo = original
    result = _start(scheduler, group, [MERGED])
    candidates = _candidates("101", "102", "103")
    prepared = await _prepare(scheduler, group, result, candidates)
    await DispatchStage(scheduler).finish(group, result, candidates, prepared, False)
    assert scheduler.sender.merged_sent == [(MERGED, [(OWNER, "", ["103"])])]
    assert set(await storage.get_seen_ids("test", OWNER)) == {"101", "102", "103"}
    assert scheduler.media.cleaned == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "recovering", "hidden"])
async def test_no_update_notice_respects_recovery_and_hidden_text(
    scheduler, group, mode
):
    if mode == "hidden":
        group.media_only_mode = MEDIA_ONLY_MODES[2]
    result = _start(scheduler, group)
    result.no_new_users.append(OWNER)
    candidates = _candidates()
    if mode == "recovering":
        candidates.recovering.add(COPY)
    scheduler._send_no_update_notice = AsyncMock()
    prepared = await _prepare(scheduler, group, result, candidates)

    await DispatchStage(scheduler).finish(group, result, candidates, prepared, True)
    if mode == "normal":
        scheduler._send_no_update_notice.assert_awaited_once_with(result, 0)
    else:
        scheduler._send_no_update_notice.assert_not_awaited()
