"""抓取兼容入口和候选阶段的持久化边界。"""

from __future__ import annotations

import asyncio
import time
from contextlib import closing
from copy import copy
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from media_support import merged_rss
from media_support.client import SchedulerFetchResult
from media_support.fxtwitter_client import FxTwitterClient, FxTwitterError
from scheduler.candidates import CandidateStage
from scheduler.config import SchedulerConfigReader
from scheduler.fetch import SchedulerFetcher
from scheduler.models import (
    PendingBaselineRebuild,
    SchedulerTaskError,
    SourceStatus,
    UserFetchResult,
)
from scheduler.runner_control import ActivePushCheck
from scheduler.runner_fetch import (
    FX_FETCH_CONCURRENCY,
    MERGED_RSS_MAX_PAGES,
    SchedulerFetchMixin,
)
from shared import TweetItem, TweetMedia
from storage import SQLiteStorage, StorageAdapter
from tests.scheduler_test_helpers import (
    SQLiteSchedulerCase,
    _FailOnceStatusSender,
    _MultiUserNitter,
    _RecordingMedia,
    _RecordingTranslator,
    _SchedulerNitter,
    _Sender,
    make_tweet,
)


def _group(kind="blogger", **options):
    sources = {
        "blogger": {"watch_users": ["alice"]},
        "list": {"watch_lists": ["12345"]},
    }
    raw = {"group_id": "test", "group_type": kind, **sources[kind], **options}
    return SchedulerConfigReader({"tweet_groups": [raw]}, None).schedule_groups()[0]


def _page(key, *ids, **options):
    return UserFetchResult(
        index=0,
        username=key,
        tweets=[make_tweet("author", sid) for sid in ids],
        scanned_status_ids=list(ids),
        anchor_status_ids=list(ids[:20]),
        **options,
    )


def _fx_page(*ids, cursor=None, reposts=()):
    return {
        "results": [
            {"id": str(sid), "text": "post", "is_retweet": sid in reposts}
            for sid in ids
        ],
        "cursor": cursor,
    }


@pytest.fixture
def scheduler(make_scheduler, monkeypatch):
    host = make_scheduler()
    monkeypatch.setattr(
        StorageAdapter, "_init_sqlite", lambda self: SQLiteStorage(Path(":memory:"))
    )
    with closing(StorageAdapter(host.owner, host.config, host.context)) as storage:
        host.storage = storage
        yield host


async def _collect(host, group, *pages):
    host._fetch_group_users = AsyncMock(return_value=list(pages))
    result = host._new_check_result("manual", group)
    collected = await CandidateStage(host).collect(group, result)
    return collected, result


def test_fetch_mixin_preserves_signatures_and_constants():
    assert FX_FETCH_CONCURRENCY == 3
    assert MERGED_RSS_MAX_PAGES == merged_rss.MERGED_RSS_MAX_PAGES
    for name in (
        "fetch_group_users",
        "fetch_group_users_merged",
        "fetch_group_user",
        "fetch_user_html_after_rss",
        "fetch_group_list",
        "filter_html_tweets_plain_text",
    ):
        assert signature(getattr(SchedulerFetchMixin, "_" + name)) == signature(
            getattr(SchedulerFetcher, name)
        )


@pytest.mark.asyncio
async def test_fetch_delegates_follow_current_host_after_copy():
    group = _group()
    host = SchedulerFetchMixin()
    host.config = {"fetch_backend": "nitter"}
    host.nitter = _MultiUserNitter({"alice": [make_tweet("alice", "101")]})
    args = (group, 20, False, {"alice": ["100"]})
    original = await host._fetch_group_users(*args)
    direct = SchedulerFetcher(SimpleNamespace(config=host.config, nitter=host.nitter))
    assert original == await direct.fetch_group_users(*args)
    assert original[0].scanned_status_ids == ["101"]

    other = copy(host)
    other.config = {"fetch_backend": "fx"}
    fx = Mock()
    fx.fetch_user_timeline.return_value = ([make_tweet("alice", "102")], None)
    other.owner = SimpleNamespace(fxtwitter=fx, html_max_pages=5)
    copied = await other._fetch_group_users(*args)
    assert copied == await SchedulerFetcher(other).fetch_group_users(*args)
    assert copied[0].scanned_status_ids == ["102"]
    assert fx.fetch_user_timeline.call_args.kwargs["max_pages"] == 5
    assert host.fetch_backend == "nitter"
    assert other.fetch_backend == "fx"
    assert host.nitter.events == ["fetch:alice", "fetch:alice"]


@pytest.mark.asyncio
async def test_host_repost_policy_controls_both_merged_routing_and_single_rss():
    group = _group(watch_users=["alice", "bob"], filter_reposts_enabled=True)
    group.send_user_interval = 0
    host = SchedulerFetchMixin()
    host.config = {"fetch_backend": "nitter"}
    host.nitter = _MultiUserNitter(
        {
            key: [make_tweet(key, str(i))]
            for i, key in enumerate(group.account_keys, 101)
        }
    )
    host._effective_filter_reposts = Mock(return_value=False)
    host._fetch_group_users_merged = AsyncMock()

    results = await host._fetch_group_users(group, 20, False, {})

    assert [page.username for page in results] == group.account_keys
    assert host.nitter.filter_reposts_calls == [False, False]
    host._fetch_group_users_merged.assert_not_awaited()


@pytest.mark.asyncio
async def test_group_fetch_respects_overridden_merged_entry():
    group = _group(watch_users=["alice", "bob"])
    host = SchedulerFetchMixin()
    host.config = {"fetch_backend": "nitter"}
    host._fetch_group_users_merged = AsyncMock(return_value=[_page("alice", "101")])
    watermarks = {"alice": ["100"]}
    results = await host._fetch_group_users(group, 20, False, watermarks)
    host._fetch_group_users_merged.assert_awaited_once_with(
        group, group.account_keys, 20, False, watermarks
    )
    assert results == [_page("alice", "101")]


