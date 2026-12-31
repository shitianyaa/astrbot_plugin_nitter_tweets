"""抓取后端选择、回退与 FxTwitter 客户端行为。"""

from __future__ import annotations

import errno
import io
import json
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

import media_support
from command_handlers.maintenance import MaintenanceCommandMixin
from command_handlers.manual import ManualCommandMixin
from media_support import FxTwitterClient, NitterClient, routing
from media_support.client import SchedulerFetchResult
from media_support.fxtwitter_client import (
    DEFAULT_FXTWITTER_BASE_URL,
    FxTwitterError,
    FxTwitterNotFoundError,
)
from media_support.status_link import StatusLink
from media_support.status_resolve import _tweet_from_fx
from scheduler.config import SchedulerConfigReader
from scheduler.models import ScheduledCheckResult, SourceStatus, UserFetchResult
from scheduler.runner_fetch import SchedulerFetchMixin
from shared.observability import safe_block_log
from shared.utils import TweetItem

# 后端路由与客户端复用


@pytest.mark.parametrize(
    "raw, mode, fx, nitter",
    [
        (None, "mix", True, True),
        ("", "mix", True, True),
        ("  ", "mix", True, True),
        ("  MiX ", "mix", True, True),
        ("  FX ", "fx", True, False),
        (" NiTTeR ", "nitter", False, True),
    ],
)
def test_backend_modes(raw, mode, fx, nitter):
    config = {"basic": {"fetch_backend": raw}, "fetch_backend": "fx"}
    assert routing.resolve_fetch_backend(config) == mode
    assert routing.backend_uses_fx(raw) is fx
    assert routing.backend_uses_nitter(raw) is nitter
    assert routing.backend_supports_sensitive_filter(raw) is fx
    for host in (
        ManualCommandMixin(),
        MaintenanceCommandMixin(),
        SchedulerFetchMixin(),
    ):
        host.config = config
        assert host.fetch_backend == mode


def test_routing_exports():
    for name in (
        "resolve_fetch_backend",
        "backend_uses_fx",
        "backend_uses_nitter",
        "backend_supports_sensitive_filter",
        "resolve_fxtwitter_client",
    ):
        assert getattr(media_support, name) is getattr(routing, name)


def test_existing_clients_take_precedence_without_caching():
    direct, owner, nested = FxTwitterClient(), FxTwitterClient(), FxTwitterClient()
    host = SimpleNamespace(
        fxtwitter=direct,
        owner=SimpleNamespace(fxtwitter=owner),
        nitter=SimpleNamespace(fxtwitter=nested),
    )
    assert routing.resolve_fxtwitter_client(host, create_if_missing=False) is direct
    host.fxtwitter = None
    assert routing.resolve_fxtwitter_client(host, create_if_missing=False) is owner
    assert (
        routing.resolve_fxtwitter_client(host, source="manual", cache_on_host=True)
        is nested
    )
    assert host.fxtwitter is None
    host.owner = None
    assert routing.resolve_fxtwitter_client(host) is nested


def test_lazy_creation_needs_an_explicit_backend_or_real_client():
    host = SimpleNamespace(config={}, nitter=SimpleNamespace())
    assert routing.resolve_fetch_backend(host.config) == "mix"
    assert routing.resolve_fxtwitter_client(host) is None
    host.config["fetch_backend"] = "nitter"
    assert routing.resolve_fxtwitter_client(host) is None
    host.config["fetch_backend"] = "  MIX "
    assert routing.resolve_fxtwitter_client(host, create_if_missing=False) is None
    assert isinstance(routing.resolve_fxtwitter_client(host), FxTwitterClient)
    assert not hasattr(host, "fxtwitter")


@pytest.mark.parametrize(
    "backend, expected_timeout", [(None, 23), ("mix", 23), ("fx", 15)]
)
def test_client_timeout_proxy_and_cache(backend, expected_timeout):
    config = {
        "basic": {
            "fetch_backend": backend,
            "http_proxy_scope": "api",
            "http_proxy_url": "http://proxy.example:8080",
            "fxtwitter_base_url": "https://test.example/Key%2FAb/api/",
        }
    }
    nitter = NitterClient({})
    nitter.timeout = 23
    nitter.fxtwitter = None
    runner = SchedulerFetchMixin()
    runner.config, runner.nitter = config, nitter
    scheduled = runner._get_fxtwitter_client()
    assert scheduled.timeout == expected_timeout
    assert scheduled.proxy_url == config["basic"]["http_proxy_url"]
    assert runner._get_fxtwitter_client() is not scheduled

    manual = ManualCommandMixin()
    manual.config, manual.nitter = config, nitter
    client = manual._get_fxtwitter_client()
    assert client.timeout == 15
    assert client.proxy_url == scheduled.proxy_url
    assert client is manual.fxtwitter
    assert client.base_url == scheduled.base_url == "https://test.example/Key%2FAb/api"


