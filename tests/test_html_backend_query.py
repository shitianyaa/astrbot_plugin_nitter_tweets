from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from command_handlers.manual import ManualCommandMixin
from media_support.html_backend.parser import parse_timeline_html
from media_support.html_backend.query import (
    MAX_QUERY_LENGTH,
    decode_watch_query,
    encode_watch_query,
    normalize_query,
    normalize_watch_query,
    query_kind,
    seen_account_key_for_query,
)
from media_support.html_backend.service import HtmlBackendConfig, HtmlNitterService
from media_support.nitter import NitterService
from shared.utils import TweetItem, TweetMedia


def test_query_kind_leading_hash_is_tag():
    assert query_kind("#圣娅") == "tag"
    assert query_kind("  #a ") == "tag"


def test_query_kind_no_leading_hash_is_phrase():
    assert query_kind("python programming") == "phrase"
    assert query_kind("foo #bar") == "phrase"
    assert query_kind("蔚蓝档案 攻略") == "phrase"


def test_normalize_query_never_auto_hash():
    assert normalize_query("  hello  ") == "hello"
    assert not normalize_query("hello").startswith("#")


def test_normalize_watch_query_tag_fixup_and_phrase_no_hash():
    q, kind = normalize_watch_query("圣娅", "tag")
    assert kind == "tag"
    assert q == "#圣娅"
    q2, kind2 = normalize_watch_query("python", "phrase")
    assert kind2 == "phrase"
    assert q2 == "python"
    assert not q2.startswith("#")


def test_normalize_watch_query_infers_type_when_missing():
    q, kind = normalize_watch_query("#x", None)
    assert kind == "tag" and q == "#x"
    q2, kind2 = normalize_watch_query("x", None)
    assert kind2 == "phrase" and q2 == "x"


def test_seen_account_key_casefold():
    assert seen_account_key_for_query("#AB") == "q:#ab"
    assert seen_account_key_for_query("  Hello ") == "q:hello"


def test_explicit_query_type_round_trips_through_string_storage():
    encoded = encode_watch_query("#literal", "phrase")
    assert encoded.startswith("nitter-query:phrase:")
    assert normalize_watch_query(encoded) == ("#literal", "phrase")
    assert decode_watch_query(encoded) == ("#literal", "phrase")

    encoded_tag = encode_watch_query("literal", "tag")
    assert normalize_watch_query(encoded_tag) == ("#literal", "tag")


def test_query_length_is_rejected_without_truncating_seen_keys():
    too_long = "x" * (MAX_QUERY_LENGTH + 1)
    assert normalize_query(too_long) == ""
    assert normalize_watch_query(too_long)[0] == ""
    assert seen_account_key_for_query(too_long) == ""
    raw = "x" * MAX_QUERY_LENGTH
    assert normalize_watch_query(raw, "tag")[0] == ""
    assert encode_watch_query(raw, "tag") == ""
    assert normalize_query("ß" * 101) == ""


def test_manual_search_reports_query_length_before_network_call():
    host = ManualCommandMixin()
    host.default_limit = 5
    host.search_max_limit = 10
    query, limit, _sort, error = host._parse_search_args(
        SimpleNamespace(get_message_str=lambda: ""),
        "x" * (MAX_QUERY_LENGTH + 1),
    )
    assert query == ""
    assert limit == 0
    assert str(MAX_QUERY_LENGTH) in error


def _parse(text, default_limit=5, max_limit=10):
    host = ManualCommandMixin()
    host.default_limit = default_limit
    host.search_max_limit = max_limit
    return host._parse_search_args(
        SimpleNamespace(get_message_str=lambda: ""),
        text,
    )


@pytest.mark.parametrize(
    ("raw", "expected_query", "expected_limit", "expected_sort", "error_sub"),
    [
        ("纳西妲 top 5", "纳西妲", 5, "top", ""),
        ("纳西妲 热门", "纳西妲", 5, "top", ""),
        ("toproad 5", "toproad", 5, "", ""),
        ("top gear 5", "top gear", 5, "", ""),
        ("hltv top 10 -n 10 -top", "hltv top 10", 10, "top", ""),
        ("1984 -n 5", "1984", 5, "", ""),
        ("-top -n 8 蔚蓝档案", "蔚蓝档案", 8, "top", ""),
        ("蔚蓝档案 -top -n 8", "蔚蓝档案", 8, "top", ""),
        ("csgo -valorant -n 5 -top", "csgo -valorant", 5, "top", ""),
        ("-topgear -n 3", "-topgear", 3, "", ""),
        ("蔚蓝档案 -n 5G", "蔚蓝档案 -n 5G", 5, "", ""),
        ("纳西妲 5 热门", "纳西妲", 5, "top", ""),
        ("deepseek娘 -3", "deepseek娘", 3, "", ""),
        ("deepseek娘 -3 -top", "deepseek娘", 3, "top", ""),
        ("deepseek娘 -last", "deepseek娘", 5, "latest", ""),
        ("deepseek娘 -最新", "deepseek娘", 5, "latest", ""),
        ("deepseek娘 -top -last", "deepseek娘", 5, "latest", ""),
        ("deepseek娘 -last -top", "deepseek娘", 5, "top", ""),
        ("csgo -valorant -3", "csgo -valorant", 3, "", ""),
        ("deepseek娘 -5G", "deepseek娘 -5G", 5, "", ""),
        ("deepseek娘 -0", None, None, None, "数量至少为 1"),
        ("白丝 -min_faves:100 -3", "白丝 -min_faves:100", 3, "", ""),
        ("deepseek娘 -3 -n 5", "deepseek娘", 5, "", ""),
        ("deepseek娘 -n 5 -3", "deepseek娘", 3, "", ""),
    ],
)
def test_parse_search_args_and_cli_flags(
    raw, expected_query, expected_limit, expected_sort, error_sub
):
    query, limit, sort, error = _parse(raw)
    if error_sub:
        assert error_sub in error
        return
    assert not error
    assert query == expected_query
    assert limit == expected_limit
    assert sort == expected_sort


def test_search_query_key_latest_gets_suffix():
    """Explicit -last (sort='latest') must not share key with no-flag (sort='')."""
    host = ManualCommandMixin()
    key_none = host._search_query_key("deepseek娘", "")
    key_latest = host._search_query_key("deepseek娘", "latest")
    key_top = host._search_query_key("deepseek娘", "top")
    assert key_none != key_latest
    assert key_none != key_top
    assert key_latest != key_top


def test_media_search_appended_filter_media_exceeds_max_length():
    host = ManualCommandMixin()
    host.default_limit = 5
    host.search_max_limit = 10

    raw_query = "x" * 195
    q, _limit, _sort, error = host._parse_search_args(
        SimpleNamespace(get_message_str=lambda: ""),
        raw_query,
    )
    assert error == ""
    assert q == raw_query

    event = SimpleNamespace(
        stop_event=MagicMock(),
        get_message_str=lambda: "",
        send=AsyncMock(),
        plain_result=lambda s: s,
    )
    asyncio.run(host._cmd_tweet_search_impl(event, raw_query, is_media_search=True))
    event.send.assert_awaited_once()
    sent_msg = event.send.call_args[0][0]
    assert f"加上搜图过滤后最多 {MAX_QUERY_LENGTH} 字符" in sent_msg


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
        "testuser", 5, instance=None, filter_reposts=None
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
