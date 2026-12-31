"""被动链接解析、消息处理与群聊仲裁。"""

from __future__ import annotations

import asyncio
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from command_handlers.link_preview import LINK_PREVIEW_MAX_LINKS, LinkPreviewMixin
from delivery.sender import TweetSender
from media_support.service import MediaService
from media_support.status_link import (
    STATUS_LINK_REGEX,
    StatusLink,
    extract_status_links,
    parse_status_link,
)
from media_support.status_resolve import (
    StatusResolveError,
    _tweet_from_fx,
    resolve_status_tweet,
    resolve_status_tweet_async,
)
from rendering.tweets import TweetMessageRenderer
from shared.arbiter import ArbiterContext, EmojiLikeArbiter
from shared.utils import TweetItem, TweetMedia

# 链接识别、解析与消息处理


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
def test_fx_status_preserves_only_boolean_sensitive_marker(marker, expected):
    link = parse_status_link("https://x.com/user/status/123")
    assert link is not None
    payload = {"text": "hello", "possibly_sensitive": marker}
    tweet = _tweet_from_fx(link, {"tweet": payload})
    assert tweet is not None
    assert tweet.possibly_sensitive is expected


def test_extract_accepts_common_hosts_and_strips_query():
    text = (
        "see https://x.com/ErroR_eroi/status/2081668333762687236?s=20 "
        "and http://twitter.com/nasa/status/1 "
        "and www.x.com/foo/status/2 "
        "and mobile.twitter.com/bar/status/3"
    )
    links = extract_status_links(text)
    assert [x.status_id for x in links] == [
        "2081668333762687236",
        "1",
        "2",
        "3",
    ]
    assert links[0].canonical_url == (
        "https://x.com/ErroR_eroi/status/2081668333762687236"
    )


def test_extract_dedupes_and_preserves_order():
    text = (
        "https://x.com/a/status/11 "
        "https://twitter.com/a/status/11?s=1 "
        "https://fxtwitter.com/a/status/11 "
        "fixupx.com/a/status/11 "
        "https://x.com/b/status/22"
    )
    links = extract_status_links(text)
    assert [x.status_id for x in links] == ["11", "22"]


def test_extract_rejects_evil_hosts_and_bad_ids():
    for host in (
        "evil-x.com",
        "x.com.evil.test",
        "evil-fxtwitter.com",
        "evil_fxtwitter.com",
        "fixupx.com.evil.test",
        "例fxtwitter.com",
        "e\u0301fxtwitter.com",
    ):
        url = f"https://{host}/a/status/1"
        assert not re.search(STATUS_LINK_REGEX, url)
        assert extract_status_links(url) == []
        assert parse_status_link(url) is None
    assert parse_status_link("https://x.com/a/status/not-a-number") is None
    assert parse_status_link("https://x.com/a/statuses/") is None


@pytest.mark.parametrize(
    "host", ["x.com", "fxtwitter.com", "fixupx.com", "twittpr.com"]
)
def test_status_link_regex_matches_message(host):
    text = f"看这个 https://{host}/nasa/status/123/photo/1?s=20 啊"
    assert re.search(STATUS_LINK_REGEX, text)
    assert extract_status_links(text) == [
        StatusLink("nasa", "123", "https://x.com/nasa/status/123")
    ]


@pytest.mark.parametrize(
    "text",
    [
        "看这个 (fixupx.com/nasa/status/123)",
        "链接：x.com/nasa/status/123",
        "看这个，fxtwitter.com/nasa/status/123",
        "|twittpr.com/nasa/status/123|",
    ],
)
def test_bare_link_after_punctuation(text):
    assert re.search(STATUS_LINK_REGEX, text)
    assert extract_status_links(text) == [
        StatusLink("nasa", "123", "https://x.com/nasa/status/123")
    ]


def test_extractor_does_not_treat_foreign_url_authority_as_bare_link():
    assert extract_status_links("https://example，fxtwitter.com/nasa/status/123") == []


def test_fx_media_only_empty_text_not_raw_dict():
    """Fx often sets text='' and puts media URL blob in raw_text — do not str(dict)."""
    link = StatusLink(
        "xxiaoyi0721",
        "2081477182787092643",
        "https://x.com/xxiaoyi0721/status/2081477182787092643",
    )
    payload = {
        "tweet": {
            "text": "",
            "raw_text": {
                "text": "https://t.co/kGl5sBFerM",
                "display_text_range": [0, 0],
                "facets": [{"type": "media", "indices": [0, 23]}],
            },
            "url": link.canonical_url,
            "created_at": "Sun Jul 26 20:30:07 +0000 2026",
            "author": {"screen_name": "xxiaoyi0721"},
            "media": {
                "all": [
                    {
                        "type": "photo",
                        "url": "https://pbs.twimg.com/media/HOLkdg8bsAAIBz-.jpg?name=orig",
                    }
                ]
            },
        }
    }
    tweet = _tweet_from_fx(link, payload)
    assert tweet is not None
    assert tweet.text == ""
    assert len(tweet.media) == 1


