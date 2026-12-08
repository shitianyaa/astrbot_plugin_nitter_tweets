"""Tests for fetch_backend three-mode switching (mix | nitter | fx),

incremental Nitter fallback, and physical isolation of Twitter Lists.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from media_support.client import SchedulerFetchResult
from media_support.fxtwitter_client import (
    FxTwitterClient,
    FxTwitterError,
    FxTwitterNotFoundError,
)
from scheduler.config import SchedulerConfigReader
from scheduler.models import ScheduledCheckResult, SourceStatus, UserFetchResult
from scheduler.runner_fetch import SchedulerFetchMixin
from shared.observability import safe_block_log
from shared.utils import TweetItem


def _make_tweet(username: str, status_id: str, is_retweet: bool = False) -> TweetItem:
    return TweetItem(
        text=f"tweet from {username} id {status_id}",
        link=f"https://x.com/{username}/status/{status_id}",
        published="2026-09-16 12:00:00",
        media=[],
        is_retweet=is_retweet,
    )


class DummyRunner(SchedulerFetchMixin):
    def __init__(
        self, config: dict, nitter: MagicMock, fxtwitter: MagicMock | None = None
    ):
        self.config = config
        self.nitter = nitter
        if fxtwitter is not None:
            self.fxtwitter = fxtwitter
            self.nitter.fxtwitter = fxtwitter
        self._log_verbose_info = MagicMock()


def _blogger_group(users: list[str], filter_reposts: bool = True):
    config = {
        "send_user_interval": 0.0,
        "tweet_groups": [
            {
                "group_id": "test_bloggers",
                "group_type": "blogger",
                "watch_users": users,
                "filter_reposts_enabled": filter_reposts,
            }
        ],
    }
    return SchedulerConfigReader(config, context=None).schedule_groups()[0]


def _tag_group(queries: list[str]):
    config = {
        "send_user_interval": 0.0,
        "tweet_groups": [
            {
                "group_id": "test_tags",
                "group_type": "tag",
                "watch_queries": queries,
                "filter_reposts_enabled": True,
            }
        ],
    }
    return SchedulerConfigReader(config, context=None).schedule_groups()[0]


def _list_group(list_ids: list[str]):
    config = {
        "send_user_interval": 0.0,
        "tweet_groups": [
            {
                "group_id": "test_lists",
                "group_type": "list",
                "watch_lists": list_ids,
                "filter_reposts_enabled": True,
            }
        ],
    }
    return SchedulerConfigReader(config, context=None).schedule_groups()[0]


@pytest.mark.asyncio
async def test_fx_fetch_keeps_fixed_three_request_limit():
    lock = threading.Lock()
    active = 0
    peak = 0

    def fetch(username, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.03)
            return [_make_tweet(username, "100")], None
        finally:
            with lock:
                active -= 1

    fx = MagicMock()
    fx.fetch_user_timeline.side_effect = fetch
    users = [f"author{i}" for i in range(8)]
    runner = DummyRunner({"fetch_backend": "fx"}, MagicMock(), fx)
    results = await runner._fetch_group_users(_blogger_group(users), 20, False, {})
    assert 1 < peak <= 3
    assert [result.username for result in results] == users
    assert fx.fetch_user_timeline.call_count == len(users)


@pytest.mark.asyncio
async def test_multi_blogger_all_success_does_not_call_nitter():
    mock_nitter = MagicMock()
    mock_nitter.fetch_merged_for_scheduler = AsyncMock()
    mock_nitter.fetch_tweets_for_scheduler = AsyncMock()

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(
        side_effect=lambda username, count=10, **kw: (
            [_make_tweet(username, "1001")],
            None,
        )
    )

    runner = DummyRunner({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _blogger_group(["alice", "bob", "carol"]),
        fetch_limit=10,
        skip_plain_text=False,
        scan_watermarks={},
    )

    assert len(results) == 3
    assert mock_fx.fetch_user_timeline.call_count == 3
    mock_nitter.fetch_merged_for_scheduler.assert_not_called()
    mock_nitter.fetch_tweets_for_scheduler.assert_not_called()
    for r in results:
        assert r.error is None
        assert r.instance == "FxTwitter"
        assert r.host_attempts == ["FxTwitter=成功"]
        assert r.fetch_status == SourceStatus.SUCCESS


@pytest.mark.asyncio
async def test_multi_blogger_partial_success_incremental_nitter_fallback():
    mock_nitter = MagicMock()
    mock_nitter.fetch_merged_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            {
                name: SchedulerFetchResult(
                    tweets=[_make_tweet(name, sid)],
                    scanned_status_ids=[sid],
                    complete=True,
                )
                for name, sid in (("bob", "2001"), ("carol", "3001"))
            },
        )
    )
    mock_nitter.fetch_tweets_for_scheduler = AsyncMock()

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"

    def fx_fetch(username, count=10, **kw):
        if username == "alice":
            return [_make_tweet("alice", "1001")], None
        raise FxTwitterError(f"HTTP 429 rate limit for {username}")

    mock_fx.fetch_user_timeline = MagicMock(side_effect=fx_fetch)

    runner = DummyRunner({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _blogger_group(["alice", "bob", "carol"], filter_reposts=True),
        fetch_limit=10,
        skip_plain_text=False,
        scan_watermarks={},
    )

    assert mock_fx.fetch_user_timeline.call_count == 3
    mock_nitter.fetch_merged_for_scheduler.assert_called_once()
    called_batch = mock_nitter.fetch_merged_for_scheduler.call_args[0][0]
    assert set(called_batch) == {"bob", "carol"}

    results_by_user = {r.username: r for r in results}
    assert results_by_user["alice"].instance == "FxTwitter"
    assert results_by_user["bob"].host_attempts == [
        "FxTwitter=失败: HTTP 429 rate limit for bob",
        "合并RSS=成功",
    ]
    assert results_by_user["carol"].host_attempts == [
        "FxTwitter=失败: HTTP 429 rate limit for carol",
        "合并RSS=成功",
    ]


@pytest.mark.asyncio
async def test_confirmed_rss_survives_html_without_its_watermark():
    nitter = MagicMock()
    nitter.fetch_tweets_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            SchedulerFetchResult(
                tweets=[],
                scanned_status_ids=["102", "100"],
                complete=True,
                reached_watermark=True,
            ),
        )
    )
    nitter.fetch_user_html.return_value = (
        "http://nitter.test",
        [_make_tweet("alice", "103")],
    )
    runner = DummyRunner({"fetch_backend": "nitter"}, nitter)

    result = await runner._fetch_group_user(
        _blogger_group(["alice"]),
        0,
        "alice",
        20,
        False,
        ["100"],
        force_nitter=True,
        require_html_watermark=True,
    )

    nitter.fetch_user_html.assert_called_once()
    assert result.scan_complete
    assert result.tweets == []
    assert result.scanned_status_ids == ["102", "100"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["mix", "nitter"])
@pytest.mark.parametrize("merged_failed", [False, True])
@pytest.mark.parametrize("html_failed", [False, True])
async def test_blogger_fallback_trace_preserves_stages_and_redacts_errors(
    backend, merged_failed, html_failed
):
    nitter = MagicMock()
    if merged_failed:
        nitter.fetch_merged_for_scheduler = AsyncMock(
            side_effect=RuntimeError("HTTP 429 https://private.test/access-secret/rss")
        )
    else:
        nitter.fetch_merged_for_scheduler = AsyncMock(
            return_value=("http://nitter.test", {})
        )
    nitter.fetch_tweets_for_scheduler = AsyncMock(side_effect=RuntimeError("HTTP 404"))
    nitter.fetch_user_html = MagicMock(
        side_effect=RuntimeError("unexpected HTML page") if html_failed else None,
        return_value=("http://nitter.test", [_make_tweet("alice", "1001")]),
    )
    fx = MagicMock()
    fx.fetch_user_timeline.side_effect = FxTwitterError("HTTP 503")
    runner = DummyRunner({"fetch_backend": backend}, nitter, fx)
    group = _blogger_group(["alice", "bob"])

    with patch("scheduler.runner_fetch.safe_block_log", wraps=safe_block_log) as log:
        results = await runner._fetch_group_users(group, 10, False, {})

    nitter.fetch_merged_for_scheduler.assert_awaited_once()
    assert nitter.fetch_tweets_for_scheduler.await_count == 2
    assert nitter.fetch_user_html.call_count == 2
    for result in results:
        assert isinstance(result, UserFetchResult)
        attempts = result.host_attempts
        if backend == "mix":
            assert attempts[0] == "FxTwitter=失败: HTTP 503"
            attempts = attempts[1:]
        assert attempts[0] == (
            "合并RSS=失败: HTTP 429 实例地址"
            if merged_failed
            else "合并RSS=无该账号结果"
        )
        assert attempts[1] == "单账号RSS=失败: HTTP 404"
        assert attempts[2] == (
            "HTML=失败: unexpected HTML page" if html_failed else "HTML=成功"
        )
        assert bool(result.error) == html_failed

    message = ScheduledCheckResult(
        reason="test",
        users=[r.username for r in results],
        source_attempts={r.username: r.host_attempts for r in results},
    ).format_structured_task_log()
    assert "单账号RSS[失败/原因" in message
    assert "单账号RSS: HTTP 404" in message
    assert " ➔ HTML[" in message
    assert "access-secret" not in message
    assert "private.test" not in message
    if not html_failed:
        assert "生效实例: Nitter" in message
    logs = "\n".join(str(call.args) for call in log.call_args_list)
    assert "批次数=1" in logs
    assert (
        "合并 RSS 抓取失败，回退逐个请求" if merged_failed else "合并 RSS 无该账号推文"
    ) in logs
    assert "access-secret" not in logs


@pytest.mark.asyncio
@pytest.mark.parametrize("html_empty", [False, True])
async def test_empty_rss_records_html_fallback_without_changing_result(html_empty):
    nitter = MagicMock()
    nitter.fetch_tweets_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            SchedulerFetchResult(tweets=[], scanned_status_ids=[], complete=True),
        )
    )
    nitter.fetch_user_html.return_value = (
        "http://nitter.test",
        [] if html_empty else [_make_tweet("alice", "1001")],
    )
    runner = DummyRunner({"fetch_backend": "nitter"}, nitter)
    results = await runner._fetch_group_users(_blogger_group(["alice"]), 10, False, {})
    assert results[0].error is None
    assert bool(results[0].tweets) != html_empty
    assert results[0].host_attempts == [
        "单账号RSS=无推文",
        "HTML=无推文" if html_empty else "HTML=成功",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "users", "failed_users", "use_merged", "expected_single_calls"),
    [
        pytest.param("mix", ["alice", "bob"], {"bob"}, False, 1, id="single-tail-fail"),
        pytest.param(
            "mix", ["alice", "bob", "carol"], {"alice"}, False, 1, id="first-fail"
        ),
        pytest.param(
            "mix",
            ["alice", "bob", "carol"],
            {"alice", "bob"},
            True,
            0,
            id="first-two-merged",
        ),
        pytest.param(
            "mix", ["alice", "bob", "carol"], {"bob"}, False, 1, id="middle-fail"
        ),
        pytest.param("fx", ["alice", "bob"], {"alice"}, False, 0, id="fx-first-fail"),
    ],
)
async def test_multi_blogger_partial_failure_preserves_order_and_indices(
    backend, users, failed_users, use_merged, expected_single_calls
):
    mock_nitter = MagicMock()
    mock_nitter.fetch_merged_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            {
                name: SchedulerFetchResult(
                    tweets=[_make_tweet(name, "1001")],
                    scanned_status_ids=["1001"],
                    complete=True,
                )
                for name in failed_users
            },
        )
    )
    mock_nitter.fetch_tweets_for_scheduler = AsyncMock(
        side_effect=lambda username, *args, **kwargs: (
            "http://nitter.test",
            SchedulerFetchResult(
                tweets=[_make_tweet(username, "2001")],
                scanned_status_ids=["2001"],
                complete=True,
            ),
        )
    )

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"

    def fx_fetch(username, count=10, **kw):
        if username in failed_users:
            raise FxTwitterError("500 Server Error")
        return [_make_tweet(username, "3001")], None

    mock_fx.fetch_user_timeline = MagicMock(side_effect=fx_fetch)

    runner = DummyRunner({"fetch_backend": backend}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _blogger_group(users, filter_reposts=True),
        fetch_limit=10,
        skip_plain_text=False,
        scan_watermarks={},
    )

    assert [r.username for r in results] == users
    assert [r.index for r in results] == list(range(len(users)))
    assert mock_nitter.fetch_tweets_for_scheduler.call_count == expected_single_calls
    if use_merged:
        mock_nitter.fetch_merged_for_scheduler.assert_called_once()
    else:
        mock_nitter.fetch_merged_for_scheduler.assert_not_called()

    stage_label = "合并RSS=成功" if use_merged else "单账号RSS=成功"
    for r in results:
        if r.username not in failed_users:
            assert r.instance == "FxTwitter"
            assert r.host_attempts == ["FxTwitter=成功"]
            assert r.error is None
        elif backend == "fx":
            assert r.error is not None
        else:
            assert r.instance == "http://nitter.test"
            assert r.host_attempts == ["FxTwitter=失败: 500 Server Error", stage_label]


@pytest.mark.asyncio
async def test_multi_blogger_all_fail_falls_back_to_nitter():
    mock_nitter = MagicMock()
    mock_nitter.fetch_merged_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            {
                name: SchedulerFetchResult(
                    tweets=[_make_tweet(name, sid)],
                    scanned_status_ids=[sid],
                    complete=True,
                )
                for name, sid in (("alice", "1001"), ("bob", "2001"))
            },
        )
    )

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(
        side_effect=FxTwitterError("FX unavailable")
    )

    runner = DummyRunner({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _blogger_group(["alice", "bob"], filter_reposts=True),
        fetch_limit=10,
        skip_plain_text=False,
        scan_watermarks={},
    )

    assert mock_fx.fetch_user_timeline.call_count == 2
    mock_nitter.fetch_merged_for_scheduler.assert_called_once()
    assert set(mock_nitter.fetch_merged_for_scheduler.call_args[0][0]) == {
        "alice",
        "bob",
    }
    assert len(results) == 2
    assert all(r.instance == "http://nitter.test" for r in results)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [FxTwitterNotFoundError("Search 404"), FxTwitterError("Search 503")],
    ids=["404", "503"],
)
async def test_tag_search_mix_falls_back_to_nitter_html(error):
    mock_nitter = MagicMock()
    mock_nitter.search = MagicMock(
        return_value=("http://nitter-html.test", [_make_tweet("taguser", "9999")])
    )

    mock_fx = MagicMock()
    mock_fx.search_tweets = MagicMock(side_effect=error)

    runner = DummyRunner({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _tag_group(["#nsfw"]), fetch_limit=10, skip_plain_text=False, scan_watermarks={}
    )

    assert len(results) == 1
    mock_fx.search_tweets.assert_called_once()
    mock_nitter.search.assert_called_once()
    assert results[0].error is None
    assert results[0].instance == "http://nitter-html.test"


@pytest.mark.asyncio
async def test_tag_search_mix_fx_success_does_not_call_nitter():
    mock_nitter = MagicMock()
    mock_nitter.search = MagicMock()

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.search_tweets = MagicMock(
        return_value=([_make_tweet("news", "5555")], None)
    )

    runner = DummyRunner({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _tag_group(["#news"]), fetch_limit=10, skip_plain_text=False, scan_watermarks={}
    )

    assert len(results) == 1
    mock_fx.search_tweets.assert_called_once()
    mock_nitter.search.assert_not_called()
    assert results[0].instance == "FxTwitter"
    assert results[0].host_attempts == ["FxTwitter=成功"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_mode", ["mix", "fx", "nitter"])
async def test_list_subscription_always_uses_nitter_never_fx(backend_mode: str):
    mock_nitter = MagicMock()
    mock_nitter.fetch_list_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter-list.test",
            SchedulerFetchResult(
                tweets=[_make_tweet("listuser", "8888")],
                scanned_status_ids=["8888"],
                complete=True,
            ),
        )
    )

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock()
    mock_fx.search_tweets = MagicMock()

    runner = DummyRunner({"fetch_backend": backend_mode}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _list_group(["1234567890"]),
        fetch_limit=10,
        skip_plain_text=False,
        scan_watermarks={},
    )

    assert len(results) == 1
    mock_fx.fetch_user_timeline.assert_not_called()
    mock_fx.search_tweets.assert_not_called()
    mock_nitter.fetch_list_for_scheduler.assert_called_once()
    assert results[0].instance == "http://nitter-list.test"


@pytest.mark.asyncio
async def test_fetch_backend_nitter_mode_never_calls_fx():
    mock_nitter = MagicMock()
    mock_nitter.fetch_merged_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            {
                "alice": SchedulerFetchResult(
                    tweets=[_make_tweet("alice", "1001")],
                    scanned_status_ids=["1001"],
                    complete=True,
                )
            },
        )
    )
    mock_nitter.search = MagicMock(
        return_value=("http://nitter.test", [_make_tweet("t", "2001")])
    )

    mock_fx = MagicMock()
    runner = DummyRunner({"fetch_backend": "nitter"}, mock_nitter, mock_fx)

    await runner._fetch_group_users(_blogger_group(["alice", "bob"]), 10, False, {})
    mock_fx.fetch_user_timeline.assert_not_called()

    await runner._fetch_group_users(_tag_group(["#test"]), 10, False, {})
    mock_fx.search_tweets.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_backend_fx_mode_never_calls_nitter():
    mock_nitter = MagicMock()
    mock_nitter.fetch_merged_for_scheduler = AsyncMock()
    mock_nitter.fetch_tweets_for_scheduler = AsyncMock()
    mock_nitter.search = MagicMock()

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(side_effect=FxTwitterError("Timeline 500"))
    mock_fx.search_tweets = MagicMock(side_effect=FxTwitterNotFoundError("Search 404"))

    runner = DummyRunner({"fetch_backend": "fx"}, mock_nitter, mock_fx)

    b_results = await runner._fetch_group_users(
        _blogger_group(["alice", "bob"]), 10, False, {}
    )
    assert len(b_results) == 2
    mock_nitter.fetch_merged_for_scheduler.assert_not_called()
    mock_nitter.fetch_tweets_for_scheduler.assert_not_called()
    assert all(
        r.error is not None and "Timeline 500" in r.error.message for r in b_results
    )

    t_results = await runner._fetch_group_users(_tag_group(["#test"]), 10, False, {})
    assert len(t_results) == 1
    mock_nitter.search.assert_not_called()
    assert t_results[0].error is not None
    assert "Search 404" in t_results[0].error.message


@pytest.mark.asyncio
async def test_single_blogger_fetch_user_mix_fallback():
    mock_nitter = MagicMock()
    mock_nitter.fetch_tweets_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            SchedulerFetchResult(
                tweets=[_make_tweet("alice", "1001")],
                scanned_status_ids=["1001"],
                complete=True,
            ),
        )
    )

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(side_effect=FxTwitterError("Temporary 429"))

    runner = DummyRunner({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    result = await runner._fetch_group_user(
        _blogger_group(["alice"]),
        0,
        "alice",
        10,
        skip_plain_text=False,
        scan_watermark=None,
    )

    mock_fx.fetch_user_timeline.assert_called_once()
    mock_nitter.fetch_tweets_for_scheduler.assert_called_once()
    assert result.instance == "http://nitter.test"
    assert len(result.tweets) == 1


def test_fetch_backend_property():
    runner = DummyRunner({}, MagicMock())
    assert runner.fetch_backend == "mix"

    runner.config = {"fetch_backend": "NITTER"}
    assert runner.fetch_backend == "nitter"

    runner.config = {"fetch_backend": "  Fx  "}
    assert runner.fetch_backend == "fx"

    runner.config = {"fetch_backend": None}
    assert runner.fetch_backend == "mix"


def test_get_fxtwitter_client_resolution():
    mock_direct = MagicMock(spec=FxTwitterClient)
    runner = DummyRunner({}, MagicMock())
    runner.fxtwitter = mock_direct
    assert runner._get_fxtwitter_client() is mock_direct

    runner2 = DummyRunner({}, MagicMock())
    runner2.fxtwitter = None
    mock_owner_fx = MagicMock(spec=FxTwitterClient)
    runner2.owner = MagicMock()
    runner2.owner.fxtwitter = mock_owner_fx
    assert runner2._get_fxtwitter_client() is mock_owner_fx

    runner3 = DummyRunner({"fetch_backend": "mix"}, MagicMock())
    runner3.fxtwitter = None
    runner3.owner = None
    runner3.nitter = MagicMock()
    runner3.nitter.fxtwitter = None
    runner3.nitter.timeout = 18.0
    assert isinstance(runner3._get_fxtwitter_client(), FxTwitterClient)

    runner4 = DummyRunner({"fetch_backend": "nitter"}, MagicMock())
    runner4.fxtwitter = None
    runner4.owner = None
    runner4.nitter = MagicMock()
    runner4.nitter.fxtwitter = None
    assert runner4._get_fxtwitter_client() is None


@pytest.mark.asyncio
async def test_scheduler_fetch_passes_configured_html_max_pages():
    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(return_value=([], None))

    runner = DummyRunner(
        {"fetch_backend": "fx", "html_max_pages": 5}, MagicMock(), mock_fx
    )
    await runner._fetch_group_users(
        _blogger_group(["alice"]),
        fetch_limit=10,
        skip_plain_text=False,
        scan_watermarks={},
    )
    mock_fx.fetch_user_timeline.assert_called_once_with(
        "alice", count=10, skip_plain_text=False, filter_reposts=True, max_pages=5
    )