# 后端切换与增量回退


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
        "tweet_groups": [
            {
                "group_id": "test_bloggers",
                "group_type": "blogger",
                "watch_users": users,
                "filter_reposts_enabled": filter_reposts,
            }
        ],
    }
    group = SchedulerConfigReader(config, context=None).schedule_groups()[0]
    group.send_user_interval = 0
    return group


def _list_group(list_ids: list[str]):
    config = {
        "tweet_groups": [
            {
                "group_id": "test_lists",
                "group_type": "list",
                "watch_lists": list_ids,
                "filter_reposts_enabled": True,
            }
        ],
    }
    group = SchedulerConfigReader(config, context=None).schedule_groups()[0]
    group.send_user_interval = 0
    return group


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

    runner = DummyRunner({"fetch_backend": backend_mode}, mock_nitter, mock_fx)
    results = await runner._fetch_group_users(
        _list_group(["1234567890"]),
        fetch_limit=10,
        skip_plain_text=False,
        scan_watermarks={},
    )

    assert len(results) == 1
    mock_fx.fetch_user_timeline.assert_not_called()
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

    mock_fx = MagicMock()
    runner = DummyRunner({"fetch_backend": "nitter"}, mock_nitter, mock_fx)

    await runner._fetch_group_users(_blogger_group(["alice", "bob"]), 10, False, {})
    mock_fx.fetch_user_timeline.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_backend_fx_mode_never_calls_nitter():
    mock_nitter = MagicMock()
    mock_nitter.fetch_merged_for_scheduler = AsyncMock()
    mock_nitter.fetch_tweets_for_scheduler = AsyncMock()

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(side_effect=FxTwitterError("Timeline 500"))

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
@pytest.mark.parametrize(
    "anchors,filter_reposts,expected_pages",
    [
        (["100", "99", "98"], True, 1),  # 过滤转推 99 后，100、98 仍同序
        (["100"], True, 5),
        (["98", "100"], True, 5),
        (["100", "99", "98"], False, 5),  # 同一水位，保留转推时不能早停
        ([], True, 5),
        (None, True, 5),
    ],
)
async def test_fx_scheduled_pagination_respects_watermark_and_page_budget(
    anchors, filter_reposts, expected_pages
):
    fx = FxTwitterClient()
    runner = DummyRunner({"fetch_backend": "fx", "html_max_pages": 5}, MagicMock(), fx)
    group = _blogger_group(["alice"], filter_reposts)
    rows = [
        {"id": "101", "text": "new"},
        {"id": "100", "text": "old"},
        {"id": "99", "text": "retweet", "is_retweet": True},
        {"id": "98", "text": "old"},
    ]
    pages = [{"results": rows, "cursor": str(i)} for i in range(4)] + [
        {"results": rows}
    ]
    with patch.object(fx, "_fetch_json", side_effect=pages) as fetch:
        (result,) = await runner._fetch_group_users(
            group, 20, False, {} if anchors is None else {"alice": anchors}
        )
    assert fetch.call_count == expected_pages
    assert result.error is None
    assert result.scanned_status_ids == (
        ["101", "100", "98"] if filter_reposts else ["101", "100", "99", "98"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "anchors,rows_per_page,expected_pages", [(["100"], 1, 15), ([], 40, 8)]
)
async def test_fx_incremental_budget_counts_raw_rows_even_when_filtered(
    anchors, rows_per_page, expected_pages
):
    fx = FxTwitterClient()
    runner = DummyRunner({"fetch_backend": "fx", "html_max_pages": 1}, MagicMock(), fx)
    pages = [
        {
            "results": [{"id": "101", "text": "new"}]
            + [{"id": "50", "text": "rt", "is_retweet": True}]
            * (min(rows_per_page, 300 - i * rows_per_page) - 1),
            "cursor": str(i),
        }
        for i in range(expected_pages)
    ]
    with patch.object(fx, "_fetch_json", side_effect=pages) as fetch:
        result = await runner._fetch_group_user(
            _blogger_group(["alice"]), 0, "alice", rows_per_page, False, anchors
        )
    assert fetch.call_count == expected_pages
    assert result.error and result.fetch_status == SourceStatus.INCOMPLETE


@pytest.mark.asyncio
async def test_fx_media_scan_preserves_fallback_budget_and_rejects_truncation():
    fx = FxTwitterClient("https://fx.example/api")
    runner = DummyRunner({"fetch_backend": "fx", "html_max_pages": 2}, MagicMock(), fx)
    group = _blogger_group(["alice"])
    photo = {"all": [{"type": "photo", "url": "https://pbs.twimg.com/p.jpg"}]}

    def page(*ids):
        return {
            "results": [{"id": str(i), "media": photo} for i in ids],
            "cursor": "more",
        }

    for responses, expected, status in [
        ([page(101, 100, 99)], 1, SourceStatus.SUCCESS),
        (
            [FxTwitterError("500", http_status=500), page(101, 100, 99), page(99, 98)],
            3,
            SourceStatus.INCOMPLETE,
        ),
        ([page(106, 105, 104, 103, 102, 101, 100, 99)], 1, SourceStatus.SUCCESS),
        ([page(106, 105, 104, 103, 102), page(101)], 2, SourceStatus.INCOMPLETE),
    ]:
        with patch.object(fx, "_fetch_json", side_effect=responses) as fetch:
            result = await runner._fetch_group_user(
                group, 0, "alice", 5, True, ["100", "99"]
            )
        assert fetch.call_count == expected
        assert result.fetch_status == status
        assert bool(result.error) == (status == SourceStatus.INCOMPLETE)
        if status == SourceStatus.SUCCESS:
            assert result.boundary_id == "100"
            assert result.scanned_status_ids == [
                row["id"] for row in responses[0]["results"]
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data,expected",
    [
        ({"results": []}, SourceStatus.EMPTY),
        ({"results": [{"id": "1", "text": "plain"}]}, SourceStatus.FILTERED_EMPTY),
        ({"results": [], "cursor": "next"}, SourceStatus.INCOMPLETE),
        ({"results": [None]}, SourceStatus.FAILED),
        ({"results": [{}]}, SourceStatus.FAILED),
        ({}, SourceStatus.FAILED),
    ],
)
async def test_fx_single_account_distinguishes_unusable_pages(data, expected):
    fx = FxTwitterClient()
    runner = DummyRunner({"fetch_backend": "fx"}, MagicMock(), fx)
    with patch.object(fx, "_fetch_json", return_value=data):
        result = await runner._fetch_group_user(
            _blogger_group(["alice"]), 0, "alice", 20, True, ["100"]
        )
    assert result.fetch_status == expected
    assert bool(result.error) == (
        expected in {SourceStatus.INCOMPLETE, SourceStatus.FAILED}
    )
    assert result.plain_text_filtered == int(expected == SourceStatus.FILTERED_EMPTY)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["fx", "mix"])
