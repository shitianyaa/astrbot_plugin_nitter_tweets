"""RSS 抓取、解析、重试与内容过滤。"""

from __future__ import annotations

import asyncio
import base64
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

import pytest

from media_support import (
    NitterClient,
    SchedulerFetchResult,
    client,
    merged_rss,
    rss_parser,
)
from media_support.client import (
    EmptyFeedError,
    InstanceFetchResult,
    TransientFetchError,
    _has_author_media,
)
from media_support.html_backend.parser import is_pure_retweet_chunk, parse_timeline_html
from media_support.html_backend.pool import HtmlNitterPool, PoolConfig
from media_support.html_backend.rate_limit import RateLimitConfig, RateLimiter
from media_support.rss_run_skip import RssRunHostSkip
from scheduler.config import SchedulerConfigReader
from scheduler.runner_fetch import SchedulerFetchMixin
from shared.utils import TweetItem, TweetMedia

# 多账号合并抓取


def _merged_rss_xml(
    tweets: list[tuple[str, str, str] | tuple[str, str, str, str]],
) -> bytes:
    items = []
    for author, sid, text, *titles in tweets:
        link = f"https://x.com/{author}/status/{sid}"
        title = titles[0] if titles else text
        items.append(
            "<item>"
            f"<title>{title}</title>"
            f"<description>{text}</description>"
            f"<link>{link}</link>"
            "<pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate>"
            "</item>"
        )
    body = "".join(items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        "<title>Merged</title>"
        f"{body}"
        "</channel></rss>"
    ).encode()


def _client() -> NitterClient:
    config = MagicMock()
    config.get = MagicMock(
        side_effect=lambda key, default=None: {
            "instances": ["http://nitter:8080"],
            "request_timeout": 12.0,
            "filter_reposts_enabled": True,
        }.get(key, default)
    )
    config.__getitem__ = MagicMock(
        side_effect=lambda key: {"basic": {}, "performance": {}}.get(key, {})
    )
    return NitterClient(config)


def _mock_rss_pages(monkeypatch, pages):
    requested = []

    def fake_urlopen(request, timeout, *, proxy_url=None):
        url = urlsplit(request.full_url)
        key = (url.path, parse_qs(url.query).get("cursor", [""])[0])
        requested.append(key)
        tweets, cursor = pages[key]
        response = MagicMock()
        response.headers = {"Min-Id": cursor}
        response.read.return_value = _merged_rss_xml(tweets)
        response.__enter__.return_value = response
        return response

    monkeypatch.setattr("media_support.client.compat_urlopen", fake_urlopen)
    return requested


def test_merged_rss_url_construction():
    """_merged_rss_url joins usernames with raw commas."""
    url = NitterClient._merged_rss_url("http://nitter:8080", ["alice", "bob", "carol"])
    assert url == "http://nitter:8080/alice,bob,carol/rss"


def test_merged_rss_url_with_cursor():
    url = NitterClient._merged_rss_url(
        "http://nitter:8080", ["alice", "bob"], cursor="abc"
    )
    assert "cursor=abc" in url
    assert "alice,bob/rss" in url


def test_batch_usernames_single_batch():
    """Few short usernames fit in one batch."""
    batches = NitterClient.batch_usernames_by_path_length(["alice", "bob", "carol"])
    assert len(batches) == 1
    assert batches[0] == ["alice", "bob", "carol"]


def test_batch_usernames_splits_by_path_length():
    """Long usernames get split when path would exceed the limit."""
    # 15 chars each + comma: "user_long_001,user_long_002,..."
    # 20 users * ~15 chars + 19 commas = ~319 chars > 250
    users = [f"user_long_{i:03d}" for i in range(20)]
    batches = NitterClient.batch_usernames_by_path_length(users)
    assert len(batches) > 1
    # Every batch's comma-joined path must be <= 250
    for batch in batches:
        path = ",".join(batch)
        assert len(path) <= 250
    # All users accounted for
    flat = [u for batch in batches for u in batch]
    assert flat == users


def test_batch_usernames_empty_input():
    batches = NitterClient.batch_usernames_by_path_length([])
    assert batches == []


def test_fetch_merged_splits_by_author(monkeypatch):
    """Merged RSS returns mixed-author tweets; results split per user."""
    client = _client()
    tweets_data = [
        ("alice", "100", "alice tweet 1"),
        ("bob", "200", "bob tweet 1"),
        ("alice", "101", "alice tweet 2"),
        ("outside", "300", "retweet by alice of outside"),
    ]
    xml = _merged_rss_xml(tweets_data)

    captured_urls: list[str] = []

    def fake_urlopen(request, timeout, *, proxy_url=None):
        captured_urls.append(request.full_url)
        resp = MagicMock()
        resp.headers = {"Min-Id": ""}
        resp.read = MagicMock(return_value=xml)
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    monkeypatch.setattr("media_support.client.compat_urlopen", fake_urlopen)

    instance, results = asyncio.run(
        client.fetch_merged_for_scheduler(["alice", "bob"], {})
    )

    # URL should contain comma-joined path
    assert any("alice,bob/rss" in url for url in captured_urls)

    # Each user gets their own tweets
    assert "alice" in results
    assert "bob" in results

    alice_result = results["alice"]
    assert len(alice_result.tweets) == 2
    assert alice_result.tweets[0].text == "alice tweet 1"
    assert alice_result.tweets[1].text == "alice tweet 2"

    bob_result = results["bob"]
    assert len(bob_result.tweets) == 1
    assert bob_result.tweets[0].text == "bob tweet 1"

    # "outside" tweets (retweets of non-batch accounts) are dropped
    assert "outside" not in results


def test_fetch_merged_with_watermark(monkeypatch):
    """A merged page can confirm both users' watermarks."""
    client = _client()
    # First page has tweets, watermark ID is in the page
    tweets_data = [
        ("alice", "100", "new alice"),
        ("bob", "200", "new bob"),
        ("alice", "099", "old alice watermark"),
    ]
    xml = _merged_rss_xml(tweets_data)

    def fake_urlopen(request, timeout, *, proxy_url=None):
        resp = MagicMock()
        resp.headers = {"Min-Id": ""}
        resp.read = MagicMock(return_value=xml)
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    monkeypatch.setattr("media_support.client.compat_urlopen", fake_urlopen)

    watermarks = {
        "alice": ["099"],
        "bob": ["200"],
    }

    instance, results = asyncio.run(
        client.fetch_merged_for_scheduler(["alice", "bob"], watermarks)
    )

    # The scan should have found the boundary and stopped
    alice_result = results["alice"]
    bob_result = results["bob"]
    assert alice_result.complete and alice_result.reached_watermark
    assert bob_result.complete and bob_result.reached_watermark


