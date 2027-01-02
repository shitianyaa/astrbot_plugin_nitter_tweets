"""调度准备、平台回执与来源进度的提交边界。"""

from __future__ import annotations

import asyncio
import threading
import types
from contextlib import closing
from copy import copy
from inspect import iscoroutinefunction, signature
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from astrbot.api.all import Plain

import scheduler as scheduler_module
from config import MEDIA_ONLY_MODES
from delivery import TweetSender
from delivery.outcomes import MergedSendOutcome, SendOutcome, send_chunk_with_receipts
from media_support.xdown import XdownMediaCandidate
from scheduler import NitterTweetScheduler
from scheduler.candidates import CandidateCollectionResult
from scheduler.dispatch import DispatchStage
from scheduler.models import PendingBaselineRebuild, PendingTweetBatch, SourceStatus
from scheduler.prepare import PrepareStage
from scheduler.runner_control import ActivePushCheck
from scheduler.runner_prepare import SchedulerPrepareMixin
from scheduler.runner_send import SchedulerSendMixin
from shared import TweetMedia, log_buffer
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
    SQLiteSchedulerCase,
    _BlockingMedia,
    _Media,
    _MultiUserNitter,
    _PartialDeliverySender,
    _PartialMergedDeliverySender,
    _RaisingMergedSender,
    _RaisingPostSendSender,
    _RaisingSender,
    _RaisingSummarySender,
    _RecordingMedia,
    _RecordingTranslator,
    _SchedulerNitter,
    _Sender,
    _StatusMedia,
    _SuccessfulPartialDeliverySender,
    make_tweet,
)

DIRECT = "telegram:FriendMessage:1"
MERGED = "aiocqhttp:GroupMessage:2"
OWNER = "list:12345"
COPY = "list:67890"