def test_fx_media_only_status_with_video_keeps_empty_body():
    """A video-only status must not expose author/player metadata as body text."""
    link = StatusLink(
        "yureiyks",
        "2081959562219794868",
        "https://x.com/yureiyks/status/2081959562219794868",
    )
    payload = {
        "tweet": {
            "text": "",
            "raw_text": {
                "text": "https://t.co/rnKeFYWAqs",
                "display_text_range": [0, 0],
            },
            "url": link.canonical_url,
            "created_at": "Wed Jul 29 07:15:37 +0000 2026",
            "author": {"screen_name": "yureiyks"},
            "media": {
                "all": [
                    {
                        "type": "video",
                        "url": "https://video.twimg.com/video.mp4",
                        "variants": [
                            {
                                "content_type": "video/mp4",
                                "bitrate": 1,
                                "url": "https://video.twimg.com/video.mp4",
                            }
                        ],
                    }
                ]
            },
        }
    }

    tweet = _tweet_from_fx(link, payload)

    assert tweet is not None
    assert tweet.text == ""
    assert tweet.translation == ""
    assert [media.kind for media in tweet.media] == ["video"]
    rendered = TweetMessageRenderer.format_tweet(
        0, "yureiyks", tweet, omit_status_url=True
    )
    assert rendered == "@yureiyks · 2026-07-29 15:15\n\n📎 视频/GIF 1 个"


def test_fx_payload_maps_photo_tweet():
    link = StatusLink(
        "ErroR_eroi",
        "2081668333762687236",
        "https://x.com/ErroR_eroi/status/2081668333762687236",
    )
    payload = {
        "tweet": {
            "text": "#ブルアカ",
            "raw_text": {
                "text": "#ブルアカ https://t.co/0TCaUvtsqi",
                "display_text_range": [0, 5],
            },
            "url": link.canonical_url,
            "created_at": "Mon Jul 27 09:09:40 +0000 2026",
            "author": {"screen_name": "ErroR_eroi"},
            "media": {
                "all": [
                    {
                        "type": "photo",
                        "url": "https://pbs.twimg.com/media/HOOSGslacAAx1Ci.jpg?name=orig",
                    }
                ]
            },
        }
    }
    tweet = _tweet_from_fx(link, payload)
    assert tweet is not None
    assert tweet.text == "#ブルアカ"
    assert tweet.username == "ErroR_eroi"
    assert [media.kind for media in tweet.media] == ["image"]
    rendered = TweetMessageRenderer.format_tweet(
        0, "ErroR_eroi", tweet, omit_status_url=True
    )
    assert "#ブルアカ" in rendered
    assert "📎 图片 1 张" in rendered


@pytest.mark.parametrize(
    ("link_url", "payload", "expected_user", "expected_link"),
    [
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "from anon url",
                "url": "https://x.com/i/status/100",
                "author": {"screen_name": "alice"},
            },
            "alice",
            "https://x.com/alice/status/100",
            id="payload-anon-url",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "uppercase placeholder",
                "url": "https://twitter.com/I/status/100?s=20",
                "author": {"username": "alice"},
            },
            "alice",
            "https://x.com/alice/status/100",
            id="payload-uppercase-i-and-username-key",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "i-web-anon",
                "url": "https://x.com/i/web/status/100",
                "author": {"screen_name": "alice"},
            },
            "alice",
            "https://x.com/alice/status/100",
            id="payload-i-web-anon-with-author",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "i-web-anon-no-author",
                "url": "https://x.com/i/web/status/100",
            },
            "i",
            "https://x.com/i/status/100",
            id="payload-i-web-anon-without-author",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "real web account",
                "url": "https://x.com/web/status/100",
                "author": {"screen_name": "other"},
            },
            "web",
            "https://x.com/web/status/100",
            id="real-web-username-preserved",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "fallback id only",
                "url": "http://fx:8787/secret/api/i/status/100",
                "author": {"screen_name": "alice"},
            },
            "alice",
            "https://x.com/alice/status/100",
            id="fallback-anon-with-private-proxy-url",
        ),
        pytest.param(
            "https://x.com/existing/status/100",
            {
                "text": "named link",
                "url": "https://x.com/real_author/status/100",
                "author": {"screen_name": "other"},
            },
            "real_author",
            "https://x.com/real_author/status/100",
            id="existing-real-author-not-overwritten",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "missing author",
                "url": "https://x.com/i/status/100",
            },
            "i",
            "https://x.com/i/status/100",
            id="missing-author-keeps-anon",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "invalid author",
                "url": "https://x.com/i/status/100",
                "author": {"screen_name": "bad user!"},
            },
            "i",
            "https://x.com/i/status/100",
            id="invalid-author-keeps-anon",
        ),
        pytest.param(
            "https://x.com/i/status/100",
            {
                "text": "placeholder author",
                "url": "https://x.com/i/status/100",
                "author": {"screen_name": "I"},
            },
            "i",
            "https://x.com/i/status/100",
            id="placeholder-i-author-ignored",
        ),
        pytest.param(
            "https://x.com/reader/status/999",
            {
                "text": "reposted original",
                "url": "https://x.com/i/status/100",
                "id": "100",
                "author": {"screen_name": "writer"},
                "reposted_by": {"screen_name": "reader"},
            },
            "writer",
            "https://x.com/writer/status/100",
            id="repost-preserves-original-id-and-author",
        ),
    ],
)
def test_fx_status_url_preserves_known_author_and_original_id(
    link_url, payload, expected_user, expected_link
):
    link = parse_status_link(link_url)
    assert link is not None
    tweet = _tweet_from_fx(link, {"tweet": payload})
    assert tweet is not None
    assert tweet.username == expected_user
    assert tweet.link == tweet.x_url == expected_link