def test_fetch_merged_empty_feed(monkeypatch):
    """Empty merged feed returns empty results (runner falls back to per-user)."""
    client = _client()
    sleep = AsyncMock()
    monkeypatch.setattr("media_support.client.asyncio.sleep", sleep)
    xml = _merged_rss_xml([])

    def fake_urlopen(request, timeout, *, proxy_url=None):
        resp = MagicMock()
        resp.headers = {"Min-Id": ""}
        resp.read = MagicMock(return_value=xml)
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    monkeypatch.setattr("media_support.client.compat_urlopen", fake_urlopen)

    instance, results = asyncio.run(
        client.fetch_merged_for_scheduler(["alice", "bob"], {})
    )
    # Both users get empty results
    assert len(results["alice"].tweets) == 0
    assert len(results["bob"].tweets) == 0

    sleep.assert_awaited_once_with(5.0)


def test_fetch_merged_boundary_collision(monkeypatch):
    """Scan past Alice's watermark until Bob's own watermark is confirmed."""
    client = _client()
    path = "/alice,bob/rss"
    bob_checkpoint = "RT by @alice: Bob's original text"
    requested = _mock_rss_pages(
        monkeypatch,
        {
            (path, ""): (
                [
                    ("alice", "1006", "alice new"),
                    ("bob", "1003", bob_checkpoint, f"RT by @alice: {bob_checkpoint}"),
                    ("alice", "1005", "alice watermark"),
                ],
                "2",
            ),
            (path, "2"): (
                [("bob", "1004", "bob new"), ("bob", "1003", bob_checkpoint)],
                "3",
            ),
        },
    )

    watermarks = {
        "alice": ["1005"],
        "bob": ["1003"],
    }

    _, results = asyncio.run(
        client.fetch_merged_for_scheduler(["alice", "bob"], watermarks)
    )

    assert requested == [(path, ""), (path, "2")]
    assert results["alice"].complete
    assert results["alice"].scanned_status_ids == ["1006", "1005"]
    assert results["bob"].complete
    assert results["bob"].scanned_status_ids == ["1004", "1003"]


def test_merged_first_scan_and_explicit_empty_watermark(monkeypatch):
    path = "/alice,bob,carol/rss"
    requested = _mock_rss_pages(
        monkeypatch,
        {
            (path, ""): (
                [("bob", "1200", "first scan"), ("carol", "1100", "old source")],
                "2",
            ),
            (path, "2"): (
                [("bob", "1050", "older post"), ("alice", "1000", "alice checkpoint")],
                "3",
            ),
        },
    )

    _, results = asyncio.run(
        _client().fetch_merged_for_scheduler(
            ["alice", "bob", "carol"], {"alice": ["1000"], "carol": []}
        )
    )

    assert requested == [(path, ""), (path, "2")]
    assert results["alice"].reached_watermark
    assert results["bob"].complete and not results["bob"].reached_watermark
    assert results["bob"].scanned_status_ids == ["1200"]
    assert not results["carol"].complete


@pytest.mark.parametrize("resumed_posting", [False, True])
def test_merged_page_budget_only_rechecks_unconfirmed_account(
    monkeypatch, resumed_posting
):
    path = "/alice,bob/rss"
    bob_new = [("bob", "1100", "newer post")] if resumed_posting else []
    bob_checkpoint = [("bob", "900", "old checkpoint")]
    requested = _mock_rss_pages(
        monkeypatch,
        {
            (path, ""): (
                bob_new
                + [
                    ("alice", "1006", "RT by @bob: written by Alice"),
                    ("bob", "900", "old checkpoint", "RT by @alice: old checkpoint"),
                    ("alice", "1005", "alice watermark"),
                ],
                "2",
            ),
            (path, "2"): ([("alice", "1004", "alice old")], "3"),
            (path, "3"): ([("alice", "1003", "alice older")], "4"),
            ("/bob/rss", ""): (
                bob_new,
                "2",
            )
            if resumed_posting
            else (bob_checkpoint, ""),
            ("/bob/rss", "2"): (
                [("bob", "950", "new post outside budget")] + bob_checkpoint,
                "",
            ),
        },
    )
    runner = SchedulerFetchMixin()
    runner.nitter = _client()
    runner.config = {
        "fetch_backend": "nitter",
        "tweet_groups": [{"watch_users": ["alice", "bob"], "send_user_interval": 0}],
    }
    runner._log_verbose_info = MagicMock()
    group = SchedulerConfigReader(runner.config, context=None).schedule_groups()[0]

    alice, bob = asyncio.run(
        runner._fetch_group_users(group, 20, False, {"alice": ["1005"], "bob": ["900"]})
    )

    assert requested == [
        (path, ""),
        (path, "2"),
        (path, "3"),
        ("/bob/rss", ""),
        *([("/bob/rss", "2")] if resumed_posting else []),
    ]
    assert alice.scan_complete and alice.host_attempts == ["合并RSS=成功"]
    assert alice.tweets[0].status_id == "1006"
    assert bob.scan_complete
    assert bob.host_attempts == ["合并RSS=未命中该账号水位", "单账号RSS=成功"]
    assert bob.scanned_status_ids == (
        ["1100", "950", "900"] if resumed_posting else ["900"]
    )


@pytest.mark.parametrize(
    "case", ["repost only", "article headline", "original also present"]
)
def test_merged_rechecks_only_unrepresented_new_posts(monkeypatch, case):
    path = "/alice,bob/rss"
    skipped = (
        ("bob", "1020", "Article preview", "RT by @alice: Article headline")
        if case == "article headline"
        else ("bob", "1020", "New post", "RT by @alice: New post")
    )
    original = ("bob", "1020", "New post")
    checkpoint = ("bob", "1000", "Bob's checkpoint")
    needs_recheck = case != "original also present"
    requested = _mock_rss_pages(
        monkeypatch,
        {
            (path, ""): (
                [
                    ("bob", "1100", "Newest"),
                    skipped,
                    *([] if needs_recheck else [original]),
                    checkpoint,
                    ("alice", "980", "Alice's checkpoint"),
                    (
                        "alice",
                        "970",
                        "Already historical",
                        "RT by @bob: Already historical",
                    ),
                ],
                "",
            ),
            ("/bob/rss", ""): ([("bob", "1100", "Newest"), original, checkpoint], ""),
        },
    )
    runner = SchedulerFetchMixin()
    runner.nitter = _client()
    runner.config = {
        "fetch_backend": "nitter",
        "tweet_groups": [{"watch_users": ["alice", "bob"], "send_user_interval": 0}],
    }
    runner._log_verbose_info = MagicMock()
    group = SchedulerConfigReader(runner.config, context=None).schedule_groups()[0]

    alice, bob = asyncio.run(
        runner._fetch_group_users(group, 20, False, {"alice": ["980"], "bob": ["1000"]})
    )

    assert requested == [(path, ""), *([("/bob/rss", "")] if needs_recheck else [])]
    assert alice.host_attempts == ["合并RSS=成功"]
    assert bob.host_attempts == (
        ["合并RSS=该账号推文需补查", "单账号RSS=成功"]
        if needs_recheck
        else ["合并RSS=成功"]
    )
    assert bob.scan_complete and bob.scanned_status_ids == ["1100", "1020", "1000"]


