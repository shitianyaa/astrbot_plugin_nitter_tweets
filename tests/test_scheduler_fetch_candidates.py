"""抓取兼容入口和候选阶段的持久化边界。"""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import copy
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from media_support import merged_rss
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
from storage import SQLiteStorage, StorageAdapter
from tests.scheduler_test_helpers import _MultiUserNitter, make_tweet


def _group(kind="blogger", **options):
    sources = {
        "blogger": {"watch_users": ["alice"]},
        "tag": {"watch_queries": ["#news"]},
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
        "fetch_group_tag",
        "fetch_group_query",
        "fetch_group_tag_html",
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
@pytest.mark.parametrize("kind", ["blogger", "tag", "list"])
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
@pytest.mark.parametrize("kind", ["tag", "list"])
async def test_empty_first_scan_waits_but_fully_filtered_page_initializes(
    scheduler, kind
):
    group = _group(kind, filter_plain_text_enabled=True)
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
    group = _group("tag", max_tweets_per_check=1)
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