@pytest.mark.parametrize("vx_succeeds", [True, False])
def test_resolve_falls_back_across_sources_without_attempt_logs(
    monkeypatch, caplog, vx_succeeds
):
    from urllib.error import HTTPError

    link = StatusLink("u", "9", "https://x.com/u/status/9")
    calls: list[str] = []

    def fake_fetch(url: str, *, timeout: float, proxy_url=None):
        calls.append(url)
        if "fxtwitter" in url:
            raise HTTPError(url, 404, "Not Found", {}, None)
        if not vx_succeeds:
            raise TimeoutError("vx down")
        return {
            "text": "hello from vx",
            "user_screen_name": "u",
            "date": "t",
            "mediaURLs": ["https://pbs.twimg.com/media/x.jpg"],
        }

    monkeypatch.setattr("media_support.status_resolve._fetch_json", fake_fetch)
    # AstrBot's logger does not propagate to the root capture handler.
    host_logger = logging.getLogger("astrbot")
    host_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG, logger="astrbot"):
            if vx_succeeds:
                assert resolve_status_tweet(link, timeout=1).text == "hello from vx"
            else:
                with pytest.raises(StatusResolveError) as error:
                    resolve_status_tweet(link, timeout=1)
                assert str(error.value) == (
                    "fxtwitter: HTTPError(404); vxtwitter: TimeoutError"
                )
    finally:
        host_logger.removeHandler(caplog.handler)
    assert len(calls) == 2
    assert "vxtwitter" in calls[-1]
    assert not caplog.records


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "preferred", "hosts"),
    [
        ("http://fx:8787/k/api/", "FxTwitter", ["http://fx:8787/k/api"]),
        (
            "https://edge.example/api",
            "VxTwitter",
            ["https://api.vxtwitter.com", "https://edge.example/api"],
        ),
        (None, "FxTwitter", ["https://api.vxtwitter.com"]),
    ],
)
async def test_status_custom_route_and_invalid_fx_skip(
    monkeypatch, base, preferred, hosts
):
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        if "api.vxtwitter.com" in url:
            raise TimeoutError()
        return {"tweet": {"text": "public", "url": "http://fx:8787/k/api/u/status/9"}}

    monkeypatch.setattr("media_support.status_resolve._fetch_json", fetch)
    link = parse_status_link("https://x.com/u/status/9")
    request = resolve_status_tweet_async(
        link, preferred_source=preferred, fxtwitter_base_url=base
    )
    if base is None:
        with pytest.raises(StatusResolveError, match="invalid base URL"):
            await request
    else:
        assert (await request).link == link.canonical_url
    assert calls == [host + "/u/status/9" for host in hosts]


@pytest.mark.asyncio
async def test_force_media_ignores_global_disable_and_max_zero(tmp_path, monkeypatch):
    config = {
        "send_image_attachments": False,
        "send_video_attachments": False,
        "max_media_per_tweet": 0,
        "media_max_size_mb": 25,
    }
    service = MediaService(config)
    service.cache_dir = tmp_path

    async def fake_download(media):
        path = tmp_path / "a.jpg"
        path.write_bytes(b"img")
        return path

    monkeypatch.setattr(service, "_download_media_path", fake_download)
    tweet = TweetItem(
        text="hi",
        link="https://x.com/u/status/1",
        published="t",
        media=[TweetMedia("image", "https://pbs.twimg.com/media/a.jpg")],
    )
    # Without force: policy skip
    results = await service.attach_media_with_results([tweet])
    assert results[0].status == "policy_skipped"
    assert tweet.media[0].path is None

    tweet2 = TweetItem(
        text="hi",
        link="https://x.com/u/status/1",
        published="t",
        media=[TweetMedia("image", "https://pbs.twimg.com/media/a.jpg")],
    )
    results2 = await service.attach_media_with_results([tweet2], force_all_media=True)
    assert results2[0].prepared_count == 1
    assert tweet2.media[0].path is not None


def test_renderer_force_flags_emit_image_component(tmp_path):
    path = tmp_path / "a.jpg"
    path.write_bytes(b"x")
    tweet = TweetItem(
        text="#tag",
        link="https://x.com/ErroR_eroi/status/2081668333762687236",
        published="Mon Jul 27 09:09:40 +0000 2026",
        media=[TweetMedia("image", "https://example.com/a.jpg", path=path)],
    )

    def _is_plain(component) -> bool:
        name = type(component).__name__
        return name == "Plain" or name.endswith("Plain")

    def _is_image(component) -> bool:
        name = type(component).__name__
        if name == "Image" or name.endswith("Image"):
            return True
        for attr in ("file", "path"):
            value = getattr(component, attr, None)
            if value and str(path) in str(value):
                return True
        return False

    # Global media off on renderer
    r = TweetMessageRenderer(send_image_attachments=False, send_video_attachments=False)
    comps_off = r.build_components(1, "ErroR_eroi", tweet, link_style="plain")
    assert len(comps_off) == 1
    assert _is_plain(comps_off[0])

    r.send_image_attachments = True
    r.send_video_attachments = True
    comps_on = r.build_components(1, "ErroR_eroi", tweet, link_style="plain")
    assert len(comps_on) >= 2
    assert _is_plain(comps_on[0])
    assert any(_is_image(c) for c in comps_on[1:])
    text = comps_on[0].text
    assert text.startswith("@ErroR_eroi")
    assert "#tag" in text
    assert "原文" not in text  # plain R1: no section title
    assert "📎" in text


