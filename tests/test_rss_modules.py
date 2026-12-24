"""RSS 独立模块与 NitterClient 兼容入口。"""

import pytest

from media_support import (
    NitterClient,
    SchedulerFetchResult,
    client,
    merged_rss,
    rss_parser,
)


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