@pytest.mark.asyncio
async def test_failed_fetch_preserves_watermark_and_records_sanitized_attempts(
    scheduler,
):
    group = _group(watch_users=["alice", "bob"])
    scheduler.nitter.instances = ["first", "second"]
    await scheduler.storage.put_scan_baseline("test", "alice", ["100"])
    failed = _page(
        "alice",
        error=SchedulerTaskError("HTTP 503 https://private.test/rss"),
        host_attempts=["FxTwitter=失败", "单账号RSS=失败"],
    )
    ok = _page("bob", "110", instance="second", retweet_filtered=2)
    candidates, result = await _collect(scheduler, group, failed, ok)

    assert result.source_statuses["alice"] == SourceStatus.FAILED
    assert result.failed_users == {"alice": "HTTP 503 实例地址"}
    assert result.source_attempts == {
        "alice": failed.host_attempts,
        "bob": ["Nitter=成功"],
    }
    assert result.source_instance_numbers == {"bob": 2}
    assert result.retweet_filtered == 2
    assert not candidates.batches
    assert await scheduler.storage.get_group_scan_watermarks("test") == {
        "alice": ["100"],
        "bob": ["110"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["blogger", "list"])
async def test_first_scan_seeds_only_the_anchor_window(scheduler, kind):
    group = _group(kind)
    key = group.account_keys[0]
    page = _page(key, "103", "102", "101")
    page.anchor_status_ids = ["103", "102"]
    candidates, result = await _collect(scheduler, group, page)

    assert candidates.batches == []
    assert candidates.owners == {}
    assert result.initialized_users == {key: 3}
    assert result.source_statuses[key] == SourceStatus.INITIALIZED
    assert await scheduler.storage.get_group_scan_watermarks("test") == {
        key: ["103", "102"]
    }
    assert (
        await scheduler.storage.get_group_seen_map("test")
        == candidates.seen_map
        == {key: ["103", "102"]}
    )
    assert await scheduler.storage.get_group_handled_seen_map("test") == {}


@pytest.mark.asyncio
async def test_empty_first_scan_waits_but_fully_filtered_page_initializes(scheduler):
    group = _group("list", filter_plain_text_enabled=True)
    key = group.account_keys[0]
    empty, result = await _collect(
        scheduler, group, _page(key, fetch_status=SourceStatus.EMPTY)
    )
    assert result.empty_users == [key]
    assert result.initialized_users == {}
    assert empty.batches == []
    assert await scheduler.storage.get_group_scan_watermarks("test") == {}

    filtered, result = await _collect(
        scheduler,
        group,
        _page(key, plain_text_filtered=2, fetch_status=SourceStatus.FILTERED_EMPTY),
    )
    assert filtered.plain_text_filtered_total == result.plain_text_filtered == 2
    assert result.initialized_users == {key: 0}
    assert await scheduler.storage.get_group_scan_watermarks("test") == {key: []}
    following, _ = await _collect(scheduler, group, _page(key, "101"))
    assert following.owners == {"101": key}
    assert await scheduler.storage.get_group_seen_map("test") == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("write_fails", [False, True])
async def test_incomplete_without_limit_rebuilds_atomically(
    scheduler, monkeypatch, write_fails
):
    group = _group("list")
    key = group.account_keys[0]
    storage = scheduler.storage
    await storage.put_scan_baseline("test", key, ["100"])
    if write_fails:
        monkeypatch.setattr(
            storage, "put_scan_baseline", AsyncMock(side_effect=OSError("disk full"))
        )
    page = _page(key, "105", "104", scan_complete=False)
    candidates, result = await _collect(scheduler, group, page)
    assert not candidates.batches
    assert not candidates.incomplete_baseline_candidates
    if write_fails:
        assert result.source_statuses[key] == SourceStatus.BASELINE_REBUILD_FAILED
        assert (
            result.baseline_rebuild_failed_users[key]
            == "写入新基准失败，保留旧水位: disk full"
        )
        assert await storage.get_group_scan_watermarks("test") == {key: ["100"]}
        assert candidates.seen_map == {key: ["100"]}
    else:
        assert result.source_statuses[key] == SourceStatus.BASELINE_REBUILT
        assert result.baseline_rebuilt_users == {key: 2}
        assert await storage.get_group_scan_watermarks("test") == {key: ["105", "104"]}
        assert candidates.seen_map == {key: ["105", "104", "100"]}
    assert await storage.get_group_seen_map("test") == candidates.seen_map
    assert await storage.get_group_handled_seen_map("test") == {}


@pytest.mark.asyncio
async def test_incomplete_with_limit_defers_rebuild_until_delivery(scheduler):
    group = _group("list", max_tweets_per_check=1)
    key = group.account_keys[0]
    storage = scheduler.storage
    await storage.put_scan_baseline("test", key, ["100"])
    page = _page(key, "105", "104", scan_complete=False)
    candidates, result = await _collect(scheduler, group, page)

    assert candidates.incomplete_baseline_candidates == {
        key: PendingBaselineRebuild(["105", "104"], {"105", "104"})
    }
    assert candidates.owners == {"105": key}
    assert result.limit_skipped_count == 1
    assert await storage.get_schedule_tweet_states("test", ["105", "104"]) == {
        "104": "limit_skipped"
    }
    assert await storage.get_group_scan_watermarks("test") == {key: ["100"]}
    assert await storage.get_group_seen_map("test") == {key: ["104", "100"]}


@pytest.mark.asyncio
async def test_group_filters_copies_then_ranks_unique_tweets_without_marking_owners(
    scheduler,
):
    group = _group(
        watch_users=["alice", "bob"],
        filter_sensitive_enabled=True,
        max_tweets_per_check=2,
    )
    storage = scheduler.storage
    for key in group.account_keys:
        await storage.put_scan_baseline("test", key, ["100"])
    await storage.add_seen_ids("test", "alice", ["109"], handled=True)
    await storage.mark_schedule_tweets("test", "bob", ["108"], "prepare_exhausted")
    alice = _page("alice", "108", "107", "106", "102", "100", "99")
    bob = _page("bob", "109", "107", "106", "105", "100")
    bob.tweets[1].possibly_sensitive = True

    candidates, result = await _collect(scheduler, group, alice, bob)

    assert candidates.candidate_sources == {
        "alice": {"108", "107", "106", "102"},
        "bob": {"109", "107", "106", "105"},
    }
    assert candidates.watermark_candidates["alice"] == (
        alice.anchor_status_ids,
        candidates.candidate_sources["alice"],
    )
    assert candidates.owners == {"106": "alice", "105": "bob"}
    assert [
        (batch.username, [tweet.status_id for tweet in batch.tweets])
        for batch in candidates.batches
    ] == [("alice", ["106"]), ("bob", ["105"])]
    assert result.sensitive_filtered == result.limit_skipped_count == 1
    assert result.selected_tweet_count == 2
    assert await storage.get_schedule_tweet_states(
        "test", [str(i) for i in range(99, 110)]
    ) == {
        "109": "handled",
        "108": "prepare_exhausted",
        "107": "sensitive_filtered",
        "102": "limit_skipped",
    }
    handled = await storage.get_group_handled_seen_map("test")
    assert set(handled["alice"]) == {"109", "108", "107", "102"}
    assert set(handled["bob"]) == {"109", "107"}
    assert await storage.get_group_scan_watermarks("test") == {
        "alice": ["100"],
        "bob": ["100"],
    }


@pytest.mark.asyncio
async def test_stale_source_recovers_all_observed_ids_before_selection(scheduler):
    group = _group()
    storage = scheduler.storage
    await storage.put_scan_baseline("test", "alice", ["100"])
    await storage.record_source_success("test", "alice", 1)
    page = _page("alice", "106", "105")
    page.anchor_status_ids = ["106"]
    result = scheduler._new_check_result("manual", group)
    scheduler._active_push = ActivePushCheck(group.group_id, result.reason, result)
    scheduler._schedule_group = Mock(return_value=group)
    scheduler._fetch_group_users = AsyncMock(return_value=[page])

    candidates = await CandidateStage(scheduler).collect(group, result)
    assert candidates.recovering == result.recovered_baselines == {"alice"}
    assert result.recovery_observed == 2
    assert candidates.batches == []
    assert scheduler._fetch_group_users.await_args.args[-1] == {}
    assert await storage.get_pending_baselines("test") == set()
    assert await storage.get_group_scan_watermarks("test") == {"alice": ["106"]}
    assert await storage.get_source_recovery_ids("test", "alice", ["106", "105"]) == {
        "106",
        "105",
    }


@pytest.mark.asyncio
async def test_historical_tweet_is_skipped_but_retry_remains_pending(scheduler):
    group = _group()
    storage = scheduler.storage
    anchor = "1900000000000000000"
    old, retry = "1700000000000000000", "1700000000000000001"
    await storage.put_scan_baseline("test", "alice", [anchor])
    page = _page("alice", old)
    page.tweets[0].published = "2023-01-01 00:00:00"
    pending = make_tweet("alice", retry)
    pending.published = page.tweets[0].published
    await storage.record_prepare_retry("test", "alice", pending, "", [], "timeout", 3)

    candidates, result = await _collect(scheduler, group, page)

    assert result.historical_skipped == 1
    assert candidates.owners == {retry: "alice"}
    assert await storage.get_schedule_tweet_states("test", [old, retry]) == {
        retry: "retry"
    }
    assert await storage.get_group_seen_map("test") == {"alice": [old, anchor]}
    assert await storage.get_group_handled_seen_map("test") == {}
    assert await storage.get_group_scan_watermarks("test") == {"alice": [anchor]}


@pytest.mark.asyncio
async def test_cancel_between_sources_leaves_discovered_tweets_pending(scheduler):
    group = _group(watch_users=["alice", "bob"])
    storage = scheduler.storage
    for key in group.account_keys:
        await storage.put_scan_baseline("test", key, ["100"])
    scheduler._push_checkpoint = Mock(side_effect=[None, asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await _collect(scheduler, group, _page("alice", "101"), _page("bob", "101"))

    before = {"alice": ["100"], "bob": ["100"]}
    assert await storage.get_group_scan_watermarks("test") == before
    assert await storage.get_group_seen_map("test") == before
    assert await storage.get_schedule_tweet_states("test", ["101"]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quota,seed,tail", [(0, (100, 99), 102), (20, (100, 99), 50), (0, (), 102)]
)
async def test_fx_backlog_crosses_first_page_before_group_quota(
    scheduler, no_scheduler_intervals, quota, seed, tail
):
    scheduler.config.update(
        basic={"fetch_backend": "fx", "html_max_pages": 1},
        tweet_groups=[
            dict(
                group_id="test",
                watch_users=["alice"],
                push_targets=["telegram:FriendMessage:1"],
                max_tweets_per_check=quota,
            )
        ],
    )
    scheduler.fxtwitter = FxTwitterClient()
    # 50 为被过滤的转推，102 在相邻两页重复时只能计算一次。
    first = _fx_page(*range(121, 102, -1), tail, cursor="older", reposts=(50,))
    second = _fx_page(102, 101, *seed)
    with patch.object(
        scheduler.fxtwitter,
        "_fetch_json",
        side_effect=[_fx_page(*seed), first, second, first],
    ):
        await scheduler.run_check(group_name="test", reason="seed")
        result = await scheduler.run_check(group_name="test", reason="backlog")
        assert result.source_statuses == {"alice": SourceStatus.UPDATED}
        assert result.limit_skipped_count == (1 if quota else 0)
        assert (await scheduler.storage.get_group_scan_watermarks("test"))["alice"] == [
            str(i) for i in range(121, 101, -1)
        ]
        repeat = await scheduler.run_check(group_name="test", reason="repeat")
        assert repeat.source_statuses == {"alice": SourceStatus.NO_NEW}
    sent = [sid for item in scheduler.sender.sent for sid in item[3]]
    assert sorted(map(int, sent)) == list(range(102 if quota else 101, 122))
    if quota:
        assert await scheduler.storage.get_schedule_tweet_states("test", ["101"]) == {
            "101": "limit_skipped"
        }


class SchedulerCandidatesTest(SQLiteSchedulerCase):
    def _fx_scheduler(self, *, filter_reposts=True):
        scheduler = self._create_scheduler(
            {
                "basic": {"fetch_backend": "fx", "html_max_pages": 3},
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["alice"],
                        "filter_reposts_enabled": filter_reposts,
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
            }
        )
        scheduler.fxtwitter = FxTwitterClient()
        return scheduler

    async def test_fx_pin_with_intervening_reposts_preserves_new_originals(self):
        scheduler = self._fx_scheduler(filter_reposts=False)

        pages = [
            _fx_page(100, 99),
            _fx_page(100, 90, reposts=(90,)),
            _fx_page(100, 90, 150, 99, reposts=(90,)),
            _fx_page(100, 90, 155, 150, 99, reposts=(90,)),
            _fx_page(100, 160, 150, 99),
        ]
        with patch.object(scheduler.fxtwitter, "_fetch_json", side_effect=pages):
            await scheduler.run_check(reason="baseline")
            ambiguous = await scheduler.run_check(reason="only-reposts")
            self.assertEqual(
                ambiguous.source_statuses["alice"], SourceStatus.INCOMPLETE
            )
            self.assertEqual(
                await scheduler.storage.get_group_scan_watermarks("default"),
                {"alice": ["100", "99"]},
            )
            self.assertFalse(scheduler.sender.sent)
            await scheduler.run_check(reason="new-original")
            self.assertCountEqual(
                [item[3] for item in scheduler.sender.sent], [["90"], ["150"]]
            )
            await scheduler.run_check(reason="known-repost")
            await scheduler.run_check(reason="following")
            self.assertCountEqual(
                [item[3] for item in scheduler.sender.sent],
                [["90"], ["150"], ["155"], ["160"]],
            )

    async def test_fx_old_pin_does_not_hide_new_tweets_or_replay_history(self):
        scheduler = self._fx_scheduler()

        updated = _fx_page(12, 130, 129, 120, 119, 118, cursor="older")
        pages = [
            _fx_page(121, reposts=(121,), cursor="next"),
            _fx_page(12, 120, 119),
            _fx_page(12, cursor="stalled"),
            _fx_page(12, cursor="stalled"),
            _fx_page(12, cursor="next"),
            updated,
            updated,
            _fx_page(131, 129, 117),
        ]
        with patch.object(
            scheduler.fxtwitter, "_fetch_json", side_effect=pages
        ) as fetch:
            baseline = await scheduler.run_check(reason="baseline")
            self.assertEqual(baseline.retweet_filtered, 1)
            self.assertEqual(fetch.call_count, 2)
            incomplete = await scheduler.run_check(reason="stalled")
            self.assertEqual(
                incomplete.source_statuses["alice"], SourceStatus.INCOMPLETE
            )
            self.assertFalse(incomplete.has_visible_no_update())
            self.assertEqual(
                await scheduler.storage.get_group_scan_watermarks("default"),
                {"alice": ["12", "120", "119"]},
            )
            self.assertFalse(scheduler.sender.sent)
            change = await scheduler.run_check(reason="new")
            self.assertEqual(change.new_tweet_count, 2)
            self.assertEqual(fetch.call_count, 6)
            repeat = await scheduler.run_check(reason="repeat")
            self.assertEqual(repeat.new_tweet_count, 0)
            await scheduler.run_check(reason="surviving-anchor")
        self.assertEqual(
            [item[3] for item in scheduler.sender.sent], [["130"], ["129"], ["131"]]
        )

    async def test_truncated_fx_media_fallback_keeps_first_baseline_pending(self):
        config = {
            "basic": {
                "fetch_backend": "fx",
                "fxtwitter_base_url": "http://fx:8787/api",
                "html_max_pages": 1,
            },
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["alice"],
                    "filter_plain_text_enabled": True,
                    "filter_reposts_enabled": True,
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        scheduler = self._create_scheduler(config)
        scheduler.fxtwitter = FxTwitterClient.from_config(config)
        photo = {"type": "photo", "url": "https://pbs.twimg.com/old.jpg"}
        pages = [
            FxTwitterError("HTTP 500", http_status=500),
            {"results": [{"id": "101", "text": "plain"}], "cursor": "older"},
            {"results": [{"id": "100", "media": {"all": [photo]}}]},
        ]
        with patch.object(
            scheduler.fxtwitter, "_fetch_json", side_effect=pages
        ) as fetch:
            first = await scheduler.run_check(reason="first")
            self.assertIn("alice", first.failed_users)
            self.assertNotIn(
                "alice", await scheduler.storage.get_group_scan_watermarks("default")
            )
            second = await scheduler.run_check(reason="recovered")
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(second.new_tweet_count, 0)
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("default"),
            {"alice": ["100"]},
        )
        self.assertFalse(scheduler.sender.sent)

    async def test_blogger_sensitive_filter_is_group_scoped_before_preparation_and_quota(
        self,
    ):
        groups = [
            {
                "group_id": f"blogger_{mode}",
                "group_type": "blogger",
                "translate_enabled": True,
                "filter_sensitive_enabled": enabled,
                "max_tweets_per_check": 2 if enabled else 0,
                "push_targets": ["telegram:FriendMessage:1"],
                "watch_users": ["NASA"],
            }
            for mode, enabled in (("filtered", True), ("all", False))
        ]
        events = []
        scheduler = self._create_scheduler(
            {
                "tweet_groups": groups,
            },
            media=_RecordingMedia(events),
            translator=_RecordingTranslator(events),
        )
        fetched = UserFetchResult(
            index=0,
            username="NASA",
            instance="https://test.example",
            tweets=[make_tweet("NASA", "100")],
            scanned_status_ids=["100"],
            anchor_status_ids=["100"],
        )
        with patch.object(
            scheduler,
            "_fetch_group_users",
            new=AsyncMock(return_value=[fetched]),
        ):
            for group in groups:
                await scheduler.run_check(group_name=group["group_id"])
            sensitive = make_tweet("NASA", "103")
            sensitive.possibly_sensitive = True
            ordinary = make_tweet("NASA", "102")
            ordinary.possibly_sensitive = False
            unknown = make_tweet("NASA", "101")
            fetched.tweets = [sensitive, ordinary, unknown]
            fetched.scanned_status_ids = ["103", "102", "101", "100"]
            fetched.anchor_status_ids = fetched.scanned_status_ids
            result = await scheduler.run_check(group_name=groups[0]["group_id"])
            self.assertEqual(
                [sid for call in scheduler.sender.sent for sid in call[3]],
                ["102", "101"],
            )
            self.assertEqual(result.sensitive_filtered, 1)
            self.assertEqual(result.selected_tweet_count, 2)
            self.assertEqual(result.limit_skipped_count, 0)
            for sid in ("102", "101"):
                self.assertIn(f"translate:{sid}", events)
                self.assertIn(f"media:{sid}", events)
            self.assertFalse(any("103" in event for event in events))
            self.assertIn("filtered_sensitive=1", result.format_log_summary())
            self.assertIn("过滤敏感推文 1 条", result.format_structured_task_log())
            self.assertIn("敏感推文过滤: 1 条", result.format_message())
            filtered_sends = len(scheduler.sender.sent)
            unfiltered = await scheduler.run_check(group_name=groups[1]["group_id"])
            self.assertEqual(
                [
                    sid
                    for call in scheduler.sender.sent[filtered_sends:]
                    for sid in call[3]
                ],
                ["103", "102", "101"],
            )
            self.assertEqual(unfiltered.sensitive_filtered, 0)
            history = await scheduler.storage.get_push_history(groups[1]["group_id"])
            self.assertIs(
                next(
                    row.tweet for row in history if row.status_id == "103"
                ).possibly_sensitive,
                True,
            )
            previous_sends = len(scheduler.sender.sent)
            again = await scheduler.run_check(group_name=groups[0]["group_id"])
            self.assertEqual(len(scheduler.sender.sent), previous_sends)
            self.assertEqual(again.sensitive_filtered, 0)

    async def test_sensitive_filter_uses_marker_from_any_source_in_the_group(self):
        nitter = _MultiUserNitter(
            {username: [make_tweet(username, "100")] for username in ("NASA", "SpaceX")}
        )
        scheduler = self._create_scheduler(
            {
                "tweet_groups": [
                    {
                        "group_id": "shared",
                        "watch_users": ["NASA", "SpaceX"],
                        "filter_reposts_enabled": False,
                        "filter_sensitive_enabled": True,
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
            },
            nitter=nitter,
        )
        await scheduler.run_check(group_name="shared")
        known = make_tweet("NASA", "103")
        known.possibly_sensitive = True
        nitter.tweets_by_user["NASA"] = [
            make_tweet("NASA", "103"),
            make_tweet("NASA", "102"),
        ]
        nitter.tweets_by_user["SpaceX"] = [known]
        result = await scheduler.run_check(group_name="shared")
        self.assertEqual(result.sensitive_filtered, 1)
        self.assertEqual(scheduler.sender.sent[-1][3], ["102"])
        self.assertEqual(result.filtered_empty_users, ["SpaceX"])
        seen = await scheduler._get_seen_map("shared")
        self.assertIn("103", seen["NASA"])
        self.assertIn("103", seen["SpaceX"])

    async def test_sensitive_filter_finishes_persisted_retry_and_advances_watermark(
        self,
    ):
        sensitive = make_tweet("NASA", "110")
        sensitive.possibly_sensitive = True
        old_retry = make_tweet("NASA", "109")
        old_retry.possibly_sensitive = True
        config = {
            "basic": {"fetch_backend": "nitter"},
            "tweet_groups": [
                {
                    "group_id": "sensitive",
                    "watch_users": ["NASA"],
                    "filter_sensitive_enabled": True,
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [make_tweet("NASA", "100")],
                        "scanned_status_ids": ["100"],
                    },
                    {
                        "tweets": [sensitive, make_tweet("NASA", "109")],
                        "scanned_status_ids": ["110", "109", "100"],
                    },
                    {
                        "tweets": [make_tweet("NASA", "111")],
                        "scanned_status_ids": ["111", "110"],
                    },
                ]
            }
        )
        scheduler = self._create_scheduler(config, nitter=nitter)
        await scheduler.run_check(group_name="sensitive")
        await scheduler.storage.record_prepare_retry(
            "sensitive",
            "NASA",
            old_retry,
            "https://test.example",
            ["telegram:FriendMessage:1"],
            "temporary preparation failure",
            3,
        )
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter)
        result = await restored.run_check(group_name="sensitive")
        self.assertEqual(result.sensitive_filtered, 2)
        self.assertEqual(result.filtered_empty_users, ["NASA"])
        self.assertEqual(result.source_statuses["NASA"], SourceStatus.FILTERED_EMPTY)
        self.assertEqual(await restored.storage.get_prepare_retries("sensitive"), {})
        self.assertEqual(
            await restored.storage.get_group_scan_watermarks("sensitive"),
            {"NASA": ["110", "109", "100"]},
        )
        self.assertEqual(restored.media.attached, 0)
        self.assertEqual(restored.sender.sent, [])
        self.assertEqual(await restored.storage.get_push_history("sensitive"), [])
        snapshot = await restored.push_control_snapshot()
        self.assertEqual(snapshot["groups"]["sensitive"]["sensitive_filtered"], 2)
        await restored.run_check(group_name="sensitive")
        self.assertEqual(restored.sender.sent[-1][3], ["111"])

    async def test_sensitive_filter_keeps_allowed_preparation_failure_retryable(self):
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "100")]})
        scheduler = self._create_scheduler(
            {
                "tweet_groups": [
                    {
                        "group_id": "sensitive",
                        "watch_users": ["NASA"],
                        "filter_sensitive_enabled": True,
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ]
            },
            nitter=nitter,
        )
        await scheduler.run_check(group_name="sensitive")
        sensitive = make_tweet("NASA", "103")
        sensitive.possibly_sensitive = True
        nitter.tweets_by_user["NASA"][:0] = [sensitive, make_tweet("NASA", "102")]
        with patch.object(
            scheduler.media,
            "attach_media",
            side_effect=RuntimeError("temporary preparation failure"),
        ):
            result = await scheduler.run_check(group_name="sensitive")
        self.assertEqual(result.sensitive_filtered, 1)
        seen = (await scheduler._get_seen_map("sensitive"))["NASA"]
        self.assertIn("103", seen)
        self.assertNotIn("102", seen)
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("sensitive"),
            {"NASA": ["100"]},
        )
        self.assertEqual(scheduler.sender.sent, [])
        await scheduler.run_check(group_name="sensitive")
        self.assertEqual(scheduler.sender.sent[-1][3], ["102"])

    async def test_long_source_interruption_rebuilds_before_media(self):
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
        scheduler = self._create_scheduler(config, nitter=nitter)
        await scheduler.run_check()
        await scheduler.storage.record_source_success(
            "global", "NASA", int(time.time()) - 72 * 3600
        )
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter)
        result = await restored.run_check()
        self.assertIn("NASA", result.baseline_rebuilt_users)
        self.assertEqual(result.recovery_observed, 2)
        self.assertEqual(result.historical_skipped, 0)
        self.assertIn(
            "恢复扫描: 共观察到 2 条推文", result.format_structured_task_log()
        )
        self.assertIn("恢复检查，已重建基线: @NASA", result.format_message())
        self.assertNotIn("扫描未完整", result.format_message())
        stats = (await restored.push_control_snapshot())["groups"][result.group_id]
        self.assertEqual(stats["recovery_observed"], 2)
        self.assertEqual(stats["historical_skipped"], 0)
        self.assertEqual(stats["limit_skipped"], 0)
        self.assertEqual(restored.media.attached, 0)
        self.assertEqual(restored.sender.sent, [])

    async def test_short_reload_keeps_incremental_progress_and_reenable_resets_it(self):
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
        first = self._create_scheduler(config, nitter=nitter)
        await first.run_check()
        first.storage.close()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "102"))
        reloaded = self._create_scheduler(config, nitter=nitter)
        await reloaded.run_check()
        self.assertEqual([item[3] for item in reloaded.sender.sent], [["102"]])
        reloaded.storage.close()
        nitter.tweets_by_user["NASA"].insert(0, make_tweet("NASA", "103"))
        enabled = self._create_scheduler(config, nitter=nitter)
        enabled._plugin_reenabled = True
        rebuilt = await enabled.run_check()
        self.assertIn("NASA", rebuilt.baseline_rebuilt_users)
        self.assertEqual(enabled.sender.sent, [])

    async def test_recovery_keeps_non_anchor_reposts_from_the_full_observed_page(self):
        backlog = [make_tweet("NASA", str(sid)) for sid in range(131, 100, -1)]
        for tweet in backlog:
            tweet.is_retweet = True
        old_outside_watermark = backlog[-1]

        def scan(tweets):
            return {
                "tweets": tweets,
                "scanned_status_ids": [tweet.status_id for tweet in tweets],
            }

        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                        "filter_reposts_enabled": False,
                    }
                ],
            },
            nitter=_SchedulerNitter(
                {
                    "NASA": [
                        scan([make_tweet("NASA", "100")]),
                        scan(backlog),
                        scan(
                            [
                                make_tweet("NASA", "132"),
                                old_outside_watermark,
                                *backlog[:-1],
                            ]
                        ),
                    ]
                }
            ),
        )
        await scheduler.run_check()
        await scheduler.set_push_paused("", True)
        await scheduler.set_push_paused("", False)
        result = await scheduler.run_check()
        self.assertEqual(result.recovery_observed, len(backlog))
        group_id = result.group_id
        self.assertIn(
            old_outside_watermark.status_id,
            await scheduler.storage.get_seen_ids(group_id, "NASA"),
        )
        await scheduler.storage.add_seen_ids(
            group_id, "NASA", [str(sid) for sid in range(200, 550)]
        )
        self.assertNotIn(
            old_outside_watermark.status_id,
            await scheduler.storage.get_seen_ids(group_id, "NASA"),
        )
        self.assertFalse(
            await scheduler.storage.get_source_recovery_ids(
                group_id, "ESA", [old_outside_watermark.status_id]
            )
        )
        await scheduler.run_check()
        self.assertEqual([item[3] for item in scheduler.sender.sent], [["132"]])

    async def test_durable_seen_prevents_evicted_status_from_resending(self):
        nitter = _MultiUserNitter({"NASA": [make_tweet("NASA", "100")]})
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
            nitter=nitter,
        )
        await scheduler.run_check()
        await scheduler.storage.add_seen_ids("global", "NASA", ["1"], handled=True)
        await scheduler.storage.add_seen_ids(
            "global", "NASA", [str(i) for i in range(200, 600)], handled=True
        )
        self.assertNotIn("1", await scheduler.storage.get_seen_ids("global", "NASA"))
        nitter.tweets_by_user["NASA"] = [
            make_tweet("NASA", "1"),
            make_tweet("NASA", "600"),
            make_tweet("NASA", "100"),
        ]
        await scheduler.run_check()
        self.assertEqual([item[3] for item in scheduler.sender.sent], [["600"]])

    async def test_reset_progress_reinitializes_without_replaying_history(self):
        sender = _Sender()
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [make_tweet("NASA", status_id)],
                        "scanned_status_ids": [status_id],
                        "anchor_status_ids": [status_id],
                    }
                    for status_id in ("100", "101", "102", "103")
                ]
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "basic": {"fetch_backend": "nitter"},
                "tweet_groups": [
                    {
                        "group_id": "science",
                        "name": "科技",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                        "enabled": True,
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
        )
        first = await scheduler.run_check(reason="test_init", group_name="science")
        self.assertEqual(first.initialized_users, {"NASA": 1})
        self.assertFalse(sender.sent)
        await scheduler.run_check(reason="test_new", group_name="science")
        self.assertEqual(len(sender.sent), 1)
        history_count = await scheduler.storage.count_push_history()

        await scheduler.storage.clear_seen_records("science")
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("science"), {}
        )
        reset = await scheduler.run_check(reason="test_reset", group_name="science")
        self.assertEqual(reset.initialized_users, {"NASA": 1})
        self.assertEqual(reset.new_tweet_count, 0)
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(await scheduler.storage.count_push_history(), history_count)
        self.assertEqual(
            await scheduler.storage.get_seen_ids("science", "NASA"), ["102"]
        )

        resumed = await scheduler.run_check(reason="test_resume", group_name="science")
        self.assertEqual(resumed.new_tweet_count, 1)
        self.assertEqual(len(sender.sent), 2)
        self.assertEqual(sender.sent[-1][3], ["103"])

    async def test_blogger_repost_only_rss_keeps_baseline_without_html(self):
        for watermark in (None, ["100"]):
            with self.subTest(watermark=watermark):
                group_id = (
                    "bloggers_first" if watermark is None else "bloggers_existing"
                )
                sender = _Sender()
                nitter = _SchedulerNitter(
                    {
                        "NASA": [
                            {"reposts_filtered": 2},
                            {
                                "tweets": [make_tweet("NASA", "110")],
                                "scanned_status_ids": ["110", *(watermark or [])],
                            },
                        ]
                    }
                )
                nitter.fetch_user_html = Mock(
                    return_value=("https://html.test", [make_tweet("NASA", "90")])
                )
                scheduler = self._create_scheduler(
                    {
                        "basic": {"fetch_backend": "nitter"},
                        "tweet_groups": [
                            {
                                "name": "博主",
                                "group_id": group_id,
                                "watch_users": ["NASA"],
                                "push_targets": ["telegram:FriendMessage:1"],
                            }
                        ],
                    },
                    nitter=nitter,
                    sender=sender,
                )
                if watermark is not None:
                    await scheduler.storage.add_seen_ids(group_id, "NASA", watermark)
                    await scheduler.storage.set_scan_watermark(
                        group_id, "NASA", watermark
                    )

                result = await scheduler.run_check(group_name=group_id)

                self.assertEqual(result.retweet_filtered, 2)
                self.assertEqual(sender.sent, [])
                self.assertEqual(
                    await scheduler.storage.get_group_scan_watermarks(group_id),
                    {"NASA": watermark or []},
                )
                nitter.fetch_user_html.assert_not_called()

                await scheduler.run_check(group_name=group_id)
                self.assertEqual([item[3] for item in sender.sent], [["110"]])

    async def test_blogger_repost_filter_override_reaches_rss_and_html_fetch(
        self,
    ):
        class HtmlBackend:
            def __init__(self):
                self.filter_reposts_calls = []

            def fetch_user(
                self,
                username,
                limit,
                *,
                filter_reposts=None,
                anchor_ids=None,
            ):
                self.filter_reposts_calls.append(filter_reposts)
                return (
                    "https://html.test",
                    [
                        TweetItem(
                            text="tweet 100",
                            link=f"https://x.com/{username}/status/100",
                            published="",
                        )
                    ][:limit],
                )

        config = {
            "filter_reposts_enabled": True,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "bloggers1",
                    "group_type": "blogger",
                    "watch_users": ["NASA"],
                    "push_targets": [],
                    "filter_reposts_enabled": False,
                }
            ],
        }
        serial_nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [],
                        "scanned_status_ids": [],
                    }
                ]
            }
        )
        html_backend = HtmlBackend()
        serial_nitter.fetch_user_html = html_backend.fetch_user
        serial_scheduler = self._create_scheduler(
            config,
            nitter=serial_nitter,
        )
        group = serial_scheduler._schedule_groups(log_invalid_targets=False)[0]

        await serial_scheduler._fetch_group_user(
            group,
            0,
            "NASA",
            20,
            False,
            None,
        )

        self.assertEqual(serial_nitter.filter_reposts_calls, [False])
        self.assertEqual(html_backend.filter_reposts_calls, [False])

    async def test_blogger_media_path_only_when_both_plain_text_and_repost_filter_on(
        self,
    ):
        """/<user>/media/rss excludes ALL retweets.  Only switch to it when
        both skip_plain_text and filter_reposts are active; when the user
        wants to keep retweets (filter_reposts=False), stay on the regular
        RSS feed so retweets are not silently dropped.
        """
        tweet = make_tweet("NASA", "100")
        scan = [{"tweets": [tweet], "scanned_status_ids": ["100"]}]

        # Case 1: both plain_text and repost filtering on → media path
        config_both = {
            "filter_reposts_enabled": True,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "b1",
                    "group_type": "blogger",
                    "watch_users": ["NASA"],
                    "push_targets": [],
                    "filter_reposts_enabled": True,
                    "filter_plain_text_enabled": True,
                }
            ],
        }
        nitter_both = _SchedulerNitter({"NASA": scan})
        sched_both = self._create_scheduler(config_both, nitter=nitter_both)
        group_both = sched_both._schedule_groups(log_invalid_targets=False)[0]
        await sched_both._fetch_group_user(group_both, 0, "NASA", 20, True, None)
        self.assertEqual(nitter_both.path_overrides, ["NASA/media"])

        # Case 2: plain_text on, repost filter off → regular RSS
        config_no_repost = {
            "filter_reposts_enabled": False,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "b2",
                    "group_type": "blogger",
                    "watch_users": ["NASA"],
                    "push_targets": [],
                    "filter_reposts_enabled": False,
                    "filter_plain_text_enabled": True,
                }
            ],
        }
        nitter_no_repost = _SchedulerNitter({"NASA": list(scan)})
        sched_nr = self._create_scheduler(config_no_repost, nitter=nitter_no_repost)
        group_nr = sched_nr._schedule_groups(log_invalid_targets=False)[0]
        await sched_nr._fetch_group_user(group_nr, 0, "NASA", 20, True, None)
        self.assertEqual(nitter_no_repost.path_overrides, [""])

    async def test_blogger_merged_skipped_when_repost_filter_off(self):
        """When filter_reposts is off, the merged RSS path must be skipped
        because author-based splitting drops retweets of outside accounts.
        Per-user requests are used instead so retweets are preserved.
        """
        tweet_a = make_tweet("alice", "100")
        tweet_b = make_tweet("bob", "200")

        class _MergedAwareNitter(_SchedulerNitter):
            def __init__(self, scans):
                super().__init__(scans)
                self.merged_called = False

            async def fetch_merged_for_scheduler(self, *a, **kw):
                self.merged_called = True
                raise AssertionError("merged path should be skipped")

        config = {
            "filter_reposts_enabled": False,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "b1",
                    "group_type": "blogger",
                    "watch_users": ["alice", "bob"],
                    "push_targets": [],
                    "filter_reposts_enabled": False,
                }
            ],
        }
        nitter = _MergedAwareNitter(
            {
                "alice": [{"tweets": [tweet_a], "scanned_status_ids": ["100"]}],
                "bob": [{"tweets": [tweet_b], "scanned_status_ids": ["200"]}],
            }
        )
        scheduler = self._create_scheduler(config, nitter=nitter)
        group = scheduler._schedule_groups(log_invalid_targets=False)[0]
        results = await scheduler._fetch_group_users(group, 20, False, {})

        self.assertFalse(nitter.merged_called)
        self.assertEqual(len(results), 2)
        self.assertEqual(nitter.calls, [("alice", None), ("bob", None)])

    async def test_scheduler_fetch_preserves_explicit_empty_anchor_ids(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "scanned_status_ids": ["102", "101"],
                        "anchor_status_ids": [],
                        "latest_status_id": "102",
                    }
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
                    }
                ],
            },
            nitter=nitter,
        )
        group = scheduler._schedule_groups(log_invalid_targets=False)[0]

        result = await scheduler._fetch_group_user(
            group,
            0,
            "NASA",
            20,
            False,
            None,
        )

        self.assertEqual(result.scanned_status_ids, ["102", "101"])
        self.assertEqual(result.anchor_status_ids, [])

    async def test_scheduler_ignores_unseen_tweets_older_than_seen_watermark(self):
        sender = _Sender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "200"),
                    make_tweet("NASA", "150"),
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
                "scheduled_fetch_limit": 2,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["200"])

        result = await scheduler.run_check(reason="test_seen_watermark_older")
        seen_ids = await scheduler.storage.get_seen_ids("global", "NASA")

        self.assertEqual(result.new_tweet_count, 0)
        self.assertEqual(sender.sent, [])
        self.assertIn("NASA", result.no_new_users)
        self.assertNotIn("150", seen_ids)
        self.assertIn("200", seen_ids)

    async def test_scheduler_sends_all_unseen_tweets_before_scan_baseline(self):
        sender = _Sender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    make_tweet("NASA", "201"),
                    make_tweet("NASA", "150"),
                    make_tweet("NASA", "200"),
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
                "scheduled_fetch_limit": 3,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["200"])

        result = await scheduler.run_check(reason="test_seen_watermark_mixed")
        seen_ids = await scheduler.storage.get_seen_ids("global", "NASA")

        self.assertEqual(result.new_tweet_count, 2)
        self.assertEqual(
            [item[3] for item in sender.sent],
            [["201"], ["150"]],
        )
        self.assertIn("150", seen_ids)
        self.assertIn("201", seen_ids)

    async def test_scheduler_uses_surviving_anchor_when_newest_anchor_is_deleted(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "scanned_status_ids": [
                            str(status_id) for status_id in range(120, 100, -1)
                        ],
                        "latest_status_id": "120",
                    },
                    {
                        "tweets": [
                            make_tweet("NASA", str(status_id))
                            for status_id in range(125, 120, -1)
                        ],
                        "scanned_status_ids": [
                            "125",
                            "124",
                            "123",
                            "122",
                            "121",
                            "119",
                        ],
                        "anchor_status_ids": [
                            str(status_id) for status_id in range(125, 105, -1)
                        ],
                        "latest_status_id": "125",
                    },
                ]
            }
        )
        sender = _Sender()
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
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )

        first = await scheduler.run_check(reason="test_deleted_newest_anchor_seed")
        second = await scheduler.run_check(reason="test_deleted_newest_anchor_update")

        self.assertEqual(first.new_tweet_count, 0)
        self.assertEqual(second.new_tweet_count, 5)
        self.assertEqual(
            [status_id for item in sender.sent for status_id in item[3]],
            ["125", "124", "123", "122", "121"],
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": [str(status_id) for status_id in range(125, 105, -1)]},
        )

    async def test_scheduler_backlog_is_sent_across_rounds_without_loss(self):
        tweets = [
            make_tweet("NASA", str(status_id)) for status_id in range(110, 100, -1)
        ]
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": tweets,
                        "scanned_status_ids": [
                            str(status_id) for status_id in range(110, 100, -1)
                        ],
                        "latest_status_id": "110",
                    }
                ]
            }
        )
        sender = _Sender()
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
                "scheduled_fetch_limit": 5,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("global", "NASA", "100")

        first = await scheduler.run_check(reason="test_backlog_first")
        second = await scheduler.run_check(reason="test_backlog_second")

        sent_ids = [status_id for item in sender.sent for status_id in item[3]]
        self.assertEqual((first.new_tweet_count, second.new_tweet_count), (10, 0))
        self.assertEqual(
            sent_ids, [str(status_id) for status_id in range(110, 100, -1)]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": [str(status_id) for status_id in range(110, 100, -1)]},
        )

    async def test_failed_old_tweet_advances_watermark_without_retry(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [
                            make_tweet("NASA", "102"),
                            make_tweet("NASA", "101"),
                        ],
                        "scanned_status_ids": ["102", "101"],
                        "latest_status_id": "102",
                    }
                ]
            }
        )
        sender = _FailOnceStatusSender("101")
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
                "scheduled_fetch_limit": 5,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("global", "NASA", "100")

        first = await scheduler.run_check(reason="test_gap_first")
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["102", "101"]},
        )
        second = await scheduler.run_check(reason="test_gap_retry")

        self.assertEqual((first.new_tweet_count, second.new_tweet_count), (2, 0))
        self.assertEqual(
            [status_id for item in sender.sent for status_id in item[3]],
            ["102", "101"],
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["102", "101"]},
        )

    async def test_empty_or_filtered_initial_scan_allows_next_tweet(self):
        for username, initial_scan in (
            (
                "NASA",
                {"scanned_status_ids": ["100"], "latest_status_id": "100"},
            ),
            ("OpenAI", {"scanned_status_ids": [], "latest_status_id": ""}),
        ):
            with self.subTest(username=username, initial_scan=initial_scan):
                status_id = "101" if username == "NASA" else "201"
                nitter = _SchedulerNitter(
                    {
                        username: [
                            initial_scan,
                            {
                                "tweets": [make_tweet(username, status_id)],
                                "scanned_status_ids": [status_id],
                                "latest_status_id": status_id,
                            },
                        ]
                    }
                )
                sender = _Sender()
                scheduler = self._create_scheduler(
                    {
                        "schedule_enabled": True,
                        "tweet_groups": [
                            {
                                "group_id": "default",
                                "watch_users": [username],
                                "push_targets": ["telegram:FriendMessage:1"],
                            }
                        ],
                        "scheduled_fetch_limit": 5,
                    },
                    nitter=nitter,
                    sender=sender,
                )
                await scheduler.storage.migrate_and_sync(
                    scheduler._schedule_groups(log_invalid_targets=False)
                )

                first = await scheduler.run_check(reason="test_empty_initial")
                second = await scheduler.run_check(reason="test_empty_next")

                self.assertEqual(first.new_tweet_count, 0)
                self.assertEqual(second.new_tweet_count, 1)
                self.assertEqual(sender.sent[-1][3], [status_id])

    async def test_empty_scan_after_initialization_preserves_watermark(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "scanned_status_ids": ["100"],
                        "latest_status_id": "100",
                    },
                    {
                        "scanned_status_ids": [],
                        "latest_status_id": "",
                    },
                    {
                        "tweets": [
                            make_tweet("NASA", "101"),
                            make_tweet("NASA", "99"),
                        ],
                        "scanned_status_ids": ["101", "100", "99"],
                        "latest_status_id": "101",
                    },
                ]
            }
        )
        sender = _Sender()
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
                "scheduled_fetch_limit": 5,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )

        await scheduler.run_check(reason="test_empty_after_initial")
        await scheduler.run_check(reason="test_empty_after_initial_empty")
        result = await scheduler.run_check(reason="test_empty_after_initial_next")

        self.assertEqual(result.new_tweet_count, 1)
        self.assertEqual(sender.sent[-1][3], ["101"])
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["101", "100", "99"]},
        )

    async def test_incomplete_scan_does_not_advance_seen_or_watermark(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101"],
                        "latest_status_id": "101",
                        "complete": False,
                    }
                ]
            }
        )
        sender = _Sender()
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
                "scheduled_fetch_limit": 5,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("global", "NASA", "100")

        result = await scheduler.run_check(reason="test_incomplete_scan")

        self.assertEqual(result.new_tweet_count, 0)
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"), ["100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["100"]},
        )

    async def _run_merged_html_check(self, *, merged_down=False, media_filter=False):
        new_tweet = make_tweet("NASA", "102")
        old_checkpoint = make_tweet("NASA", "100")
        other_checkpoint = make_tweet("NASAHubble", "200")
        html_tweets = [new_tweet]
        if media_filter:
            historical = make_tweet("NASA", "99")
            for tweet in (new_tweet, historical):
                tweet.media = [
                    TweetMedia(
                        "image",
                        "https://example.test/media.jpg",
                        path=Path("media.jpg"),
                    )
                ]
            html_tweets.extend([old_checkpoint, historical])
        nitter = SimpleNamespace(
            fetch_merged_for_scheduler=AsyncMock(
                return_value=(
                    "https://nitter.test",
                    {
                        "NASA": SchedulerFetchResult([new_tweet], ["102"]),
                        "NASAHubble": SchedulerFetchResult(
                            [other_checkpoint], ["200"], complete=True
                        ),
                    },
                )
            ),
            fetch_tweets_for_scheduler=AsyncMock(side_effect=RuntimeError("RSS down")),
            fetch_user_html=Mock(
                side_effect=lambda username, *args, **kwargs: (
                    "https://nitter.test",
                    html_tweets if username == "NASA" else [other_checkpoint],
                )
            ),
        )
        if merged_down:
            nitter.fetch_merged_for_scheduler.side_effect = RuntimeError(
                "Merged RSS down"
            )
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "basic": {"fetch_backend": "nitter"},
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "filter_plain_text_enabled": media_filter,
                        "watch_users": ["NASA", "NASAHubble"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        for username, status_id in [("NASA", "100"), ("NASAHubble", "200")]:
            await scheduler.storage.add_seen_ids("global", username, [status_id])
            await scheduler.storage.set_scan_watermark("global", username, [status_id])

        result = await scheduler.run_check(reason="test_merged_html")
        return scheduler, nitter, sender, result

    async def test_merged_partial_html_fallback_preserves_old_watermark(self):
        scheduler, nitter, sender, result = await self._run_merged_html_check()
        nitter.fetch_tweets_for_scheduler.assert_awaited_once()
        self.assertEqual(
            nitter.fetch_tweets_for_scheduler.await_args.args, ("NASA", ["100"])
        )
        nitter.fetch_user_html.assert_called_once()
        self.assertEqual(result.source_statuses["NASA"], "incomplete")
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"), ["100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["100"], "NASAHubble": ["200"]},
        )

    async def test_merged_failure_preserves_watermark_until_rss_recovers(self):
        scheduler, nitter, sender, result = await self._run_merged_html_check(
            merged_down=True
        )
        self.assertEqual(result.source_statuses["NASA"], "incomplete")
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["100"], "NASAHubble": ["200"]},
        )

        async def recover_rss(username, watermark, **kwargs):
            ids = ["102", "101", "100"] if username == "NASA" else ["200"]
            self.assertEqual(watermark, ids[-1:])
            return "https://nitter.test", SchedulerFetchResult(
                [make_tweet(username, status_id) for status_id in ids],
                ids,
                complete=True,
            )

        nitter.fetch_tweets_for_scheduler.side_effect = recover_rss
        result = await scheduler.run_check(reason="test_rss_recovered")
        self.assertEqual(result.new_tweet_count, 2)
        self.assertCountEqual(
            [status_id for delivery in sender.sent for status_id in delivery[3]],
            ["101", "102"],
        )

    async def test_merged_html_matches_checkpoint_before_media_filtering(self):
        scheduler, nitter, sender, result = await self._run_merged_html_check(
            media_filter=True
        )
        self.assertTrue(
            nitter.fetch_tweets_for_scheduler.await_args.kwargs["skip_plain_text"]
        )
        self.assertEqual(result.new_tweet_count, 1)
        self.assertEqual(sender.sent[-1][3], ["102"])
        self.assertEqual(
            (await scheduler.storage.get_group_scan_watermarks("global"))["NASA"],
            ["102", "100", "99"],
        )

    async def test_scheduler_fetch_passes_path_override_without_type_error(self):
        from unittest.mock import AsyncMock

        from media_support.client import NitterClient
        from scheduler.runner_fetch import SchedulerFetchMixin

        client = NitterClient({"instances": ["http://127.0.0.1:8080"]})
        tweet = make_tweet("NASA", "101")
        expected = (
            "http://127.0.0.1:8080",
            SchedulerFetchResult(
                tweets=[tweet], scanned_status_ids=["101"], complete=True
            ),
        )

        with patch.object(
            client,
            "_fetch_tweets_for_scheduler_from_instances",
            new_callable=AsyncMock,
            return_value=expected,
        ) as mock_inner:
            # 1. Direct call to client.fetch_tweets_for_scheduler_from_instances with path_override
            result = await client.fetch_tweets_for_scheduler_from_instances(
                "NASA",
                ["100"],
                ["http://127.0.0.1:8080"],
                start_index=0,
                skip_plain_text=True,
                retry_attempts=2,
                filter_reposts=True,
                path_override="NASA/media",
            )
            self.assertEqual(result, expected)
            mock_inner.assert_awaited_once_with(
                "NASA",
                ["100"],
                ["http://127.0.0.1:8080"],
                skip_plain_text=True,
                retry_attempts=2,
                total_retry_attempts_per_instance=False,
                filter_reposts=True,
                path_override="NASA/media",
            )

        # 2. The serial scheduler path forwards the same media override.
        runner = SchedulerFetchMixin()
        runner.nitter = client
        runner.config = {}
        runner._log_verbose_info = lambda *args, **kwargs: None
        runner._effective_filter_reposts = lambda group: True

        group = SimpleNamespace(
            group_id="test",
            group_type="blogger",
            is_list_group=False,
        )
        with patch.object(
            client,
            "_fetch_tweets_for_scheduler_from_instances",
            new_callable=AsyncMock,
            return_value=expected,
        ) as mock_inner:
            user_result = await runner._fetch_group_user(
                group,
                0,
                "NASA",
                20,
                skip_plain_text=True,
                scan_watermark=["100"],
                force_nitter=True,
            )
            self.assertEqual(user_result.username, "NASA")
            self.assertIsNone(user_result.error)
            mock_inner.assert_awaited_once_with(
                "NASA",
                ["100"],
                ["http://127.0.0.1:8080"],
                skip_plain_text=True,
                retry_attempts=2,
                filter_reposts=True,
                path_override="NASA/media",
            )