async def test_fx_outage_skips_only_unsent_accounts_then_resets(backend):
    users = [f"author{i}" for i in range(30)]
    group = _blogger_group(users)
    nitter = MagicMock()
    nitter.fetch_merged_for_scheduler = AsyncMock(
        return_value=(
            "http://nitter.test",
            {
                name: SchedulerFetchResult(
                    tweets=[_make_tweet(name, "100")],
                    scanned_status_ids=["100"],
                    complete=True,
                )
                for name in users
            },
        )
    )
    fx = FxTwitterClient()
    runner = DummyRunner({"fetch_backend": backend}, nitter, fx)
    with patch(
        "media_support.fxtwitter_client.safe_urlopen",
        side_effect=URLError(TimeoutError("https://private.test/secret")),
    ) as send:
        results = await runner._fetch_group_users(group, 20, False, {})
    assert 3 <= send.call_count <= 5
    assert [r.username for r in results] == users
    skipped = [r for r in results if r.host_attempts[0].startswith("FxTwitter=跳过")]
    assert len(skipped) == len(users) - send.call_count
    if backend == "fx":
        assert all(r.error for r in results)
        assert all(r.error.kind == "FxCircuitOpen" for r in skipped)
        nitter.fetch_merged_for_scheduler.assert_not_called()
    else:
        assert all(
            not r.error and r.host_attempts[-1] == "合并RSS=成功" for r in results
        )
    log = ScheduledCheckResult(
        reason="test",
        users=users,
        source_attempts={r.username: r.host_attempts for r in results},
        failed_users={r.username: r.error.message for r in results if r.error},
    ).format_structured_task_log()
    assert f"请求失败 {send.call_count} 个源，跳过 {len(skipped)} 个源" in log
    assert f"补查成功 {30 if backend == 'mix' else 0} 个源" in log
    assert "private.test" not in log
    with patch.object(fx, "_fetch_json", return_value={"results": []}) as fetch:
        recovered = await runner._fetch_group_users(group, 20, False, {})
    assert fetch.call_count == 30
    assert all(r.fetch_status == SourceStatus.EMPTY for r in recovered)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reset", [404, 200, URLError(OSError(errno.EINVAL, "invalid"))]
)
async def test_fx_outage_requires_consecutive_system_failures(monkeypatch, reset):
    # 固定完成顺序，单独验证错误分类和复位；真实并发由整组故障用例覆盖。
    monkeypatch.setattr("scheduler.fetch.FX_FETCH_CONCURRENCY", 1)
    responses = [
        _make_response(b"", status=503),
        _make_response(b"", status=429),
        _make_response(b'{"results":[]}', status=reset)
        if isinstance(reset, int)
        else reset,
        URLError(OSError(errno.ENETUNREACH, "network unreachable")),
        OSError(errno.EHOSTUNREACH, "host unreachable"),
        _make_response(b"", status=502),
        _make_response(b'{"results":[]}'),
    ]
    users = [f"author{i}" for i in range(len(responses))]
    runner = DummyRunner({"fetch_backend": "fx"}, MagicMock(), FxTwitterClient())
    with patch(
        "media_support.fxtwitter_client.safe_urlopen", side_effect=responses
    ) as send:
        results = await runner._fetch_group_users(_blogger_group(users), 20, False, {})
    assert send.call_count == 6
    assert results[-1].error.kind == "FxCircuitOpen"
    assert bool(results[2].error) == (reset != 200)


