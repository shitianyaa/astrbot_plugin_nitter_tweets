"""HTML 时间线解析与实例轮换。"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from command_handlers.manual import ManualCommandMixin
from media_support.client import NitterClient, TransientFetchError
from media_support.host_score import (
    DEFAULT_SCORE,
    FAILURE_FACTOR,
    MAX_SCORE,
    MIN_SCORE,
    SUCCESS_DELTA,
    HostScoreBook,
)
from media_support.html_backend.http_session import HttpSession
from media_support.html_backend.logging_util import QuietHtmlLog
from media_support.html_backend.modes import classify_page
from media_support.html_backend.parser import parse_timeline_html
from media_support.html_backend.pool import HtmlNitterPool, PoolConfig
from media_support.html_backend.service import HtmlBackendConfig, HtmlNitterService
from media_support.network import SafeRedirectHandler, UnsafeUrlError, validate_http_url
from media_support.nitter import NitterService
from shared.utils import TweetItem, TweetMedia


def test_parse_timeline_html_minimal_fixture():
    html = """
    <div class="timeline-item">
      <a href="/nasa/status/1234567890">link</a>
      <div class="tweet-content media-body">Hello world</div>
      <span class="tweet-date"><a title="Jul 23, 2026">date</a></span>
      <div class="attachments">
        <a class="still-image" href="https://pbs.twimg.com/media/ABC?name=small"></a>
      </div>
    </div>
    """
    page = parse_timeline_html(html, "https://nitter.example")
    assert page.raw_item_count == 1
    assert len(page.tweets) == 1
    tweet = page.tweets[0]
    assert tweet.status_id == "1234567890"
    assert tweet.username == "nasa"
    assert tweet.link == "https://x.com/nasa/status/1234567890"
    assert "Hello world" in tweet.text
    assert tweet.media and tweet.media[0].is_image
    assert "name=orig" in tweet.media[0].url


def test_parse_timeline_html_keeps_full_body_links():
    html = """<div class="timeline-item">
      <a href="/nasa/status/123">link</a>
      <div class="tweet-content">See <a href="https://github.com/example/project/issues/42?x=1&amp;y=2">github.com/example/project/…</a>.
      <a href="https://nitter.net/someone/status/99">nitter.net/someone/status/99</a>
      <a href="https://nitter.example/nasa">@nasa</a></div>
    </div>"""

    page = parse_timeline_html(html, "https://nitter.example")

    assert page.tweets[0].text == (
        "See https://github.com/example/project/issues/42?x=1&y=2.\n"
        "      https://nitter.net/someone/status/99\n"
        "      @nasa"
    )


def test_parse_timeline_html_media_only_body_does_not_leak_page_chrome():
    html = """
    <div class="timeline-item">
      <div class="tweet-body">
        <div class="fullname">Yurei Display Name</div>
        <a class="username">@yureiyks</a>
        <div class="attachments">
          <a class="hls-button">启用 HLS 播放</a>
          <video src="/video/2082364407330341030.mp4"></video>
        </div>
      </div>
      <a href="/yureiyks/status/2082364407330341030">status</a>
    </div>
    """

    page = parse_timeline_html(html, "https://nitter.example")

    assert len(page.tweets) == 1
    tweet = page.tweets[0]
    assert tweet.text == "(无正文)"
    assert [(media.kind, media.url) for media in tweet.media] == [
        ("video", "https://nitter.example/video/2082364407330341030.mp4")
    ]


def test_parse_timeline_html_text_photo_status_keeps_body_and_media():
    html = """
    <div class="timeline-item">
      <div class="tweet-body">
        <div class="tweet-content media-body">狼群之名终将响彻大地！</div>
        <div class="attachments">
          <a class="still-image" href="/pic/orig/media%2FHOOD.jpg"></a>
        </div>
      </div>
      <span class="tweet-date"><a title="Jul 28, 2026 · 11:54 AM UTC">date</a></span>
      <a href="/Yodachipoi/status/2082072289068351718">status</a>
    </div>
    """

    page = parse_timeline_html(html, "https://nitter.example")

    assert len(page.tweets) == 1
    tweet = page.tweets[0]
    assert tweet.text == "狼群之名终将响彻大地！"
    assert [(media.kind, media.url) for media in tweet.media] == [
        ("image", "https://nitter.example/pic/orig/media%2FHOOD.jpg")
    ]


def test_html_service_has_one_shared_instance_pool():
    service = HtmlNitterService(
        HtmlBackendConfig(instances=["https://a.example", "https://b.example"])
    )
    assert service.pool.instances == ["https://a.example", "https://b.example"]
    assert service.pool.limiter is service.limiter
    assert service.pool.session is service.session


def test_html_fetch_user_always_uses_the_shared_pool():
    service = HtmlNitterService(HtmlBackendConfig(instances=["https://a.example"]))
    service.pool.fetch_user = MagicMock(return_value=("https://a.example", []))
    assert service.fetch_user("testuser", limit=5) == ("https://a.example", [])
    service.pool.fetch_user.assert_called_once_with(
        "testuser", 5, instance=None, filter_reposts=None, anchor_ids=None
    )


def test_unified_user_fetch_returns_rss_without_html_request():
    service = NitterService({"instances": ["https://a.example"]})
    tweet = TweetItem(text="tweet", link="https://x.com/test/status/1", published="")
    service.fetch_tweets = AsyncMock(return_value=("https://a.example", [tweet]))
    service.fetch_user_html = MagicMock(side_effect=AssertionError("unexpected HTML"))
    assert asyncio.run(service.fetch_user("testuser", 5)) == (
        "https://a.example",
        [tweet],
    )


def test_unified_user_fetch_falls_back_to_html_automatically():
    service = NitterService({"instances": ["https://a.example"]})
    tweet = TweetItem(text="tweet", link="https://x.com/test/status/2", published="")
    service.fetch_tweets = AsyncMock(return_value=("https://a.example", []))
    service.fetch_user_html = MagicMock(return_value=("https://a.example", [tweet]))
    assert asyncio.run(service.fetch_user("testuser", 5)) == (
        "https://a.example",
        [tweet],
    )
    service.fetch_user_html.assert_called_once_with("testuser", 5, filter_reposts=None)


def test_nitter_service_fetch_user_skip_plain_text_html_fallback():
    """Verify NitterService.fetch_user filters non-media tweets when falling back to HTML."""
    service = NitterService({"instances": ["https://nitter.test"]})
    service.fetch_tweets = AsyncMock(return_value=("https://nitter.test", []))
    plain_tweet = TweetItem(
        text="plain", link="https://x.com/testuser/status/1", published=""
    )
    media_tweet = TweetItem(
        text="media tweet",
        link="https://x.com/testuser/status/2",
        published="",
        media=[TweetMedia(kind="image", url="https://img.test/pic.jpg")],
    )
    service.fetch_user_html = MagicMock(
        return_value=("https://nitter.test", [plain_tweet, media_tweet])
    )

    _used, tweets = asyncio.run(service.fetch_user("testuser", 5, skip_plain_text=True))
    assert len(tweets) == 1
    assert tweets[0].status_id == "2"
    service.fetch_tweets.assert_called_once_with(
        "testuser", 5, skip_plain_text=True, filter_reposts=None
    )


# 时间线与异常页面识别


@pytest.mark.parametrize(
    "body,expected",
    [
        (b'<div class="timeline-item"><div class="tweet-content">ok</div></div>', "ok"),
        (b'<div class="timeline">No items found</div>', "ok"),
        (b'<div class="error-panel">User not found</div>', "error"),
        (
            b'<div class="timeline"></div><div class="error-panel">blocked</div>',
            "error",
        ),
        (b"unexpected page", "other"),
    ],
    ids=[
        "timeline",
        "empty-timeline",
        "error-panel",
        "error-overrides-timeline",
        "unknown",
    ],
)
def test_classify_page_body(body, expected):
    assert classify_page(b"<html><body>" + body + b"</body></html>") == expected


@pytest.mark.parametrize("title", [b"Login - Nitter", b"Maintenance", b"Access Denied"])
def test_classify_page_rejects_error_title(title):
    assert (
        classify_page(b"<html><head><title>" + title + b"</title></head></html>")
        == "error"
    )


def test_classify_page_marks_blank_body_as_empty():
    assert classify_page(b"  ") == "empty"


def test_tweet_text_with_error_phrases_stays_ok():
    """通用英文短语出现在推文正文里完全正常，不能据此判定实例故障。"""
    for phrase in (
        b"Access Denied",
        b"just a moment",
        b"this site is under maintenance",
        b"service unavailable",
    ):
        html = (
            b'<html><body><div class="timeline">'
            b'<div class="timeline-item"><div class="tweet-content">'
            + phrase
            + b" happens when the API key expires</div></div>"
            b"</div></body></html>"
        )
        assert classify_page(html) == "ok", phrase


def test_cloudflare_beacon_does_not_fail_a_healthy_page():
    """CF 会往正常 200 响应里注入 beacon 脚本；这不是挑战页。

    仅支持自建实例后不再检测第三方挑战页，真实时间线内容说了算。
    """
    html = (
        b"<!DOCTYPE html><html><body>"
        b'<div class="timeline-item"><div class="tweet-content">normal</div></div>'
        b'<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
        b"</body></html>"
    )
    assert classify_page(html) == "ok"


def test_cloudflare_interstitial_without_timeline_is_not_ok():
    """挑战页没有时间线内容，仍然不会被当作可用页面。"""
    html = (
        b"<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
        b'<body><script src="/cdn-cgi/challenge-platform/x.js"></script></body></html>'
    )
    assert classify_page(html) in {"error", "other"}


# 日志分级


def test_process_goes_to_debug_and_session_load_is_suppressed():
    main, debug = [], []
    log = QuietHtmlLog(main.append, debug_emit=debug.append)
    log("session load nitter.example keys=['a']")
    processes = [
        "user try 1/2 user=nasa",
        "list try 1/2 list_id=123",
        "user empty, rotate next (1/3)",
        "defer cooling remain=30s",
        "defer cooling remain=10s",
        "list global retry 1/2: all cooling",
    ]
    for text in processes:
        log(text)
    assert main == []
    assert debug == processes


def test_attempt_failures_go_to_debug_and_rotation_summaries_stay_visible():
    main, debug = [], []
    log = QuietHtmlLog(main.append, debug_emit=debug.append)
    messages = [
        "list fail, rotate next (1/2): HTTP 503",
        "list ok after rotate tried=2/2",
        "list empty after rotate hosts=2",
        "punish host http=429 cooldown=30s",
        "list fail, rotate next (2/2): invalid page",
    ]
    for text in messages:
        log(text)
    assert main == messages[1:4]
    assert debug == [messages[0], messages[4]]


def test_custom_single_callback_keeps_process_without_new_protocol():
    messages = []
    log = QuietHtmlLog(messages.append)
    log("session load host keys=[]")
    log("user try 1/2 user=nasa")
    log("defer cooling remain=5s")
    assert messages == ["user try 1/2 user=nasa", "defer cooling remain=5s"]


def test_service_wraps_callbacks_and_keeps_both_routes():
    from media_support.html_backend.service import HtmlBackendConfig, HtmlNitterService

    main, debug = [], []
    service = HtmlNitterService(
        HtmlBackendConfig(), log=main.append, debug_log=debug.append
    )
    service.log("session load host keys=[]")
    service.log("list try 1/1 list_id=123")
    service.log("punish host http=429 cooldown=30s")
    assert main == ["punish host http=429 cooldown=30s"]
    assert debug == ["list try 1/1 list_id=123"]


def test_production_service_records_debug_even_with_default_config(monkeypatch):
    from unittest.mock import MagicMock

    from media_support.nitter import NitterService
    from shared import log_buffer

    monkeypatch.setattr("shared.observability.logger", MagicMock())
    log_buffer.clear()
    service = NitterService({})
    service.html.log("list try 1/1 list_id=123")
    service.html.log("list fail, rotate next: timeout")
    assert len(log_buffer.snapshot(ring="debug")) == 2
    assert log_buffer.snapshot() == []
    log_buffer.clear()


# List 抓取与实例轮换


def _pool(hosts: list[str]) -> HtmlNitterPool:
    from media_support.host_score import HostScoreBook

    pool = HtmlNitterPool.__new__(HtmlNitterPool)
    pool.config = PoolConfig(instances=hosts, max_pages=1)
    pool.instances = [pool._norm(h) for h in hosts]
    pool.scores = HostScoreBook()
    pool.log = MagicMock()
    pool.session = MagicMock()
    pool.session.host_of = lambda base: base.replace("https://", "").split("/")[0]
    pool.limiter = MagicMock()
    pool.limiter.is_cooling = MagicMock(return_value=False)
    pool.limiter.cooldown_remaining = MagicMock(return_value=0.0)
    return pool


def _tweet(status_id: str) -> TweetItem:
    return TweetItem(
        text=f"t{status_id}",
        link=f"https://x.com/u/status/{status_id}",
        published="2026-07-24",
    )


def test_list_rotates_to_next_host_on_failure():
    pool = _pool(
        [
            "https://a.example",
            "https://b.example",
            "https://c.example",
        ]
    )
    tried: list[str] = []

    def paginate(base, list_id, limit, **kwargs):
        tried.append(base)
        if "a.example" in base:
            raise RuntimeError("a down")
        if "b.example" in base:
            return [_tweet("2")]
        return [_tweet("3")]

    pool._paginate_list = paginate  # type: ignore[method-assign]

    base, tweets = pool.fetch_list("123", 5)
    assert "b.example" in base
    assert [t.status_id for t in tweets] == ["2"]
    assert tried == [
        "https://a.example",
        "https://b.example",
    ]
    # Should log rotate and success-after-rotate
    log_text = " ".join(str(c) for c in pool.log.call_args_list)
    assert "rotate next" in log_text
    assert "ok after rotate" in log_text


def test_list_prefers_higher_success_score():
    hosts = ["https://a.example", "https://b.example", "https://c.example"]
    pool = _pool(hosts)
    pool.scores.record_success("https://c.example")
    starts: list[str] = []

    def paginate(base, list_id, limit, **kwargs):
        starts.append(base)
        return [_tweet("9")]

    pool._paginate_list = paginate  # type: ignore[method-assign]

    pool.fetch_list("123", 3)
    assert starts[0].endswith("c.example")


def test_list_tries_cooling_host_after_ready_fail():
    pool = _pool(["https://ready.example", "https://cool.example"])

    def is_cooling(host: str) -> bool:
        return "cool" in host

    pool.limiter.is_cooling = MagicMock(side_effect=is_cooling)
    tried: list[str] = []

    def paginate(base, list_id, limit, **kwargs):
        tried.append(base)
        if "ready" in base:
            raise RuntimeError("ready failed")
        return [_tweet("7")]

    pool._paginate_list = paginate  # type: ignore[method-assign]
    base, tweets = pool.fetch_list("123", 2)
    assert "cool.example" in base
    assert tried[0].endswith("ready.example")
    assert tried[1].endswith("cool.example")
    assert tweets[0].status_id == "7"


def test_list_explicit_instance_does_not_rotate_pool():
    pool = _pool(["https://a.example", "https://b.example"])
    tried: list[str] = []

    def paginate(base, list_id, limit, **kwargs):
        tried.append(base)
        raise RuntimeError("only this host")

    pool._paginate_list = paginate  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="HTML list failed"):
        pool.fetch_list("123", 1, instance="https://a.example")
    assert tried == ["https://a.example"]


def test_hosts_for_probe_alias():
    pool = _pool(["https://a.example", "https://b.example"])
    assert pool._hosts_for_probe("https://a.example") == ["https://a.example"]
    rotated = pool._hosts_for_probe(None)
    assert set(rotated) == {"https://a.example", "https://b.example"}
    assert len(rotated) == 2


def test_list_all_hosts_empty_returns_empty_not_raise():
    """Pure-RT-only / empty timelines must not hard-fail List schedule."""
    pool = _pool(["https://a.example", "https://b.example"])
    tried: list[str] = []

    def paginate(base, list_id, limit, **kwargs):
        tried.append(base)
        return []

    pool._paginate_list = paginate  # type: ignore[method-assign]
    base, tweets = pool.fetch_list("123", 20)
    assert tweets == []
    assert base in {"https://a.example", "https://b.example"}
    assert len(tried) == 2
    assert tweets.host_attempts == ["#1=空结果", "#2=空结果"]


def test_list_empty_result_reports_mixed_host_attempts():
    pool = _pool(["https://a.example", "https://b.example"])

    def paginate(base, list_id, limit, **kwargs):
        del list_id, limit
        if "a.example" in base:
            raise RuntimeError("a.example HTTP 403")
        return []

    pool._paginate_list = paginate  # type: ignore[method-assign]
    _base, tweets = pool.fetch_list("123", 20)

    assert tweets.host_attempts == ["#1=HTTP 403", "#2=空结果"]


def test_list_empty_result_preserves_rt_filter_statistics():
    from media_support.html_backend.pool import HtmlListResult

    pool = _pool(["https://a.example", "https://b.example"])

    def paginate(base, list_id, limit, **kwargs):
        del base, list_id, limit
        return HtmlListResult([], raw_item_count=3, retweet_filtered=3)

    pool._paginate_list = paginate  # type: ignore[method-assign]
    _base, tweets = pool.fetch_list("123", 20)
    assert tweets == []
    assert tweets.raw_item_count == 6
    assert tweets.retweet_filtered == 6


def test_list_all_hosts_error_still_raises(monkeypatch):
    pool = _pool(["https://a.example", "https://b.example"])
    sleeps = []
    tried = []
    monkeypatch.setattr("media_support.html_backend.pool.time.sleep", sleeps.append)

    def paginate(base, list_id, limit, **kwargs):
        tried.append(base)
        raise RuntimeError(f"down {base}")

    pool._paginate_list = paginate  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="HTML list failed"):
        pool.fetch_list("123", 1)
    assert len(tried) == len(pool.instances) * pool.config.max_global_retries
    assert sleeps == [pool.config.retry_delay_base]


def test_fetch_user_all_hosts_empty_returns_empty_not_raise():
    pool = _pool(["https://a.example", "https://b.example"])

    def paginate(base, user, limit, **kwargs):
        return []

    pool._paginate_user = paginate  # type: ignore[method-assign]
    base, tweets = pool.fetch_user("nasa", 5)
    assert tweets == []
    assert base in {"https://a.example", "https://b.example"}


def test_host_failure_status_prefers_typed_exception():
    from media_support.html_backend.pool import HtmlFetchError, _format_host_failure

    # Typed errors report their own status, including the gate reason that the
    # message-matching fallback never recognised.
    assert (
        _format_host_failure(HtmlFetchError("a.example HTTP 503", "HTTP 503"))
        == "HTTP 503"
    )
    assert (
        _format_host_failure(
            HtmlFetchError("a.example unexpected HTML page", "异常页面")
        )
        == "异常页面"
    )
    # HtmlFetchError stays catchable as RuntimeError for the rotation paths.
    assert isinstance(HtmlFetchError("boom", "HTTP 403"), RuntimeError)


def test_host_failure_status_falls_back_to_message_matching():
    from media_support.html_backend.pool import _format_host_failure

    assert _format_host_failure(RuntimeError("a.example HTTP 403")) == "HTTP 403"
    assert _format_host_failure(TimeoutError("read timed out")) == "TimeoutError"


def test_pool_rotate_fail_logs_redact_instance_urls_and_sensitive_info():
    """Verify pool rotate failure logs redact raw instance URLs and sensitive parameters."""
    hosts = ["https://a.example"]
    pool = _pool(hosts)
    pool.config.max_global_retries = 1
    logged: list[str] = []
    pool.log = MagicMock(side_effect=lambda msg: logged.append(str(msg)))

    # 1. fetch_user
    pool._paginate_user = MagicMock(
        side_effect=RuntimeError(
            "connect failed to https://my-nitter.internal:8443/nasa?auth=supersecret"
        )
    )
    with pytest.raises(RuntimeError):
        pool.fetch_user("nasa", 5)
    user_fail_logs = [m for m in logged if "user fail" in m]
    assert len(user_fail_logs) == 1
    assert "https://my-nitter.internal:8443" not in user_fail_logs[0]
    assert "supersecret" not in user_fail_logs[0]
    assert "实例地址" in user_fail_logs[0]

    # 2. fetch_list
    logged.clear()
    pool._paginate_list = MagicMock(
        side_effect=RuntimeError(
            "connect failed to https://my-list.internal:8443/list?auth=supersecret"
        )
    )
    with pytest.raises(RuntimeError):
        pool.fetch_list("9999", 5)
    list_fail_logs = [m for m in logged if "list fail" in m]
    assert len(list_fail_logs) == 1
    assert "https://my-list.internal:8443" not in list_fail_logs[0]
    assert "supersecret" not in list_fail_logs[0]
    assert "实例地址" in list_fail_logs[0]


# 网络边界与会话


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/NASA",
        "http://nitter:8080/user?cursor=test",
        "http://host.docker.internal:8080/NASA",
        "http://169.254.169.254/latest/meta-data",
    ],
)
def test_validate_http_url_allows_self_hosted_and_private_targets(url: str):
    assert validate_http_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@example.com",
        "https://example.com:0",
        "ftp://example.com/file",
        "file:///etc/passwd",
        "https://example.com/a b",
    ],
)
def test_validate_http_url_rejects_invalid_syntax_or_protocol(url: str):
    with pytest.raises(UnsafeUrlError):
        validate_http_url(url)


@pytest.mark.parametrize(
    "value",
    [
        "http://127.0.0.1:8080",
        "http://nitter:8080",
        "http://host.docker.internal:8080",
    ],
)
def test_manual_instance_probe_accepts_self_hosted_addresses(value: str):
    assert ManualCommandMixin._looks_like_instance(value)


def test_redirect_handler_allows_private_http_target():
    redirected = SafeRedirectHandler().redirect_request(
        Request("https://example.com/start"),
        None,
        302,
        "Found",
        {},
        "http://127.0.0.1:8080/next",
    )
    assert redirected.full_url == "http://127.0.0.1:8080/next"


def test_redirect_handler_rejects_non_http_target():
    with pytest.raises(UnsafeUrlError):
        SafeRedirectHandler().redirect_request(
            Request("https://example.com/start"),
            None,
            302,
            "Found",
            {},
            "file:///etc/passwd",
        )


def test_cookie_persistence_uses_windows_safe_ipv6_filename(tmp_path):
    host = "2001:4860:4860::8888"
    session = HttpSession(session_dir=tmp_path)
    session.set_cookie("auth", "value", host, host_only=True)
    session.save_cookies(host)

    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert ":" not in files[0].name
    assert files[0].name.startswith("ipv6-")
    restored = HttpSession(session_dir=tmp_path)
    assert restored.load_cookies(host)
    assert [(cookie.name, cookie.domain) for cookie in restored.jar] == [("auth", host)]


def test_cookie_persistence_hashes_very_long_host(tmp_path):
    host = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 61])
    session = HttpSession(session_dir=tmp_path)
    session.set_cookie("auth", "value", host, host_only=True)
    session.save_cookies(host)

    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert files[0].name.startswith("host-")
    assert len(files[0].name) <= 255
    assert HttpSession(session_dir=tmp_path).load_cookies(host)


def test_html_parser_keeps_private_media_but_excludes_quote_and_article_media():
    html = """
    <div class="timeline-item">
      <a href="/u/status/1"></a>
      <div class="tweet-content">body</div>
      <div class="attachments">
        <a class="still-image" href="/pic/orig/media%2Fmain.jpg"></a>
        <a class="still-image" href="http://127.0.0.1:9000/private.jpg"></a>
      </div>
      <div class="quote quote-big">
        <a class="still-image" href="/pic/orig/media%2Fquote.jpg"></a>
      </div>
      <a href="/i/article/123"><img src="/pic/media%2Farticle.jpg" /></a>
    </div>
    """

    media = parse_timeline_html(html, "http://nitter:8080").tweets[0].media

    assert [item.url for item in media] == [
        "http://nitter:8080/pic/orig/media%2Fmain.jpg",
        "http://127.0.0.1:9000/private.jpg",
    ]


def test_html_parser_keeps_outer_media_around_quote_in_both_orders():
    def parse_media(body: str) -> list[str]:
        html = (
            '<div class="timeline-item"><a href="/u/status/1"></a>'
            '<div class="tweet-content">body</div>'
            f"{body}</div>"
        )
        return [
            item.url
            for item in parse_timeline_html(html, "https://nitter.example")
            .tweets[0]
            .media
        ]

    outer = (
        '<div class="attachments">'
        '<a class="still-image" href="/pic/orig/media%2Fouter.jpg"></a>'
        "</div>"
    )
    quote = (
        '<div class="quote">'
        '<a class="still-image" href="/pic/orig/media%2Fquote.jpg"></a>'
        "</div>"
    )
    expected = ["https://nitter.example/pic/orig/media%2Fouter.jpg"]
    assert parse_media(outer + quote) == expected
    assert parse_media(quote + outer) == expected


def test_rss_host_skip_is_context_local_for_overlapping_tasks():
    client = NitterClient({"instances": ["https://a.example", "https://b.example"]})

    async def worker(instance: str):
        client.begin_run_host_skip()
        try:
            await asyncio.sleep(0)
            client._mark_run_host_skip(instance, TransientFetchError("HTTP 429"))
            await asyncio.sleep(0)
            current = client._active_run_host_skip()
            return current.filter_instances(client.instances)
        finally:
            client.end_run_host_skip()

    async def run():
        return await asyncio.gather(
            worker("https://a.example"), worker("https://b.example")
        )

    assert asyncio.run(run()) == [["https://b.example"], ["https://a.example"]]


def test_rss_host_skip_does_not_retry_when_all_hosts_failed_this_run():
    client = NitterClient({"instances": ["https://a.example", "https://b.example"]})
    active = client.begin_run_host_skip()
    active.mark("https://a.example")
    active.mark("https://b.example")
    try:
        assert client._instances_for_run(client.instances) == []
    finally:
        client.end_run_host_skip()


def test_html_http_session_serializes_shared_opener():
    class Response:
        status = 200
        headers: ClassVar[dict] = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            time.sleep(0.01)
            return b"<html>ok</html>"

        def getcode(self):
            return 200

        def geturl(self):
            return "http://nitter:8080/"

    class Opener:
        def __init__(self):
            self.lock = threading.Lock()
            self.active = 0
            self.maximum = 0

        def open(self, _request, timeout=None):
            del timeout
            with self.lock:
                self.active += 1
                self.maximum = max(self.maximum, self.active)
            time.sleep(0.01)
            with self.lock:
                self.active -= 1
            return Response()

    session = HttpSession()
    opener = Opener()
    session.opener = opener
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: session.request("http://nitter:8080/"), range(4)))
    assert opener.maximum == 1


def test_html_http_session_keeps_http_error_body_read_inside_lock():
    tracker_lock = threading.Lock()
    tracker = {"active": 0, "maximum": 0}

    class ErrorBody:
        def read(self, _limit):
            with tracker_lock:
                tracker["active"] += 1
                tracker["maximum"] = max(tracker["maximum"], tracker["active"])
            time.sleep(0.01)
            with tracker_lock:
                tracker["active"] -= 1
            return b"rate limited"

        def close(self):
            return None

    class ErrorOpener:
        def open(self, request, timeout=None):
            del timeout
            raise HTTPError(request.full_url, 429, "Too Many Requests", {}, ErrorBody())

    session = HttpSession(proxy="http://127.0.0.1:8080")
    session.opener = ErrorOpener()
    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(
            executor.map(lambda _: session.request("http://nitter:8080/"), range(4))
        )

    assert [response.code for response in responses] == [429, 429, 429, 429]
    assert tracker["maximum"] == 1


# 实例评分


def test_default_score_and_order_preserves_input_when_equal():
    book = HostScoreBook()
    urls = [
        "https://a.example",
        "https://b.example",
        "https://c.example",
    ]
    assert book.order(urls) == urls
    assert book.score("https://a.example") == DEFAULT_SCORE


def test_success_raises_and_failure_penalizes():
    book = HostScoreBook()
    book.record_success("https://good.example")
    book.record_failure("https://bad.example")
    assert book.score("good.example") == DEFAULT_SCORE + SUCCESS_DELTA
    assert book.score("bad.example") == DEFAULT_SCORE * FAILURE_FACTOR
    ordered = book.order(
        ["https://bad.example", "https://good.example", "https://mid.example"]
    )
    assert ordered[0].endswith("good.example")
    assert ordered[-1].endswith("bad.example")


def test_score_clamped():
    book = HostScoreBook()
    for _ in range(50):
        book.record_success("https://hot.example")
    assert book.score("hot.example") == MAX_SCORE
    for _ in range(50):
        book.record_failure("https://cold.example")
    assert book.score("cold.example") == MIN_SCORE


def test_soft_success_smaller_than_full():
    book = HostScoreBook()
    book.record_success("https://a.example", soft=True)
    book.record_success("https://b.example", soft=False)
    assert book.score("b.example") > book.score("a.example")


def test_pool_orders_ready_by_score(monkeypatch=None):
    from unittest.mock import MagicMock

    from media_support.host_score import HostScoreBook
    from media_support.html_backend.pool import HtmlNitterPool, PoolConfig

    book = HostScoreBook()
    book.record_success("https://b.example")
    book.record_failure("https://a.example")
    pool = HtmlNitterPool.__new__(HtmlNitterPool)
    pool.config = PoolConfig(
        instances=["https://a.example", "https://b.example", "https://c.example"]
    )
    pool.instances = ["https://a.example", "https://b.example", "https://c.example"]
    pool.scores = book
    pool.log = MagicMock()
    pool.session = MagicMock()
    pool.session.host_of = lambda base: base.replace("https://", "").split("/")[0]
    pool.limiter = MagicMock()
    pool.limiter.is_cooling = MagicMock(return_value=False)
    ordered = pool._hosts_for_rotation()
    assert ordered[0] == "https://b.example"
    assert ordered[1] == "https://c.example"
    assert ordered[2] == "https://a.example"


def test_pool_cooling_hosts_last():
    from unittest.mock import MagicMock

    from media_support.host_score import HostScoreBook
    from media_support.html_backend.pool import HtmlNitterPool, PoolConfig

    book = HostScoreBook()
    book.record_success("https://cool.example")  # high score but cooling
    book.record_failure("https://ready.example")
    pool = HtmlNitterPool.__new__(HtmlNitterPool)
    pool.config = PoolConfig(
        instances=["https://cool.example", "https://ready.example"]
    )
    pool.instances = ["https://cool.example", "https://ready.example"]
    pool.scores = book
    pool.log = MagicMock()
    pool.session = MagicMock()
    pool.session.host_of = lambda base: base.replace("https://", "").split("/")[0]
    pool.limiter = MagicMock()
    pool.limiter.is_cooling = MagicMock(side_effect=lambda h: "cool" in h)
    pool.limiter.cooldown_remaining = MagicMock(return_value=10.0)
    ordered = pool._hosts_for_rotation()
    assert ordered[0] == "https://ready.example"
    assert ordered[1] == "https://cool.example"


def test_rss_instances_for_run_orders_by_score():
    from media_support.client import NitterClient

    client = NitterClient.__new__(NitterClient)
    client.host_scores = HostScoreBook()
    client._run_host_skip = None
    client.host_scores.record_success("https://b.example")
    client.host_scores.record_failure("https://a.example")
    ordered = client._instances_for_run(
        ["https://a.example", "https://b.example", "https://c.example"]
    )
    assert ordered[0] == "https://b.example"
    assert ordered[-1] == "https://a.example"


def test_get_html_transport_error_records_failure():
    from unittest.mock import MagicMock

    from media_support.host_score import DEFAULT_SCORE, FAILURE_FACTOR, HostScoreBook
    from media_support.html_backend.pool import HtmlNitterPool, PoolConfig

    pool = HtmlNitterPool.__new__(HtmlNitterPool)
    pool.config = PoolConfig(instances=["https://down.example"])
    pool.scores = HostScoreBook()
    pool.log = MagicMock()
    pool.session = MagicMock()
    pool.session.host_of = lambda base: "down.example"
    pool.session.request = MagicMock(side_effect=TimeoutError("timed out"))
    pool.limiter = MagicMock()
    pool.gates = MagicMock()
    pool.gates.ensure = MagicMock(return_value=True)

    try:
        pool._get_html("https://down.example", "/user?cursor=x")
        raised = False
    except TimeoutError:
        raised = True
    assert raised
    assert pool.scores.score("down.example") == DEFAULT_SCORE * FAILURE_FACTOR


def test_get_html_explicit_failure_not_double_scored():
    from unittest.mock import MagicMock

    from media_support.host_score import DEFAULT_SCORE, FAILURE_FACTOR, HostScoreBook
    from media_support.html_backend.pool import HtmlNitterPool, PoolConfig

    pool = HtmlNitterPool.__new__(HtmlNitterPool)
    pool.config = PoolConfig(instances=["https://x.example"])
    pool.scores = HostScoreBook()
    pool.log = MagicMock()
    pool.session = MagicMock()
    pool.session.host_of = lambda base: "x.example"
    pool.session.request = MagicMock(
        return_value=MagicMock(code=429, body=b"rate", error=None)
    )
    pool.limiter = MagicMock()
    pool.limiter.punish = MagicMock(return_value=30.0)
    pool.gates = MagicMock()
    pool.gates.ensure = MagicMock(return_value=True)

    try:
        pool._get_html("https://x.example", "/u")
        raised = False
    except RuntimeError:
        raised = True
    assert raised
    # One failure only (not explicit branch + outer except).
    assert pool.scores.score("x.example") == DEFAULT_SCORE * FAILURE_FACTOR


def test_list_empty_soft_success_and_nonempty_full():
    from media_support.host_score import (
        DEFAULT_SCORE,
        SOFT_SUCCESS_DELTA,
        SUCCESS_DELTA,
    )

    pool = _pool(["https://a.example", "https://b.example"])

    def paginate(base, list_id, limit, **kwargs):
        if "a.example" in base:
            return []
        return [
            TweetItem(
                text="hit",
                link="https://x.com/u/status/1",
                published="",
            )
        ]

    pool._paginate_list = paginate  # type: ignore[method-assign]
    base, tweets = pool.fetch_list("123", 5)
    assert "b.example" in base
    assert len(tweets) == 1
    assert pool.scores.score("a.example") == DEFAULT_SCORE + SOFT_SUCCESS_DELTA
    assert pool.scores.score("b.example") == DEFAULT_SCORE + SUCCESS_DELTA