@pytest.mark.asyncio
async def test_force_media_uses_isolated_sender_renderer(monkeypatch):
    sender = TweetSender(
        {
            "send_image_attachments": False,
            "send_video_attachments": False,
        }
    )
    original_renderer = sender.renderer
    gate = asyncio.Event()
    observed = []

    async def fake_send(self, *args, **kwargs):
        observed.append(self)
        await gate.wait()
        return True

    monkeypatch.setattr(TweetSender, "_send_with_current_media_flags", fake_send)
    task = asyncio.create_task(sender.send(object(), "u", "i", [], force_media=True))
    for _ in range(100):
        if observed:
            break
        await asyncio.sleep(0)
    assert observed

    forced_sender = observed[0]
    assert forced_sender is not sender
    assert forced_sender.send_image_attachments is True
    assert forced_sender.send_video_attachments is True
    assert sender.renderer is original_renderer
    assert sender.send_image_attachments is False
    assert sender.send_video_attachments is False

    normal_task = asyncio.create_task(
        sender.send(object(), "u", "i", [], force_media=False)
    )
    for _ in range(100):
        if len(observed) >= 2:
            break
        await asyncio.sleep(0)
    assert len(observed) >= 2
    assert observed[1] is sender
    gate.set()
    assert await task is True
    assert await normal_task is True


class _FakePlugin(LinkPreviewMixin):
    def __init__(self, enabled: bool = True):
        self.config = {"auto_parse_tweet_links_enabled": enabled}
        self.translator = SimpleNamespace(
            attach_translations=AsyncMock(return_value=None)
        )
        self.media = SimpleNamespace(
            attach_media_with_results=AsyncMock(return_value=[]),
            cleanup_after_send=MagicMock(),
        )
        self.sender = SimpleNamespace(send=AsyncMock(return_value=True))


def _make_event(*, text: str, sender: str = "100", self_id: str = "200"):
    event = MagicMock()
    event.get_message_str.return_value = text
    event.message_str = text
    event.get_sender_id.return_value = sender
    event.get_self_id.return_value = self_id
    event.unified_msg_origin = "aiocqhttp:GroupMessage:1"
    event.stop_event = MagicMock()
    event.plain_result = lambda s: s
    event.send = AsyncMock()
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,text,sender",
    [
        (False, "https://x.com/a/status/1", "100"),
        (True, "https://x.com/a/status/1", "200"),
        (True, "hello only", "100"),
    ],
    ids=["disabled", "bot-self", "no-link"],
)
async def test_handler_ignores_message(enabled, text, sender):
    plugin = _FakePlugin(enabled=enabled)
    event = _make_event(text=text, sender=sender, self_id="200")
    await plugin._cmd_link_preview_impl(event)
    event.stop_event.assert_not_called()
    plugin.sender.send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["x.com", "fxtwitter.com"])
async def test_handler_processes_and_sends(monkeypatch, host):
    plugin = _FakePlugin(enabled=True)
    event = _make_event(text=f"看 https://{host}/ErroR_eroi/status/2081668333762687236")

    async def fake_resolve(
        link, *, timeout=20.0, media_quality="high", proxy_url=None, **kwargs
    ):
        assert (
            link.canonical_url == "https://x.com/ErroR_eroi/status/2081668333762687236"
        )
        return TweetItem(
            text="#ブルアカ",
            link=link.canonical_url,
            published="t",
            media=[
                TweetMedia("image", "https://pbs.twimg.com/media/example.jpg"),
                TweetMedia("dynamic", "https://video.twimg.com/example.mp4"),
            ],
        )

    monkeypatch.setattr(
        "command_handlers.link_preview.resolve_status_tweet_async",
        fake_resolve,
    )
    log = MagicMock()
    monkeypatch.setattr("command_handlers.link_preview.safe_task_log", log)
    await plugin._cmd_link_preview_impl(event)
    assert log.call_args.kwargs["media_summary"] == "图片 1 张, 视频 1 条"
    event.stop_event.assert_called_once()
    plugin.translator.attach_translations.assert_awaited()
    plugin.media.attach_media_with_results.assert_awaited()
    kwargs = plugin.media.attach_media_with_results.await_args.kwargs
    assert kwargs.get("force_all_media") is True
    plugin.sender.send.assert_awaited()
    send_kwargs = plugin.sender.send.await_args.kwargs
    assert send_kwargs.get("force_media") is True
    assert send_kwargs.get("omit_status_url") is True
    plugin.media.cleanup_after_send.assert_called()


def _mock_preview_sources(monkeypatch, responses):
    fetch = MagicMock(side_effect=responses)
    log = MagicMock()
    monkeypatch.setattr("media_support.status_resolve._fetch_json", fetch)
    monkeypatch.setattr("command_handlers.link_preview.safe_task_log", log)
    return fetch, log


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "marker", "sent"),
    [
        (None, True, False),
        (None, False, True),
        (None, None, True),
        (None, "true", True),
        (None, 1, True),
        (False, True, True),
    ],
)
async def test_handler_applies_global_sensitive_filter_after_vx_fallback(
    monkeypatch, setting, marker, sent
):
    plugin = _FakePlugin()
    plugin.config["basic"] = {"fetch_backend": "nitter"}
    if setting is not None:
        plugin.config["basic"]["filter_manual_and_preview_sensitive_enabled"] = setting
    url = "https://x.com/u/status/77"
    payload = {"text": "test", "user_screen_name": "u"}
    if marker is not None:
        payload["possibly_sensitive"] = marker
    fetch, log = _mock_preview_sources(
        monkeypatch, [TimeoutError("FxTwitter"), payload]
    )

    event = _make_event(text=url)

    await plugin._cmd_link_preview_impl(event)

    assert fetch.call_count == 2
    assert "api.vxtwitter.com" in fetch.call_args.args[0]
    assert plugin.sender.send.await_count == int(sent)
    assert plugin.translator.attach_translations.await_count == int(sent)
    assert plugin.media.attach_media_with_results.await_count == int(sent)
    if sent:
        (tweet,) = plugin.sender.send.await_args.args[3]
        expected_marker = marker if isinstance(marker, bool) else None
        assert tweet.possibly_sensitive is expected_marker
    else:
        assert log.call_args.kwargs["filtered_count"] == 1
        assert not plugin._link_preview_debounce_hit(event.unified_msg_origin, "77")
        assert plugin._claim_link_preview(event.unified_msg_origin, "77")