# FxTwitter 客户端


@pytest.mark.parametrize(
    "url",
    [
        "https://twitter.com/author/status/20?s=1",
        "http://fx:8787/key/api/author/status/20",
    ],
)
def test_fx_timeline_and_status_preserve_quote_and_reposter(url):
    payload = {
        "id": "20",
        "url": url,
        "author": {"screen_name": "author"},
        "text": "",
        "reposted_by": {"screen_name": "reader"},
        "quote": {
            "id": "18",
            "author": {"screen_name": "quoted"},
            "text": "Quoted text",
            "media": {"photos": [{"url": "https://pbs.twimg.com/media/quoted.jpg"}]},
        },
    }
    link = StatusLink("reader", "21", "https://x.com/reader/status/21")
    for tweet in (
        FxTwitterClient()._tweet_from_payload(payload),
        _tweet_from_fx(link, {"tweet": payload}),
    ):
        assert tweet is not None
        assert tweet.is_retweet and tweet.reposted_by == "reader"
        assert tweet.link == tweet.x_url == "https://x.com/author/status/20"
        assert not tweet.media
        assert tweet.quote is not None
        assert tweet.quote.username == "quoted"
        assert tweet.quote.text == "Quoted text"
        assert tweet.quote.url == "https://x.com/quoted/status/18"