def test_fetch_merged_media_flag_appends_media_path(monkeypatch):
    """When media=True the merged URL gets a /media suffix."""
    client = _client()
    xml = _merged_rss_xml([("alice", "100", "alice media tweet")])

    captured_urls: list[str] = []

    def fake_urlopen(request, timeout, *, proxy_url=None):
        captured_urls.append(request.full_url)
        resp = MagicMock()
        resp.headers = {"Min-Id": ""}
        resp.read = MagicMock(return_value=xml)
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    monkeypatch.setattr("media_support.client.compat_urlopen", fake_urlopen)

    asyncio.run(client.fetch_merged_for_scheduler(["alice", "bob"], {}, media=True))
    assert any("alice,bob/media/rss" in url for url in captured_urls)

    # Without media flag the path has no /media suffix
    captured_urls.clear()
    asyncio.run(client.fetch_merged_for_scheduler(["alice", "bob"], {}, media=False))
    assert any("alice,bob/rss" in url for url in captured_urls)
    assert not any("/media/rss" in url for url in captured_urls)


# List 抓取与回退


def _list_rss_xml(
    tweets: list[tuple[str, str, str] | tuple[str, str, str, str]],
) -> bytes:
    items = []
    for author, sid, text, *title in tweets:
        link = f"https://x.com/{author}/status/{sid}"
        items.append(
            "<item>"
            f"<title>{escape(title[0] if title else text)}</title>"
            f"<description><![CDATA[{text}]]></description>"
            f"<link>{link}</link>"
            "<pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate>"
            "</item>"
        )
    body = "".join(items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        "<title>Test List</title>"
        f"{body}"
        "</channel></rss>"
    ).encode()


def _client_with_instance(instance: str = "http://nitter:8080") -> NitterClient:
    config = MagicMock()
    config.get = MagicMock(
        side_effect=lambda key, default=None: {
            "instances": [instance],
            "request_timeout": 12.0,
            "filter_reposts_enabled": True,
        }.get(key, default)
    )
    config.__getitem__ = MagicMock(
        side_effect=lambda key: {"basic": {}, "performance": {}}.get(key, {})
    )
    return NitterClient(config)


@pytest.mark.parametrize(
    "path", ["media", "amplify_video_thumb", "ext_tw_video_thumb", "tweet_video_thumb"]
)
def test_shitter_author_media_direct_and_encoded(path):
    target = f"{path}/photo.jpg?format=jpg&name=small"
    encoded = base64.urlsafe_b64encode(target.encode()).decode()
    for src in (
        f"https://pbs.twimg.com/{target}",
        f"https://mirror.example/prefix/pic/enc/{encoded}",
        f"/pic/enc/{encoded.rstrip('=')}",
        f"/pic/{path}%2Fphoto.jpg",
    ):
        assert _has_author_media(f'<img src="{src}">')


@pytest.mark.parametrize(
    "src",
    [
        "https://pbs.twimg.com/card_img/1/cover.jpg",
        "https://pbs.twimg.com/cards/cover.jpg",
        "https://pbs.twimg.com/profile_images/avatar.jpg",
        "https://notpbs.twimg.com/media/photo.jpg",
        "https://pbs.twimg.com.example.org/media/photo.jpg",
        "https://example.org/?url=https://pbs.twimg.com/media/photo.jpg",
        "/pic/card_img%2Fcover.jpg",
        "/pic/enc/!!!",
        "/pic/enc/" + base64.urlsafe_b64encode(b"card_img/cover.jpg").decode(),
        "/pic/enc/" + base64.urlsafe_b64encode(b"media/" + b"x" * 4096).decode(),
    ],
)
def test_non_author_or_invalid_media_src_is_ignored(src):
    assert not _has_author_media(f'<img src="{src}">')


def test_shitter_list_filter_counts_only_author_media(monkeypatch):
    client = _client_with_instance()
    image = '<img src="https://pbs.twimg.com/media/photo.jpg">'
    rows = [
        ("alice", "105", image),
        ("bob", "104", image, "RT by @reader: post"),
        ("bob", "103", f"<blockquote>{image}</blockquote>"),
        ("bob", "102", f'<a href="/i/article/1">{image}</a>'),
        ("alice", "101", f"<blockquote>quoted</blockquote>{image}"),
        ("bob", "100", "old"),
    ]
    _mock_list_rss(monkeypatch, {"": (rows, "")})
    _, result = asyncio.run(
        client.fetch_list_for_scheduler(
            "12345", ["100"], skip_plain_text=True, filter_reposts=True
        )
    )
    assert [tweet.status_id for tweet in result.tweets] == ["105", "101"]
    assert result.scanned_status_ids == ["105", "103", "102", "101", "100"]
    assert result.plain_text_filtered == 3
    assert result.reposts_filtered == 1
    assert result.complete and result.reached_watermark


def test_list_rss_url_construction():
    """_list_rss_url builds /i/lists/<id>/rss."""
    url = NitterClient._list_rss_url("http://nitter:8080", "2081623084780671084")
    assert url == "http://nitter:8080/i/lists/2081623084780671084/rss"


def test_list_rss_url_with_cursor():
    url = NitterClient._list_rss_url("http://nitter:8080", "123", cursor="abc")
    assert "cursor=abc" in url
    assert "/i/lists/123/rss" in url


@pytest.mark.parametrize(
    "mirror", ["http://nitter:8080", "http://localhost", "http://localhost:8080"]
)
def test_list_rss_restores_mirror_links_and_keeps_full_external_urls(mirror):
    instance = "http://nitter:8080"
    client = _client_with_instance(instance)
    body = (
        '<p>Learn more at <a href="https://www.example.org/project/details">'
        "example.org/project/details</a>.</p><br>"
        f'<a href="{mirror}/other/status/20#m">{mirror}/other/status/…</a>'
    )

    tweets, _, _, _ = client._parse_rss(
        _list_rss_xml([("nasa", "10", body)]), instance, 0
    )

    assert tweets[0].text == (
        "Learn more at https://www.example.org/project/details.\nhttps://x.com/other/status/20"
    )


