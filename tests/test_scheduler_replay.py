"""历史重推的宿主委托、在途互斥与投递终态。"""

from __future__ import annotations

import asyncio
import types
from contextlib import closing
from copy import copy
from inspect import iscoroutinefunction, signature
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from delivery import TweetSender
from delivery.outcomes import SendAttempt, SendOutcome
from scheduler.replay import PushHistoryReplayer
from scheduler.runner import NitterTweetScheduler
from shared.push_control import before_platform_send, platform_tweet_ids
from storage import SQLiteStorage, StorageAdapter
from tests.scheduler_test_helpers import (
    SQLiteSchedulerCase,
    _BlockingMedia,
    _MultiUserNitter,
    _PartialDeliverySender,
    _RaisingMergedSender,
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


class SchedulerReplayTest(SQLiteSchedulerCase):
    async def test_plain_fallback_keeps_partial_failure_in_scheduled_and_replay_history(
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
            "send_batch_summary_enabled": False,
        }
        sender = TweetSender(config)
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        scheduler.context = types.SimpleNamespace(send_message=AsyncMock())
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        rejection = RuntimeError("ActionFailed: retcode=1200 res_id failed")
        scheduler.context.send_message.side_effect = [rejection, True, rejection, True]
        await scheduler.run_check()
        rows = await scheduler.storage.get_push_history("default")
        self.assertEqual(len(rows), 1)
        result = await scheduler.replay_push_history_batch([rows[0].id])
        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        rows = await scheduler.storage.get_push_history("default")
        self.assertCountEqual(
            [(row.source, row.delivery_status, row.delivery_error) for row in rows],
            [
                (source, "partial_failed", str(rejection))
                for source in ("scheduled", "replay")
            ],
        )

    async def test_replay_exception_records_only_submitted_or_completed_chunks(self):
        from scheduler.models import PendingTweetBatch

        target = "aiocqhttp:GroupMessage:1"
        config = {"merge_tweet_threshold": 1}
        for stage in ("render", "submission"):
            with self.subTest(stage=stage):
                sender = TweetSender(config)
                sender.FORWARD_TWEET_CHUNK_SIZE = 1
                sender._delivery_adapter_for_umo = Mock(
                    return_value=types.SimpleNamespace(supports_merged_forward=True)
                )
                sender.renderer = Mock(wraps=sender.renderer)
                sender.renderer.build_merged_nodes_for_uin.side_effect = [
                    Mock(),
                    RuntimeError("render failed") if stage == "render" else Mock(),
                ]
                calls = []

                async def send_context_message(*args):
                    await before_platform_send()
                    calls.append(platform_tweet_ids.get())
                    if len(calls) == 2:
                        raise RuntimeError("submission failed")
                    return SendAttempt(success=True)

                sender._send_context_message = AsyncMock(
                    side_effect=send_context_message
                )
                scheduler = self._create_scheduler(config, sender=sender)
                tweets = [make_tweet("NASA", sid) for sid in ("101", "102", "103")]
                outcome = await scheduler._send_replay_to_umo(
                    target,
                    [
                        PendingTweetBatch(
                            username="NASA",
                            instance="",
                            tweets=tweets,
                            fetched_ids=[],
                            seen_ids=[],
                        )
                    ],
                    group_id=stage,
                    group_label="",
                    omit_status_url=True,
                    hide_original_when_translated=False,
                )
                expected = [("101", "success")]
                if stage == "submission":
                    expected.append(("102", "failed"))
                self.assertFalse(outcome.success)
                self.assertCountEqual(
                    outcome.attempted_status_ids, [sid for sid, _ in expected]
                )
                self.assertEqual(
                    sender._send_context_message.await_count, len(expected)
                )
                rows = await scheduler.storage.get_push_history(stage)
                self.assertCountEqual(
                    [(row.status_id, row.delivery_status) for row in rows], expected
                )

    async def test_subscription_and_replay_use_group_original_display(self):
        target = "telegram:FriendMessage:1"
        sender = _Sender()
        sender.send_to_umo_with_outcome = AsyncMock(
            wraps=sender.send_to_umo_with_outcome
        )
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "901")]})
        config = {
            "schedule_enabled": True,
            "ai_translation": {"show_original_when_translated": False},
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                    "hide_original_when_translated": False,
                    "translate_enabled": True,
                }
            ],
            "send_target_interval": 0,
        }
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        scheduler.translator.attach_translations = AsyncMock(
            wraps=scheduler.translator.attach_translations
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["900"])
        await scheduler.run_check(reason="test_group_original_display")
        assert (
            sender.send_to_umo_with_outcome.await_args.kwargs[
                "hide_original_when_translated"
            ]
            is False
        )
        rows = await scheduler.storage.get_push_history("global", "NASA")
        record_id = rows[0].id
        result = await scheduler.replay_push_history(record_id, [target])
        self.assertTrue(result["success"])
        self.assertEqual(scheduler.translator.attach_translations.await_count, 2)
        assert (
            sender.send_to_umo_with_outcome.await_args.kwargs[
                "hide_original_when_translated"
            ]
            is False
        )

        config["ai_translation"]["show_original_when_translated"] = True
        from config import config_get

        config_get(config, "tweet_groups")[0]["hide_original_when_translated"] = True
        config_get(config, "tweet_groups")[0]["translate_enabled"] = False
        result = await scheduler.replay_push_history_batch([record_id])
        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        self.assertEqual(scheduler.translator.attach_translations.await_count, 2)
        assert (
            sender.send_to_umo_with_outcome.await_args.kwargs[
                "hide_original_when_translated"
            ]
            is True
        )

    async def test_replay_push_history_uses_real_scheduler_and_records_delivery(self):
        events = []
        sender = _Sender(events=events)
        media = _RecordingMedia(events)
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "global",
                        "name": "默认分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target, "weixin:FriendMessage:2"],
                        "media_only_enabled": True,
                    }
                ],
            },
            sender=sender,
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        record_id = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "901"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history(record_id, [target])

        self.assertTrue(result["success"])
        self.assertEqual(result["success_targets"], 1)
        self.assertEqual(
            sender.sent[-1],
            (target, "NASA", "https://nitter.test", ["901"]),
        )
        self.assertEqual(sender.media_only_flags, [False])
        self.assertEqual(events, ["media:901", f"send:{target}:NASA", "cleanup:901"])
        replay_rows = await scheduler.storage.get_push_history("global", "NASA")
        self.assertTrue(
            any(
                row.source == "replay" and row.target_umo == target
                for row in replay_rows
            )
        )

    async def test_replay_push_history_rejects_stale_target_before_media_prepare(self):
        events = []
        sender = _Sender(events=events)
        media = _RecordingMedia(events)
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
            },
            sender=sender,
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        record_id = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "902"),
            "telegram:FriendMessage:1",
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history(
            record_id,
            ["telegram:FriendMessage:missing"],
        )

        self.assertFalse(result["success"])
        self.assertEqual(result["invalid_targets"], ["telegram:FriendMessage:missing"])
        self.assertEqual(events, [])

    async def test_replay_partial_delivery_is_recorded_but_not_counted_success(self):
        target = "lark:GroupMessage:chat-1"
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
            sender=_PartialDeliverySender(),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        record_id = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "903"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history(record_id, [target])

        self.assertFalse(result["success"])
        self.assertEqual(result["success_targets"], 0)
        self.assertIn(target, result["failed_targets"])
        replay_rows = await scheduler.storage.get_push_history("global", "NASA")
        self.assertTrue(
            any(
                row.source == "replay"
                and row.target_umo == target
                and row.delivery_status == "partial_failed"
                for row in replay_rows
            )
        )

    async def test_replay_provider_failure_is_confined_to_one_group(self):
        from ai.enrichment import TweetTranslator

        generate = AsyncMock(
            side_effect=[
                ValueError("insufficient_quota"),
                types.SimpleNamespace(
                    completion_text='{"items":[{"id":1,"translation":"一"},{"id":2,"translation":"二"}]}'
                ),
            ]
        )
        translator = TweetTranslator(
            types.SimpleNamespace(llm_generate=generate),
            {"translation_provider_id": "test", "translate_batch_enabled": True},
        )
        scheduler = self._create_scheduler({}, translator=translator)
        plans = []
        for name in ("g1", "g2"):
            group = types.SimpleNamespace(
                group_id=name, name=name, group_type="blogger", translate_enabled=True
            )
            records = [
                types.SimpleNamespace(
                    username=name,
                    instance="",
                    pushed_at=i,
                    tweet=make_tweet(name, str(i)),
                )
                for i in (101, 102)
            ]
            plans.append((group, records, ["telegram:FriendMessage:1"]))
        with patch.object(
            scheduler, "_send_replay_to_umo", new=AsyncMock(return_value=True)
        ) as send:
            await scheduler._run_replay_push_history_batch(plans, [])
        self.assertEqual(generate.await_count, 2)
        self.assertEqual(send.await_count, 2)
        self.assertEqual(
            [
                [tweet.translation for tweet in call.args[1][0].tweets]
                for call in send.await_args_list
            ],
            [["", ""], ["一", "二"]],
        )

    async def test_replay_batch_aggregates_groups_and_records_history(self):
        events = []
        sender = _Sender(
            events=events,
            merge_targets={"telegram:FriendMessage:1", "telegram:FriendMessage:2"},
        )
        media = _RecordingMedia(events)
        tg1 = "telegram:FriendMessage:1"
        tg2 = "telegram:FriendMessage:2"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "merge_tweet_threshold": 1,
                "tweet_groups": [
                    {
                        "group_id": "g1",
                        "name": "博主组",
                        "group_type": "blogger",
                        "watch_users": ["NASA", "spacex"],
                        "push_targets": [tg1],
                    },
                    {
                        "group_id": "g2",
                        "name": "List 组",
                        "group_type": "list",
                        "watch_lists": ["123"],
                        "push_targets": [tg2],
                    },
                ],
            },
            sender=sender,
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        # StorageAdapter does not forward pushed_at; write via the underlying
        # sqlite handle so the merged-forward order (oldest first) is testable.
        sqlite_storage = await scheduler.storage._ensure_sqlite_connected()
        rid_902 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g1",
            "NASA",
            make_tweet("NASA", "902"),
            tg1,
            "scheduled",
            "https://nitter.test",
            200,
        )
        rid_901 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g1",
            "NASA",
            make_tweet("NASA", "901"),
            tg1,
            "scheduled",
            "https://nitter.test",
            100,
        )
        rid_903 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g1",
            "spacex",
            make_tweet("spacex", "903"),
            tg1,
            "scheduled",
            "https://nitter.test",
            300,
        )
        rid_904 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g2",
            "list:123",
            make_tweet("photo", "904"),
            tg2,
            "scheduled",
            "https://nitter.test",
            400,
        )

        result = await scheduler.replay_push_history_batch(
            [rid_901, rid_902, rid_903, rid_904],
            {"g1": [tg1]},
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 4)
        self.assertEqual(
            [(g["group_id"], g["record_count"]) for g in result["groups"]],
            [("g1", 3), ("g2", 1)],
        )
        await scheduler._replay_batch_task

        # Group g1 aggregates per source, oldest first; g2 falls back to its
        # full current target list when omitted from targets_by_group.
        self.assertEqual(
            sender.merged_sent,
            [
                (
                    tg1,
                    [
                        ("NASA", "https://nitter.test", ["901", "902"]),
                        ("spacex", "https://nitter.test", ["903"]),
                    ],
                ),
                (tg2, [("list:123", "https://nitter.test", ["904"])]),
            ],
        )
        self.assertEqual(
            events,
            [
                "media:901,902,903",
                f"merged:{tg1}",
                "cleanup:901,902",
                "cleanup:903",
                "media:904",
                f"merged:{tg2}",
                "cleanup:904",
            ],
        )
        replay_rows = []
        for group_id, user in (("g1", "NASA"), ("g1", "spacex"), ("g2", "list:123")):
            replay_rows.extend(await scheduler.storage.get_push_history(group_id, user))
        replay_rows = [row for row in replay_rows if row.source == "replay"]
        self.assertEqual(
            sorted((row.username, row.status_id) for row in replay_rows),
            [("NASA", "901"), ("NASA", "902"), ("list:123", "904"), ("spacex", "903")],
        )
        self.assertTrue(all(row.delivery_status == "success" for row in replay_rows))

    async def test_replay_batch_skips_group_with_stale_target_and_replays_rest(self):
        sender = _Sender(merge_targets={"telegram:FriendMessage:2"})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "merge_tweet_threshold": 1,
                "tweet_groups": [
                    {
                        "group_id": "g1",
                        "name": "组1",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    },
                    {
                        "group_id": "g2",
                        "name": "组2",
                        "watch_users": ["ESA"],
                        "push_targets": ["telegram:FriendMessage:2"],
                    },
                ],
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid_911 = await scheduler.storage.record_push_history(
            "g1",
            "NASA",
            make_tweet("NASA", "911"),
            "telegram:FriendMessage:1",
            "scheduled",
            "https://nitter.test",
        )
        rid_912 = await scheduler.storage.record_push_history(
            "g2",
            "ESA",
            make_tweet("ESA", "912"),
            "telegram:FriendMessage:2",
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history_batch(
            [rid_911, rid_912],
            {"g1": ["telegram:FriendMessage:gone"]},
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 1)
        self.assertEqual([item["group_id"] for item in result["skipped"]], ["g1"])
        await scheduler._replay_batch_task

        self.assertEqual(
            [umo for umo, _batches in sender.merged_sent], ["telegram:FriendMessage:2"]
        )

    async def test_replay_batch_rejects_second_trigger_while_running(self):
        media = _BlockingMedia("921", expected_attached=1)
        target = "telegram:FriendMessage:1"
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
            sender=_Sender(),
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid_921 = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "921"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        first = await scheduler.replay_push_history_batch([rid_921])
        self.assertTrue(first["success"])
        second = await scheduler.replay_push_history_batch([rid_921])
        self.assertFalse(second["success"])
        self.assertIn("已有批量重推正在进行", str(second["error"]))

        media.release.set()
        await scheduler._replay_batch_task

    async def test_replay_batch_reports_invalid_records_and_over_limit(self):
        scheduler = self._create_scheduler({"schedule_enabled": True})
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )

        missing = await scheduler.replay_push_history_batch([999_999])
        self.assertFalse(missing["success"])
        self.assertEqual(
            missing["skipped"], [{"record_id": "999999", "reason": "未找到推送记录"}]
        )

        over_limit = await scheduler.replay_push_history_batch(list(range(1, 52)))
        self.assertFalse(over_limit["success"])
        self.assertIn("最多", str(over_limit["error"]))

    async def test_replay_batch_partial_delivery_records_only_delivered(self):
        class _PartialMergedSender(_Sender):
            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                await super().send_merged_to_umo(context, umo, batches, **kwargs)
                return types.SimpleNamespace(
                    success=False,
                    warning="",
                    error="partial failure",
                    mode="forward",
                    delivery_status="partial_failed",
                    delivery_error="partial failure",
                    delivered_status_ids=("931",),
                )

        target = "telegram:FriendMessage:1"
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
            sender=_PartialMergedSender(merge_targets={target}),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "931"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "932"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]

        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        replay_rows = [
            row
            for row in await scheduler.storage.get_push_history("global", "NASA")
            if row.source == "replay"
        ]
        self.assertEqual([row.status_id for row in replay_rows], ["931"])
        self.assertEqual(replay_rows[0].delivery_status, "partial_failed")

    async def test_replay_batch_records_merged_chunk_outcomes(self):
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
        }
        sender = TweetSender(config)
        sender.FORWARD_TWEET_CHUNK_SIZE = 1
        sender.forward_reject_plain_fallback_enabled = False
        sender._delivery_adapter_for_umo = Mock(
            return_value=types.SimpleNamespace(supports_merged_forward=True)
        )
        scheduler = self._create_scheduler(config, sender=sender)
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        sqlite = scheduler.storage.sqlite
        assert sqlite is not None

        scenarios = (
            (
                SendAttempt(
                    success=False,
                    retryable=True,
                    rejected=True,
                    error="ActionFailed: retcode=1200 res_id failed",
                ),
                "failed",
                True,
            ),
            (
                SendAttempt(success=False, error="platform disconnected"),
                "failed",
                False,
            ),
            (SendAttempt(success=False, error="target unavailable"), "failed", False),
            (
                SendAttempt(success=False, uncertain=True, error="send timed out"),
                "uncertain",
                False,
            ),
        )
        for index, (failure, status, continue_sending) in enumerate(scenarios):
            with self.subTest(error=failure.error):
                sender._send_context_message = AsyncMock(
                    side_effect=[
                        SendAttempt(success=True),
                        failure,
                        SendAttempt(success=True),
                    ]
                )
                status_ids = [str(933 + index * 3 + offset) for offset in range(3)]
                record_ids = [
                    sqlite.record_push_history(
                        "default",
                        "NASA",
                        make_tweet("NASA", sid),
                        target,
                        "scheduled",
                        "https://nitter.test",
                        pushed_at=1_700_000_000 + int(sid),
                    )
                    for sid in status_ids
                ]
                result = await scheduler.replay_push_history_batch(record_ids)
                self.assertTrue(result["success"])
                await scheduler._replay_batch_task

                self.assertEqual(
                    sender._send_context_message.await_count,
                    3 if continue_sending else 2,
                )
                rows = await scheduler.storage.get_push_history("default", "NASA")
                expected = [
                    (status_ids[0], "success", ""),
                    (status_ids[1], status, failure.error),
                ]
                if continue_sending:
                    expected.append((status_ids[2], "success", ""))
                self.assertCountEqual(
                    [
                        (row.status_id, row.delivery_status, row.delivery_error)
                        for row in rows
                        if row.source == "replay" and row.status_id in status_ids
                    ],
                    expected,
                )

    async def test_replay_batch_records_each_split_receipt_after_rejection(self):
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
        }
        sender = TweetSender(config)
        sender.FORWARD_TWEET_CHUNK_SIZE = 2
        sender._delivery_adapter_for_umo = Mock(
            return_value=types.SimpleNamespace(supports_merged_forward=True)
        )
        scheduler = self._create_scheduler(config, sender=sender)
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        sqlite = scheduler.storage.sqlite
        assert sqlite is not None

        rejected = SendAttempt(
            success=False,
            retryable=True,
            rejected=True,
            error="ActionFailed: retcode=1200 res_id failed",
        )
        accepted = SendAttempt(success=True)
        uncertain = SendAttempt(success=False, uncertain=True, error="send timed out")
        forward = "merged scheduled tweets"
        fallback = "merged scheduled tweet fallback"
        scenarios = (
            (False, accepted, [forward] * 4, ["failed", "success", "success"]),
            (
                True,
                accepted,
                [forward, forward, fallback, forward, forward],
                ["failed", "success", "success"],
            ),
            (False, uncertain, [forward] * 3, ["failed", "uncertain"]),
        )
        for index, (fallback_enabled, right_receipt, labels, statuses) in enumerate(
            scenarios
        ):
            with self.subTest(
                fallback=fallback_enabled, uncertain=right_receipt.uncertain
            ):
                sender.forward_reject_plain_fallback_enabled = fallback_enabled
                receipts = [rejected, rejected]
                if fallback_enabled:
                    receipts.append(rejected)
                sender._send_context_message = AsyncMock(
                    side_effect=[*receipts, right_receipt, accepted]
                )
                status_ids = [str(960 + index * 3 + offset) for offset in range(3)]
                record_ids = [
                    sqlite.record_push_history(
                        "default",
                        "NASA",
                        make_tweet("NASA", sid),
                        target,
                        "scheduled",
                        "https://nitter.test",
                        pushed_at=1_700_000_000 + int(sid),
                    )
                    for sid in status_ids
                ]
                result = await scheduler.replay_push_history_batch(record_ids)
                self.assertTrue(result["success"])
                await scheduler._replay_batch_task

                self.assertEqual(
                    [
                        call.args[3]
                        for call in sender._send_context_message.await_args_list
                    ],
                    labels,
                )
                rows = await scheduler.storage.get_push_history("default", "NASA")
                self.assertCountEqual(
                    [
                        (row.status_id, row.delivery_status)
                        for row in rows
                        if row.source == "replay" and row.status_id in status_ids
                    ],
                    list(zip(status_ids, statuses)),
                )

    async def test_replay_batch_preparation_crash_leaves_history_and_seen_unchanged(
        self,
    ):
        target = "telegram:FriendMessage:1"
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
            sender=_RaisingMergedSender(merge_targets={target}),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "941"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "942"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]
        seen_before = await scheduler.storage.get_seen_ids("global", "NASA")

        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        failed_rows = [
            row
            for row in await scheduler.storage.get_push_history("global", "NASA")
            if row.source == "replay"
        ]
        self.assertEqual(failed_rows, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"), seen_before
        )

    async def test_replay_batch_skips_group_with_explicit_empty_targets(self):
        sender = _Sender()
        target = "telegram:FriendMessage:1"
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
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "951"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        # 显式空选择（{"g": []}）意为不推送该组，而不是回退全部分组目标。
        result = await scheduler.replay_push_history_batch([rid], {"default": []})

        self.assertFalse(result["success"])
        self.assertEqual(
            result["skipped"],
            [{"group_id": "default", "reason": "未选择推送目标"}],
        )
        self.assertEqual(sender.merged_sent, [])
        self.assertEqual(sender.sent, [])

    async def test_replay_batch_keeps_valid_targets_when_some_are_stale(self):
        sender = _Sender(merge_targets={"telegram:FriendMessage:1"})
        tg1 = "telegram:FriendMessage:1"
        stale = "telegram:FriendMessage:gone"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [tg1],
                    }
                ],
                "merge_tweet_threshold": 1,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "952"),
            tg1,
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history_batch(
            [rid], {"default": [tg1, stale]}
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(
            result["skipped"],
            [
                {
                    "group_id": "default",
                    "target": stale,
                    "reason": "推送目标已不在当前分组配置中",
                }
            ],
        )
        await scheduler._replay_batch_task
        self.assertEqual([umo for umo, _batches in sender.merged_sent], [tg1])

    async def test_replay_batch_drops_fractional_and_boolean_record_ids(self):
        sender = _Sender()
        target = "telegram:FriendMessage:1"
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
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "953"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        # 12.7 截断会指向错误记录、True 会被 int() 转成 1：两者都必须丢弃。
        result = await scheduler.replay_push_history_batch([12.7, True, rid])

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 1)
        await scheduler._replay_batch_task
        self.assertEqual(len(sender.sent), 1)

    async def test_replay_batch_splits_same_user_records_by_instance(self):
        sender = _Sender(merge_targets={"telegram:FriendMessage:1"})
        target = "telegram:FriendMessage:1"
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
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "954"),
            target,
            "scheduled",
            "https://nitter-a.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "955"),
            target,
            "scheduled",
            "https://nitter-b.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]

        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        # 不同来源实例的记录不能混进一个批次，否则实例链接剥离会用错 host。
        self.assertEqual(len(sender.merged_sent), 1)
        self.assertEqual(sender.merged_sent[0][0], target)
        self.assertEqual(
            sorted(sender.merged_sent[0][1]),
            [
                ("NASA", "https://nitter-a.test", ["954"]),
                ("NASA", "https://nitter-b.test", ["955"]),
            ],
        )

    async def test_replay_batch_direct_path_sends_each_tweet_individually(self):
        sender = _Sender()
        target = "telegram:FriendMessage:1"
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
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "956"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "957"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]

        # fake sender 未声明合并转发支持：即使达到阈值也必须逐条直发，
        # 而不是把两条拼进一条消息。
        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        self.assertEqual(sender.merged_sent, [])
        # 两条记录 pushed_at 相同，逐条直发的先后顺序不保证，按无序比较。
        self.assertEqual(
            sorted(sender.sent),
            [
                (target, "NASA", "https://nitter.test", ["956"]),
                (target, "NASA", "https://nitter.test", ["957"]),
            ],
        )
        self.assertEqual(
            sorted(sender.group_labels),
            [(target, "NASA", ""), (target, "NASA", "默认分组")],
        )
        replay_rows = [
            row
            for row in await scheduler.storage.get_push_history("global", "NASA")
            if row.source == "replay"
        ]
        self.assertEqual(sorted(row.status_id for row in replay_rows), ["956", "957"])
        self.assertTrue(all(row.delivery_status == "success" for row in replay_rows))

    async def test_replay_batch_direct_path_records_each_tweet_outcome(self):
        target = "telegram:FriendMessage:1"
        sender = _Sender()
        outcomes = {
            "956": SendOutcome(success=True),
            "957": SendOutcome(
                success=False,
                delivery_status="uncertain",
                warning=TweetSender.UNCERTAIN_DELIVERY_WARNING,
            ),
            "958": SendOutcome(success=False, error="rejected"),
            "960": SendOutcome(success=True),
        }
        history_before_exception = []

        async def send_tweet(context, umo, username, instance, tweets, **kwargs):
            status_id = tweets[0].status_id
            if status_id == "959":
                rows = await scheduler.storage.get_push_history("global", "NASA")
                history_before_exception.extend(
                    (row.status_id, row.delivery_status)
                    for row in rows
                    if row.source == "replay"
                )
                raise RuntimeError("rendering failed")
            return outcomes[status_id]

        sender.send_to_umo_with_outcome = send_tweet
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
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        sqlite = scheduler.storage.sqlite
        assert sqlite is not None
        for pushed_at, sid in enumerate(
            ("960", "959", "958", "957", "956"), start=1_700_000_000
        ):
            sqlite.record_push_history(
                "default",
                "NASA",
                make_tweet("NASA", sid),
                target,
                "scheduled",
                "https://nitter.test",
                pushed_at=pushed_at,
            )
        original_rows = await scheduler.storage.get_push_history("global", "NASA")
        result = await scheduler.replay_push_history_batch(
            [row.id for row in original_rows]
        )
        self.assertTrue(result["success"])
        await scheduler._replay_batch_task

        self.assertEqual(history_before_exception, [("960", "success")])
        rows = await scheduler.storage.get_push_history("global", "NASA")
        self.assertCountEqual(
            [
                (row.status_id, row.delivery_status, row.delivery_error)
                for row in rows
                if row.source == "replay"
            ],
            [
                ("956", "success", ""),
                ("957", "uncertain", TweetSender.UNCERTAIN_DELIVERY_WARNING),
                ("958", "failed", "rejected"),
                ("959", "failed", "rendering failed"),
                ("960", "success", ""),
            ],
        )

    async def test_replay_batch_skips_records_inflight_from_single_replay(self):
        class _BlockingDirectSender(_Sender):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.release = asyncio.Event()

            async def send_to_umo_with_outcome(self, *args, **kwargs):
                await self.release.wait()
                return await super().send_to_umo_with_outcome(*args, **kwargs)

        sender = _BlockingDirectSender()
        target = "telegram:FriendMessage:1"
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
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "958"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        single_task = asyncio.create_task(scheduler.replay_push_history(rid, [target]))
        await asyncio.sleep(0)  # 单条重推已在入口登记在途
        self.assertIn(rid, scheduler._replay_inflight_ids)

        batch = await scheduler.replay_push_history_batch([rid])

        self.assertFalse(batch["success"])
        self.assertEqual(
            batch["skipped"],
            [{"record_id": str(rid), "reason": "记录正在重推中"}],
        )

        sender.release.set()
        single = await single_task
        self.assertTrue(single["success"])
        self.assertEqual(scheduler._replay_inflight_ids, set())

    async def test_single_replay_rejected_while_batch_holds_record(self):
        class _BlockingMergedSender(_Sender):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.release = asyncio.Event()

            async def send_merged_to_umo(self, *args, **kwargs):
                await self.release.wait()
                return await super().send_merged_to_umo(*args, **kwargs)

        target = "telegram:FriendMessage:1"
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
            sender=_BlockingMergedSender(merge_targets={target}),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            make_tweet("NASA", "959"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        batch = await scheduler.replay_push_history_batch([rid], {"default": [target]})
        self.assertTrue(batch["success"])

        single = await scheduler.replay_push_history(rid, [target])
        self.assertFalse(single["success"])
        self.assertIn("正在重推中", str(single["error"]))

        scheduler.sender.release.set()
        await scheduler._replay_batch_task
        self.assertEqual(scheduler._replay_inflight_ids, set())
