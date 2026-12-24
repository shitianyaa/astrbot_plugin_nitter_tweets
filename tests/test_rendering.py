"""推文排版、渲染接口与作者显示。"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

import pytest

import rendering
from media_support.html_backend.parser import parse_timeline_html
from rendering import (
    TweetMessageRenderer,
    components,
    formatting,
    forward_nodes,
    tweets,
)
from shared import TweetItem, TweetMedia, TweetQuote, file_uri
from shared.utils import (
    normalize_external_links,
    restore_nitter_links,
    strip_external_links,
)
from storage.sqlite_serde import SQLiteSerdeMixin
from tests.scheduler_test_helpers import make_tweet

# 推文排版与链接


def _tw(**kw):
    base = {
        "status_id": "1",
        "username": "nasa",
        "text": "Hello #space https://t.co/abc world",
        "x_url": "https://x.com/nasa/status/1",
        "link": "https://x.com/nasa/status/1",
        "published": "2026-07-23 12:00:00",
        "media": [],
        "translation": "",
        "ai_warnings": [],
        "media_warnings": [],
        "is_repost": False,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_telegram_footer_has_explicit_status_link():
    out = TweetMessageRenderer.format_tweet(
        0,
        "nasa",
        _tw(),
        omit_status_url=False,
        link_style="telegram_md",
    )
    first = out.split("\n\n", 1)[0]
    assert first == "**@nasa** · 2026-07-23 12:00"
    assert out.endswith("\n\n[查看原帖](https://x.com/nasa/status/1)")
    assert "原文" not in out
    assert "Hello #space https://t.co/abc world" in out


def test_telegram_header_escapes_author_markdown():
    out = TweetMessageRenderer.format_tweet(
        0,
        "ignored",
        _tw(
            username="real_user",
            x_url="https://x.com/real_user/status/1",
            link="https://x.com/real_user/status/1",
        ),
        omit_status_url=False,
        link_style="telegram_md",
    )
    assert out.startswith("**@real\\_user** · ")


@pytest.mark.parametrize("with_status_url", [False, True])
def test_telegram_author_is_escaped_without_a_status_entry(with_status_url):
    status_url = "https://x.com/real_user_name/status/1" if with_status_url else ""
    tweet = _tw(
        username="real_user_name", link=status_url, x_url=status_url, published=""
    )
    kwargs = {"omit_status_url": with_status_url, "link_style": "telegram_md"}

    text = TweetMessageRenderer.format_tweet(0, "ignored", tweet, **kwargs)
    components = TweetMessageRenderer().build_media_only_components(
        "ignored", tweet, **kwargs
    )

    assert text.splitlines()[0] == r"**@real\_user\_name**"
    assert components[0].text == r"@real\_user\_name"


def test_omit_false_keeps_inline_urls_and_footer_link():
    out = TweetMessageRenderer.format_tweet(
        0,
        "nasa",
        _tw(
            text="Hello https://x.com/a/status/1 world",
            translation="hello https://t.co/x",
        ),
        omit_status_url=False,
        link_style="plain",
    )
    assert "https://t.co/x" in out
    assert "Hello https://x.com/a/status/1 world" in out
    assert out.endswith("\n\nhttps://x.com/nasa/status/1")


def test_omit_false_restores_current_nitter_short_links():
    out = TweetMessageRenderer.format_tweet(
        0,
        "nasa",
        _tw(
            text=(
                "RT @AsumuInori: 名古屋...哭 https://nitter.top/t.co/abc "
                "https://example.com/keep"
            )
        ),
        source="https://nitter.top",
        omit_status_url=False,
        link_style="qq_official_md",
    )

    assert "https://nitter.top/t.co/abc" not in out
    assert "https://t.co/abc" in out
    assert "https://example.com/keep" in out


@pytest.mark.parametrize("link_style", ["plain", "telegram_md", "qq_official_md"])
def test_omit_status_url_only_hides_generated_status_link(link_style):
    tweet = _tw(
        text="Three.js： https://example.com/docs.",
        translation="Guide: https://example.net/start.",
    )

    shown = TweetMessageRenderer.format_tweet(
        1, "nasa", tweet, link_style=link_style, omit_status_url=False
    )
    hidden = TweetMessageRenderer.format_tweet(
        1, "nasa", tweet, link_style=link_style, omit_status_url=True
    )

    assert tweet.x_url in shown
    assert tweet.x_url not in hidden
    assert tweet.text in hidden
    assert tweet.translation in hidden


@pytest.mark.parametrize("link_style", ["plain", "telegram_md", "qq_official_md"])
def test_media_warning_keeps_only_one_generated_status_link(link_style):
    warning = "视频/GIF 下载失败"
    tweet = _tw(media_warnings=[warning])
    shown = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, omit_status_url=False, link_style=link_style
    )
    hidden = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, omit_status_url=True, link_style=link_style
    )

    assert warning in shown and warning in hidden
    assert shown.count(tweet.x_url) == 1
    assert tweet.x_url not in hidden
    if link_style == "plain":
        assert shown.endswith(f"{warning}\n\n{tweet.x_url}")
    else:
        assert shown.endswith(f"{warning}\n\n[查看原帖]({tweet.x_url})")


@pytest.mark.parametrize("link_style", ["plain", "telegram_md", "qq_official_md"])
@pytest.mark.parametrize("omit_status_url", [False, True])
def test_quote_layout_and_platform_links(link_style, omit_status_url):
    tweet = _tw(
        text="My comment https://example.org/info",
        quote=TweetQuote(
            "quoted",
            "Quoted text https://example.org/quoted",
            "https://x.com/quoted/status/2",
        ),
    )
    text = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, omit_status_url=omit_status_url, link_style=link_style
    )
    if link_style == "plain":
        blocks = [
            "@nasa · 2026-07-23 12:00",
            tweet.text,
            f"引用 @quoted\n{tweet.quote.text}",
        ]
        if not omit_status_url:
            blocks.append(tweet.x_url)
    else:
        blocks = [
            "**@nasa** · 2026-07-23 12:00",
            tweet.text,
            f"**引用 @quoted**\n\n> {tweet.quote.text}",
        ]
        if not omit_status_url:
            blocks.append(f"[查看本帖]({tweet.x_url}) · [查看引用]({tweet.quote.url})")
    assert text == "\n\n".join(blocks)


@pytest.mark.parametrize("omit_status_url", [False, True])
def test_onebot_direct_and_raw_merged_messages_use_same_translated_repost_layout(
    omit_status_url,
):
    tweet = TweetItem(
        text="Comment",
        link="https://x.com/original/status/20",
        published="2026-12-06 07:30:18",
        is_retweet=True,
        reposted_by="reader",
        translation="评论",
        quote=TweetQuote("quoted", "Quoted text", "https://x.com/quoted/status/2"),
    )
    restored = SQLiteSerdeMixin._deserialize_tweet(
        SQLiteSerdeMixin._serialize_tweet(tweet)
    )
    assert restored == tweet
    renderer = TweetMessageRenderer(send_batch_summary_enabled=False)
    direct = renderer.build_direct_tweet_components(
        0, "reader", restored, omit_status_url=omit_status_url
    )[0].text
    nodes = renderer.build_merged_onebot_nodes_for_uin(
        "10001", [("reader", "", [restored])], omit_status_url=omit_status_url
    )
    assert len(nodes) == 1
    node = nodes[0]["data"]
    assert direct == node["content"][0]["data"]["text"]
    assert (node["user_id"], node["nickname"]) == ("@original", "@original")
    assert "time" not in node
    expected = "🔁 @reader 转推\n@original · 2026-12-06 07:30 · 译文\n\n评论\n\n原文\nComment\n\n引用 @quoted\nQuoted text"
    if not omit_status_url:
        expected += f"\n\n{tweet.x_url}"
    assert direct == expected


def test_old_history_without_repost_author_and_quote_metadata_remains_sendable():
    tweet = SQLiteSerdeMixin._deserialize_tweet(
        '{"text":"Original text","link":"https://x.com/author/status/1","is_retweet":true}'
    )
    assert (
        TweetMessageRenderer.format_tweet(0, "author", tweet)
        == "🔁 转推\n@author\n\nOriginal text"
    )


@pytest.mark.parametrize("link_style", ["plain", "telegram_md", "qq_official_md"])
@pytest.mark.parametrize("omit_status_url", [False, True])
def test_repost_header_and_footer(link_style, omit_status_url):
    tweet = _tw(
        username="Yje_02",
        x_url="https://x.com/Yje_02/status/20",
        is_retweet=True,
        reposted_by="Boss_rabbit",
        published="2026-12-06 07:30:18",
        text="hello",
    )
    text = TweetMessageRenderer.format_tweet(
        0, "Boss_rabbit", tweet, omit_status_url=omit_status_url, link_style=link_style
    )
    if link_style == "plain":
        byline = "🔁 @Boss_rabbit 转推\n@Yje_02"
        footer = tweet.x_url
    else:
        byline = "🔁 **@Boss\\_rabbit** 转推  \n**@Yje\\_02**"
        footer = f"[查看原帖]({tweet.x_url})"
    blocks = [f"{byline} · 2026-12-06 07:30", tweet.text]
    if not omit_status_url:
        blocks.append(footer)
    assert text == "\n\n".join(blocks)


def test_passive_preview_keeps_links_and_adjacent_text_in_onebot_node():
    body = "10. http://Transitions.dev（6.6k⭐）：43 个以上调好的界面转场动效"
    next_line = "Three.js 和 https://en.wikipedia.org/wiki/Primer_(film)"
    tweet = _tw(text=f"{body}\n{next_line}")

    nodes = TweetMessageRenderer().build_nodes_for_uin(
        uin="10001", username="nasa", instance="status-link", tweets=[tweet]
    )
    text = "".join(
        getattr(component, "text", "") for component in nodes.nodes[0].content
    )

    assert body in text
    assert next_line in text
    assert tweet.x_url not in text


@pytest.mark.parametrize(
    ("link_style", "heading"),
    [("plain", "@nasa"), ("telegram_md", "**@nasa**"), ("qq_official_md", "**@nasa**")],
)
def test_empty_body_omits_placeholder(link_style, heading):
    tweet = _tw(text="   ", translation="")
    out = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, omit_status_url=True, link_style=link_style
    )
    assert out == f"{heading} · 2026-07-23 12:00"


def test_plain_translation_preserves_original_paragraphs():
    tweet = _tw(text="Hello\n\n#space https://t.co/abc world", translation="你好世界")
    assert TweetMessageRenderer.format_tweet(0, "nasa", tweet) == (
        "@nasa · 2026-07-23 12:00 · 译文\n\n你好世界\n\n原文\n" + tweet.text
    )


def test_plain_hide_original_only_translation_body():
    out = TweetMessageRenderer.format_tweet(
        0,
        "nasa",
        _tw(translation="你好世界"),
        omit_status_url=True,
        hide_original_when_translated=True,
        link_style="plain",
    )
    assert "翻译" not in out
    assert "原文" not in out
    assert "· 译文" in out
    assert ">" not in out
    assert "你好世界" in out
    assert "Hello #space" not in out


def test_hide_original_without_translation_keeps_body():
    out = TweetMessageRenderer.format_tweet(
        0,
        "nasa",
        _tw(),
        omit_status_url=True,
        hide_original_when_translated=True,
        link_style="plain",
    )
    assert "原文" not in out
    assert "Hello #space https://t.co/abc world" in out


@pytest.mark.parametrize("link_style", ["plain", "telegram_md", "qq_official_md"])
@pytest.mark.parametrize("hidden", [False, True])
def test_identical_translation_shows_body_once(link_style, hidden):
    tweet = _tw(text="Hello", translation="Hello", published="")
    text = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, link_style=link_style, hide_original_when_translated=hidden
    )
    assert text == ("@nasa" if link_style == "plain" else "**@nasa**") + "\n\nHello"


@pytest.mark.parametrize("link_style", ["telegram_md", "qq_official_md"])
def test_translated_repost_with_quote_and_missing_metadata(link_style):
    tweet = _tw(
        is_retweet=True,
        reposted_by="reader",
        text="Next stop",
        translation="下一站",
        published="",
        quote=TweetQuote("", "one\n\n*two*", ""),
    )
    out = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, link_style=link_style, omit_status_url=False
    )
    assert out == (
        "🔁 **@reader** 转推  \n**@nasa** · 译文\n\n下一站\n\n**原文**\n\nNext stop\n\n"
        "**引用**\n\n> one\n>\n> \\*two\\*\n\n[查看本帖](https://x.com/nasa/status/1)"
    )


def test_plain_media_only_no_empty_placeholder():
    media = SimpleNamespace(
        kind="image",
        url="https://pbs.twimg.com/media/a.jpg",
        is_image=True,
        is_video=False,
        is_dynamic=False,
        local_path=None,
    )
    tw = _tw(
        text="",
        username="u",
        published="t",
        media=[media],
        x_url="https://x.com/u/status/1",
        link="https://x.com/u/status/1",
    )
    out = TweetMessageRenderer.format_tweet(
        0,
        "u",
        tw,
        omit_status_url=True,
        link_style="plain",
    )
    assert "（无正文）" not in out
    assert "(无正文)" not in out
    assert out.startswith("@u · t\n\n")
    assert "📎 图片 1 张" in out
    # author + media summary only
    assert out.count("\n\n") == 1


def test_telegram_translation_and_original_before_footer():
    tweet = _tw(translation="你好世界")
    out = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, omit_status_url=False, link_style="telegram_md"
    )
    assert out == (
        "**@nasa** · 2026-07-23 12:00 · 译文\n\n你好世界\n\n**原文**\n\n"
        f"{tweet.text}\n\n[查看原帖]({tweet.x_url})"
    )


@pytest.mark.parametrize("link_style", ["plain", "telegram_md", "qq_official_md"])
@pytest.mark.parametrize("omit_status_url", [False, True])
def test_missing_time_leaves_no_extra_line(link_style, omit_status_url):
    tweet = _tw(published="", text="hello")
    out = TweetMessageRenderer.format_tweet(
        0, "nasa", tweet, link_style=link_style, omit_status_url=omit_status_url
    )
    byline = "@nasa" if link_style == "plain" else "**@nasa**"
    blocks = [byline, tweet.text]
    if not omit_status_url:
        blocks.append(
            tweet.x_url if link_style == "plain" else f"[查看原帖]({tweet.x_url})"
        )
    assert out == "\n\n".join(blocks)


@pytest.mark.parametrize("omit_status_url", [True, False])
def test_media_only_telegram_header_respects_omit_status_url(omit_status_url):
    tweet = _tw()
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=False)
    comps = r.build_media_only_components(
        "nasa",
        tweet,
        link_style="telegram_md",
        omit_status_url=omit_status_url,
    )
    assert comps
    text = getattr(comps[0], "text", None) or str(comps[0])
    expected = "@nasa" if omit_status_url else f"@nasa · [🔗 查看推文]({tweet.x_url})"
    assert text == expected
    assert tweet.published not in text
    assert "Hello" not in text


def test_build_direct_components_strips_source_instance_links():
    tweet = _tw(
        text="Check status at https://nitter.example.com/nasa/status/123 and extern https://example.com/page",
        media=[],
    )
    r = TweetMessageRenderer(send_image_attachments=False, send_video_attachments=False)
    comps = r.build_direct_components(
        username="nasa",
        instance="https://nitter.example.com",
        tweets=[tweet],
        omit_status_url=False,
    )
    assert comps
    text = getattr(comps[0], "text", "")
    assert "https://nitter.example.com" not in text
    assert "https://x.com/nasa/status/123" in text
    assert "https://example.com/page" in text


def test_build_nodes_for_uin_strips_source_instance_links():
    tweet = _tw(
        text="Check status at https://nitter.example.com/nasa/status/123 and extern https://example.com/page",
        media=[],
    )
    r = TweetMessageRenderer(send_image_attachments=False, send_video_attachments=False)
    nodes = r.build_nodes_for_uin(
        uin="10001",
        username="nasa",
        instance="https://nitter.example.com",
        tweets=[tweet],
        omit_status_url=False,
    )
    assert nodes and len(nodes.nodes) >= 1
    # Check text content in node
    node_content = nodes.nodes[0].content
    text = "".join(getattr(c, "text", "") for c in node_content)
    assert "https://nitter.example.com" not in text
    assert "https://x.com/nasa/status/123" in text
    assert "https://example.com/page" in text


def _img_media(path="a.jpg"):
    return SimpleNamespace(
        path=Path(path),
        url="https://pbs.twimg.com/media/a.jpg",
        is_image=True,
        is_video=False,
    )


def _vid_media(path="v.mp4"):
    return SimpleNamespace(
        path=Path(path),
        url="https://example.com/v.mp4",
        is_image=False,
        is_video=True,
    )


def _kind(component) -> str:
    """Lowercased component kind, tolerant of stubbed astrbot classes (_Plain)."""
    return type(component).__name__.lower().lstrip("_")


def test_pure_media_renderer_has_no_text_in_direct_or_forward_content():
    from delivery import TweetSender

    original = TweetSender(
        {"send_image_attachments": True, "send_video_attachments": True}
    )
    sender = original.without_media_text()
    tweet = _tw(media=[_img_media(), _vid_media()], translation="translated")
    video_only = _tw(media=[_vid_media()])
    batches = [("nasa", "", [tweet, video_only])]
    r = sender.renderer
    direct = r.build_merged_direct_components(
        batches, media_only=True, batch_summary="summary"
    )
    assert [_kind(c) for c in direct] == ["image", "video", "video"]
    for nodes in (
        r.build_onebot_nodes(
            SimpleNamespace(get_self_id=lambda: "1", get_sender_id=lambda: None),
            "nasa",
            "",
            [tweet, video_only],
            media_only=True,
        ),
        r.build_merged_onebot_nodes_for_uin(
            1, batches, media_only=True, batch_summary="summary"
        ),
    ):
        assert len(nodes) == 3
        assert all(node["data"]["content"] for node in nodes)
        assert all(
            segment["type"] in {"image", "video"}
            for node in nodes
            for segment in node["data"]["content"]
        )
    for nodes in (
        r.build_nodes_for_uin(1, "nasa", "", [tweet, video_only], media_only=True),
        r.build_merged_nodes_for_uin(1, batches, media_only=True),
    ):
        assert len(nodes.nodes) == 3
        assert all(node.content for node in nodes.nodes)
        assert all(
            _kind(c) in {"image", "video"} for node in nodes.nodes for c in node.content
        )
    assert r.format_plain("nasa", "", [tweet], media_only=True) == ""
    assert r.format_merged_plain(batches, media_only=True) == ""
    assert r.format_video_attachment_text(1, "nasa", tweet, media_only=True) == ""
    assert original.renderer.hide_media_text is False
    assert (
        _kind(original.renderer.build_media_only_components("nasa", tweet)[0])
        == "plain"
    )


def test_forward_nodes_merge_images_into_tweet_node():
    tweet = _tw(media=[_img_media(), _img_media("b.jpg")])
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=False)
    nodes = r.build_nodes_for_uin(
        uin="10000", username="nasa", instance="", tweets=[tweet]
    )
    # No header args -> no header node; the whole tweet is a single node.
    assert len(nodes.nodes) == 1
    node = nodes.nodes[0]
    kinds = [_kind(c) for c in node.content]
    assert kinds == ["plain", "image", "image"]
    assert (node.uin, node.name) == ("@nasa", "@nasa")


def test_forward_node_identity_prefers_tweet_author():
    tweets = [
        _tw(
            username="cat_a",
            x_url="https://x.com/cat_a/status/1",
            link="https://x.com/cat_a/status/1",
        ),
        _tw(
            username="cat_b",
            x_url="https://x.com/cat_b/status/2",
            link="https://x.com/cat_b/status/2",
        ),
    ]
    r = TweetMessageRenderer(send_image_attachments=False, send_video_attachments=False)
    nodes = r.build_nodes_for_uin(
        uin="10000", username="q:cats", instance="", tweets=tweets
    )
    assert [node.name for node in nodes.nodes] == ["@cat_a", "@cat_b"]
    assert [node.uin for node in nodes.nodes] == ["@cat_a", "@cat_b"]


def test_forward_video_keeps_own_node_with_author_identity():
    tweet = _tw(media=[_img_media(), _vid_media()])
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=True)
    nodes = r.build_nodes_for_uin(
        uin="10000", username="nasa", instance="", tweets=[tweet]
    )
    assert len(nodes.nodes) == 2
    tweet_node, video_node = nodes.nodes
    assert [_kind(c) for c in tweet_node.content] == ["plain", "image"]
    assert [_kind(c) for c in video_node.content] == ["video"]
    video_text = "".join(getattr(c, "text", "") for c in video_node.content)
    assert not video_text
    assert "视频/GIF 附件" not in video_text
    assert (video_node.uin, video_node.name) == ("@nasa", "@nasa")


@pytest.mark.parametrize("omit_status_url", [False, True])
def test_forward_exclude_videos_notice_stays_in_tweet_node(omit_status_url):
    tweet = _tw(media=[_vid_media()])
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=True)
    nodes = r.build_nodes_for_uin(
        uin="10000",
        username="nasa",
        instance="",
        tweets=[tweet],
        exclude_videos=True,
        omit_status_url=omit_status_url,
    )
    raw_nodes = r.build_merged_onebot_nodes_for_uin(
        10000,
        [("nasa", "", [tweet])],
        exclude_videos=True,
        omit_status_url=omit_status_url,
    )
    assert len(nodes.nodes) == 1
    assert len(nodes.nodes[0].content) == 1
    text = nodes.nodes[0].content[0].text
    assert raw_nodes[-1]["data"]["content"] == [r.raw_text(text)]
    assert "视频/GIF 附件发送失败，本次已省略" in text
    assert "已关闭" not in text
    if omit_status_url:
        assert tweet.x_url not in text
    else:
        assert text.endswith(f"\n\n{tweet.x_url}")
        assert text.count(tweet.x_url) == 1


def test_video_disabled_notice_keeps_disabled_wording():
    tweet = _tw(media=[_vid_media()])
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=False)
    nodes = r.build_nodes_for_uin(
        uin="10000",
        username="nasa",
        instance="",
        tweets=[tweet],
    )
    assert len(nodes.nodes) == 1
    texts = "".join(getattr(c, "text", "") for c in nodes.nodes[0].content)
    assert "视频/GIF 发送已关闭，已跳过下载" in texts
    assert "发送失败" not in texts


def test_video_omitted_notice_uses_failed_wording():
    tweet = _tw(
        media=[_vid_media()],
        username="nasa",
        x_url="https://x.com/nasa/status/1",
        link="https://x.com/nasa/status/1",
    )
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=True)
    comps = r.build_video_omitted_notice_components([tweet])
    assert len(comps) == 1
    text = getattr(comps[0], "text", "")
    assert "视频/GIF 附件发送失败，本次已省略" in text
    assert "已关闭" not in text


def test_merged_onebot_nodes_merge_images_and_use_author_identity():
    tweet = _tw(
        username="cat_a",
        x_url="https://x.com/cat_a/status/1",
        link="https://x.com/cat_a/status/1",
        media=[_img_media(), _img_media("b.jpg")],
    )
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=False)
    nodes = r.build_merged_onebot_nodes_for_uin(10000, [("q:cats", "", [tweet])])
    # Merged builders always lead with a header node.
    assert len(nodes) == 2
    assert nodes[0]["data"]["nickname"] == "Nitter"
    node = nodes[1]["data"]
    assert (node["user_id"], node["nickname"]) == ("@cat_a", "@cat_a")
    assert [seg["type"] for seg in node["content"]] == ["text", "image", "image"]


def test_onebot_nodes_merge_images_and_use_author_identity():
    tweet = _tw(media=[_img_media()])
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=False)
    event = SimpleNamespace(get_self_id=lambda: "10001", get_sender_id=lambda: None)
    nodes = r.build_onebot_nodes(event, "nasa", "", [tweet])
    assert len(nodes) == 1
    node = nodes[0]["data"]
    assert (node["user_id"], node["nickname"]) == ("@nasa", "@nasa")
    assert [seg["type"] for seg in node["content"]] == ["text", "image"]


def test_merged_nodes_media_only_single_node_with_author():
    tweet = _tw(text="", media=[_img_media()])
    r = TweetMessageRenderer(send_image_attachments=True, send_video_attachments=False)
    nodes = r.build_merged_nodes_for_uin(
        10000, [("q:cats", "", [tweet])], media_only=True
    )
    assert len(nodes.nodes) == 2
    node = nodes.nodes[1]
    kinds = [_kind(c) for c in node.content]
    assert kinds == ["plain", "image"]
    assert (node.uin, node.name) == ("@nasa", "@nasa")


def test_default_omit_preserves_original_and_translation_urls():
    out = TweetMessageRenderer.format_tweet(
        1,
        "nasa",
        _tw(
            text="Hello https://x.com/a/status/1 world",
            translation="hello https://t.co/x",
        ),
    )
    assert "https://x.com/nasa/status/1" not in out
    assert "原文链接" not in out
    assert "Hello https://x.com/a/status/1 world" in out
    assert "hello https://t.co/x" in out


def test_normalize_external_links_rewrites_nitter_quote_urls():
    assert (
        normalize_external_links("Check http://localhost/nasa/status/123456#m")
        == "Check https://x.com/nasa/status/123456"
    )
    assert (
        normalize_external_links("Check http://localhost:8080/nasa/status/123456#m")
        == "Check https://x.com/nasa/status/123456"
    )
    assert (
        normalize_external_links("Check http://127.0.0.1:8080/user_x/statuses/789")
        == "Check https://x.com/user_x/status/789"
    )
    assert (
        normalize_external_links("Check https://nitter.example.org/alice/status/999#m")
        == "Check https://x.com/alice/status/999"
    )


def test_strip_external_links_removes_localhost_and_orphaned_dashes():
    assert (
        strip_external_links("Quote test\n— http://localhost/nasa/status/123#m")
        == "Quote test"
    )
    assert (
        strip_external_links("Quote test\n\n— http://localhost:8080/nasa/status/123#m")
        == "Quote test"
    )
    assert strip_external_links("— http://localhost/nasa/status/123#m") == ""
    assert strip_external_links("— http://127.0.0.1:8080/nasa/status/123#m") == ""


@pytest.mark.parametrize(
    "source",
    [
        "http://localhost",
        "http://localhost:8080",
        "http://nitter:8080",
        "https://nitter.example.org",
    ],
)
@pytest.mark.parametrize("link_style", ["plain", "telegram_md", "qq_official_md"])
@pytest.mark.parametrize("omit_status_url", [False, True])
def test_renderer_normalizes_localhost_quote_links(source, link_style, omit_status_url):
    tw = _tw(
        text="Great finding!\n— http://localhost:8080/someone/status/123#m",
        translation="Interesting!\n— http://localhost/someone/status/123#m",
        username="nasa",
    )
    out = TweetMessageRenderer.format_tweet(
        0,
        "nasa",
        tw,
        source=source,
        link_style=link_style,
        omit_status_url=omit_status_url,
    )
    assert "localhost" not in out
    assert out.count("https://x.com/someone/status/123") == 2
    assert "Great finding!" in out
    assert "Interesting!" in out


def test_nitter_fallback_restores_only_known_mirror_paths():
    text = (
        "nitter.net/alice/status/7（引用）；http://[fd00::1]:8080/bob/status/8#m\n"
        "http://localhost:8080/alice/status/9#m（引用） http://localhost/t.co/Ab9\n"
        "http://[fd00::1]:8080/about http://nitter-brand.example/bob/status/8\n"
        "http://localhost/about http://localhost/alice/status/9extra\n"
        "https://example.com/go?next=https://nitter.net/cat/status/9\n"
        "https://example.com/go?next=http://localhost/alice/status/9#m\n"
        "https://nitter.net/cat/status/9extra http://Transitions.dev（6.6k⭐）：43"
    )
    restored = restore_nitter_links(text, "http://[fd00::1]:8080")
    expected = text.replace("nitter.net/alice/status/7", "https://x.com/alice/status/7")
    expected = expected.replace(
        "http://[fd00::1]:8080/bob/status/8#m", "https://x.com/bob/status/8"
    )
    expected = expected.replace(
        "http://localhost:8080/alice/status/9#m", "https://x.com/alice/status/9"
    )
    expected = expected.replace("http://localhost/t.co/Ab9", "https://t.co/Ab9")

    assert restored == expected
    assert restore_nitter_links(text, "status-link") == text
    assert restore_nitter_links(text, "FxTwitter") == text
    assert restore_nitter_links(text, "") == text
    assert restore_nitter_links(text, "http://[") == text


def test_nitter_fallback_preserves_piped_url_boundaries():
    text = (
        "https://piped.video/watch?v=abcDEFG1234（回放）。\n"
        "https://piped.video/watch?v=abcDEFG1234&t=30 https://piped.video/abcDEFG1234?si=abc.\n"
        "https://example.com/redirect?next=https://piped.video/abcDEFG1234\n"
        "https://piped.video/watch?v=abc https://piped.video/channel/UC123"
    )
    expected = (
        "https://youtu.be/abcDEFG1234（回放）。\n"
        "https://youtu.be/abcDEFG1234?t=30 https://youtu.be/abcDEFG1234?si=abc.\n"
        "https://example.com/redirect?next=https://piped.video/abcDEFG1234\n"
        "https://piped.video/watch?v=abc https://piped.video/channel/UC123"
    )

    assert restore_nitter_links(text, "http://nitter:8080") == expected
    assert restore_nitter_links(text, "status-link") == text


def test_normalize_external_links_does_not_rewrite_arbitrary_urls():
    assert (
        normalize_external_links("https://example.com/alice/status/999")
        == "https://example.com/alice/status/999"
    )
    assert (
        normalize_external_links("https://github.com/torvalds/status/12345")
        == "https://github.com/torvalds/status/12345"
    )
    assert (
        normalize_external_links("https://status.io/team/status/123")
        == "https://status.io/team/status/123"
    )


def test_strip_external_links_preserves_legitimate_dash_lines():
    text = "第一段\n—\n第二段\n——\n第三段"
    assert strip_external_links(text) == text


def test_build_image_node_has_no_repeated_caption():
    """Images ride in the tweet node; the caption text stays single and leading."""
    renderer = TweetMessageRenderer()
    tweet = _tw()
    tweet.media.append(_img_media())
    components = renderer.build_components(
        1,
        "nasa",
        tweet,
        source="https://nitter.example",
        include_images=True,
        include_videos=False,
        omit_status_url=False,
    )
    plains = [c for c in components if "plain" in type(c).__name__.lower()]
    assert len(plains) == 1
    images = [c for c in components if "image" in type(c).__name__.lower()]
    assert len(images) == 1

    raw_content = renderer._build_onebot_tweet_content(
        1,
        "nasa",
        "https://nitter.example",
        tweet,
        include_videos=False,
        include_images=True,
        omit_status_url=False,
    )
    assert [part["type"] for part in raw_content] == ["text", "image"]


@pytest.mark.parametrize("class_call", [False, True], ids=["instance", "class"])
def test_video_attachment_caption_and_node_contract(class_call):
    renderer = TweetMessageRenderer()
    formatter = TweetMessageRenderer if class_call else renderer
    tweet = _tw()
    caption = formatter.format_video_attachment_text(
        1,
        "nasa",
        tweet,
        omit_status_url=False,
        hide_original_when_translated=False,
        link_style="plain",
    )
    assert "视频" in caption or "GIF" in caption
    assert "nasa" in caption.lower()
    assert tweet.link in caption
    components = renderer.build_video_node_components(
        1,
        "nasa",
        tweet,
        _vid_media(),
        omit_status_url=False,
        hide_original_when_translated=False,
        link_style="plain",
    )
    assert [_kind(component) for component in components] == ["video"]


@pytest.mark.parametrize("style", ["plain", "telegram_md", "qq_official_md"])
@pytest.mark.parametrize(
    "body,quoted", [("正文译文", ""), ("", "引用译文"), ("正文译文", "引用译文")]
)
def test_quote_translation_visibility_after_history_roundtrip(style, body, quoted):
    tweet = TweetItem(
        text="MainText",
        link="https://x.com/nasa/status/1",
        published="",
        translation=body,
        quote=TweetQuote(
            "other", "QuoteText", "https://x.com/other/status/2", translation=quoted
        ),
    )
    restored = SQLiteSerdeMixin._deserialize_tweet(
        SQLiteSerdeMixin._serialize_tweet(tweet)
    )
    assert restored == tweet
    for hide in (True, False):
        output = TweetMessageRenderer.format_tweet(
            0, "nasa", restored, link_style=style, hide_original_when_translated=hide
        )
        assert ("MainText" in output) == (not hide or not body)
        assert ("QuoteText" in output) == (not hide or not quoted)
        assert body in output and quoted in output


# 渲染模块与兼容接口


def test_rendering_reexports_share_the_original_objects():
    assert rendering.TweetMessageRenderer is tweets.TweetMessageRenderer
    for name in ("TweetBatch", "format_twitter_trends", "render_source_label"):
        assert (
            getattr(rendering, name)
            is getattr(tweets, name)
            is getattr(formatting, name)
        )
    assert TweetMessageRenderer.format_batch_summary is formatting.format_batch_summary
    assert TweetMessageRenderer.raw_media is forward_nodes.raw_media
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
    assert TweetMessageRenderer.qq_official_markdown_text(text) == expected
    link = r"[a\_b](https://example.org/a_%28b%29)"
    assert formatting.telegram_markdown_link("a_b", url) == link
    assert TweetMessageRenderer.telegram_markdown_link("a_b", url) == link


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
    renderer = TweetMessageRenderer(send_batch_summary_enabled=False)
    full = formatting.format_tweet(*args, **options)
    short = formatting.format_tweet_with_source(
        *args, **options, send_batch_summary_enabled=False
    )
    assert "译文\nhttps://example.org/a" in full
    assert "引用译文" in full and "quoted" not in full and "original" not in full
    assert full.replace("📎 图片 1 张\n\n", "") == short
    assert "📎 图片 1 张" in full and tweet.x_url in short
    assert TweetMessageRenderer.format_tweet(*args, **options) == full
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
        TweetMessageRenderer.format_video_attachment_text(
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
    renderer = TweetMessageRenderer(send_batch_summary_enabled=False)
    assert (
        forward_nodes._source_node_name(key)
        == formatting.render_source_label(key)
        == label
    )
    assert (
        forward_nodes._author_node_identity(key, tweet)
        == TweetMessageRenderer._author_node_identity(key, tweet)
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
        TweetMessageRenderer.format_video_attachment_text(
            1, key, tweet, media_only=True
        )
        == label
    )
    assert renderer.format_video_attachment_text(1, key, tweet, media_only=True) == ""


def test_group_summary_and_notice_without_summary():
    tweet = TweetItem("body", "https://x.com/a/status/1", "")
    batches = [("q:moon", "", [tweet]), ("q:moon", "", [tweet])]
    renderer = TweetMessageRenderer(send_batch_summary_enabled=False)
    summary = "📬 space · 1 个搜索订阅 · 2 条新推文"
    assert (
        formatting.format_merged_header(batches, "space")
        == TweetMessageRenderer.format_merged_header(batches, "space")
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
    renderer = TweetMessageRenderer(
        send_video_attachments=True, send_batch_summary_enabled=False
    )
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


# 搜索结果作者名


def test_display_username_prefers_link_author_for_query_keys():
    tweet = TweetItem(
        text="body text here",
        link="https://x.com/AuthorName/status/42",
        published="",
    )
    assert TweetMessageRenderer.display_username("#tagquery", tweet) == "AuthorName"
    assert TweetMessageRenderer.display_username("q:#tagquery", tweet) == "AuthorName"
    assert TweetMessageRenderer.display_username("AuthorName", tweet) == "AuthorName"
    explicit_author = SimpleNamespace(username="realuser")
    assert TweetMessageRenderer.display_username("#标签", explicit_author) == "realuser"
    assert (
        TweetMessageRenderer.display_username("q:#tag", explicit_author) == "realuser"
    )


def test_format_tweet_search_query_not_as_author():
    tweet = TweetItem(
        text="hello body",
        link="https://x.com/RealUser/status/99",
        published="",
    )
    text = TweetMessageRenderer.format_tweet(
        1, "#蔚蓝档案", tweet, omit_status_url=True
    )
    assert "@RealUser" in text
    assert "#蔚蓝档案" not in text.split("原文")[0]
    assert "hello body" in text


def test_format_tweet_telegram_header_has_explicit_link_not_query():
    tweet = TweetItem(
        text="visible body for link",
        link="https://x.com/RealUser/status/99",
        published="",
    )
    text = TweetMessageRenderer.format_tweet(
        1, "#tag", tweet, link_style="telegram_md", omit_status_url=False
    )
    assert text.startswith("**@RealUser**\n\n")
    assert text.endswith("\n\n[查看原帖](https://x.com/RealUser/status/99)")
    assert "visible body for link" in text
    assert not text.startswith("[#tag]")


def test_parse_timeline_extracts_body_and_username():
    html = """
    <div class="timeline-item ">
      <a class="tweet-link" href="/SomeUser/status/12345">x</a>
      <div class="tweet-content media-body" dir="auto">Hello <b>world</b></div>
    </div>
    """
    page = parse_timeline_html(html, "https://nitter.example")
    assert len(page.tweets) == 1
    assert page.tweets[0].username == "SomeUser"
    assert "Hello world" in page.tweets[0].text
    assert page.tweets[0].status_id == "12345"


class MediaOnlyRenderingTest(unittest.TestCase):
    def test_media_only_renderer_does_not_leak_body_or_link(self):
        renderer = TweetMessageRenderer(
            send_image_attachments=True,
            send_video_attachments=True,
        )
        tweet = make_tweet("NASA", "101")
        tweet.text = "secret body"
        tweet.translation = "secret translation"
        tweet.media = [
            TweetMedia("image", "https://example.test/101.jpg", path=Path("101.jpg"))
        ]

        text = renderer.format_plain(
            "NASA",
            "https://nitter.test",
            [tweet],
            media_only=True,
        )

        self.assertIn("@NASA", text)
        self.assertNotIn("secret body", text)
        self.assertNotIn("secret translation", text)
        self.assertNotIn("https://x.com", text)

    def test_media_only_onebot_video_retry_does_not_leak_link(self):
        renderer = TweetMessageRenderer(
            send_image_attachments=True,
            send_video_attachments=True,
        )
        tweet = make_tweet("NASA", "101")
        tweet.text = "secret body"
        tweet.media = [
            TweetMedia("video", "https://example.test/101.mp4", path=Path("101.mp4"))
        ]

        nodes = renderer.build_merged_onebot_nodes_for_uin(
            10000,
            [("NASA", "https://nitter.test", [tweet])],
            exclude_videos=True,
            media_only=True,
        )
        rendered = repr(nodes)

        self.assertIn("@NASA", rendered)
        self.assertNotIn("secret body", rendered)
        self.assertNotIn("https://x.com", rendered)