def test_list_rss_separates_nitter_quote_and_records_reposter():
    instance = "http://nitter:8080"
    client = _client_with_instance(instance)
    html = (
        '<p>My comment <a href="https://example.org/info">example.org/info</a></p>'
        "<hr/><blockquote><b>Quoted author (@quoted)</b><p><p>Quoted<br>text</p>"
        '</p><footer>— <cite><a href="http://localhost/quoted/status/3#m">'
        "http://localhost/quoted/status/3#m</a></footer></blockquote>"
    )
    rows = [
        ("author", "20", html),
        ("original", "19", "<p>Original text</p>", "RT by @reader: Original text"),
    ]
    tweets, _, _, _ = client._parse_rss(
        _list_rss_xml(rows), instance, 0, filter_reposts=False
    )
    quote, repost = tweets
    assert quote.text == "My comment https://example.org/info"
    assert quote.quote is not None
    assert quote.quote.username == "quoted"
    assert quote.quote.text == "Quoted\ntext"
    assert quote.quote.url == "https://x.com/quoted/status/3"
    assert not quote.is_retweet
    assert repost.is_retweet and repost.reposted_by == "reader"
    assert repost.x_url == "https://x.com/original/status/19"
    assert client._filter_reposts(tweets, "", enabled=True) == ([quote], 1)


def test_fetch_list_for_scheduler_initial_scan(monkeypatch):
    """Initial scan (no watermark) fetches first page and seeds."""
    client = _client_with_instance()
    tweets_data = [
        ("userA", "100", "hello"),
        ("userB", "200", "world"),
        ("userA", "101", "again"),
    ]
    xml = _list_rss_xml(tweets_data)

    def fake_urlopen(request, timeout, *, proxy_url=None):
        resp = MagicMock()
        resp.headers = {"Min-Id": ""}
        resp.read = MagicMock(return_value=xml)
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    monkeypatch.setattr("media_support.client.compat_urlopen", fake_urlopen)

    result = asyncio.run(client.fetch_list_for_scheduler("12345", None))
    instance, scan_result = result
    assert scan_result.complete is True
    assert len(scan_result.tweets) == 3
    assert scan_result.tweets[0].text == "hello"
    assert scan_result.anchor_status_ids  # seeded from first page


def _mock_list_rss(monkeypatch, pages):
    def fake_urlopen(request, timeout, *, proxy_url=None):
        url = urlsplit(request.full_url)
        assert url.path == "/i/lists/12345/rss"
        cursor = parse_qs(url.query).get("cursor", [""])[0]
        rows, next_cursor = pages[cursor]
        response = MagicMock()
        response.headers = {"Min-Id": next_cursor}
        response.read.return_value = _list_rss_xml(rows)
        response.__enter__.return_value = response
        return response

    monkeypatch.setattr("media_support.client.compat_urlopen", fake_urlopen)


@pytest.mark.parametrize("global_enabled", [False, True])
@pytest.mark.parametrize("group_enabled", [False, True])
def test_list_rss_applies_group_repost_switch(
    monkeypatch, global_enabled, group_enabled
):
    from scheduler.runner_fetch import SchedulerFetchMixin

    _mock_list_rss(
        monkeypatch,
        {
            "": (
                [
                    ("alice", "104", "original"),
                    ("bob", "103", "old post", "RT by @alice: old post"),
                    ("carol", "102", "my comment<blockquote>quoted post</blockquote>"),
                    ("bob", "101", "reply", "R to @alice: reply"),
                    ("carol", "100", "RT by @alice: literal text"),
                ],
                "",
            )
        },
    )
    runner = SchedulerFetchMixin()
    runner.config = {"basic": {"filter_reposts_enabled": global_enabled}}
    runner.nitter = _client_with_instance()
    runner._log_verbose_info = MagicMock()
    group = SimpleNamespace(
        group_id="g", group_type="list", filter_reposts_enabled=group_enabled
    )

    result = asyncio.run(
        runner._fetch_group_list(
            group,
            0,
            "list:12345",
            20,
            None,
            filter_reposts=runner._effective_filter_reposts(group),
        )
    )
    applies = group_enabled
    expected = (
        ["104", "102", "101", "100"] if applies else ["104", "103", "102", "101", "100"]
    )
    assert [tweet.status_id for tweet in result.tweets] == expected
    assert result.anchor_status_ids == expected
    assert result.retweet_filtered == int(applies)


@pytest.mark.parametrize("watermark", [None, ["100"]])
def test_list_rss_skips_repost_only_page_and_matches_original(monkeypatch, watermark):
    client = _client_with_instance()
    _mock_list_rss(
        monkeypatch,
        {
            "": ([("alice", "100", "old", "RT by @bob: old")], "more"),
            "more": (
                [
                    ("bob", "120", '<img src="/pic/media/example.jpg">'),
                    ("alice", "100", "old"),
                ],
                "later",
            ),
        },
    )
    _, result = asyncio.run(
        client.fetch_list_for_scheduler(
            "12345", watermark, skip_plain_text=True, filter_reposts=True
        )
    )
    assert [tweet.status_id for tweet in result.tweets] == ["120"]
    assert result.scanned_status_ids == result.anchor_status_ids == ["120", "100"]
    assert result.plain_text_filtered == result.reposts_filtered == 1
    assert result.complete and result.reached_watermark is (watermark is not None)


@pytest.mark.parametrize("watermark", [None, ["100"]])
def test_list_rss_entire_feed_filtered_stays_successful(monkeypatch, watermark):
    from scheduler.runner_fetch import SchedulerFetchMixin, SourceStatus

    _mock_list_rss(
        monkeypatch, {"": ([("alice", "100", "old", "RT by @bob: old")], "")}
    )
    runner = SchedulerFetchMixin()
    runner.nitter = _client_with_instance()
    runner._log_verbose_info = MagicMock()
    group = SimpleNamespace(group_id="g", group_type="list")
    result = asyncio.run(
        runner._fetch_group_list(group, 0, "list:12345", 20, watermark)
    )
    assert result.fetch_status == SourceStatus.FILTERED_EMPTY
    assert result.scan_complete and result.retweet_filtered == 1
    assert (
        not result.tweets
        and not result.anchor_status_ids
        and not result.scanned_status_ids
    )


# --- runner_fetch: List RSS success guard & fallback tests ---