@pytest.fixture
def scheduler(make_scheduler, monkeypatch, no_scheduler_intervals):
    config = {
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
async def test_watermark_settlement_outlives_recent_seen_window(scheduler, group):
    result = _start(scheduler, group)
    candidates = _candidates()
    ids = [str(i) for i in range(401, 100, -1)]
    candidates.watermark_candidates[OWNER] = (ids[:20], set(ids))
    for batch in (ids[:-1], ids[-1:]):
        await scheduler._store_incremental_seen_ids(
            "test", OWNER, batch, candidates.seen_map, handled=True
        )
    await DispatchStage(scheduler)._advance_watermarks("test", result, candidates)
    assert result.source_statuses[OWNER] == SourceStatus.UPDATED
    assert await scheduler.storage.get_group_scan_watermarks("test") == {
        OWNER: ids[:20]
    }
    assert len(await scheduler.storage.get_seen_ids("test", OWNER)) == 300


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
        scheduler.context.send_message = AsyncMock(return_value=True)
        await DispatchStage(scheduler).send_no_update_notice(result, 0)
        sent_chain = scheduler.context.send_message.await_args.args[1]
        assert getattr(sent_chain, "use_markdown_", None) is False
    else:
        scheduler._send_no_update_notice.assert_not_awaited()


class SchedulerDispatchTest(SQLiteSchedulerCase):
    async def test_restart_preserves_receipts_and_only_recovers_submitted_chunks(self):
        class ProcessExit(BaseException):
            pass

        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
            "send_batch_summary_enabled": False,
        }
        sender = TweetSender(config)
        sender.FORWARD_TWEET_CHUNK_SIZE = 1
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        submitted = []

        async def submit(*args):
            submitted.append(platform_tweet_ids.get()[0])
            if len(submitted) == 2:
                raise ProcessExit()
            return True

        scheduler.context = types.SimpleNamespace(
            send_message=AsyncMock(side_effect=submit)
        )
        await scheduler.run_check()
        new_ids = ("104", "103", "102")
        nitter.tweets_by_user["NASA"][:0] = [make_tweet("NASA", sid) for sid in new_ids]
        with self.assertRaises(ProcessExit):
            await scheduler.run_check()
        first, pending = submitted
        untouched = next(sid for sid in new_ids if sid not in submitted)
        sqlite = scheduler.storage.sqlite
        self.assertIsNotNone(sqlite)
        self.assertCountEqual(
            [
                tuple(row)
                for row in sqlite.conn.execute(
                    "SELECT status_id, state FROM schedule_delivery"
                )
            ],
            [(first, "success"), (pending, "sending"), (untouched, "prepared")],
        )
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter, sender=sender)
        restored.context = types.SimpleNamespace(
            send_message=AsyncMock(return_value=True)
        )
        self.assertTrue(await restored._ensure_storage_ready())
        rows = await restored.storage.get_push_history("default")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [(first, "success"), (pending, "uncertain")],
        )
        await restored.run_check()
        self.assertEqual(restored.context.send_message.await_count, 1)
        rows = await restored.storage.get_push_history("default")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [(first, "success"), (pending, "uncertain"), (untouched, "success")],
        )

    async def test_split_receipts_distinguish_recovery_and_skipped_targets(self):
        targets = ["aiocqhttp:GroupMessage:1", "aiocqhttp:GroupMessage:2"]
        config = {
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": targets,
                }
            ],
            "merge_tweet_threshold": 1,
            "forward_reject_plain_fallback_enabled": False,
            "send_batch_summary_enabled": False,
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(
            config, nitter=nitter, sender=TweetSender(config)
        )
        scheduler.context = types.SimpleNamespace(send_message=AsyncMock())
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            make_tweet("NASA", sid) for sid in ("103", "102")
        ]
        reject = RuntimeError("ActionFailed: retcode=100 no message receipt")
        scheduler.context.send_message.side_effect = [
            reject,
            True,
            True,
            reject,
            True,
            reject,
        ]
        with patch("shared.observability.logger") as logger:
            result = await scheduler.run_check()
        logger.warning.assert_called_once()
        message = logger.warning.call_args.args[0]
        self.assertIn("疑似平台风控", message)
        self.assertNotIn("平台拒收", message)
        self.assertIn("拆分重试: 2 次", message)
        self.assertIn("跳过投递: 1 次", message)
        self.assertIn(targets[1], message)
        self.assertEqual(result.pushed_target_successes, 1)
        self.assertEqual(result.delivery_outcomes, {"success": 3, "skipped": 1})
        summary = result.format_structured_task_log()
        self.assertIn("完整送达 1 个目标，部分送达 1 个目标", summary)
        self.assertIn("成功 3 次，跳过 1 次", summary)
        rows = await scheduler.storage.get_push_history("default")
        self.assertCountEqual(
            [row.delivery_status for row in rows], ["success"] * 3 + ["partial_failed"]
        )
        await scheduler.run_check()
        self.assertEqual(scheduler.context.send_message.await_count, 6)

    async def test_cancel_during_submission_record_does_not_call_platform(self):
        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
            "send_batch_summary_enabled": False,
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(
            config, nitter=nitter, sender=TweetSender(config)
        )
        scheduler.context = types.SimpleNamespace(
            send_message=AsyncMock(return_value=True)
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        begin = SQLiteStorage.begin_schedule_delivery

        def delayed_begin(sqlite, group_id, target, items, submitted=True):
            if submitted:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(3):
                    raise TimeoutError("submission record remained blocked")
            begin(sqlite, group_id, target, items, submitted)

        with patch.object(SQLiteStorage, "begin_schedule_delivery", delayed_begin):
            task = asyncio.create_task(scheduler.run_check())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                task.cancel()
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        scheduler.context.send_message.assert_not_awaited()
        self.assertEqual(await scheduler.storage.get_push_history("default"), [])
        self.assertEqual(
            await scheduler.storage.get_schedule_deliveries("default", target, ["102"]),
            set(),
        )
        await scheduler.run_check()
        scheduler.context.send_message.assert_awaited_once()

    async def test_cancel_during_merge_keeps_only_delivered_ids_from_partial_chunk(
        self,
    ):
        target = "aiocqhttp:GroupMessage:1"
        next_chunk = asyncio.Event()

        class ChunkedSender(_Sender):
            def __init__(self):
                super().__init__(merge_targets={target})
                self.submitted = []

            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                ids = [tweet.status_id for _, _, tweets in batches for tweet in tweets]
                if not self.submitted:

                    async def partial():
                        await before_platform_send()
                        self.submitted.extend(ids[:2])
                        return SendOutcome(
                            success=False,
                            delivery_status="partial_failed",
                            delivered_status_ids=(ids[0],),
                        )

                    await send_chunk_with_receipts(tuple(ids[:2]), partial)
                    ids = ids[2:]
                for sid in ids:
                    if len(self.submitted) == 2 and not next_chunk.is_set():
                        next_chunk.set()
                        await asyncio.Event().wait()

                    async def submit():
                        await before_platform_send()
                        self.submitted.append(sid)
                        return SendOutcome(success=True)

                    await send_chunk_with_receipts((sid,), submit)
                return SendOutcome(success=True, mode="full_forward")

        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        sender = ChunkedSender()
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            make_tweet("NASA", sid) for sid in ("104", "103", "102")
        ]
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(next_chunk.wait(), 3)
        checking.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await checking
        history = await scheduler.storage.get_push_history("global")
        self.assertEqual(
            [(row.status_id, row.delivery_status) for row in history],
            [
                (sender.submitted[0], "partial_failed"),
            ],
        )
        self.assertEqual(len(sender.submitted), 2)
        await scheduler.run_check()
        self.assertCountEqual(sender.submitted, ["102", "103", "104"])

    async def test_merge_keeps_confirmed_chunk_and_records_uncertain_plain_fallback(
        self,
    ):
        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
            "forward_reject_plain_fallback_enabled": True,
        }
        sender = TweetSender(config)
        sender.FORWARD_SPLIT_MIN_TWEETS = 1
        send_message = AsyncMock(
            side_effect=[
                RuntimeError("ActionFailed: retcode=1200 res_id failed"),
                True,
                RuntimeError("ActionFailed: retcode=1200 res_id failed"),
                RuntimeError("plain send rejected"),
                TimeoutError("plain fallback timed out"),
            ]
        )
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        scheduler.context = types.SimpleNamespace(send_message=send_message)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            make_tweet("NASA", sid) for sid in ("103", "102")
        ]
        await scheduler.run_check()
        self.assertEqual(send_message.await_count, 5)
        fallback_chain = send_message.await_args.args[1]
        self.assertIsInstance(fallback_chain.chain[0], Plain)
        self.assertIn("tweet 102", fallback_chain.chain[0].text)
        self.assertNotIn("tweet 103", fallback_chain.chain[0].text)
        rows = await scheduler.storage.get_push_history("global")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [("103", "success"), ("102", "uncertain")],
        )
        await scheduler.run_check()
        self.assertEqual(send_message.await_count, 5)

    async def test_cancel_during_resubmission_keeps_other_split_receipts(self):
        target = "aiocqhttp:GroupMessage:1"
        fallback_submitted = asyncio.Event()

        class InterruptedFallbackSender(_Sender):
            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                async def success():
                    await before_platform_send()
                    return SendOutcome(success=True)

                async def failure():
                    await before_platform_send()
                    return SendOutcome(success=False, delivery_status="failed")

                async def fallback():
                    await before_platform_send()
                    fallback_submitted.set()
                    await asyncio.Event().wait()

                await send_chunk_with_receipts(("104",), success)
                await send_chunk_with_receipts(("103", "102"), failure)
                await send_chunk_with_receipts(("102",), fallback)

        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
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
                "merge_tweet_threshold": 1,
            },
            nitter=nitter,
            sender=InterruptedFallbackSender(merge_targets={target}),
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            make_tweet("NASA", sid) for sid in ("104", "103", "102")
        ]
        checking = asyncio.create_task(scheduler.run_check())
        try:
            await asyncio.wait_for(fallback_submitted.wait(), 3)
        finally:
            checking.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await checking

        rows = await scheduler.storage.get_push_history("global")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [("104", "success"), ("103", "failed"), ("102", "uncertain")],
        )

    async def test_receipt_write_failure_is_reconciled_before_dispatch_to_next_target(
        self,
    ):
        class BoundarySender(_Sender):
            async def send_to_umo_with_outcome(self, *args, **kwargs):
                await before_platform_send()
                return await super().send_to_umo_with_outcome(*args, **kwargs)

        first = "telegram:FriendMessage:1"
        second = "telegram:FriendMessage:2"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [first, second],
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        sender = BoundarySender()
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        cursor = log_buffer.next_seq() - 1
        with patch.object(
            scheduler.storage,
            "settle_schedule_delivery",
            side_effect=OSError(
                "disk full token=synthetic-secret https://private.example.test/storage"
            ),
        ):
            stopped = await scheduler.run_check()
        self.assertEqual(stopped.skipped_reason, "push_storage_failed")
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent], [(first, ["102"])]
        )
        self.assertEqual(await scheduler.storage.get_push_history("global"), [])
        await scheduler.run_check()
        logs = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn(
            f"保存投递结果失败: group={stopped.group_id}, source=@NASA, error=disk full",
            logs,
        )
        self.assertIn(f"group={stopped.group_id}，投递待核实 1 条", logs)
        self.assertNotIn("synthetic-secret", logs)
        self.assertNotIn("private.example.test", logs)
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent],
            [(first, ["102"]), (second, ["102"])],
        )
        history = await scheduler.storage.get_push_history("global")
        self.assertCountEqual(
            [(row.target_umo, row.delivery_status) for row in history],
            [
                (first, "uncertain"),
                (second, "success"),
            ],
        )

    async def test_preparation_retries_survive_restart_and_missing_feed_item(self):
        config = {
            "schedule_enabled": True,
            "send_image_attachments": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "name": "默认分组",
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                    "media_only_enabled": True,
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        media = _StatusMedia({"102": ("transient_failure", None)})
        scheduler = self._create_scheduler(config, nitter=nitter, media=media)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        tweet = nitter.tweets_by_user["NASA"][0]
        media_url = "https://example.test/media.jpg"
        candidate = XdownMediaCandidate("image", media_url, label="original")
        tweet.media = [TweetMedia("image", media_url, path=Path("temporary.jpg"))]
        tweet.media_candidates = [candidate]
        original_prepare = media.attach_media_with_results

        async def fail_preparation(tweets, *, apply_media_limit=False):
            await original_prepare(tweets, apply_media_limit=apply_media_limit)
            tweets[0].media.clear()
            tweets[0].media_candidates.clear()
            raise OSError("temporary media timeout")

        cursor = log_buffer.next_seq() - 1
        with patch.object(
            media, "attach_media_with_results", side_effect=fail_preparation
        ):
            result = await scheduler.run_check()
        self.assertEqual(result.media_only_retrying, 1)
        self.assertFalse(result.failed_users)
        debug = "\n".join(
            line
            for entry in log_buffer.snapshot(cursor, ring="debug")
            for line in entry["lines"]
        )
        main = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn(
            "source=@NASA, status=102, attempts=1/3, error=temporary media timeout",
            debug,
        )
        self.assertIn("媒体待重试 1 条", main)
        self.assertNotIn("temporary media timeout", main)
        nitter.tweets_by_user["NASA"].pop(0)
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter, media=media)

        async def check_retry_inputs(tweets, *, apply_media_limit=False):
            self.assertEqual(
                [(m.url, m.path) for m in tweets[0].media], [(media_url, None)]
            )
            self.assertEqual(tweets[0].media_candidates, [candidate])
            return await original_prepare(tweets, apply_media_limit=apply_media_limit)

        with patch.object(
            media, "attach_media_with_results", side_effect=check_retry_inputs
        ) as prepare:
            self.assertEqual((await restored.run_check()).media_only_retrying, 1)
            prepare.assert_awaited_once()
        cursor = log_buffer.next_seq() - 1
        self.assertEqual((await restored.run_check()).prepare_exhausted, 1)
        main = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn("媒体准备重试耗尽 1 条", main)
        self.assertIn("@NASA（推文 102）没有可用媒体", main)
        await restored.run_check()
        self.assertEqual(media.attached, 3)
        history = await restored.storage.get_push_history(group_id="global")
        self.assertEqual(
            [(row.status_id, row.delivery_status) for row in history],
            [("102", "failed")],
        )

    def test_all_targets_delivered_rejects_empty_target_list(self):
        batch = scheduler_module.PendingTweetBatch(
            username="NASA",
            instance="https://nitter.test",
            tweets=[make_tweet("NASA", "101")],
            fetched_ids=["101"],
            seen_ids=[],
            delivered_targets={"telegram:FriendMessage:1"},
        )

        self.assertFalse(
            scheduler_module.NitterTweetScheduler._all_targets_delivered([], batch)
        )
        self.assertTrue(
            scheduler_module.NitterTweetScheduler._all_targets_delivered(
                ["telegram:FriendMessage:1"], batch
            )
        )

    async def test_failed_scheduled_push_marks_seen_and_does_not_retry(self):
        sender = _Sender(success=False)
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "201"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_failed_seen")
        seen_ids = await scheduler.storage.get_seen_ids("global", "NASA")

        self.assertIn("201", seen_ids)
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "direct send failed")
        second = await scheduler.run_check(reason="test_failed_seen_again")
        self.assertEqual(second.new_tweet_count, 0)
        self.assertEqual(len(sender.sent), 1)

    async def test_send_exception_marks_seen_and_does_not_retry(self):
        sender = _RaisingSender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "202"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_send_exception_seen")
        self.assertIn("202", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "send crashed")
        second = await scheduler.run_check(reason="test_send_exception_seen_again")
        self.assertEqual(second.new_tweet_count, 0)

    async def test_post_send_bookkeeping_exception_does_not_add_failed_history(self):
        target = "telegram:FriendMessage:1"
        sender = _RaisingPostSendSender()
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
                "scheduled_fetch_limit": 1,
            },
            nitter=_MultiUserNitter({"NASA": [make_tweet("NASA", "204")]}),
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_post_send_bookkeeping")

        self.assertIn("204", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "success")
        self.assertEqual(history[0].delivery_error, "")

    async def test_merged_post_send_bookkeeping_exception_does_not_add_failed_history(
        self,
    ):
        target = "aiocqhttp:GroupMessage:1"
        sender = _RaisingPostSendSender(merge_targets={target})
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
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 1,
            },
            nitter=_MultiUserNitter({"NASA": [make_tweet("NASA", "205")]}),
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_merged_post_send_bookkeeping")

        self.assertIn("205", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "success")
        self.assertEqual(history[0].delivery_error, "")

    async def test_partial_failed_push_records_history_and_marks_seen(self):
        target = "lark:GroupMessage:chat-1"
        sender = _PartialDeliverySender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "201"),
                ],
            }
        )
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
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        result = await scheduler.run_check(reason="test_partial_failed_history")

        self.assertEqual(result.pushed_target_successes, 0)
        self.assertEqual(result.pushes[0].success_targets, 0)
        self.assertIn("201", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].status_id, "201")
        self.assertEqual(history[0].target_umo, target)
        self.assertEqual(history[0].delivery_status, "partial_failed")
        self.assertEqual(history[0].delivery_error, "media failed")

    async def test_successful_partial_media_delivery_marks_seen_and_history(self):
        target = "lark:GroupMessage:chat-1"
        sender = _SuccessfulPartialDeliverySender(report_delivered_ids=False)
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "201"),
                ],
            }
        )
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
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        result = await scheduler.run_check(reason="test_partial_media_complete")

        self.assertEqual(result.pushed_target_successes, 0)
        self.assertEqual(result.pushes[0].success_targets, 0)
        self.assertIn("部分送达 1 个目标", result.format_structured_task_log())
        self.assertIn("201", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "partial_failed")
        self.assertEqual(history[0].delivery_error, "media failed")

    async def test_partial_failed_without_delivered_ids_records_failed_history_and_marks_seen(
        self,
    ):
        target = "lark:GroupMessage:chat-1"
        sender = _PartialDeliverySender(report_delivered_ids=False)
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "201"),
                ],
            }
        )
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
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        result = await scheduler.run_check(
            reason="test_partial_failed_without_delivered_ids"
        )

        self.assertEqual(result.pushed_target_successes, 0)
        self.assertIn("201", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "media failed")

    def test_partial_failed_without_delivery_details_normalizes_to_failed(self):
        outcome = types.SimpleNamespace(
            success=False,
            error="",
            delivery_status="partial_failed",
            delivery_error="",
            delivered_status_ids=(),
        )

        self.assertEqual(
            NitterTweetScheduler._delivery_history_status(outcome), "failed"
        )
        self.assertEqual(NitterTweetScheduler._delivery_history_error(outcome), "")

    async def test_merged_partial_history_only_records_delivered_status_ids(self):
        target = "aiocqhttp:GroupMessage:1"
        sender = _PartialMergedDeliverySender(
            ["101"],
            merge_targets={target},
        )
        nitter = _MultiUserNitter(
            {
                "NASA": [make_tweet("NASA", "101")],
                "NASAHubble": [make_tweet("NASAHubble", "201")],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA", "NASAHubble"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 2,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.add_seen_ids("global", "NASAHubble", ["200"])

        result = await scheduler.run_check(reason="test_merged_partial_history")

        self.assertEqual(result.merged_push_success_targets, 0)
        nasa_history = await scheduler.storage.get_push_history("global", "NASA")
        hubble_history = await scheduler.storage.get_push_history(
            "global", "NASAHubble"
        )
        self.assertEqual([row.status_id for row in nasa_history], ["101"])
        self.assertEqual(nasa_history[0].delivery_status, "partial_failed")
        self.assertEqual(hubble_history, [])
        self.assertIn("101", await scheduler.storage.get_seen_ids("global", "NASA"))
        self.assertIn(
            "201", await scheduler.storage.get_seen_ids("global", "NASAHubble")
        )

    async def test_merged_failed_push_records_history_and_marks_seen(self):
        target = "aiocqhttp:GroupMessage:1"
        sender = _Sender(success=False, merge_targets={target})
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "301")]})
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
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        first = await scheduler.run_check(reason="test_merged_failed_history")

        self.assertEqual(first.merged_push_success_targets, 0)
        self.assertIn("301", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "send failed")
        second = await scheduler.run_check(reason="test_merged_failed_history_again")
        self.assertEqual(second.new_tweet_count, 0)

    async def test_merged_send_exception_records_history_and_marks_seen(self):
        target = "aiocqhttp:GroupMessage:1"
        sender = _RaisingMergedSender(merge_targets={target})
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "302")]})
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
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_merged_exception_history")

        self.assertIn("302", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "merge crashed")
        second = await scheduler.run_check(reason="test_merged_exception_history_again")
        self.assertEqual(second.new_tweet_count, 0)

    async def test_delivery_prepares_tweets_serially(self):
        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [
                            make_tweet("NASA", "101"),
                            make_tweet("NASA", "102"),
                        ],
                        "scanned_status_ids": ["101", "102", "100"],
                        "anchor_status_ids": ["101", "102", "100"],
                    }
                ]
            }
        )
        events = []
        sender = _Sender(events=events)
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingTranslator(_RecordingTranslator):
            active = 0
            max_active = 0

            async def attach_translations(self, tweets, target, *, enabled=True):
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                try:
                    await super().attach_translations(tweets, target)
                    if tweets[0].status_id == "101":
                        started.set()
                        await release.wait()
                finally:
                    self.active -= 1

        translator = BlockingTranslator(events)
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "translate_enabled": True,
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
            translator=translator,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        task = asyncio.create_task(
            scheduler.run_check(reason="test_completion_order", group_name="media")
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            await asyncio.sleep(0)
            self.assertNotIn("translate:102", events)
            self.assertEqual(sender.sent, [])
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=2)

        self.assertEqual(translator.max_active, 1)

        self.assertEqual([item[3] for item in sender.sent], [["101"], ["102"]])
        self.assertEqual(
            [event for event in events if event.startswith("translate:")],
            ["translate:101", "translate:102"],
        )

    async def test_translation_batches_release_immediate_before_second_and_merge_once(
        self,
    ):
        await self._check_batch_delivery(cancel=False)

    async def test_cancel_second_translation_batch_and_resume_pending_targets(self):
        await self._check_batch_delivery(cancel=True)

    async def _check_batch_delivery(self, *, cancel):
        import json

        from ai.enrichment import TweetTranslator

        direct = "telegram:FriendMessage:1"
        qq = "aiocqhttp:GroupMessage:1"
        sender = _Sender(merge_targets={qq})
        sizes = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def generate(prompt, **kwargs):
            entries = json.loads(prompt.split("待翻译数据：\n")[-1])
            sizes.append(len(entries))
            if len(sizes) == 2:
                entered.set()
                await release.wait()
            return types.SimpleNamespace(
                completion_text=json.dumps(
                    {"items": [{"id": v["id"], "translation": "译文"} for v in entries]}
                )
            )

        translator = TweetTranslator(
            types.SimpleNamespace(llm_generate=generate),
            {
                "translation_provider_id": "test",
                "translate_batch_enabled": True,
                "translate_batch_size": 12,
            },
        )
        users = {"NASA": 100, "NASAHubble": 200}
        nitter = _MultiUserNitter(
            {
                name: [make_tweet(name, str(base + i)) for i in range(10, -1, -1)]
                for name, base in users.items()
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": list(users),
                        "translate_enabled": True,
                        "push_targets": [direct, qq],
                    }
                ],
                "merge_tweet_threshold": 15,
                "scheduled_fetch_limit": 20,
            },
            sender=sender,
            translator=translator,
            nitter=nitter,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        for name, base in users.items():
            await scheduler.storage.add_seen_ids("global", name, [str(base)])
        job = asyncio.create_task(scheduler.run_check(reason="batch"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            self.assertEqual(sizes, [12, 8])
            self.assertEqual(len(sender.sent), 12)
            self.assertFalse(sender.merged_sent)
            if cancel:
                job.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await job
                self.assertGreaterEqual(scheduler.media.cleaned, 12)
                self.assertEqual(
                    await scheduler.storage.get_group_handled_seen_map("global"), {}
                )
        finally:
            release.set()
            if not job.cancelled():
                await job
        if cancel:
            await scheduler.run_check(reason="resume")
        self.assertEqual(len(sender.sent), 20)
        self.assertEqual(len({row[3][0] for row in sender.sent}), 20)
        self.assertEqual(len(sender.merged_sent), 1)
        self.assertEqual(sum(len(row[2]) for row in sender.merged_sent[0][1]), 20)
        if not cancel:
            self.assertEqual(sizes, [12, 8])

    async def test_ordinary_targets_send_per_account_but_qq_merges_at_end(self):
        events = []
        media = _Media()
        sender = _Sender(
            merge_targets={"aiocqhttp:GroupMessage:1"},
            events=events,
        )
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "101"),
                    make_tweet("NASA", "100"),
                ],
                "NASAHubble": [
                    make_tweet("NASAHubble", "201"),
                    make_tweet("NASAHubble", "200"),
                ],
            },
            events=events,
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA", "NASAHubble"],
                        "push_targets": [
                            "telegram:FriendMessage:1",
                            "aiocqhttp:GroupMessage:1",
                        ],
                    }
                ],
                "scheduled_fetch_limit": 2,
                "merge_tweet_threshold": 2,
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.add_seen_ids("global", "NASAHubble", ["200"])

        result = await scheduler.run_check(reason="test_immediate_mixed_merge")

        self.assertEqual(
            events,
            [
                "fetch:NASA",
                "fetch:NASAHubble",
                "send:telegram:FriendMessage:1:NASA",
                "send:telegram:FriendMessage:1:NASAHubble",
                "merged:aiocqhttp:GroupMessage:1",
            ],
        )
        self.assertEqual(result.push_mode, "mixed")
        self.assertEqual(result.new_tweet_count, 2)
        self.assertEqual(result.pushed_target_successes, 3)
        self.assertEqual(result.pushed_target_attempts, 3)
        self.assertEqual(
            sender.merged_sent,
            [
                (
                    "aiocqhttp:GroupMessage:1",
                    [
                        ("NASA", "https://nitter.test", ["101"]),
                        ("NASAHubble", "https://nitter.test", ["201"]),
                    ],
                )
            ],
        )
        self.assertEqual(media.cleaned, 2)
        self.assertEqual(len(sender.merged_batch_summaries), 1)
        merged_summary = sender.merged_batch_summaries[0][1]
        self.assertIn("📬", merged_summary)
        self.assertIn("2 位博主", merged_summary)
        self.assertIn("2 条新推文", merged_summary)
        self.assertIn("默认分组", merged_summary)

    async def test_serial_prepare_cancellation_cleans_buffered_and_inflight_media(self):
        target = "aiocqhttp:GroupMessage:1"
        media = _BlockingMedia("101")
        sender = _Sender(merge_targets={target})
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "102"),
                    make_tweet("NASA", "101"),
                ]
            }
        )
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
                "merge_tweet_threshold": 2,
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        task = asyncio.create_task(
            scheduler.run_check(reason="test_serial_prepare_cancel")
        )
        await asyncio.wait_for(media.all_attached.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(media.attached_ids, ["102", "101"])
        self.assertEqual(media.cleaned_ids, ["102", "101"])
        self.assertEqual(
            await scheduler.storage.get_group_handled_seen_map("global"), {}
        )
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"),
            ["100"],
        )

    async def test_partial_target_failure_marks_seen_without_retrying_success(self):
        good_target = "telegram:FriendMessage:1"
        failed_target = "weixin_oc:FriendMessage:2"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "latest_status_id": "101",
                    },
                    {
                        "tweets": [make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "latest_status_id": "101",
                    },
                ]
            }
        )
        sender = _Sender(failed_targets={failed_target})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [good_target, failed_target],
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        first = await scheduler.run_check(reason="partial_target_first")
        self.assertEqual(first.pushed_target_successes, 1)
        self.assertIn("101", await scheduler.storage.get_seen_ids("global", "NASA"))
        self.assertEqual(
            await scheduler.storage.get_group_handled_seen_map("global"),
            {"NASA": ["101"]},
        )

        sender.failed_targets.clear()
        second = await scheduler.run_check(reason="partial_target_retry")
        self.assertEqual(second.new_tweet_count, 0)
        self.assertEqual(second.pushed_target_attempts, 0)
        self.assertEqual(len(sender.sent), 2)

    async def test_merged_forward_chunk_early_failure_leaves_unattempted_tail_pending(
        self,
    ):
        ids = [str(i) for i in range(109, 100, -1)]
        scan = {
            "tweets": [make_tweet("NASA", sid) for sid in ids],
            "scanned_status_ids": [*ids, "100"],
            "latest_status_id": ids[0],
        }
        nitter = _SchedulerNitter({"NASA": [scan]})
        sender = TweetSender({"merge_tweet_threshold": 2})
        chunk = sender._send_merged_forward_chunk_to_umo = AsyncMock(
            return_value=MergedSendOutcome(
                False,
                "failed",
                error="first chunk down",
                delivery_status="failed",
                delivery_error="first chunk down",
            )
        )
        direct = sender.send_to_umo_with_outcome = AsyncMock(
            return_value=SendOutcome(True, "direct", delivered_status_ids=("101",))
        )
        group = {
            "group_id": "default",
            "watch_users": ["NASA"],
            "push_targets": [MERGED],
        }
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "merge_tweet_threshold": 2,
                "tweet_groups": [group],
            },
            nitter=nitter,
            sender=sender,
        )
        storage = scheduler.storage
        await storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await storage.put_scan_baseline("global", "NASA", ["100"])

        await scheduler.run_check(reason="chunk_early_failure")
        chunk.assert_awaited_once()
        batches = chunk.await_args.args[2]
        self.assertEqual(sender._status_ids_from_batches(batches), tuple(ids[:-1]))
        direct.assert_not_awaited()
        self.assertNotIn("101", await storage.get_seen_ids("global", "NASA"))
        watermarks = await storage.get_group_scan_watermarks("global")
        self.assertEqual(watermarks.get("NASA"), ["100"])
        deliveries = await storage.get_schedule_deliveries("global", MERGED, ids)
        self.assertNotIn("101", deliveries)
        history = await storage.get_push_history("global", "NASA")
        self.assertNotIn("101", {row.status_id for row in history})

        await scheduler.run_check(reason="chunk_tail_retry")
        chunk.assert_awaited_once()
        direct.assert_awaited_once()
        self.assertEqual(
            [tweet.status_id for tweet in direct.await_args.args[4]], ["101"]
        )
        self.assertIn("101", await storage.get_seen_ids("global", "NASA"))
        watermarks = await storage.get_group_scan_watermarks("global")
        self.assertEqual(watermarks["NASA"][0], "109")

    async def test_set_push_paused_cancelled_during_sqlite_still_updates_memory(self):
        group = {
            "group_id": "default",
            "watch_users": ["NASA"],
            "push_targets": [DIRECT],
        }
        scheduler = self._create_scheduler({"tweet_groups": [group]})
        await scheduler._ensure_storage_ready()
        _start(scheduler, scheduler._schedule_group("default"))
        active = scheduler._active_push
        storage = scheduler.storage
        original = storage.set_push_pause

        async def cancel_during_write(paused):
            entered, release = asyncio.Event(), asyncio.Event()

            async def slow_write(*args):
                entered.set()
                await release.wait()
                return await original(*args)

            with patch.object(storage, "set_push_pause", slow_write):
                task = asyncio.create_task(
                    scheduler.set_push_paused("", paused, origin="test")
                )
                await asyncio.wait_for(entered.wait(), timeout=2)
                task.cancel()
                await asyncio.sleep(0)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

            self.assertEqual(await storage.get_push_pauses(), (paused, set()))
            self.assertIs(scheduler._push_paused, paused)
            self.assertEqual(
                scheduler._push_block_reason("default"), "push_paused" if paused else ""
            )

        await cancel_during_write(True)
        self.assertTrue(active.stop.is_set())
        await cancel_during_write(False)
        self.assertTrue(active.stop.is_set())

    async def test_cleanup_batch_media_many_finishes_all_batches_on_cancel(self):
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        cleaned = []

        def cleanup(tweets):
            sid = tweets[0].status_id
            if sid == "1":
                loop.call_soon_threadsafe(started.set)
                release.wait(timeout=2)
            cleaned.append(sid)

        scheduler = self._create_scheduler(
            {}, media=types.SimpleNamespace(cleanup_after_send=cleanup)
        )
        batches = [_batch(sid) for sid in ("1", "2", "3")]
        task = asyncio.create_task(scheduler._cleanup_batch_media_many(batches))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(cleaned, ["1", "2", "3"])
        self.assertTrue(all(batch.media_cleaned for batch in batches))