@pytest.mark.asyncio
async def test_handler_forwards_media_quality_and_proxy_to_resolver(monkeypatch):
    # status 渠道曾经完全绕过 media_quality，拿到的恒是 pbs 原图。
    plugin = _FakePlugin(enabled=True)
    plugin.config["media_quality"] = "low"
    proxy = "http://proxy.example:8080"
    plugin.config["basic"] = {
        "http_proxy_scope": "api",
        "http_proxy_url": proxy,
        "fxtwitter_base_url": "http://fx:8787/api",
    }
    resolve = AsyncMock(
        return_value=TweetItem(
            text="ok", link="https://x.com/u/status/77", published=""
        )
    )
    monkeypatch.setattr(
        "command_handlers.link_preview.resolve_status_tweet_async", resolve
    )
    await plugin._cmd_link_preview_impl(_make_event(text="https://x.com/u/status/77"))
    assert resolve.await_args.kwargs["media_quality"] == "low"
    assert resolve.await_args.kwargs["proxy_url"] == proxy
    assert resolve.await_args.kwargs["fxtwitter_base_url"] == "http://fx:8787/api"


@pytest.mark.asyncio
async def test_handler_caps_links_and_debounces(monkeypatch):
    plugin = _FakePlugin(enabled=True)
    ids = [str(i) for i in range(1, LINK_PREVIEW_MAX_LINKS + 3)]
    text = " ".join(f"https://x.com/u/status/{i}" for i in ids)
    event = _make_event(text=text)
    seen: list[str] = []

    async def fake_resolve(
        link, *, timeout=20.0, media_quality="high", proxy_url=None, **kwargs
    ):
        seen.append(link.status_id)
        return TweetItem(text="t", link=link.canonical_url, published="t", media=[])

    monkeypatch.setattr(
        "command_handlers.link_preview.resolve_status_tweet_async",
        fake_resolve,
    )
    await plugin._cmd_link_preview_impl(event)
    assert seen == ids[:LINK_PREVIEW_MAX_LINKS]

    # Second call same links should debounce all
    seen.clear()
    event2 = _make_event(text=text)
    await plugin._cmd_link_preview_impl(event2)
    assert seen == []


@pytest.mark.asyncio
async def test_handler_deduplicates_concurrent_same_link(monkeypatch):
    plugin = _FakePlugin(enabled=True)
    link_text = "https://x.com/u/status/9"
    resolve_started = asyncio.Event()
    release_resolve = asyncio.Event()
    calls = 0

    async def resolve(
        link, *, timeout=20.0, media_quality="high", proxy_url=None, **kwargs
    ):
        nonlocal calls
        calls += 1
        resolve_started.set()
        await release_resolve.wait()
        return TweetItem(text="ok", link=link.canonical_url, published="t", media=[])

    monkeypatch.setattr(
        "command_handlers.link_preview.resolve_status_tweet_async",
        resolve,
    )
    first = asyncio.create_task(
        plugin._cmd_link_preview_impl(_make_event(text=link_text))
    )
    await resolve_started.wait()
    second = asyncio.create_task(
        plugin._cmd_link_preview_impl(_make_event(text=link_text))
    )
    await asyncio.sleep(0)
    release_resolve.set()
    await asyncio.gather(first, second)

    assert calls == 1
    plugin.sender.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["resolve", "send"])