def test_fetch_group_list_empty_tweets_complete_does_not_fallback():
    """When RSS returns 0 tweets but scan is complete (e.g. calm period,
    watermark reached), do NOT fallback to HTML — return empty result directly.
    """
    from media_support.client import SchedulerFetchResult
    from scheduler.runner_fetch import SchedulerFetchMixin

    runner = SchedulerFetchMixin()
    runner._log_verbose_info = MagicMock()
    runner._effective_filter_reposts = MagicMock(return_value=True)

    scan_res = SchedulerFetchResult(
        tweets=[],
        scanned_status_ids=["100"],
        anchor_status_ids=["100"],
        latest_status_id="100",
        complete=True,
    )
    runner.nitter = MagicMock()
    runner.nitter.fetch_list_for_scheduler = AsyncMock(
        return_value=("http://nitter:8080", scan_res)
    )
    runner.nitter.fetch_list = MagicMock()

    group = SimpleNamespace(group_id="g1", group_type="list", is_list_group=True)
    res = asyncio.run(runner._fetch_group_list(group, 0, "list:12345", 20, ["100"]))

    assert res.tweets == []
    assert res.scan_complete is True
    runner.nitter.fetch_list_for_scheduler.assert_called_once()
    runner.nitter.fetch_list.assert_not_called()


def test_fetch_group_list_rss_error_falls_back_to_html():
    """When RSS raises an error, it must fallback to HTML fetch_list."""
    from scheduler.runner_fetch import SchedulerFetchMixin

    runner = SchedulerFetchMixin()
    runner._log_verbose_info = MagicMock()
    runner._effective_filter_reposts = MagicMock(return_value=True)

    runner.nitter = MagicMock()
    runner.nitter.fetch_list_for_scheduler = AsyncMock(
        side_effect=RuntimeError("RSS failed")
    )
    mock_tweet = MagicMock(status_id="200")
    runner.nitter.fetch_list = MagicMock(
        return_value=("http://nitter:8080", [mock_tweet])
    )

    group = SimpleNamespace(group_id="g1", group_type="list", is_list_group=True)
    res = asyncio.run(runner._fetch_group_list(group, 0, "list:12345", 20, ["100"]))

    runner.nitter.fetch_list_for_scheduler.assert_called_once()
    runner.nitter.fetch_list.assert_called_once()
    assert len(res.tweets) == 1


def test_fetch_group_list_rss_error_sanitizes_log():
    """RSS failure warning log must sanitize sensitive text in exception."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from scheduler.runner_fetch import SchedulerFetchMixin

    runner = SchedulerFetchMixin()
    runner._log_verbose_info = MagicMock()
    runner._effective_filter_reposts = MagicMock(return_value=True)

    runner.nitter = MagicMock()
    runner.nitter.fetch_list_for_scheduler = AsyncMock(
        side_effect=RuntimeError(
            "connection error to http://admin:pass@internal.net/?token=secret123"
        )
    )
    runner.nitter.fetch_list = MagicMock(return_value=("http://nitter:8080", []))

    group = SimpleNamespace(group_id="g1", group_type="list", is_list_group=True)
    with patch("shared.observability.logger.debug") as mock_warn:
        asyncio.run(runner._fetch_group_list(group, 0, "list:12345", 20, ["100"]))
        assert mock_warn.called
        warning_msg = mock_warn.call_args[0][0]
        assert "pass@" not in warning_msg
        assert "secret123" not in warning_msg
        assert "实例地址" in warning_msg


def test_fetch_group_users_merged_rss_error_sanitizes_log():
    """Merged RSS failure warning log must sanitize sensitive text in exception."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from scheduler.runner_fetch import SchedulerFetchMixin

    runner = SchedulerFetchMixin()
    runner._log_verbose_info = MagicMock()
    runner._effective_filter_reposts = MagicMock(return_value=True)
    runner._fetch_group_user = AsyncMock(
        side_effect=lambda *args, **kwargs: SimpleNamespace(host_attempts=[])
    )

    runner.nitter = MagicMock()
    runner.nitter.fetch_merged_for_scheduler = AsyncMock(
        side_effect=RuntimeError(
            "connection error to http://admin:pass@internal.net/?token=secret123"
        )
    )

    group = SimpleNamespace(
        group_id="g1",
        group_type="blogger",
        is_tag_group=False,
        is_list_group=False,
        is_blogger_group=True,
        send_user_interval=0,
    )
    with patch("shared.observability.logger.debug") as mock_warn:
        asyncio.run(
            runner._fetch_group_users_merged(
                group,
                ["user1", "user2"],
                20,
                skip_plain_text=False,
                scan_watermarks={},
            )
        )
        assert mock_warn.called
        warning_msg = mock_warn.call_args[0][0]
        assert "pass@" not in warning_msg
        assert "secret123" not in warning_msg
        assert "实例地址" in warning_msg


# RSS 解析和兼容接口


def test_client_reexports_original_symbols():
    assert (
        client.SchedulerFetchResult
        is SchedulerFetchResult
        is merged_rss.SchedulerFetchResult
    )
    assert client._split_rss_quote is rss_parser._split_rss_quote
    assert client._has_author_media is rss_parser._has_author_media
    assert client._is_author_image_src is rss_parser._is_author_image_src
    assert client._AuthorMediaDetector is rss_parser._AuthorMediaDetector
    assert NitterClient._merged_rss_url is merged_rss.merged_rss_url
    assert (
        NitterClient.batch_usernames_by_path_length
        is merged_rss.batch_usernames_by_path_length
    )


def test_parse_rss_only_keeps_author_media_and_preserves_filtered_ids():
    image = '<img src="/pic/media%2Fphoto.jpg">'
    descriptions = [
        f"<blockquote>{image}</blockquote>",
        '<img src="/pic/card_img%2Fcover.jpg">',
        f'<a href="/i/article/9">{image}</a>',
        f"<blockquote>quote</blockquote>{image}",
    ]
    items = "".join(
        f"<item><link>/alice/status/{sid}</link>"
        f"<description><![CDATA[{html}]]></description></item>"
        for sid, html in enumerate(descriptions, 1)
    )
    data = f"<rss><channel>{items}</channel></rss>".encode()
    tweets, filtered, scanned, count = rss_parser.parse_rss(
        data, "https://mirror.example", 0, skip_plain_text=True
    )
    assert [tweet.status_id for tweet in tweets] == ["4"]
    assert (filtered, scanned, count) == (3, ["1", "2", "3", "4"], 4)
    assert rss_parser.latest_status_id(scanned) == "1"


def test_client_passes_its_response_limit_to_parser():
    host = NitterClient({})
    host.RSS_RESPONSE_LIMIT = 3
    with pytest.raises(ValueError, match="3 字节"):
        host._parse_rss(b"<rss/>", "", 0)