def _make_response(data: bytes, status: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.geturl = MagicMock(return_value="https://api.fxtwitter.com/test")
    bio = io.BytesIO(data)
    resp.read = bio.read
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


class TestFxTwitterClientRoutesAndGuards:
    @pytest.mark.parametrize("wrapped", [False, True])
    @pytest.mark.parametrize(
        ("marker", "expected"),
        [
            (True, True),
            (False, False),
            (None, None),
            ("true", None),
            ("false", None),
            (1, None),
        ],
    )
    def test_sensitive_marker_requires_boolean(self, wrapped, marker, expected):
        payload = {"id": "123", "text": "hello", "author": {"screen_name": "user"}}
        if marker is not None:
            payload["possibly_sensitive"] = marker
        tweet = FxTwitterClient()._tweet_from_payload(
            {"tweet": payload} if wrapped else payload
        )
        assert tweet is not None
        assert tweet.possibly_sensitive is expected

    def test_default_base_url(self):
        client = FxTwitterClient()
        assert client.base_url == DEFAULT_FXTWITTER_BASE_URL

    @pytest.mark.parametrize("http_error", [True, False])
    def test_self_hosted_media_500_uses_same_site_and_filters(
        self, monkeypatch, http_error
    ):
        base = "https://edge.example/Key%2FAb/api"
        client = FxTwitterClient(base + "/")
        urls = []
        photo = {"all": [{"type": "photo", "url": "https://pbs.twimg.com/p.jpg"}]}
        data = {
            "results": [
                {"id": "1", "text": "plain"},
                {"id": "2", "quote": {"text": "quoted", "media": photo}},
                {"id": "3", "media": photo, "reposted_by": {"screen_name": "reader"}},
                {"id": "4", "media": photo, "possibly_sensitive": True},
            ],
            "cursor": "more",
        }

        def open_url(req, **kwargs):
            urls.append(req.full_url)
            if len(urls) == 1:
                if http_error:
                    raise HTTPError(req.full_url, 500, "private", {}, None)
                return _make_response(b"", 500)
            return _make_response(json.dumps(data).encode())

        monkeypatch.setattr("media_support.fxtwitter_client.safe_urlopen", open_url)
        tweets, cursor = client.fetch_user_timeline(
            "u", count=1, media_filter="image", max_pages=1
        )
        assert [t.status_id for t in tweets] == ["4"]
        assert tweets[0].possibly_sensitive and cursor is None
        assert urls == [
            f"{base}/2/profile/u/{endpoint}?count=20"
            for endpoint in ("media", "statuses")
        ]
        client.fetch_user_timeline("u", count=1, skip_plain_text=True)
        assert urls[-1] == urls[0]

    @pytest.mark.parametrize(
        ("base", "cursor", "error", "expected"),
        [
            ("https://API.FXTWITTER.COM./", None, 500, 1),
            ("http://fx/api", "resume", 500, 1),
            ("http://fx/api", None, 503, 1),
            ("http://fx/api", None, 200, 1),
            ("http://fx/api", None, 500, 2),
        ],
    )
    def test_media_http_failure_boundaries(
        self, monkeypatch, base, cursor, error, expected
    ):
        private = b'{"code":500,"message":"private site path"}'
        request = MagicMock(side_effect=lambda *a, **kw: _make_response(private, error))
        monkeypatch.setattr("media_support.fxtwitter_client.safe_urlopen", request)
        with pytest.raises(FxTwitterError) as raised:
            FxTwitterClient(base).fetch_user_timeline(
                "u", cursor=cursor, skip_plain_text=True
            )
        assert raised.value.http_status == (error if error != 200 else None)
        assert "private" not in str(raised.value)
        assert request.call_count == expected

    def test_only_first_page_can_switch_and_only_manual_can_accept_partial_media(self):
        client = FxTwitterClient("http://fx/api")
        failure = FxTwitterError("HTTP 500", http_status=500)
        plain = {"id": "1", "text": "plain"}
        media = {
            "id": "2",
            "media": {"all": [{"type": "photo", "url": "https://pbs.twimg.com/2.jpg"}]},
        }
        first = {"results": [plain], "cursor": "more"}
        with patch.object(client, "_fetch_json", side_effect=[first, failure]) as fetch:
            with pytest.raises(FxTwitterError, match="500"):
                client.fetch_user_timeline("u", skip_plain_text=True)
            assert fetch.call_count == 2 and "/media?" in fetch.call_args.args[0]

        def check_fallback(*pages, manual=False, max_pages=2, expected_ids=None):
            with patch.object(
                client, "_fetch_json", side_effect=[failure, *pages]
            ) as fetch:
                options = dict(
                    count=2,
                    skip_plain_text=True,
                    max_pages=max_pages,
                    allow_partial_fallback=manual,
                )
                if expected_ids is None:
                    with pytest.raises(FxTwitterError, match="扫描未完整"):
                        client.fetch_user_timeline("u", **options)
                else:
                    tweets, cursor = client.fetch_user_timeline("u", **options)
                    assert [t.status_id for t in tweets] == expected_ids
                    assert cursor is None
            assert fetch.call_count == 1 + len(pages)
            assert "/statuses?" in fetch.call_args.args[0]
            if len(pages) > 1:
                assert "cursor=more" in fetch.call_args.args[0]

        # 重复媒体只能算一次，部分结果仅供手动查询。
        partial = {"results": [media, media], "cursor": "next"}
        check_fallback(first, partial)
        check_fallback(first, partial, manual=True, expected_ids=["2"])

        # 手动查询零命中时，区分页数耗尽和游标停滞（仍剩一页预算）。
        check_fallback(first, {"results": [plain], "cursor": "next"}, manual=True)
        check_fallback(first, first, manual=True, max_pages=3)
        check_fallback(
            {"results": [], "cursor": "more"}, {"results": [], "cursor": "next"}
        )
        check_fallback(first, {"results": [plain]}, expected_ids=[])
        check_fallback({"results": []}, manual=True, expected_ids=[])

    def test_invalid_base_url_never_sends_timeline_request(self, monkeypatch):
        request = MagicMock()
        monkeypatch.setattr("media_support.fxtwitter_client.safe_urlopen", request)
        for raw in (None, "/", "https://example.com/api#fragment"):
            client = FxTwitterClient.from_config({"basic": {"fxtwitter_base_url": raw}})
            with pytest.raises(FxTwitterError, match="fxtwitter_base_url"):
                client.fetch_user_timeline("u")
        request.assert_not_called()

    def test_user_timeline_routing_plain_reposts_true(self, monkeypatch):
        """skip_plain_text=False, filter_reposts=True -> calls /statuses, filters retweets."""
        client = FxTwitterClient()
        requested_urls: list[str] = []

        sample_data = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "1",
                    "text": "Hello world",
                    "url": "https://x.com/user/status/1",
                    "created_at": "Wed Oct 10 20:19:24 +0000 2018",
                    "reposted_by": {"screen_name": "user"},  # is_retweet = True
                },
                {
                    "type": "status",
                    "id": "2",
                    "text": "Original tweet",
                    "url": "https://x.com/user/status/2",
                    "created_at": "Wed Oct 10 20:20:24 +0000 2018",
                },
            ],
            "cursor": {"top": "cur_top", "bottom": "cur_bottom"},
        }

        def mock_fetch_json(url: str, **kwargs) -> dict[str, Any]:
            requested_urls.append(url)
            return sample_data

        monkeypatch.setattr(client, "_fetch_json", mock_fetch_json)

        tweets, next_cursor = client.fetch_user_timeline(
            "@user", count=1, skip_plain_text=False, filter_reposts=True
        )

        assert len(requested_urls) == 1
        assert "/2/profile/user/statuses" in requested_urls[0]
        assert "count=1" in requested_urls[0]
        assert next_cursor == "cur_bottom"
        assert len(tweets) == 1
        assert tweets[0].status_id == "2"
        assert tweets[0].is_retweet is False

    def test_user_timeline_routing_plain_reposts_false(self, monkeypatch):
        """skip_plain_text=False, filter_reposts=False -> calls /statuses, keeps retweets."""
        client = FxTwitterClient()
        requested_urls: list[str] = []

        sample_data = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "1",
                    "text": "Hello retweet",
                    "url": "https://x.com/author/status/1",
                    "created_at": "Wed Oct 10 20:19:24 +0000 2018",
                    "reposted_by": {"screen_name": "user"},
                },
                {
                    "type": "status",
                    "id": "2",
                    "text": "Original tweet",
                    "url": "https://x.com/user/status/2",
                    "created_at": "Wed Oct 10 20:20:24 +0000 2018",
                },
            ],
        }

        def mock_fetch_json(url: str, **kwargs) -> dict[str, Any]:
            requested_urls.append(url)
            return sample_data

        monkeypatch.setattr(client, "_fetch_json", mock_fetch_json)

        tweets, next_cursor = client.fetch_user_timeline(
            "user", count=10, skip_plain_text=False, filter_reposts=False
        )

        assert "/2/profile/user/statuses" in requested_urls[0]
        assert len(tweets) == 2
        assert tweets[0].is_retweet is True
        assert tweets[1].is_retweet is False

    def test_user_timeline_routing_media_reposts_true(self, monkeypatch):
        """skip_plain_text=True, filter_reposts=True -> calls /media."""
        client = FxTwitterClient()
        requested_urls: list[str] = []

        sample_data = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "1",
                    "text": "Photo tweet",
                    "url": "https://x.com/user/status/1",
                    "media": {
                        "all": [{"type": "photo", "url": "https://pbs.twimg.com/m.jpg"}]
                    },
                }
            ],
        }

        def mock_fetch_json(url: str, **kwargs) -> dict[str, Any]:
            requested_urls.append(url)
            return sample_data

        monkeypatch.setattr(client, "_fetch_json", mock_fetch_json)

        tweets, _ = client.fetch_user_timeline(
            "user", count=10, skip_plain_text=True, filter_reposts=True
        )

        assert len(requested_urls) == 1
        assert "/2/profile/user/media" in requested_urls[0]
        assert len(tweets) == 1
        assert len(tweets[0].media) == 1

    def test_user_timeline_retweet_guard_skip_plain_reposts_false(self, monkeypatch):
        """RETWEET GUARD: skip_plain_text=True, filter_reposts=False.

        MUST call /statuses (NOT /media) and filter plain text locally, so that
        retweets containing media are preserved!
        """
        client = FxTwitterClient()
        requested_urls: list[str] = []

        sample_data = {
            "code": 200,
            "results": [
                # 1. Plain text tweet (should be filtered out by skip_plain_text)
                {
                    "type": "status",
                    "id": "1",
                    "text": "Plain text tweet",
                    "url": "https://x.com/user/status/1",
                },
                # 2. Retweet with media (MUST be kept!)
                {
                    "type": "status",
                    "id": "2",
                    "text": "Retweet with media",
                    "url": "https://x.com/artist/status/2",
                    "reposted_by": {"screen_name": "user"},
                    "media": {
                        "all": [
                            {"type": "photo", "url": "https://pbs.twimg.com/art.jpg"}
                        ]
                    },
                },
                # 3. Plain text retweet (filtered out by skip_plain_text)
                {
                    "type": "status",
                    "id": "3",
                    "text": "Plain text retweet",
                    "url": "https://x.com/other/status/3",
                    "reposted_by": {"screen_name": "user"},
                },
                # 4. Own tweet with media (kept)
                {
                    "type": "status",
                    "id": "4",
                    "text": "Own photo",
                    "url": "https://x.com/user/status/4",
                    "media": {
                        "all": [
                            {"type": "photo", "url": "https://pbs.twimg.com/own.jpg"}
                        ]
                    },
                },
            ],
        }

        def mock_fetch_json(url: str, **kwargs) -> dict[str, Any]:
            requested_urls.append(url)
            return sample_data

        monkeypatch.setattr(client, "_fetch_json", mock_fetch_json)

        tweets, _ = client.fetch_user_timeline(
            "user", count=10, skip_plain_text=True, filter_reposts=False
        )

        assert len(requested_urls) == 1
        # Crucial: verify it routed to /statuses and NOT /media!
        assert "/2/profile/user/statuses" in requested_urls[0]
        assert "/2/profile/user/media" not in requested_urls[0]

        # Plain text tweets (id 1 and 3) must be filtered out locally
        assert len(tweets) == 2
        status_ids = [t.status_id for t in tweets]
        assert status_ids == ["2", "4"]

        # Tweet 2 is a retweet with media that was preserved
        assert tweets[0].is_retweet is True
        assert len(tweets[0].media) == 1
        assert tweets[0].media[0].url == "https://pbs.twimg.com/art.jpg"

        # Tweet 4 is an original tweet with media
        assert tweets[1].is_retweet is False
        assert len(tweets[1].media) == 1

    def test_user_timeline_empty_username(self):
        client = FxTwitterClient()
        tweets, cursor = client.fetch_user_timeline("", count=10)
        assert tweets == []
        assert cursor is None

    def test_user_timeline_with_cursor(self, monkeypatch):
        client = FxTwitterClient()
        requested_urls: list[str] = []

        def mock_fetch_json(url: str, **kwargs) -> dict[str, Any]:
            requested_urls.append(url)
            return {"code": 200, "results": []}

        monkeypatch.setattr(client, "_fetch_json", mock_fetch_json)
        client.fetch_user_timeline("user", cursor="cur_xyz")
        assert "cursor=cur_xyz" in requested_urls[0]

    def test_user_timeline_pagination_skip_plain_text(self, monkeypatch):
        """skip_plain_text=True: overfetches (count=20) and follows cursor when accumulated < count."""
        client = FxTwitterClient()
        requested_urls: list[str] = []

        page1_data = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "1",
                    "text": "Photo 1",
                    "url": "https://x.com/user/status/1",
                    "media": {
                        "all": [{"type": "photo", "url": "https://pbs.twimg.com/1.jpg"}]
                    },
                }
            ],
            "cursor": {"bottom": "cursor_p2"},
        }
        page2_data = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "2",
                    "text": "Photo 2",
                    "url": "https://x.com/user/status/2",
                    "media": {
                        "all": [{"type": "photo", "url": "https://pbs.twimg.com/2.jpg"}]
                    },
                }
            ],
            "cursor": {"bottom": "cursor_p3"},
        }

        def mock_fetch_json(url: str, **kwargs) -> dict[str, Any]:
            requested_urls.append(url)
            if "cursor=cursor_p2" in url:
                return page2_data
            return page1_data

        monkeypatch.setattr(client, "_fetch_json", mock_fetch_json)

        tweets, next_cursor = client.fetch_user_timeline(
            "user", count=2, skip_plain_text=True, filter_reposts=True
        )

        assert len(requested_urls) == 2
        assert "count=20" in requested_urls[0]
        assert "/2/profile/user/media" in requested_urls[0]
        assert "cursor=cursor_p2" in requested_urls[1]
        assert next_cursor == "cursor_p3"
        assert len(tweets) == 2
        assert [t.status_id for t in tweets] == ["1", "2"]

    def test_user_timeline_pagination_stops_at_max_pages(self, monkeypatch):
        """Pagination terminates after max_pages even if accumulated < count."""
        client = FxTwitterClient()
        requested_urls: list[str] = []

        page_counter = 0

        def mock_fetch_json(url: str, **kwargs) -> dict[str, Any]:
            nonlocal page_counter
            page_counter += 1
            requested_urls.append(url)
            return {
                "code": 200,
                "results": [
                    {
                        "type": "status",
                        "id": str(page_counter),
                        "text": f"Photo {page_counter}",
                        "url": f"https://x.com/user/status/{page_counter}",
                        "media": {
                            "all": [
                                {
                                    "type": "photo",
                                    "url": f"https://pbs.twimg.com/{page_counter}.jpg",
                                }
                            ]
                        },
                    }
                ],
                "cursor": {"bottom": f"cursor_p{page_counter + 1}"},
            }

        monkeypatch.setattr(client, "_fetch_json", mock_fetch_json)

        tweets, next_cursor = client.fetch_user_timeline(
            "user", count=10, skip_plain_text=True, filter_reposts=True, max_pages=2
        )

        assert len(requested_urls) == 2
        assert len(tweets) == 2
        assert next_cursor == "cursor_p3"

    def test_user_timeline_media_filter_video_and_image(self, monkeypatch):
        """media_filter='video' only keeps video tweets; media_filter='image' only keeps image tweets."""
        client = FxTwitterClient()
        data = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "1",
                    "text": "Photo tweet",
                    "url": "https://x.com/u/status/1",
                    "media": {
                        "all": [{"type": "photo", "url": "https://pbs.twimg.com/1.jpg"}]
                    },
                },
                {
                    "type": "status",
                    "id": "2",
                    "text": "Video tweet",
                    "url": "https://x.com/u/status/2",
                    "media": {
                        "all": [
                            {"type": "video", "url": "https://video.twimg.com/2.mp4"}
                        ]
                    },
                },
            ],
            "cursor": {"bottom": "cur_same"},
        }
        monkeypatch.setattr(client, "_fetch_json", lambda url, **kw: data)

        videos, _ = client.fetch_user_timeline(
            "u", count=5, cursor="cur_same", media_filter="video"
        )
        assert len(videos) == 1
        assert videos[0].status_id == "2"

        images, _ = client.fetch_user_timeline(
            "u", count=5, cursor="cur_same", media_filter="image"
        )
        assert len(images) == 1
        assert images[0].status_id == "1"

    def test_user_timeline_stalled_cursor_returns_none_next_cursor(self, monkeypatch):
        client = FxTwitterClient()
        data = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "1",
                    "text": "Hi",
                    "url": "https://x.com/u/status/1",
                }
            ],
            "cursor": {"bottom": "cur_same"},
        }
        monkeypatch.setattr(client, "_fetch_json", lambda url, **kw: data)
        tweets, next_cursor = client.fetch_user_timeline(
            "u", count=10, cursor="cur_same"
        )
        assert len(tweets) == 1
        assert next_cursor is None