async def test_preview_debounces_only_after_success(monkeypatch, failure):
    plugin = _FakePlugin(enabled=True)
    url = "https://x.com/u/status/9"
    tweet = TweetItem(text="ok", link=url, published="")
    resolve = AsyncMock(return_value=tweet)
    if failure == "resolve":
        resolve.side_effect = [StatusResolveError("temporary failure"), tweet]
    else:
        plugin.sender.send.side_effect = [False, True]
    monkeypatch.setattr(
        "command_handlers.link_preview.resolve_status_tweet_async", resolve
    )

    for _ in range(3):
        await plugin._cmd_link_preview_impl(_make_event(text=url))
    assert resolve.await_count == 2
    assert plugin.sender.send.await_count == (1 if failure == "resolve" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,first,second",
    [
        ("VxTwitter", "VxTwitter", "FxTwitter"),
        ("FxTwitter", "FxTwitter", "VxTwitter"),
        ("invalid", "FxTwitter", "VxTwitter"),
    ],
)
async def test_preview_source_order_and_summary(monkeypatch, source, first, second):
    plugin = _FakePlugin()
    plugin.config["basic"] = {"link_preview_preferred_source": source}
    fallback_payload = (
        {"tweet": {"text": "fallback", "author": {"screen_name": "u"}}}
        if second == "FxTwitter"
        else {"text": "fallback", "user_screen_name": "u"}
    )
    fetch, log = _mock_preview_sources(
        monkeypatch,
        [TimeoutError(), fallback_payload],
    )

    await plugin._cmd_link_preview_impl(_make_event(text="https://x.com/u/status/9"))
    assert [call.args[0].split("/")[2] for call in fetch.call_args_list] == [
        f"api.{first.lower()}.com",
        f"api.{second.lower()}.com",
    ]
    assert log.call_args.kwargs["instance"] == second
    assert log.call_args.kwargs["failover_trace"] == f"{first} → {second}"
    plugin.sender.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["FxTwitter", "VxTwitter"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_quote_sensitivity_independent_of_outer_post(
    monkeypatch, source, enabled
):
    plugin = _FakePlugin()
    plugin.config["basic"] = {
        "link_preview_preferred_source": source,
        "filter_manual_and_preview_sensitive_enabled": enabled,
    }
    quoted = {"text": "private quote", "possibly_sensitive": True}
    if source == "FxTwitter":
        responses = [
            {
                "tweet": {
                    "text": "comment",
                    "quote": dict(quoted, author={"screen_name": "quoted"}, id="8"),
                }
            }
        ]
    else:
        responses = [
            {
                "text": "comment",
                "qrt": dict(quoted, user_screen_name="quoted", tweetID="8"),
                "qrtURL": "https://twitter.com/i/status/8",
            }
        ]
    fetch, _ = _mock_preview_sources(monkeypatch, responses)
    await plugin._cmd_link_preview_impl(_make_event(text="https://x.com/u/status/9"))
    assert fetch.call_count == len(responses)
    tweet = plugin.sender.send.await_args.args[3][0]
    assert tweet.text == "comment"
    if enabled:
        assert tweet.quote is None
    else:
        assert tweet.quote.username == "quoted"
        assert tweet.quote.text == "private quote"
        assert tweet.quote.possibly_sensitive is True
        assert tweet.quote.url.endswith("/status/8")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"text": "unsafe", "possibly_sensitive": True},
        {"text": "", "qrt": {"text": "unsafe", "possibly_sensitive": True}},
        {
            "text": "RT",
            "possibly_sensitive": False,
            "retweet": {"tweetID": "7", "text": "unsafe", "possibly_sensitive": True},
        },
    ],
)
async def test_vx_sensitive_result_skips_without_fallback_or_translation(
    payload, monkeypatch
):
    plugin = _FakePlugin()
    plugin.config["basic"] = {"link_preview_preferred_source": "VxTwitter"}
    fetch = MagicMock(return_value=payload)
    monkeypatch.setattr("media_support.status_resolve._fetch_json", fetch)
    await plugin._cmd_link_preview_impl(_make_event(text="https://x.com/u/status/9"))
    fetch.assert_called_once()
    assert "api.vxtwitter.com" in fetch.call_args.args[0]
    plugin.translator.attach_translations.assert_not_awaited()
    plugin.media.attach_media_with_results.assert_not_awaited()
    plugin.sender.send.assert_not_awaited()


def test_vx_repost_uses_original_and_keeps_nested_quote(monkeypatch):
    from media_support.status_resolve import resolve_status_tweet

    payload = {
        "text": "RT shortened",
        "user_screen_name": "reader",
        "retweet": {
            "user_screen_name": "writer",
            "tweetID": "7",
            "text": "original",
            "media_extended": [
                {
                    "type": "video",
                    "url": "https://video.twimg.com/file.mp4",
                    "duration_millis": 10333,
                }
            ],
            "qrt": {
                "text": "quote",
                "tweetID": "6",
                "user_screen_name": "quoted",
                "mediaURLs": ["https://pbs.twimg.com/media/b.jpg"],
            },
        },
    }
    fetch = MagicMock(return_value=payload)
    monkeypatch.setattr("media_support.status_resolve._fetch_json", fetch)
    tweet = resolve_status_tweet(
        parse_status_link("https://x.com/reader/status/9"), preferred_source="VxTwitter"
    )
    fetch.assert_called_once()
    assert tweet.is_retweet and tweet.reposted_by == "reader"
    assert tweet.x_url == "https://x.com/writer/status/7"
    assert tweet.text == "original"
    assert tweet.quote.url == "https://x.com/quoted/status/6"
    assert len(tweet.media) == len(tweet.media_candidates) == 1
    assert (
        tweet.media[0].duration_seconds
        == tweet.media_candidates[0].duration_seconds
        == 10.333
    )
    assert (
        TweetMessageRenderer.format_tweet(0, "reader", tweet)
        == "🔁 @reader 转推\n@writer\n\noriginal\n\n引用 @quoted\nquote\n\n📎 视频/GIF 1 个"
    )


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://twitter.com/i/status/8", "https://x.com/i/status/8"),
        ("https://invalid.example/i/status/8", ""),
    ],
)
def test_vx_quote_url_only_is_validated(url, expected):
    from media_support.status_resolve import _tweet_from_vx

    tweet = _tweet_from_vx(
        parse_status_link("https://x.com/user/status/9"),
        {"text": "comment", "qrtURL": url},
    )
    assert (tweet.quote.url if tweet.quote else "") == expected
    if expected:
        text = TweetMessageRenderer.format_tweet(0, "user", tweet, omit_status_url=True)
        assert "引用（未获取到正文）" in text and "https://" not in text


def test_media_short_links_preserve_real_external_links():
    from media_support.status_resolve import _tweet_from_vx

    link = parse_status_link("https://x.com/u/status/1")
    short = "https://t.co/abc"
    photo = "https://pbs.twimg.com/media/a.jpg"
    assert _tweet_from_vx(link, {"text": short, "mediaURLs": [photo]}).text == ""
    assert _tweet_from_vx(link, {"text": short}).text == short
    assert (
        _tweet_from_vx(link, {"text": "go " + short, "mediaURLs": [photo]}).text
        == "go " + short
    )