def test_exact_merged_path_boundary_and_cursor_encoding():
    users = [f"u{i:014d}" for i in range(15)] + ["last_user1"]
    assert len(",".join(users)) == 250
    assert merged_rss.batch_usernames_by_path_length([*users, " @next ", ""]) == [
        users,
        ["next"],
    ]
    assert merged_rss.merged_rss_url("https://mirror.example/", ["@a", "b"], "a+b") == (
        "https://mirror.example/a,b/rss?cursor=a%2Bb"
    )


def test_merged_result_requires_both_complete_scan_and_anchors():
    assert not merged_rss.has_complete_merged_result(None)
    assert not merged_rss.has_complete_merged_result(SchedulerFetchResult([], ["7"]))
    assert not merged_rss.has_complete_merged_result(
        SchedulerFetchResult([], [], complete=True)
    )
    assert merged_rss.has_complete_merged_result(
        SchedulerFetchResult([], ["7"], complete=True)
    )


# 实例轮换重试


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [False, True], ids=["manual", "scheduler"])
@pytest.mark.parametrize("succeeds", [False, True], ids=["exhausted", "early-success"])
async def test_rotation_first_order_and_delay(monkeypatch, scheduled, succeeds):
    hosts = ["https://a.example", "https://b.example", "https://c.example"]
    client = NitterClient({"instances": hosts})
    attempts = []
    sleep = AsyncMock()
    monkeypatch.setattr("media_support.client.asyncio.sleep", sleep)

    def fetch(instance, *args, **kwargs):
        attempts.append(instance)
        if scheduled:
            assert args[-1] is False  # Keep the explicit repost filter through retries.
            assert kwargs == {"path_override": ""}
        if succeeds and instance == hosts[1]:
            if scheduled:
                return SchedulerFetchResult(
                    tweets=["tweet"], scanned_status_ids=["1"], complete=True
                )
            return InstanceFetchResult(tweets=["tweet"], saw_items=True)
        raise RuntimeError(f"{instance} failed")

    if scheduled:
        monkeypatch.setattr(client, "_fetch_for_scheduler_from_instance", fetch)
        operation = client._fetch_tweets_for_scheduler_from_instances(
            "test_user", None, hosts, retry_attempts=2, filter_reposts=False
        )
    else:
        monkeypatch.setattr(client, "_fetch_from_instance", fetch)
        operation = client._fetch_tweets_with_stats_from_instances(
            "test_user", 10, hosts, retry_attempts=2
        )

    if succeeds:
        instance, *_ = await operation
        assert instance == hosts[1]
    else:
        with pytest.raises(RuntimeError, match="failed"):
            await operation
    assert attempts == (hosts[:2] if succeeds else hosts * 2)
    assert sleep.await_args_list == ([] if succeeds else [call(5.0)])


def test_host_skip_mark_and_filter():
    skip = RssRunHostSkip()
    skip.mark("https://nitter.example/a")
    skip.mark("https://nitter.example/b")
    assert skip.filter_instances(
        [
            "https://nitter.example/a",
            "https://other.example/",
            "https://nitter.example/b",
        ]
    ) == ["https://other.example/"]


def test_empty_feed_is_not_marked_as_skip():
    client = NitterClient({"instances": ["https://a.example", "https://b.example"]})
    client.begin_run_host_skip()
    client._mark_run_host_skip("https://a.example", TransientFetchError("HTTP 429"))
    client._mark_run_host_skip("https://b.example", EmptyFeedError("empty"))
    assert client._run_host_skip.is_skipped("https://a.example")
    assert not client._run_host_skip.is_skipped("https://b.example")
    client.end_run_host_skip()
    assert client._run_host_skip is None


def test_instances_for_run_skips_marked():
    client = NitterClient({"instances": ["https://a.example", "https://b.example"]})
    client.begin_run_host_skip()
    client._run_host_skip.mark("https://a.example")
    assert client._instances_for_run(client.instances) == ["https://b.example"]
    client.end_run_host_skip()


def test_nested_begin_end_restores_skip():
    client = NitterClient({"instances": ["https://a.example"]})
    outer = client.begin_run_host_skip()
    outer.mark("https://a.example")
    inner = client.begin_run_host_skip()
    assert not inner.is_skipped("https://a.example")
    client.end_run_host_skip()
    assert client._run_host_skip.is_skipped("https://a.example")
    client.end_run_host_skip()
    assert client._run_host_skip is None


# 全局重试与限流


@pytest.mark.parametrize("operation", ["search", "fetch_user"])
@pytest.mark.parametrize("cooldown", [False, True], ids=["failure", "cooldown"])
def test_global_retry_recovers_with_expected_delay(monkeypatch, operation, cooldown):
    sleep = MagicMock()
    monkeypatch.setattr("media_support.html_backend.pool.time.sleep", sleep)
    pool = HtmlNitterPool(
        PoolConfig(
            instances=["https://a.example", "https://b.example"],
            max_global_retries=2,
            retry_delay_base=5.0,
            retry_delay_on_cooldown=30.0,
        )
    )
    once = MagicMock(
        side_effect=[
            RuntimeError(
                "all instances in cooldown" if cooldown else "all instances failed"
            ),
            ("https://a.example", []),
        ]
    )
    monkeypatch.setattr(
        pool, "_search_once" if operation == "search" else "_fetch_user_once", once
    )
    assert getattr(pool, operation)("test", limit=5) == ("https://a.example", [])
    assert once.call_count == 2
    assert sleep.call_args_list == [call(30.0 if cooldown else 5.0)]


@pytest.mark.parametrize("operation", ["search", "fetch_user"])
def test_global_retry_exhausts_budget_and_propagates_final_error(
    monkeypatch, operation
):
    sleep = MagicMock()
    monkeypatch.setattr("media_support.html_backend.pool.time.sleep", sleep)
    pool = HtmlNitterPool(
        PoolConfig(
            instances=["https://a.example"], max_global_retries=2, retry_delay_base=5.0
        )
    )
    once = MagicMock(side_effect=RuntimeError("persistent failure"))
    monkeypatch.setattr(
        pool, "_search_once" if operation == "search" else "_fetch_user_once", once
    )
    with pytest.raises(RuntimeError, match="persistent failure"):
        getattr(pool, operation)("test", limit=5)
    assert once.call_count == 2
    assert sleep.call_args_list == [call(5.0)]


@pytest.mark.parametrize(
    "probe", [False, True], ids=["validation-error", "explicit-instance"]
)
def test_search_does_not_retry_validation_or_explicit_instance(monkeypatch, probe):
    sleep = MagicMock()
    monkeypatch.setattr("media_support.html_backend.pool.time.sleep", sleep)
    pool = HtmlNitterPool(
        PoolConfig(instances=["https://a.example"], max_global_retries=2)
    )
    error = RuntimeError("instance failed") if probe else ValueError("empty query")
    once = MagicMock(side_effect=error)
    monkeypatch.setattr(pool, "_search_once", once)
    with pytest.raises(type(error), match=str(error)):
        pool.search(
            "test", limit=5, **({"instance": "https://probe.example"} if probe else {})
        )
    assert once.call_count == 1
    sleep.assert_not_called()