class TestFxTwitterClientFetchJson:
    def test_fetch_json_http_404(self, monkeypatch):
        client = FxTwitterClient()

        def mock_safe_urlopen(req, timeout, *, proxy_url=None):
            raise HTTPError(
                req.full_url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b"")
            )

        monkeypatch.setattr(
            "media_support.fxtwitter_client.safe_urlopen", mock_safe_urlopen
        )

        with pytest.raises(FxTwitterNotFoundError) as exc_info:
            client._fetch_json("https://api.fxtwitter.com/2/profile/u/statuses")
        assert "404" in str(exc_info.value)

    def test_fetch_json_payload_code_404(self, monkeypatch):
        client = FxTwitterClient()
        resp = _make_response(b'{"code": 404, "message": "Not Found"}', status=200)

        monkeypatch.setattr(
            "media_support.fxtwitter_client.safe_urlopen",
            lambda req, timeout, *, proxy_url=None: resp,
        )

        with pytest.raises(FxTwitterNotFoundError) as exc_info:
            client._fetch_json("https://api.fxtwitter.com/2/profile/u/statuses")
        assert "404" in str(exc_info.value)

    def test_fetch_json_other_http_error(self, monkeypatch):
        client = FxTwitterClient()

        def mock_safe_urlopen(req, timeout, *, proxy_url=None):
            raise HTTPError(
                req.full_url,
                500,
                "Internal Server Error",
                hdrs=None,
                fp=io.BytesIO(b""),
            )

        monkeypatch.setattr(
            "media_support.fxtwitter_client.safe_urlopen", mock_safe_urlopen
        )

        with pytest.raises(FxTwitterError) as exc_info:
            client._fetch_json("https://api.fxtwitter.com/2/profile/u/statuses")
        assert "500" in str(exc_info.value)

    def test_fetch_json_invalid_json(self, monkeypatch):
        client = FxTwitterClient()
        resp = _make_response(b"not a json", status=200)
        monkeypatch.setattr(
            "media_support.fxtwitter_client.safe_urlopen",
            lambda req, timeout, *, proxy_url=None: resp,
        )

        with pytest.raises(FxTwitterError) as exc_info:
            client._fetch_json("https://api.fxtwitter.com/2/profile/u/statuses")
        assert "json" in str(exc_info.value).lower()