@pytest.mark.parametrize(
    "original,expected",
    [
        (None, "reader/status/9"),
        ({"text": "original", "user_screen_name": "writer"}, "writer/status/7"),
    ],
)
def test_vx_repost_anonymous_permalink(original, expected):
    from media_support.status_resolve import _tweet_from_vx

    tweet = _tweet_from_vx(
        parse_status_link("https://x.com/reader/status/9"),
        {
            "text": "RT",
            "user_screen_name": "reader",
            "retweetURL": "https://twitter.com/i/status/7",
            "retweet": original,
        },
    )
    assert tweet.link == "https://x.com/" + expected
    assert tweet.username != "i"


@pytest.mark.parametrize(
    "mode,entries,umo,allowed",
    [
        ("不限制", ["1"], "qq:GroupMessage:1", True),
        ("黑名单", [], "qq:GroupMessage:1", True),
        ("白名单", [], "qq:GroupMessage:1", False),
        ("黑名单", [" 1 "], "qq:GroupMessage:1", False),
        ("白名单", ["1"], "other:GroupMessage:1", True),
        ("黑名单", ["qq:GroupMessage:1"], "other:GroupMessage:1", True),
        ("白名单", ["qq:GroupMessage:1"], "qq:GroupMessage:1", True),
        ("白名单", ["qq:GroupMessage:1"], "other:GroupMessage:1", False),
        ("白名单", [], "qq:FriendMessage:1", True),
        ("黑名单", ["1"], "qq:FriendMessage:1", True),
    ],
)
def test_group_preview_scope(mode, entries, umo, allowed):
    plugin = _FakePlugin()
    plugin.config = {
        "basic": {"link_preview_group_mode": mode, "link_preview_groups": entries}
    }
    event = _make_event(text="x")
    event.unified_msg_origin = umo
    event.get_group_id.return_value = "1"
    assert plugin._link_preview_group_allowed(event) is allowed


@pytest.mark.parametrize(
    "umo,private,allowed",
    [
        ("", False, False),
        ("broken", True, True),
        ("qq:GroupMessage:", False, False),
        ("qq:FriendMessage:1", True, True),
    ],
)
def test_preview_whitelist_requires_known_group_or_private_chat(umo, private, allowed):
    plugin = _FakePlugin()
    plugin.config.update(link_preview_group_mode="白名单", link_preview_groups=["1"])
    event = _make_event(text="x")
    event.unified_msg_origin = umo
    event.get_group_id.return_value = ""
    event.is_private_chat.return_value = private
    assert plugin._link_preview_group_allowed(event) is allowed


@pytest.mark.asyncio
async def test_blocked_preview_is_silent_before_arbitration(monkeypatch):
    plugin = _FakePlugin()
    plugin.config.update(link_preview_group_mode="黑名单", link_preview_groups=["1"])
    event = _make_event(text="https://x.com/test/status/123")
    event.get_group_id.return_value = "1"
    resolve = AsyncMock()
    arbiter = AsyncMock()
    monkeypatch.setattr(
        "command_handlers.link_preview.resolve_status_tweet_async", resolve
    )
    monkeypatch.setattr(
        "command_handlers.link_preview.EmojiLikeArbiter.compete", arbiter
    )
    await plugin._cmd_link_preview_impl(event)
    event.stop_event.assert_not_called()
    event.send.assert_not_awaited()
    arbiter.assert_not_awaited()
    resolve.assert_not_awaited()
    plugin.translator.attach_translations.assert_not_awaited()


@pytest.mark.asyncio
async def test_multiple_links_send_one_at_a_time_and_share_only_fallback(monkeypatch):
    from ai.enrichment import TweetTranslator

    plugin = _FakePlugin()
    calls = []

    async def resolve(link, **kwargs):
        calls.append("resolve" + link.status_id)
        return TweetItem(
            text="English message number " + link.status_id,
            link=link.canonical_url,
            published="",
        )

    async def generate(**kwargs):
        calls.append("translate")
        assert "待翻译数据" not in kwargs["prompt"]
        return SimpleNamespace(completion_text="翻译结果")

    async def send(event, user, source, tweets, **kwargs):
        calls.append("send" + tweets[0].status_id)
        return True

    warnings = MagicMock()
    monkeypatch.setattr("ai.provider.safe_block_log", warnings)
    monkeypatch.setattr(
        "command_handlers.link_preview.resolve_status_tweet_async", resolve
    )
    plugin.translator = TweetTranslator(
        SimpleNamespace(llm_generate=generate),
        {
            "translation_provider_id": "p",
            "translate_thinking_mode": "关闭思考",
            "translate_enabled": True,
            "translate_batch_enabled": True,
        },
    )
    plugin.sender.send = send
    await plugin._cmd_link_preview_impl(
        _make_event(text="https://x.com/u/status/11 https://x.com/u/status/22")
    )
    assert calls == [
        "resolve11",
        "translate",
        "send11",
        "resolve22",
        "translate",
        "send22",
    ]
    warnings.assert_called_once()


# 群聊表情仲裁


class _SharedState:
    """模拟某条群消息上的表情贴法状态。"""

    def __init__(self) -> None:
        self.likes: dict[str, set[int]] = {}

    def add(self, emoji_id: int, uid: int) -> None:
        self.likes.setdefault(str(emoji_id), set()).add(uid)

    def users(self, emoji_id: int | str) -> list[int]:
        return sorted(self.likes.get(str(emoji_id), set()))


