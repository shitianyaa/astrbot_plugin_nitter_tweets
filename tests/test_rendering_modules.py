"""Direct module contracts and compatibility with the renderer facade."""

from pathlib import Path

import pytest

import rendering
from rendering import TweetMessageRenderer as Renderer
from rendering import components, formatting, forward_nodes, tweets
from shared import TweetItem, TweetMedia, TweetQuote, file_uri


def test_rendering_reexports_share_the_original_objects():
    assert rendering.TweetMessageRenderer is tweets.TweetMessageRenderer
    for name in ("TweetBatch", "format_twitter_trends", "render_source_label"):
        assert (
            getattr(rendering, name)
            is getattr(tweets, name)
            is getattr(formatting, name)
        )
    assert Renderer.format_batch_summary is formatting.format_batch_summary
    assert Renderer.raw_media is forward_nodes.raw_media
    assert (
        formatting.format_twitter_trends(
            [{"name": " "}, {"name": "Moon", "context": "science"}]
        )
        == "🔥 Twitter/X 实时趋势热搜榜\n\n1. Moon (science)\n\n数据来源：FxTwitter / X"
    )


def test_markdown_keeps_balanced_parentheses_and_breaks_qq_link_syntax():
    url = "https://example.org/a_(b)"
    assert formatting.split_url_trailing_punctuation(url + ")。") == (url, ")。")
    text = f"  # a_b [x](y)\n({url})。"
    expected = "  \\# a\\_b [x]\u200b(y)\n(https://example.org/a_%28b%29)。"
    assert formatting.qq_official_markdown_text(text) == expected
    assert Renderer.qq_official_markdown_text(text) == expected
    link = r"[a\_b](https://example.org/a_%28b%29)"
    assert formatting.telegram_markdown_link("a_b", url) == link
    assert Renderer.telegram_markdown_link("a_b", url) == link


@pytest.mark.parametrize("style", ["plain", "qq_official_md", "telegram_md"])
def test_partial_translation_quote_and_summary_overrides(style):
    tweet = TweetItem(
        "original https://example.org/a",
        "https://x.com/a_b/status/7",
        "",
        translation="译文",
        translation_partial=True,
        quote=TweetQuote(
            "other", "quoted", "https://x.com/other/status/8", translation="引用译文"
        ),
        media=[TweetMedia("image", "photo")],
    )
    args = (3, "q:moon", tweet)
    options = dict(
        link_style=style, omit_status_url=False, hide_original_when_translated=True
    )
    renderer = Renderer(send_batch_summary_enabled=False)
    full = formatting.format_tweet(*args, **options)
    short = formatting.format_tweet_with_source(
        *args, **options, send_batch_summary_enabled=False
    )
    assert "译文\nhttps://example.org/a" in full
    assert "引用译文" in full and "quoted" not in full and "original" not in full
    assert full.replace("📎 图片 1 张\n\n", "") == short
    assert "📎 图片 1 张" in full and tweet.x_url in short
    assert Renderer.format_tweet(*args, **options) == full
    assert (
        renderer.format_tweet(*args, **options, send_batch_summary_enabled=True) == full
    )
    assert (
        renderer.format_tweet_with_source(
            *args, **options, send_batch_summary_enabled=None
        )
        == short
    )
    assert (
        Renderer.format_video_attachment_text(
            *args, **options, send_batch_summary_enabled=False
        )
        == short + "\n\n视频/GIF 附件"
    )


@pytest.mark.parametrize(
    ("key", "label"),
    [("q:#moon", "搜索「#moon」"), ("list:123", "List 123"), ("", "@unknown")],
)
def test_media_only_source_labels_and_hidden_text(key, label):
    tweet = TweetItem("", "", "")
    batch = (key, "", [tweet])
    renderer = Renderer(send_batch_summary_enabled=False)
    assert (
        forward_nodes._source_node_name(key)
        == formatting.render_source_label(key)
        == label
    )
    assert (
        forward_nodes._author_node_identity(key, tweet)
        == Renderer._author_node_identity(key, tweet)
        == label
    )
    assert (
        formatting.format_plain(*batch, media_only=True)
        == renderer.format_plain(*batch, media_only=True)
        == label
    )
    renderer.hide_media_text = True
    assert (
        formatting.format_merged_plain([batch], media_only=True, hide_media_text=True)
        == renderer.format_merged_plain([batch], media_only=True)
        == ""
    )
    assert (
        Renderer.format_video_attachment_text(1, key, tweet, media_only=True) == label
    )
    assert renderer.format_video_attachment_text(1, key, tweet, media_only=True) == ""


def test_group_summary_and_notice_without_summary():
    tweet = TweetItem("body", "https://x.com/a/status/1", "")
    batches = [("q:moon", "", [tweet]), ("q:moon", "", [tweet])]
    renderer = Renderer(send_batch_summary_enabled=False)
    summary = "📬 space · 1 个搜索订阅 · 2 条新推文"
    assert (
        formatting.format_merged_header(batches, "space")
        == Renderer.format_merged_header(batches, "space")
        == summary
    )
    assert renderer.format_merged_header(batches, batch_summary="override") == ""
    options = dict(notices=[" ", " notice "], header_text="header")
    assert (
        formatting.format_plain(
            *batches[0], **options, send_batch_summary_enabled=False
        )
        == renderer.format_plain(*batches[0], **options)
        == "⚠️\n- notice\n\n@a\n\nbody"
    )


def test_forward_media_segments_and_component_order():
    image = TweetMedia("image", "photo", Path("a.jpg"))
    video = TweetMedia("dynamic", "clip", Path("b.mp4"))
    tweet = TweetItem("body", "https://x.com/real/status/7", "", media=[image, video])
    batch = ("list:123", "", [tweet])
    renderer = Renderer(send_video_attachments=True, send_batch_summary_enabled=False)
    custom = {"type": "image", "data": {"file": "custom"}}

    def segment(media):
        return custom if media is image else None

    assert forward_nodes.raw_media(image, segment) is custom
    fallback = {"type": "video", "data": {"file": file_uri(video.path)}}
    assert forward_nodes.raw_media(video, segment) == fallback
    raw = forward_nodes.build_merged_onebot_nodes_for_uin(
        renderer, 1, [batch], media_segment_builder=segment
    )
    assert raw == renderer.build_merged_onebot_nodes_for_uin(
        1, [batch], media_segment_builder=segment
    )
    assert [node["data"]["nickname"] for node in raw] == ["@real", "@real"]
    assert [node["data"]["content"] for node in raw] == [
        [forward_nodes.raw_text("@real\n\nbody"), custom],
        [fallback],
    ]
    nodes = forward_nodes.build_nodes_for_uin(renderer, 1, *batch).nodes
    assert [node.name for node in nodes] == ["@real", "@real"]
    direct = components.build_direct_components(renderer, *batch)
    assert direct[0].text == nodes[0].content[0].text == "@real\n\nbody"
    assert [type(item) for item in direct] == [
        components.Plain,
        components.Image,
        components.Video,
    ]
    assert [type(item) for node in nodes for item in node.content] == [
        type(item) for item in direct
    ]