def test_global_retry_delay_increases_progressively(monkeypatch):
    sleep = MagicMock()
    monkeypatch.setattr("media_support.html_backend.pool.time.sleep", sleep)
    pool = HtmlNitterPool(
        PoolConfig(
            instances=["https://a.example"], max_global_retries=3, retry_delay_base=5.0
        )
    )
    once = MagicMock(
        side_effect=[
            RuntimeError("fail"),
            RuntimeError("fail"),
            ("https://a.example", []),
        ]
    )
    monkeypatch.setattr(pool, "_search_once", once)
    pool.search("test", limit=5)
    assert once.call_count == 3
    assert sleep.call_args_list == [call(5.0), call(10.0)]


def test_rate_limiter_concurrent_punish_reward_and_cooling():
    limiter = RateLimiter()
    errors = []

    def worker():
        try:
            for _ in range(20):
                limiter.punish("host.example")
                limiter.is_cooling("host.example")
                limiter.reward("host.example")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []


def test_rate_limiter_punish_doubles_until_cap():
    limiter = RateLimiter(
        RateLimitConfig(cooldown_base=30.0, cooldown_cap=300.0, global_min_interval=0)
    )
    assert limiter.punish("h.example") == 30.0
    assert limiter.punish("h.example") == 60.0
    assert limiter.punish("h.example") == 120.0
    assert limiter.punish("h.example") == 240.0
    assert limiter.punish("h.example") == 300.0
    assert limiter.is_cooling("h.example")
    limiter.reward("h.example")
    assert limiter._cooldown_strikes["h.example"] == 0


# 转发过滤


def test_is_pure_retweet_chunk_detects_header():
    rt = """<div class="timeline-item">
      <div class="retweet-header"><span>foo retweeted</span></div>
      <a href="/orig/status/1">x</a>
      <div class="tweet-content">hi</div>
    </div>"""
    assert is_pure_retweet_chunk(rt) is True
    normal = """<div class="timeline-item">
      <a href="/u/status/2">x</a>
      <div class="tweet-content">hello</div>
    </div>"""
    assert is_pure_retweet_chunk(normal) is False


def test_parse_timeline_marks_is_retweet():
    html = """
    <div class="timeline-item">
      <div class="retweet-header">Someone retweeted</div>
      <a class="tweet-date" href="/other/status/11" title="t"></a>
      <div class="tweet-content">rt body</div>
    </div>
    <div class="timeline-item">
      <a class="tweet-date" href="/real/status/22" title="t"></a>
      <div class="tweet-content">orig body</div>
    </div>
    """
    page = parse_timeline_html(html, "https://nitter.example")
    assert len(page.tweets) == 2
    by_id = {t.status_id: t for t in page.tweets}
    assert by_id["11"].is_retweet is True
    assert by_id["22"].is_retweet is False


def test_filter_reposts_enabled_override():
    client = NitterClient.__new__(NitterClient)
    client.filter_reposts_enabled = True
    tweets = [
        TweetItem(text="a", link="https://x.com/watched/status/1", published=""),
        TweetItem(text="b", link="https://x.com/other/status/2", published=""),
    ]
    kept, n = client._filter_reposts(tweets, "watched", enabled=True)
    assert n == 1 and len(kept) == 1 and kept[0].status_id == "1"
    kept2, n2 = client._filter_reposts(tweets, "watched", enabled=False)
    assert n2 == 0 and len(kept2) == 2


def test_effective_group_repost_filter_only_uses_group_switch():
    host = SchedulerFetchMixin.__new__(SchedulerFetchMixin)
    group = SimpleNamespace(filter_reposts_enabled=True)

    for global_enabled, group_enabled, expected in (
        (True, True, True),
        (True, False, False),
        (False, True, True),
        (False, False, False),
    ):
        host.config = {"filter_reposts_enabled": global_enabled}
        group.filter_reposts_enabled = group_enabled
        assert host._effective_filter_reposts(group) is expected