class _FakeBot:
    """模拟 CQHTTP Bot，通过 __getattr__ 转发（与 aiocqhttp.AsyncApi 一致）。"""

    def __init__(
        self,
        state: _SharedState,
        self_id: int,
        barrier: asyncio.Barrier | None = None,
        *,
        set_throws: bool = False,
        fetch_throws: bool = False,
    ) -> None:
        self.state = state
        self.self_id = self_id
        self.barrier = barrier
        self.fail_set = set_throws
        self.fail_fetch = fetch_throws
        self._first = False

    async def set_msg_emoji_like(
        self,
        message_id: int | None = None,
        emoji_id: int | None = None,
        emoji_type: str | None = None,
        set: bool = True,  # noqa: A002
        **kw: object,
    ) -> None:
        if self.fail_set:
            raise RuntimeError("set_msg_emoji_like rejected")
        if set:
            self.state.add(emoji_id, self.self_id)  # type: ignore[arg-type]

    async def fetch_emoji_like(
        self,
        message_id: int | None = None,
        emoji_id: str | None = None,
        emojiId: str | None = None,
        emojiType: str | None = None,
        count: int | None = None,
        **kw: object,
    ) -> dict:
        if self.fail_fetch:
            raise RuntimeError("fetch_emoji_like failed")
        eid = emojiId or emoji_id
        snapshot = list(self.state.users(eid))  # 先读快照
        if self.barrier is not None and not self._first:
            self._first = True
            await self.barrier.wait()  # Phase 1 对齐后再放行
        return {"emojiLikesList": [{"tinyId": u} for u in snapshot]}


@pytest.fixture
def arbiter():
    arbiter = EmojiLikeArbiter()
    # Keep the event-loop yields. Fake bots publish likes without network delays.
    arbiter._WAIT_SEC = 0
    arbiter._FEEDBACK_WAIT_SEC = 0
    return arbiter


def _ctx(bot: _FakeBot, msg_time: int = 0) -> ArbiterContext:
    return ArbiterContext(message_id=111, msg_time=msg_time, self_id=bot.self_id)


@pytest.mark.asyncio
async def test_phase1_preoccupied_loses_without_set(arbiter):
    """A: 别人已贴 289 → 立即认输，不做任何 set。"""
    st = _SharedState()
    st.add(arbiter._EMOJI_ID, 999)
    bot = _FakeBot(st, 1)
    ok = await arbiter.compete(bot, _ctx(bot))
    assert ok is False


@pytest.mark.asyncio
async def test_single_participant_fast_path_wins(arbiter):
    """B: 单参与者 → 快路径直接赢，不贴 124。"""
    st = _SharedState()
    bot = _FakeBot(st, 1)
    ok = await arbiter.compete(bot, _ctx(bot))
    assert ok is True
    # 贴了 289 但没贴 124
    assert 1 in st.users(arbiter._EMOJI_ID)
    assert st.users(arbiter._FEEDBACK_EMOJI_ID) == []


@pytest.mark.asyncio
async def test_two_bots_concurrent_exactly_one_wins(arbiter):
    """C: 两 Bot 真实并发(msg_time=0) → 恰好一个赢。"""
    st = _SharedState()
    gate = asyncio.Barrier(2)
    b1 = _FakeBot(st, 1, gate)
    b2 = _FakeBot(st, 2, gate)
    r1, r2 = await asyncio.gather(
        arbiter.compete(b1, _ctx(b1, 0)),
        arbiter.compete(b2, _ctx(b2, 0)),
    )
    assert (r1, r2) == (True, False)
    assert st.users(arbiter._EMOJI_ID) == [1, 2]


@pytest.mark.asyncio
async def test_msg_time_rotation_flips_winner(arbiter):
    """C2: msg_time=60 → 起点轮转 → 胜者翻转。"""
    st = _SharedState()
    gate = asyncio.Barrier(2)
    b1 = _FakeBot(st, 1, gate)
    b2 = _FakeBot(st, 2, gate)
    r1, r2 = await asyncio.gather(
        arbiter.compete(b1, _ctx(b1, 60)),
        arbiter.compete(b2, _ctx(b2, 60)),
    )
    assert (r1, r2) == (False, True)
    assert st.users(arbiter._EMOJI_ID) == [1, 2]


@pytest.mark.asyncio
async def test_set_throws_loses(arbiter):
    """D: set_msg_emoji_like 抛异常 → 认输。"""
    st = _SharedState()
    bot = _FakeBot(st, 1, set_throws=True)
    ok = await arbiter.compete(bot, _ctx(bot))
    assert ok is False


@pytest.mark.asyncio
async def test_fetch_throws_degrades_to_win(arbiter):
    """E: fetch_emoji_like 全抛异常 → 兜底算赢（优雅降级：API 不可用时不阻塞解析）。"""
    st = _SharedState()
    bot = _FakeBot(st, 1, fetch_throws=True)
    ok = await arbiter.compete(bot, _ctx(bot))
    assert ok is True


def test_decide_order_deterministic_and_rotates(arbiter):
    """F: _decide_order 同输入同输出；msg_time+60 轮转。"""
    o1 = arbiter._decide_order([2, 1, 3], 1000)
    o2 = arbiter._decide_order([2, 1, 3], 1000)
    o3 = arbiter._decide_order([2, 1, 3], 1060)
    assert o1 == o2
    assert o3 != o1