def test_rss_plain_text_filter_uses_effective_repost_override():
    client = NitterClient({})
    rss = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss><channel><item>
      <title>plain repost</title>
      <description>plain repost</description>
      <link>https://nitter.example/other/status/123</link>
      <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>
    </item></channel></rss>"""

    deferred, filtered_count, _, _ = client._parse_rss(
        rss,
        "https://nitter.example",
        0,
        skip_plain_text=True,
        username="watched",
        filter_reposts=True,
    )
    removed_by_plain_text, plain_text_count, _, _ = client._parse_rss(
        rss,
        "https://nitter.example",
        0,
        skip_plain_text=True,
        username="watched",
        filter_reposts=False,
    )

    assert len(deferred) == 1
    assert filtered_count == 0
    assert removed_by_plain_text == []
    assert plain_text_count == 1


def test_paginate_search_drops_is_retweet():
    from media_support.html_backend.pool import HtmlNitterPool, PoolConfig

    pool = HtmlNitterPool.__new__(HtmlNitterPool)
    pool.config = PoolConfig(instances=["https://nitter.example"], max_pages=1)

    page_tweets = [
        TweetItem(
            text="rt",
            link="https://x.com/a/status/1",
            published="",
            is_retweet=True,
        ),
        TweetItem(
            text="ok",
            link="https://x.com/b/status/2",
            published="",
            is_retweet=False,
        ),
    ]

    class Page:
        tweets = page_tweets
        next_cursor = ""

    calls = {"n": 0}

    def fake_get(base, path):
        calls["n"] += 1
        return b"<html></html>"

    pool._get_html = fake_get  # type: ignore

    import media_support.html_backend.pool as pool_mod

    original = pool_mod.parse_timeline_html

    def fake_parse(html, instance, **kwargs):
        return Page()

    pool_mod.parse_timeline_html = fake_parse  # type: ignore
    try:
        # bind method
        out = HtmlNitterPool._paginate_search(
            pool, "https://nitter.example", "#tag", 10, kind="tag"
        )
        unfiltered = HtmlNitterPool._paginate_search(
            pool,
            "https://nitter.example",
            "#tag",
            10,
            kind="tag",
            filter_reposts=False,
        )
    finally:
        pool_mod.parse_timeline_html = original

    assert len(out) == 1
    assert out[0].status_id == "2"
    assert out.raw_item_count == 2
    assert out.retweet_filtered == 1

    assert [tweet.status_id for tweet in unfiltered] == ["1", "2"]
    assert unfiltered.retweet_filtered == 0


def test_retweet_header_inside_tweet_body_not_killed_by_icon():
    # Real Nitter: retweet-header is inside tweet-body, before tweet-content.
    # Footer icon-retweet alone must not mark originals.
    from media_support.html_backend.parser import (
        is_pure_retweet_chunk,
        parse_timeline_html,
    )

    rt = (
        '<div class="timeline-item">'
        '<div class="tweet-body">'
        '<div class="retweet-header"><span class="icon-retweet"></span>Someone retweeted</div>'
        '<a href="/bob/status/2">x</a>'
        '<div class="tweet-content">political long post</div>'
        '<span class="icon-retweet"></span>'
        "</div></div>"
    )
    orig = (
        '<div class="timeline-item">'
        '<div class="tweet-body">'
        '<a href="/alice/status/1">x</a>'
        '<div class="tweet-content">明日方舟 铃兰 cos</div>'
        '<span class="icon-retweet"></span>'
        "</div></div>"
    )
    assert is_pure_retweet_chunk(rt) is True
    assert is_pure_retweet_chunk(orig) is False
    page = parse_timeline_html(rt + orig, "https://nitter.example")
    assert [t.is_retweet for t in page.tweets] == [True, False]


def test_filter_html_plain_text_keeps_media():
    tweets = [
        TweetItem(text="a", link="https://x.com/a/status/1", published=""),
        TweetItem(
            text="b",
            link="https://x.com/b/status/2",
            published="",
            media=[TweetMedia(kind="image", url="https://pbs.twimg.com/media/x")],
        ),
    ]
    kept, filtered = SchedulerFetchMixin._filter_html_tweets_plain_text(
        tweets, skip_plain_text=True
    )
    assert filtered == 1
    assert [tweet.status_id for tweet in kept] == ["2"]


def _html_row(sid: str, *, author: str = "alice", repost: bool = False) -> str:
    header = '<div class="retweet-header">Alice retweeted</div>' if repost else ""
    return (
        f'<div class="timeline-item"><a href="/{author}/status/{sid}#m"></a>'
        f'<div class="tweet-body">{header}<div class="tweet-content">Post {sid}</div></div></div>'
    )


def test_nitter_html_keeps_quote_separate_and_marks_reposts():
    html = (
        '<div class="timeline-item"><a href="/writer/status/20#m"></a>'
        '<div class="tweet-body"><div class="retweet-header">Reader retweeted</div>'
        '<div class="tweet-content">My comment</div>'
        '<div class="quote quote-big"><a class="quote-link" href="/quoted/status/2#m"></a>'
        '<div class="quote-text" dir="auto">Quoted text</div>'
        '<div class="quote-media"><img src="/pic/media%2Fquoted.jpg"></div></div>'
        "</div></div>"
    )
    (tweet,) = parse_timeline_html(html, "https://mirror.example").tweets
    assert tweet.is_retweet
    assert tweet.quote is not None
    assert tweet.quote.username == "quoted"
    assert tweet.quote.text == "Quoted text"
    assert tweet.quote.url == "https://x.com/quoted/status/2"
    assert tweet.text == "My comment"
    assert not tweet.media


@pytest.mark.parametrize("kind", ["list", "tag"])
@pytest.mark.parametrize("across_pages", [False, True])
def test_html_filtered_repost_does_not_match_watermark(monkeypatch, kind, across_pages):
    base = "https://nitter.example"
    pool = HtmlNitterPool(PoolConfig(instances=[base], max_pages=2))
    repost = _html_row("100", repost=True)
    originals = _html_row("120", author="bob") + _html_row("100") + _html_row("80")
    paths = []

    def fake_get(_base, path):
        paths.append(path)
        if across_pages and len(paths) == 1:
            return (
                repost + '<div class="show-more"><a href="?cursor=more">More</a></div>'
            ).encode()
        return (originals if across_pages else repost + originals).encode()

    monkeypatch.setattr(pool, "_get_html", fake_get)
    options = {"filter_reposts": True, "anchor_ids": ["100"]}
    if kind == "list":
        result = pool._paginate_list(base, "123", 20, **options)
    else:
        result = pool._paginate_search(base, "#test", 20, kind="tag", **options)
    assert len(paths) == (2 if across_pages else 1)
    assert [tweet.status_id for tweet in result] == ["120", "100"]
    assert result.anchor_status_ids == ["120", "100", "80"]
    assert result.scan_complete and result.retweet_filtered == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_blogger_nitter_filters_self_reposts(monkeypatch, enabled):
    base = "https://nitter.example"
    client = NitterClient({"basic": {"instances": [base]}})
    items = [
        ("101", "RT by @alice: older text", "older text"),
        ("102", "original text", "original text"),
    ]
    body = "".join(
        f"<item><title>{title}</title><description>{text}</description>"
        f"<link>{base}/alice/status/{sid}</link></item>"
        for sid, title, text in items
    )
    parsed, _, ids, _ = client._parse_rss(
        f"<rss><channel>{body}</channel></rss>".encode(),
        base,
        0,
        username="alice",
        filter_reposts=enabled,
    )
    kept, count = client._filter_reposts(parsed, "alice", enabled=enabled)
    assert (
        [tweet.status_id for tweet in kept]
        == ids
        == (["102"] if enabled else ["101", "102"])
    )
    assert count == int(enabled)
    pool = HtmlNitterPool(PoolConfig(instances=[base]))
    monkeypatch.setattr(
        pool,
        "_get_html",
        lambda *_: (_html_row("101", repost=True) + _html_row("102")).encode(),
    )
    assert [
        tweet.status_id
        for tweet in pool._paginate_user(base, "alice", 10, filter_reposts=enabled)
    ] == ids


@pytest.mark.parametrize("kind", ["list", "tag"])
@pytest.mark.parametrize("other_empty_first", [False, True])
def test_html_repost_only_page_with_remaining_cursor_is_incomplete(
    monkeypatch, kind, other_empty_first
):
    partial = "https://partial.example"
    empty = "https://empty.example"
    instances = [empty, partial] if other_empty_first else [partial, empty]
    pool = HtmlNitterPool(PoolConfig(instances=instances, max_pages=1))
    repost_page = (
        _html_row("100", repost=True)
        + '<div class="show-more"><a href="?cursor=more">More</a></div>'
    ).encode()
    monkeypatch.setattr(
        pool, "_get_html", lambda base, _path: repost_page if base == partial else b""
    )
    if kind == "list":
        _, result = pool.fetch_list("123", 20, filter_reposts=True)
    else:
        _, result = pool.search("#test", 20, kind="tag", filter_reposts=True)
    assert not result and not result.anchor_status_ids
    assert not result.scan_complete and result.retweet_filtered == 1
