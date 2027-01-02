"""平台适配器选择、消息发送与拒收处理。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from astrbot.api.message_components import Plain
from astrbot.core.message.message_event_result import MessageChain

import delivery.qq_official as qq_official_delivery_module
import delivery.telegram as telegram_delivery_module
from delivery import SendOutcome, TweetSender
from delivery.default import DefaultDeliveryAdapter, build_message_chain
from delivery.onebot import OneBotDeliveryAdapter
from delivery.outcomes import SendAttempt
from delivery.platforms import (
    PlatformDeliveryRegistry,
    PlatformProfile,
    PlatformResolver,
)
from delivery.qq_official import QQOfficialDeliveryAdapter
from delivery.telegram import TelegramDeliveryAdapter, _TelegramClientWithoutLinkPreview
from rendering.tweets import TweetMessageRenderer
from scheduler.runner_send import SchedulerSendMixin
from shared import TweetItem, TweetMedia, TweetQuote
from shared.delivery_trace import take_delivery_trace, trace_delivery_task

# 平台识别与 Telegram 发送


def test_event_custom_platform_id_keeps_telegram_type_candidates():
    event = SimpleNamespace(
        get_platform_id=lambda: "tg-main",
        get_platform_name=lambda: "telegram",
        platform_meta=SimpleNamespace(
            id="tg-main",
            name="Telegram",
            type="telegram",
        ),
        platform=None,
        platform_inst=None,
        bot=None,
    )

    profile = PlatformResolver().from_event(event)

    assert profile.platform_id == "tg-main"
    assert "telegram" in profile.normalized_types
    assert profile.is_telegram is True


@pytest.mark.parametrize(
    "platform_type",
    ["aiocqhttp", "onebot", "onebot_v11", "napcat", "snowluma"],
)
def test_private_qq_platform_types_use_onebot_delivery(platform_type):
    profile = PlatformResolver().from_umo(None, f"{platform_type}:GroupMessage:123")

    adapter = PlatformDeliveryRegistry().adapter_for(None, profile)

    assert profile.is_onebot is True
    assert profile.is_qq_official is False
    assert isinstance(adapter, OneBotDeliveryAdapter)
    assert adapter.supports_merged_forward is True
    assert adapter.should_split_direct_images is True
    assert adapter.should_split_direct_videos is True


@pytest.mark.parametrize(
    "platform_type",
    ["qq_official", "qq_official_webhook", "qqofficial", "qqofficial_webhook"],
)
def test_qq_official_event_stays_out_of_onebot_even_with_call_action(platform_type):
    event = SimpleNamespace(
        get_platform_id=lambda: "official-bot",
        get_platform_name=lambda: platform_type,
        platform_meta=SimpleNamespace(
            id="official-bot",
            name=platform_type,
            type=platform_type,
        ),
        platform=None,
        platform_inst=None,
        bot=SimpleNamespace(call_action=lambda *args, **kwargs: None),
    )

    profile = PlatformResolver().from_event(event)
    adapter = PlatformDeliveryRegistry().adapter_for(None, profile)

    assert profile.is_qq_official is True
    assert profile.is_onebot is False
    assert isinstance(adapter, QQOfficialDeliveryAdapter)
    assert isinstance(adapter, DefaultDeliveryAdapter)
    assert adapter.supports_merged_forward is False
    assert adapter.should_split_direct_images is True
    assert adapter.should_split_direct_videos is True


@pytest.mark.parametrize(
    "platform_type",
    ["qq_official", "qq_official_webhook", "qqofficial", "qqofficial_webhook"],
)
def test_qq_official_umo_uses_official_adapter(platform_type):
    profile = PlatformResolver().from_umo(
        None,
        f"{platform_type}:GroupMessage:group-openid",
    )

    adapter = PlatformDeliveryRegistry().adapter_for(None, profile)

    assert profile.is_qq_official is True
    assert profile.is_onebot is False
    assert isinstance(adapter, QQOfficialDeliveryAdapter)


@pytest.mark.parametrize("instance_id", ["qq", "qq_official", "qqofficial"])
def test_resolved_onebot_metadata_takes_priority_over_instance_id(instance_id):
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(
            id=instance_id,
            name="aiocqhttp",
            type="aiocqhttp",
        ),
        config={"type": "qq_official"},
    )
    context = SimpleNamespace(
        get_platform_inst=lambda platform_id: (
            platform if platform_id == instance_id else None
        )
    )

    profile = PlatformResolver().from_umo(
        context,
        f"{instance_id}:GroupMessage:123",
    )
    adapter = PlatformDeliveryRegistry().adapter_for(None, profile)

    assert profile.normalized_types == {"aiocqhttp"}
    assert profile.is_onebot is True
    assert profile.is_qq_official is False
    assert isinstance(adapter, OneBotDeliveryAdapter)


def test_legacy_qq_instance_id_is_not_treated_as_qq_official():
    profile = PlatformResolver().from_umo(None, "qq:GroupMessage:123")
    adapter = PlatformDeliveryRegistry().adapter_for(None, profile)

    assert profile.is_qq_official is False
    assert profile.is_onebot is False
    assert profile.should_split_qq_direct_images is True
    assert profile.should_split_qq_direct_videos is True
    assert isinstance(adapter, DefaultDeliveryAdapter)


class _TelegramClient:
    def __init__(self):
        self.message_kwargs = None

    async def send_message(self, **kwargs):
        self.message_kwargs = kwargs


class _TelegramEvent:
    def __init__(self, client):
        self.client = client
        self.message_obj = SimpleNamespace(group_id="chat-1")

    @classmethod
    async def send_with_client(cls, client, chain, target):
        await client.send_message(chat_id=target, text="[tweet](https://x.com/status)")


@pytest.mark.asyncio
async def test_telegram_client_proxy_disables_link_preview():
    client = _TelegramClient()
    proxy = _TelegramClientWithoutLinkPreview(client)

    await proxy.send_message(chat_id="chat-1", text="tweet")

    assert client.message_kwargs["link_preview_options"].is_disabled is True


@pytest.mark.asyncio
async def test_telegram_adapter_event_chain_uses_preview_disabled_client():
    client = _TelegramClient()
    sender = SimpleNamespace(
        _event_target=lambda event: "telegram:GroupMessage:chat-1",
        _adapter_flood_control_attempt=lambda *args, **kwargs: None,
        _send_exception_attempt=lambda *args, **kwargs: None,
    )
    adapter = TelegramDeliveryAdapter(sender, SimpleNamespace())

    result = await adapter.send_event_chain(_TelegramEvent(client), object(), "test")

    assert result.success is True
    assert client.message_kwargs["link_preview_options"].is_disabled is True


@pytest.mark.asyncio
async def test_telegram_adapter_context_chain_uses_platform_client(monkeypatch):
    class TelegramPlatformEvent:
        send_with_client = staticmethod(_TelegramEvent.send_with_client)

    tg_event_module = ModuleType("astrbot.core.platform.sources.telegram.tg_event")
    tg_event_module.TelegramPlatformEvent = TelegramPlatformEvent
    monkeypatch.setitem(
        sys.modules,
        "astrbot.core.platform.sources.telegram.tg_event",
        tg_event_module,
    )

    client = _TelegramClient()
    sender = SimpleNamespace(
        _adapter_flood_control_attempt=lambda *args, **kwargs: None,
        _send_exception_attempt=lambda *args, **kwargs: None,
    )
    profile = SimpleNamespace(
        platform=SimpleNamespace(client=client),
        session_id="chat-1",
    )
    adapter = TelegramDeliveryAdapter(sender, profile)

    result = await adapter.send_context_chain(
        SimpleNamespace(), "telegram:GroupMessage:chat-1", object(), "test"
    )

    assert result.success is True
    assert client.message_kwargs["link_preview_options"].is_disabled is True


@pytest.mark.asyncio
async def test_telegram_flood_control_waits_and_retries_same_message(monkeypatch):
    sender = TweetSender({})
    calls = []
    sleep_calls = []

    class _Context:
        async def send_message(self, umo, chain):
            del chain
            calls.append(umo)
            if len(calls) == 1:
                raise RuntimeError("Flood control exceeded. Retry in 18 seconds")
            return True

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr(telegram_delivery_module.asyncio, "sleep", fake_sleep)
    attempt = await sender._send_context_message(
        _Context(),
        "telegram:GroupMessage:-1001",
        MessageChain([Plain("hello")]),
        "direct scheduled tweets",
    )

    assert attempt.success is True
    assert calls == ["telegram:GroupMessage:-1001"] * 2
    assert sleep_calls == [19.0]


@pytest.mark.asyncio
async def test_telegram_flood_control_retry_failure_skips_fallback(monkeypatch):
    sender = TweetSender({})
    calls = []
    sleep_calls = []

    class _Context:
        async def send_message(self, umo, chain):
            del chain
            calls.append(umo)
            raise RuntimeError("Flood control exceeded. Retry in 18 seconds")

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr(telegram_delivery_module.asyncio, "sleep", fake_sleep)
    tweet = TweetItem(
        text="tweet 110",
        link="https://x.com/NASA/status/110",
        published="",
    )
    outcome = await sender._send_direct_to_umo(
        _Context(),
        "telegram:GroupMessage:-1001",
        "NASA",
        "https://nitter.test",
        [tweet],
    )

    assert outcome.success is False
    assert "Telegram 限流仍未解除" in outcome.warning
    assert calls == ["telegram:GroupMessage:-1001"] * 2
    assert sleep_calls == [19.0]


@pytest.mark.asyncio
async def test_default_adapter_applies_link_style_to_message_chain(monkeypatch):
    attempt = SimpleNamespace(
        success=True,
        uncertain=False,
        retryable=False,
        error="",
        warning="",
    )
    sender = SimpleNamespace(
        send_video_attachments=False,
        send_image_attachments=False,
        renderer=SimpleNamespace(
            build_direct_components=MagicMock(return_value=[]),
        ),
        _send_event_chain=AsyncMock(return_value=attempt),
        _send_context_message=AsyncMock(return_value=attempt),
    )
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())
    applied_styles: list[str] = []

    def capture_chain(components, *, link_style="plain"):
        applied_styles.append(link_style)
        return components

    monkeypatch.setattr(adapter, "_message_chain", capture_chain)

    tweet = TweetItem(text="tweet 1", link="https://x.com/user/status/1", published="")
    assert await adapter.send_event(
        object(),
        "user",
        "instance",
        [tweet],
        link_style="telegram_md",
    )
    outcome = await adapter.send_to_umo(
        object(),
        "telegram:GroupMessage:1",
        "user",
        "instance",
        [tweet],
        link_style="telegram_md",
    )

    assert outcome.success is True
    assert applied_styles == ["telegram_md", "telegram_md"]


@pytest.mark.asyncio
async def test_sender_umo_and_merged_preserve_omit_hide_and_telegram_link_style():
    sender = TweetSender({"merge_tweet_threshold": 5})
    sent_chains: list[MessageChain] = []

    class _Context:
        async def send_message(self, umo, chain):
            del umo
            sent_chains.append(chain)
            return True

    tweet = TweetItem(
        text="Original body",
        translation="Translated body",
        link="https://x.com/nasa/status/42",
        published="2026-07-23 12:00:00",
    )
    ok = await sender.send_to_umo(
        _Context(),
        "telegram:GroupMessage:1",
        "nasa",
        "https://nitter.example",
        [tweet],
        omit_status_url=False,
        hide_original_when_translated=True,
    )
    assert ok is True
    outcome = await sender.send_merged_to_umo(
        _Context(),
        "telegram:GroupMessage:1",
        [("nasa", "https://nitter.example", [tweet])],
        omit_status_url=False,
        hide_original_when_translated=True,
    )
    assert outcome.success is True
    assert len(sent_chains) == 2
    for chain in sent_chains:
        assert getattr(chain, "use_markdown_", False) is True
        text = "".join(c.text for c in chain.chain if isinstance(c, Plain))
        assert "Translated body" in text
        assert "Original body" not in text
        assert "[查看原帖](https://x.com/nasa/status/42)" in text


@pytest.mark.asyncio
@trace_delivery_task
async def test_merged_direct_retries_and_fallback_preserve_telegram_markdown(tmp_path):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"mp4")
    sender = TweetSender({"merge_tweet_threshold": 5})
    sent_chains: list[MessageChain] = []

    class _Context:
        async def send_message(self, umo, chain):
            del umo
            sent_chains.append(chain)
            return len(sent_chains) >= 3

    tweet = TweetItem(
        text="Original body",
        translation="Translated body",
        link="https://x.com/nasa/status/42",
        published="2026-07-23 12:00:00",
        media=[TweetMedia(kind="video", url="https://video.example/1.mp4", path=clip)],
    )
    outcome = await sender.send_merged_to_umo(
        _Context(),
        "telegram:GroupMessage:1",
        [("nasa", "https://nitter.example", [tweet])],
        omit_status_url=False,
        hide_original_when_translated=True,
    )

    assert outcome.success is True
    assert "纯文本补发" in take_delivery_trace().routes
    assert len(sent_chains) == 3
    for chain in sent_chains:
        assert getattr(chain, "use_markdown_", False) is True
        text = "".join(c.text for c in chain.chain if isinstance(c, Plain))
        assert "[查看原帖](https://x.com/nasa/status/42)" in text


@pytest.mark.asyncio
@trace_delivery_task
async def test_forward_plain_fallbacks_preserve_telegram_markdown(monkeypatch):
    plain_chain = build_message_chain([Plain("hi")], link_style="plain")
    assert getattr(plain_chain, "use_markdown_", None) is False

    sender = TweetSender({})
    tweet = TweetItem(
        text="Body",
        link="https://x.com/nasa/status/42",
        published="2026-07-23 12:00:00",
    )

    merged_chains: list[MessageChain] = []

    class _MergedContext:
        async def send_message(self, umo, chain):
            del umo
            merged_chains.append(chain)
            return len(merged_chains) >= 2

    merged_outcome = await sender._send_merged_forward_chunk_to_umo(
        _MergedContext(),
        "telegram:GroupMessage:1",
        [("nasa", "https://nitter.example", [tweet])],
        omit_status_url=False,
        link_style="telegram_md",
    )
    assert merged_outcome.success is True
    assert "纯文本补发" in take_delivery_trace().routes
    assert merged_outcome.mode == "plain_fallback"
    assert len(merged_chains) == 2
    assert getattr(merged_chains[-1], "use_markdown_", False) is True
    assert "[查看原帖](https://x.com/nasa/status/42)" in "".join(
        c.text for c in merged_chains[-1].chain if isinstance(c, Plain)
    )

    monkeypatch.setattr(
        sender,
        "_send_direct_to_umo",
        AsyncMock(return_value=SendOutcome(success=False, error="direct failed")),
    )
    forward_chains: list[MessageChain] = []

    class _ForwardContext:
        async def send_message(self, umo, chain):
            del umo
            forward_chains.append(chain)
            return len(forward_chains) >= 2

    forward_outcome = await sender._send_forward_chunk_to_umo(
        _ForwardContext(),
        "telegram:GroupMessage:1",
        "nasa",
        "https://nitter.example",
        [tweet],
        omit_status_url=False,
        link_style="telegram_md",
    )
    assert forward_outcome.success is True
    assert "纯文本补发" in take_delivery_trace().routes
    assert len(forward_chains) == 2
    assert getattr(forward_chains[-1], "use_markdown_", False) is True
    assert "[查看原帖](https://x.com/nasa/status/42)" in "".join(
        c.text for c in forward_chains[-1].chain if isinstance(c, Plain)
    )


# OneBot 直接发送图片


def _onebot_tweet(tmp_path, number=1, *, video=False):
    image_path = tmp_path / f"{number}.jpg"
    image_path.write_bytes(b"image")
    media = [TweetMedia("image", "https://pbs.twimg.com/media/a.jpg", image_path)]
    if video:
        video_path = tmp_path / f"{number}.mp4"
        video_path.write_bytes(b"video")
        media.append(TweetMedia("video", "https://video.twimg.com/a.mp4", video_path))
    return TweetItem(
        text=f"body {number}",
        link=f"https://x.com/author{number}/status/{number}",
        published="2026-11-08 12:00:00",
        media=media,
        translation=f"translation {number}",
    )


def _onebot_adapter(*, raw=True, private=False):
    sender = TweetSender({"send_video_attachments": True, "merge_tweet_threshold": 0})
    sender._send_context_message = AsyncMock(return_value=SendAttempt(success=True))
    sender._send_event_chain = AsyncMock(return_value=SendAttempt(success=True))
    action = AsyncMock() if raw else None
    sender._onebot_call_action_for_umo = MagicMock(return_value=action)
    profile = PlatformProfile(
        platform_id="bot", platform_types=("aiocqhttp",), call_action=action
    )
    adapter = OneBotDeliveryAdapter(sender, profile)
    event = SimpleNamespace(
        bot=None,
        get_group_id=lambda: "" if private else "123",
        get_sender_id=lambda: "456",
    )
    return adapter, sender, action, event


async def _send(adapter, event, entry, tweets, private=False, **kwargs):
    if entry == "event":
        return await adapter.send_event(
            event, "group", "https://nitter.example", tweets, **kwargs
        )
    outcome = await adapter.send_to_umo(
        object(),
        "bot:FriendMessage:456" if private else "bot:GroupMessage:123",
        "group",
        "https://nitter.example",
        tweets,
        **kwargs,
    )
    return outcome.success


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "private", "mode"),
    [
        ("event", False, "normal"),
        ("umo", True, "author_only"),
        ("event", True, "no_text"),
        ("umo", False, "translation_only"),
    ],
)
async def test_each_tweet_has_its_own_text_and_all_images(
    tmp_path, entry, private, mode
):
    adapter, sender, action, event = _onebot_adapter(private=private)
    tweets = [_onebot_tweet(tmp_path, 1), _onebot_tweet(tmp_path, 2)]
    # More than one image must still belong to the same tweet message.
    tweets[0].media.append(tweets[1].media[0])
    media_only = mode in {"author_only", "no_text"}
    if mode == "no_text":
        sender = sender.without_media_text()
        adapter.sender = sender
    assert await _send(
        adapter,
        event,
        entry,
        tweets,
        private,
        media_only=media_only,
        hide_original_when_translated=mode == "translation_only",
        header_text="header",
    )
    assert action.await_count == 2
    for number, call in enumerate(action.call_args_list, start=1):
        assert call.args[0] == ("send_private_msg" if private else "send_group_msg")
        segments = call.kwargs["message"]
        text = "".join(s["data"]["text"] for s in segments if s["type"] == "text")
        assert len([s for s in segments if s["type"] == "image"]) == (
            2 if number == 1 else 1
        )
        assert (f"author{number}" in text) == (mode != "no_text")
        assert (f"body {number}" in text) == (mode == "normal")
        assert (f"translation {number}" in text) == (not media_only)
        assert ("12:00" in text) == (not media_only)
        assert f"body {3 - number}" not in text
        assert ("header" in text) == (number == 1 and mode != "no_text")
    sender._send_context_message.assert_not_awaited()
    sender._send_event_chain.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_raw_action_uses_one_mixed_component_chain(tmp_path):
    adapter, sender, _action, event = _onebot_adapter(raw=False)
    assert await _send(adapter, event, "umo", [_onebot_tweet(tmp_path)])
    send = sender._send_context_message
    send.assert_awaited_once()
    chain = send.call_args.args[2].chain
    assert any(type(c).__name__ == "Plain" and "body 1" in c.text for c in chain)
    assert any(type(c).__name__ == "Image" for c in chain)


@pytest.mark.asyncio
async def test_video_stays_in_a_separate_message(tmp_path):
    adapter, _sender, action, event = _onebot_adapter()
    assert await _send(adapter, event, "event", [_onebot_tweet(tmp_path, video=True)])
    messages = [call.kwargs["message"] for call in action.call_args_list]
    assert len(messages) == 2
    assert {s["type"] for s in messages[0]} == {"text", "image"}
    assert [s["type"] for s in messages[1]] == ["video"]


@pytest.mark.asyncio
async def test_transport_retry_preserves_whole_message(tmp_path):
    adapter, _sender, action, event = _onebot_adapter()
    action.side_effect = [RuntimeError("cannot read file"), None]
    assert await _send(adapter, event, "umo", [_onebot_tweet(tmp_path)])
    first, second = [call.kwargs["message"] for call in action.call_args_list]
    assert first[:-1] == second[:-1]
    assert first[-1]["data"]["file"].startswith("file:///")
    assert second[-1]["data"]["file"].startswith("base64://")


@pytest.mark.asyncio
async def test_uncertain_delivery_never_retries_body(tmp_path):
    adapter, sender, action, event = _onebot_adapter()
    action.side_effect = TimeoutError("websocket api call timeout")
    assert await _send(adapter, event, "event", [_onebot_tweet(tmp_path)])
    action.assert_awaited_once()
    sender._send_context_message.assert_not_awaited()
    sender._send_event_chain.assert_not_awaited()


@pytest.mark.asyncio
async def test_exhausted_transport_uses_existing_split_fallback(tmp_path):
    adapter, sender, action, event = _onebot_adapter()
    action.side_effect = RuntimeError("cannot read file")
    tweet = _onebot_tweet(tmp_path)
    assert await _send(adapter, event, "umo", [tweet])
    send = sender._send_context_message
    assert send.await_count >= 2  # Text and the image failure notice.
    messages = [call.kwargs["message"] for call in action.call_args_list]
    first_split = next(
        i for i, m in enumerate(messages) if not any(s["type"] == "text" for s in m)
    )
    assert [m[-1]["data"]["file"].split(":", 1)[0] for m in messages[:first_split]] == [
        "file",
        "base64",
        "https",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "media_only", "omit_url"),
    [("event", False, False), ("umo", True, True)],
)
async def test_rejected_images_are_not_retried_or_restored_by_fallback(
    tmp_path, entry, media_only, omit_url
):
    adapter, sender, action, event = _onebot_adapter()
    action.side_effect = RuntimeError(
        "Timeout: NTEvent serviceAndMethod:NodeIKernelMsgService/sendMsg "
        "ListenerName:NodeIKernelMsgListener/onMsgInfoListUpdate"
    )
    accepted = await _send(
        adapter,
        event,
        entry,
        [_onebot_tweet(tmp_path)],
        media_only=media_only,
        omit_status_url=omit_url,
    )
    assert accepted is not media_only
    action.assert_awaited_once()
    send = (
        sender._send_event_chain if entry == "event" else sender._send_context_message
    )
    if media_only:
        send.assert_not_awaited()
    else:
        chains = [
            call.args[1 if entry == "event" else 2].chain
            for call in send.call_args_list
        ]
        assert all(type(c).__name__ == "Plain" for chain in chains for c in chain)
        notice = "".join(c.text for c in chains[-1])
        assert "图片" in notice
        assert ("https://x.com/author1/status/1" in notice) is not omit_url


@pytest.mark.asyncio
async def test_pure_media_transport_failure_cannot_restore_hidden_text(tmp_path):
    adapter, sender, action, event = _onebot_adapter()
    sender.renderer.hide_media_text = True
    action.side_effect = RuntimeError("cannot read file")
    assert not await _send(
        adapter, event, "umo", [_onebot_tweet(tmp_path)], media_only=True
    )
    for call in action.call_args_list:
        assert all(s["type"] == "image" for s in call.kwargs["message"])
    send = sender._send_context_message
    for call in send.call_args_list:
        chain = call.args[2].chain
        assert not any(getattr(c, "text", "") for c in chain)


@pytest.mark.asyncio
async def test_mixed_image_sizes_keep_each_images_encoding_limit(tmp_path):
    adapter, _sender, action, event = _onebot_adapter()
    tweet = _onebot_tweet(tmp_path)
    large = tmp_path / "large.jpg"
    large.write_bytes(b"x" * (9 * 1024 * 1024))
    tweet.media.append(
        TweetMedia("image", "https://pbs.twimg.com/media/large.jpg", large)
    )
    action.side_effect = [RuntimeError("cannot read file"), None]
    assert await _send(adapter, event, "umo", [tweet])
    retry = action.call_args.kwargs["message"]
    image_files = [s["data"]["file"] for s in retry if s["type"] == "image"]
    assert image_files[0].startswith("base64://")
    assert image_files[1] == "https://pbs.twimg.com/media/large.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["event", "umo"])
async def test_terminal_video_failure_keeps_event_and_background_semantics(
    tmp_path, entry
):
    adapter, _sender, action, event = _onebot_adapter()
    failed = SimpleNamespace(attempt=SendAttempt(success=False, error="not supported"))
    adapter._send_event_media_item = AsyncMock(return_value=failed)
    adapter._send_umo_media_item = AsyncMock(return_value=failed)
    accepted = await _send(adapter, event, entry, [_onebot_tweet(tmp_path, video=True)])
    assert accepted is (entry == "umo")
    action.assert_awaited_once()  # The image body was delivered before video failed.


@pytest.mark.asyncio
async def test_image_attachment_switch_still_hides_images(tmp_path):
    adapter, sender, action, event = _onebot_adapter()
    sender.send_image_attachments = sender.renderer.send_image_attachments = False
    assert await _send(adapter, event, "event", [_onebot_tweet(tmp_path, video=True)])
    assert all(
        segment["type"] != "image"
        for call in action.call_args_list
        for segment in call.kwargs["message"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_success", [False, True])
async def test_rejected_image_and_failed_text_preserve_history_errors_and_ids(
    tmp_path, prior_success
):
    adapter, sender, action, _event = _onebot_adapter()
    rejection = (
        "Timeout: NTEvent serviceAndMethod:NodeIKernelMsgService/sendMsg "
        "ListenerName:NodeIKernelMsgListener/onMsgInfoListUpdate"
    )
    action.side_effect = ([None] if prior_success else []) + [RuntimeError(rejection)]
    sender._send_context_message.return_value = SendAttempt(
        success=False, error="text fallback failed"
    )
    tweets = [_onebot_tweet(tmp_path, n) for n in range(1, 3 if prior_success else 2)]
    outcome = await adapter.send_to_umo(
        object(), "bot:GroupMessage:123", "group", "https://nitter.example", tweets
    )
    assert not outcome.success
    assert outcome.error.startswith("text fallback failed")
    assert rejection in outcome.error
    assert outcome.delivery_error == outcome.error
    assert SchedulerSendMixin._delivery_history_error(outcome) == outcome.error
    expected_status = "partial_failed" if prior_success else "failed"
    assert outcome.delivery_status == expected_status
    assert SchedulerSendMixin._delivery_history_status(outcome) == expected_status
    assert outcome.delivered_status_ids == (("1",) if prior_success else ())
    assert action.await_count == len(tweets)
    if prior_success:
        assert SchedulerSendMixin._delivery_history_status_ids(outcome, tweets) == (
            "1",
        )


@pytest.mark.asyncio
async def test_terminal_body_failure_retains_previously_delivered_ids(tmp_path):
    adapter, _sender, _action, _event = _onebot_adapter()
    adapter._send_direct_image_body = AsyncMock(
        side_effect=[
            SendAttempt(success=True),
            SendAttempt(success=False, error="fatal"),
        ]
    )
    outcome = await adapter.send_to_umo(
        object(),
        "bot:GroupMessage:123",
        "group",
        "https://nitter.example",
        [_onebot_tweet(tmp_path, 1), _onebot_tweet(tmp_path, 2)],
    )
    assert not outcome.success
    assert outcome.delivery_status == "partial_failed"
    assert outcome.delivered_status_ids == ("1",)
    assert outcome.delivery_error == "fatal"


@pytest.mark.asyncio
@pytest.mark.parametrize("image_rejected", [True, False])
async def test_video_error_survives_fallback_and_later_tweet_failure(
    tmp_path, image_rejected
):
    adapter, _sender, action, _event = _onebot_adapter()
    adapter._send_umo_media_item = AsyncMock(
        return_value=SimpleNamespace(
            attempt=SendAttempt(success=False, error="video failed")
        )
    )
    tweets = [_onebot_tweet(tmp_path, 1, video=True)]
    if image_rejected:
        action.side_effect = RuntimeError(
            "Timeout: NTEvent serviceAndMethod:NodeIKernelMsgService/sendMsg "
            "ListenerName:NodeIKernelMsgListener/onMsgInfoListUpdate"
        )
    else:
        tweets.append(_onebot_tweet(tmp_path, 2))
        adapter._send_direct_image_body = AsyncMock(
            side_effect=[
                SendAttempt(success=True),
                SendAttempt(success=False, error="later tweet failed"),
            ]
        )
    outcome = await adapter.send_to_umo(
        object(), "bot:GroupMessage:123", "group", "https://nitter.example", tweets
    )
    assert outcome.success is image_rejected
    assert outcome.delivery_status == "partial_failed"
    assert "video failed" in outcome.error
    assert (
        "NodeIKernelMsgService/sendMsg" if image_rejected else "later tweet failed"
    ) in outcome.error
    assert outcome.delivery_error == outcome.error
    assert SchedulerSendMixin._delivery_history_error(outcome) == outcome.error
    if image_rejected:
        action.assert_awaited_once()
    else:
        assert outcome.delivered_status_ids == ("1",)
        for number, call in enumerate(
            adapter._send_direct_image_body.call_args_list, 1
        ):
            text = "".join(component.text for component in call.args[0])
            assert f"body {number}" in text


@pytest.mark.asyncio
async def test_direct_image_recovery_logged_without_raw_exception(
    tmp_path, monkeypatch
):
    from shared.delivery_trace import take_delivery_trace, trace_delivery_task
    from shared.observability import safe_task_log

    adapter, sender, action, event = _onebot_adapter()
    sender._delivery_adapter_for_event = lambda _: adapter
    logger = MagicMock()
    buffer = MagicMock()
    monkeypatch.setattr("shared.observability.logger", logger)
    monkeypatch.setattr("shared.observability.log_buffer.append", buffer)
    action.side_effect = [
        RuntimeError("ENOENT secret-response base64://YWJj target=321654"),
        None,
    ]

    @trace_delivery_task
    async def send():
        assert await sender.send(event, "author", "", [_onebot_tweet(tmp_path)])
        safe_task_log(
            "info", "发送完成", sent_count=1, delivery_trace=take_delivery_trace()
        )

    await send()
    logger.warning.assert_not_called()
    summary = logger.info.call_args.args[0]
    assert "OneBot 直发" in summary
    assert "本地路径 → Base64" in summary
    debug = "\n".join(c.args[0] for c in logger.debug.call_args_list)
    assert "encoding=path" in debug and "status=retryable" in debug
    assert "encoding=base64" in debug and "status=sent" in debug
    assert "协议端无法读取文件" in debug
    for value in ("secret-response", "YWJj", "321654", str(tmp_path)):
        assert value not in str(logger.mock_calls) + str(buffer.mock_calls)


# QQ 官方平台发送


def _sender(*, images: bool = True, videos: bool = False):
    sender = SimpleNamespace(
        send_image_attachments=images,
        send_video_attachments=videos,
        renderer=TweetMessageRenderer(
            send_image_attachments=images,
            send_video_attachments=videos,
        ),
        _send_event_chain=AsyncMock(return_value=SendAttempt(success=True)),
        _send_context_message=AsyncMock(return_value=SendAttempt(success=True)),
        _status_ids_from_tweets=lambda tweets: tuple(
            tweet.status_id for tweet in tweets if tweet.status_id
        ),
    )
    return sender


def _chain_components(chain):
    return list(getattr(chain, "chain", getattr(chain, "components", ())) or ())


def _plain_text(chain):
    return "".join(
        str(getattr(component, "text", "") or "")
        for component in _chain_components(chain)
    )


def _qq_tweet(
    *,
    media=None,
    text="hello *world*",
    translation="",
    link="https://x.com/nasa/status/1",
) -> TweetItem:
    return TweetItem(
        text=text,
        link=link,
        published="2026-08-10 12:00:00",
        media=list(media or []),
        translation=translation,
    )


def _qq_adapter(sender):
    return QQOfficialDeliveryAdapter(
        sender,
        SimpleNamespace(
            should_split_qq_direct_images=True,
            should_split_qq_direct_videos=True,
        ),
    )


@pytest.mark.asyncio
async def test_qq_official_pure_media_skips_empty_markdown_and_text():
    sender = _sender(images=True, videos=True)
    sender.renderer.hide_media_text = True
    sender.renderer.send_batch_summary_enabled = False
    adapter = _qq_adapter(sender)
    tweet = _qq_tweet(
        media=[
            TweetMedia("image", "https://pbs.example/a.jpg", Path("a.jpg")),
            TweetMedia("video", "https://video.example/a.mp4", Path("a.mp4")),
        ]
    )
    outcome = await adapter.send_to_umo(
        object(), "qq_official:GroupMessage:1", "nasa", "", [tweet], media_only=True
    )
    assert outcome.success
    assert sender._send_context_message.await_count == 2
    assert all(
        _chain_components(call.args[2]) and not _plain_text(call.args[2])
        for call in sender._send_context_message.await_args_list
    )


def _official_umo_adapter(
    sender,
    api=None,
    *,
    messages=None,
    message_type="GroupMessage",
    session_id=None,
    session_scene=None,
    remember_session_scene=None,
):
    resolved_session = (
        session_id
        if session_id is not None
        else ("group-openid" if message_type == "GroupMessage" else "user-openid")
    )
    client_attrs = {}
    if messages is not None:
        client_attrs["messages"] = messages
    if api is not None:
        client_attrs["api"] = api
    platform_attrs = {"client": SimpleNamespace(**client_attrs)}
    if session_scene is not None:
        platform_attrs["_session_scene"] = session_scene
    if remember_session_scene is not None:
        platform_attrs["remember_session_scene"] = remember_session_scene
    profile = SimpleNamespace(
        message_type=message_type,
        session_id=resolved_session,
        platform=SimpleNamespace(**platform_attrs),
        should_split_qq_direct_images=True,
        should_split_qq_direct_videos=True,
    )
    adapter = QQOfficialDeliveryAdapter(sender, profile)

    async def send_context(context, umo, chain, label):
        handled = await adapter.send_context_chain(context, umo, chain, label)
        return handled or SendAttempt(success=True)

    sender._send_context_message = AsyncMock(side_effect=send_context)
    return adapter


def test_qq_official_markdown_layout_respects_link_and_translation_policy():
    tweet = _qq_tweet(
        text="原文 *需要转义*\n> quote",
        translation="译文 [也需要转义]",
    )

    rendered = TweetMessageRenderer.format_tweet(
        1,
        "nasa",
        tweet,
        omit_status_url=False,
        link_style="qq_official_md",
    )

    assert rendered.startswith("**@nasa** · 2026-08-10 12:00 · 译文\n\n")
    assert rendered.endswith("\n\n[查看原帖](https://x.com/nasa/status/1)")
    assert "译文 [也需要转义]" in rendered
    assert "**原文**\n\n原文 \\*需要转义\\*" in rendered
    assert "\\> quote" in rendered

    hidden = TweetMessageRenderer.format_tweet(
        1,
        "nasa",
        tweet,
        omit_status_url=True,
        hide_original_when_translated=True,
        link_style="qq_official_md",
    )
    assert hidden.startswith("**@nasa** · 2026-08-10 12:00 · 译文\n\n")
    assert "查看原帖" not in hidden
    assert "https://x.com" not in hidden
    assert "原文" not in hidden


def test_qq_official_header_escapes_dynamic_markdown_fields():
    renderer = TweetMessageRenderer()

    components = renderer.build_direct_components(
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
        notices=["notice *body*"],
        group_label="*group*",
        header_text="# custom\n> quoted",
        batch_summary="- summary",
        link_style="qq_official_md",
    )

    header = str(getattr(components[0], "text", ""))
    assert header == (
        "\\- summary\n\\# custom\n\\> quoted\n分组\uff1a\\*group\\*\n⚠️\n- notice \\*body\\*"
    )


@pytest.mark.asyncio
async def test_qq_official_text_event_uses_markdown():
    sender = _sender(images=False, videos=False)
    adapter = _qq_adapter(sender)

    accepted = await adapter.send_event(
        object(),
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )

    assert accepted is True
    chain = sender._send_event_chain.await_args.args[1]
    assert chain.use_markdown_ is True
    assert "**@nasa**" in _plain_text(chain)


@pytest.mark.asyncio
async def test_qq_official_umo_sends_markdown_by_official_group_api():
    sender = _sender(images=False, videos=False)
    api = SimpleNamespace(post_group_message=AsyncMock(return_value={"id": "1"}))
    adapter = _official_umo_adapter(sender, api)

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )

    assert outcome.success is True
    api.post_group_message.assert_awaited_once()
    payload = api.post_group_message.await_args.kwargs
    assert payload["group_openid"] == "group-openid"
    assert payload["msg_type"] == 2
    assert payload["markdown"]["content"].startswith("**@nasa**")
    assert "content" not in payload
    assert "msg_id" not in payload
    assert "event_id" not in payload


@pytest.mark.asyncio
async def test_qq_official_umo_sends_markdown_by_official_c2c_api():
    sender = _sender(images=False, videos=False)
    api = SimpleNamespace(post_c2c_message=AsyncMock(return_value={"id": "1"}))
    adapter = _official_umo_adapter(sender, api, message_type="FriendMessage")

    outcome = await adapter.send_to_umo(
        object(),
        "official:FriendMessage:user-openid",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )

    assert outcome.success is True
    api.post_c2c_message.assert_awaited_once()
    payload = api.post_c2c_message.await_args.kwargs
    assert payload["openid"] == "user-openid"
    assert payload["msg_type"] == 2
    assert payload["markdown"]["content"].startswith("**@nasa**")
    assert "content" not in payload
    assert "msg_id" not in payload
    assert "event_id" not in payload


@pytest.mark.asyncio
async def test_qq_official_scheduled_summary_uses_markdown_api():
    sender = _sender(images=False, videos=False)
    api = SimpleNamespace(post_group_message=AsyncMock(return_value={"id": "1"}))
    adapter = _official_umo_adapter(sender, api)

    outcome = await adapter.send_summary_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "📬 *默认* 分组 · 1 个博主 · 1 条新推文",
    )

    assert outcome.success is True
    api.post_group_message.assert_awaited_once()
    payload = api.post_group_message.await_args.kwargs
    assert payload["group_openid"] == "group-openid"
    assert payload["msg_type"] == 2
    assert (
        payload["markdown"]["content"] == "📬 \\*默认\\* 分组 · 1 个博主 · 1 条新推文"
    )
    assert "content" not in payload


class _QQAPIError(RuntimeError):
    def __init__(
        self, message: str = "", *, code: int | None = None, status: int | None = None
    ):
        super().__init__(message)
        self.code = code
        self.status = status


class RateLimitError(RuntimeError):
    def __init__(
        self, message: str = "rate limited", *, retry_after: float | None = None
    ):
        super().__init__(message)
        self.retry_after = retry_after


class SequenceNumberError(RuntimeError):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "message_type",
        "raw_session_id",
        "expected_target",
        "sdk_method",
        "legacy_method",
    ),
    [
        (
            "GroupMessage",
            "user_A1B2C3D4E5F60718293A4B5C6D7E8F90",
            "A1B2C3D4E5F60718293A4B5C6D7E8F90",
            "send_group",
            "post_group_message",
        ),
        (
            "FriendMessage",
            "user-openid",
            "user-openid",
            "send_c2c",
            "post_c2c_message",
        ),
    ],
)
async def test_qq_official_umo_prefers_v431_sdk_over_legacy_api(
    message_type,
    raw_session_id,
    expected_target,
    sdk_method,
    legacy_method,
):
    sender = _sender(images=False, videos=False)
    messages = SimpleNamespace(**{sdk_method: AsyncMock(return_value={"id": "sdk-1"})})
    legacy_api = SimpleNamespace(
        **{legacy_method: AsyncMock(return_value={"id": "legacy-1"})}
    )
    adapter = _official_umo_adapter(
        sender,
        legacy_api,
        messages=messages,
        message_type=message_type,
        session_id=raw_session_id,
    )

    outcome = await adapter.send_to_umo(
        object(),
        f"official:{message_type}:{raw_session_id}",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )

    assert outcome.success is True
    sdk_call = getattr(messages, sdk_method)
    sdk_call.assert_awaited_once()
    getattr(legacy_api, legacy_method).assert_not_awaited()
    assert sdk_call.await_args.args == (expected_target,)
    payload = sdk_call.await_args.kwargs
    assert payload["msg_type"] == 2
    assert payload["markdown"]["content"].startswith("**@nasa**")
    assert "content" not in payload
    assert "msg_id" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rejection_exc",
    [
        RuntimeError("不允许发送原生 markdown"),
        _QQAPIError("markdown not allowed", code=40034012),
        _QQAPIError("forbidden markdown", code=50056),
    ],
)
async def test_qq_official_umo_markdown_rejection_falls_back_to_plain_text(
    rejection_exc,
):
    sender = _sender(images=False, videos=False)
    api = SimpleNamespace(
        post_group_message=AsyncMock(
            side_effect=[
                rejection_exc,
                {"id": "1"},
            ]
        )
    )
    adapter = _official_umo_adapter(sender, api)
    tweet = _qq_tweet(text="line 1\nline 2")
    tweet.quote = TweetQuote("quoted", "quoted text", "https://x.com/quoted/status/2")

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [tweet],
        omit_status_url=False,
    )

    assert outcome.success is True
    assert api.post_group_message.await_count == 2
    markdown_payload = api.post_group_message.await_args_list[0].kwargs
    plain_payload = api.post_group_message.await_args_list[1].kwargs
    assert markdown_payload["msg_type"] == 2
    assert markdown_payload["markdown"]["content"] == (
        "**@nasa** · 2026-08-10 12:00\n\nline 1\nline 2\n\n"
        "**引用 @quoted**\n\n> quoted text\n\n"
        f"[查看本帖]({tweet.x_url}) · [查看引用]({tweet.quote.url})"
    )
    assert plain_payload["msg_type"] == 0
    assert plain_payload["content"] == (
        "@nasa · 2026-08-10 12:00\n\nline 1\nline 2\n\n"
        f"引用 @quoted\nquoted text\n\n{tweet.x_url}"
    )
    assert "**" not in plain_payload["content"]
    assert "markdown" not in plain_payload
    assert plain_payload["msg_seq"] == markdown_payload["msg_seq"] + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rate_exc", "expected_sleep"),
    [
        (RateLimitError("hit rate limit", retry_after=3), 4.0),
        (_QQAPIError("proactive frequency limit", code=40034100), 5.0),
        (SequenceNumberError("too many requests"), 5.0),
    ],
)
async def test_qq_official_rate_limit_waits_once_and_retries(
    monkeypatch, rate_exc, expected_sleep
):
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(qq_official_delivery_module.asyncio, "sleep", fake_sleep)
    sender = _sender(images=False, videos=False)
    messages = SimpleNamespace(
        send_group=AsyncMock(side_effect=[rate_exc, {"id": "ok"}])
    )
    adapter = _official_umo_adapter(sender, messages=messages)

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )

    assert outcome.success is True
    assert sleeps == [expected_sleep]
    assert messages.send_group.await_count == 2
    assert messages.send_group.await_args_list[0].kwargs["msg_type"] == 2
    assert messages.send_group.await_args_list[1].kwargs["msg_type"] == 2


@pytest.mark.asyncio
async def test_qq_official_rate_limit_stops_without_plain_fallback_when_exhausted(
    monkeypatch,
):
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(qq_official_delivery_module.asyncio, "sleep", fake_sleep)

    # Excessive retry_after skips sleeping and stops retryable degradation.
    sender = _sender(images=False, videos=False)
    messages_long = SimpleNamespace(
        send_group=AsyncMock(side_effect=RateLimitError("slow down", retry_after=120))
    )
    adapter_long = _official_umo_adapter(sender, messages=messages_long)
    long_outcome = await adapter_long.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )
    assert long_outcome.success is False
    assert "限流" in long_outcome.warning
    assert sleeps == []
    assert messages_long.send_group.await_count == 1

    # Repeated rate limit after one backoff stops without falling back to plain text.
    messages_repeat = SimpleNamespace(
        send_group=AsyncMock(
            side_effect=[
                RateLimitError("first", retry_after=2),
                RateLimitError("still limited", retry_after=4),
            ]
        )
    )
    adapter_repeat = _official_umo_adapter(sender, messages=messages_repeat)
    repeat_outcome = await adapter_repeat.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )
    assert repeat_outcome.success is False
    assert "限流" in repeat_outcome.warning
    assert sleeps == [3.0]
    assert messages_repeat.send_group.await_count == 2

    # AstrBot event/media path uses retry_after_flood_control on 429/RateLimitError.
    sleeps.clear()
    real_sender = TweetSender({})
    real_sender.platform_resolver = SimpleNamespace(
        from_event=lambda _event: PlatformProfile(
            platform_id="qq_official",
            platform_types=("qq_official",),
            message_type="GroupMessage",
            session_id="group-openid",
        )
    )
    event = SimpleNamespace(
        unified_msg_origin="qq_official:GroupMessage:group-openid",
        send=AsyncMock(side_effect=[RateLimitError("media 429", retry_after=2), None]),
    )
    attempt = await real_sender._send_event_chain(
        event,
        MessageChain([Plain("media")]),
        "qq media",
    )
    assert attempt.success is True
    assert sleeps == [3.0]
    assert event.send.await_count == 2


@pytest.mark.asyncio
async def test_qq_official_proactive_scene_warmup_and_channel_delegation():
    group_openid = "A1B2C3D4E5F60718293A4B5C6D7E8F90"

    # 1. Confirmed group text send warms cold-start group scene (unique_session normalized).
    scenes: dict[str, str] = {}
    remembered: list[tuple[str, str]] = []

    def remember(sid: str, scene: str) -> None:
        remembered.append((sid, scene))
        scenes[sid] = scene

    sender = _sender(images=False, videos=False)
    messages = SimpleNamespace(send_group=AsyncMock(return_value={"id": "ok"}))
    adapter = _official_umo_adapter(
        sender,
        messages=messages,
        session_id=f"user_{group_openid}",
        session_scene=scenes,
        remember_session_scene=remember,
    )
    outcome = await adapter.send_to_umo(
        object(),
        f"official:GroupMessage:user_{group_openid}",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )
    assert outcome.success is True
    assert remembered == [(group_openid, "group")]

    # 2. media_only + hide_media_text warms 32-hex group_openid, skips numeric guild channel_id,
    # and never overwrites an existing "channel" scene.
    tweet_with_img = _qq_tweet(
        media=[TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg"))]
    )
    for session_id, initial_scene, expected_calls in [
        (group_openid, {}, [(group_openid, "group")]),
        ("1234567890", {}, []),
        (group_openid, {group_openid: "channel"}, []),
    ]:
        seen_calls: list[tuple[str, str]] = []
        media_sender = _sender(images=True, videos=False)
        media_sender.renderer.hide_media_text = True
        media_sender.renderer.send_batch_summary_enabled = False
        media_adapter = _official_umo_adapter(
            media_sender,
            messages=SimpleNamespace(send_group=AsyncMock(return_value={"id": "ok"})),
            session_id=session_id,
            session_scene=dict(initial_scene),
            remember_session_scene=lambda sid, scene, calls=seen_calls: calls.append(
                (sid, scene)
            ),
        )
        media_outcome = await media_adapter.send_to_umo(
            object(),
            f"official:GroupMessage:{session_id}",
            "nasa",
            "https://nitter.example",
            [tweet_with_img],
            media_only=True,
        )
        assert media_outcome.success is True
        assert seen_calls == expected_calls

    # 3. Recorded guild "channel" scene delegates to AstrBot (returns None from send_context_chain).
    channel_messages = SimpleNamespace(send_group=AsyncMock(return_value={"id": "no"}))
    channel_adapter = _official_umo_adapter(
        _sender(images=False, videos=False),
        messages=channel_messages,
        session_id="987654321",
        session_scene={"987654321": "channel"},
    )
    chain = QQOfficialDeliveryAdapter._message_chain(
        [Plain("**@nasa**")],
        link_style="qq_official_md",
        plain_text="@nasa",
    )
    delegated = await channel_adapter.send_context_chain(
        object(),
        "official:GroupMessage:987654321",
        chain,
        "guild channel",
    )
    assert delegated is None
    channel_messages.send_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_qq_official_splits_oversized_messages_within_limit():
    limit = QQOfficialDeliveryAdapter.MAX_MESSAGE_CHARS

    # 1. Multi-tweet UMO push > 3800 chars splits at tweet boundaries and pairs plain fallbacks.
    t1 = _qq_tweet(
        text="第一条正文 " + ("a" * 2200), link="https://x.com/nasa/status/1"
    )
    t2 = _qq_tweet(
        text="第二条正文 " + ("b" * 2200), link="https://x.com/nasa/status/2"
    )
    sender = _sender(images=False, videos=False)
    messages = SimpleNamespace(
        send_group=AsyncMock(
            side_effect=[
                _QQAPIError("markdown blocked", code=40034012),
                {"id": "plain-1"},
                _QQAPIError("markdown blocked", code=40034012),
                {"id": "plain-2"},
            ]
        )
    )
    adapter = _official_umo_adapter(sender, messages=messages)
    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [t1, t2],
    )
    assert outcome.success is True
    assert messages.send_group.await_count == 4
    md_chunks = [
        call.kwargs["markdown"]["content"]
        for call in messages.send_group.await_args_list
        if call.kwargs["msg_type"] == 2
    ]
    plain_chunks = [
        call.kwargs["content"]
        for call in messages.send_group.await_args_list
        if call.kwargs["msg_type"] == 0
    ]
    assert len(md_chunks) == 2
    assert len(plain_chunks) == 2
    assert all(len(chunk) <= limit for chunk in md_chunks)
    assert all(len(chunk) <= limit and "**" not in chunk for chunk in plain_chunks)
    assert "第一条正文" in md_chunks[0] and "第二条正文" not in md_chunks[0]
    assert "第二条正文" in md_chunks[1]
    assert "第一条正文" in plain_chunks[0] and "第二条正文" in plain_chunks[1]

    # 2. Single oversized tweet (> 4500 chars) splits on paragraph boundaries in send_event.
    long_body = "\n\n".join(f"段落{i} " + ("x" * 1000) for i in range(5))
    long_tweet = _qq_tweet(text=long_body)
    event_sender = _sender(images=False, videos=False)
    event_adapter = _qq_adapter(event_sender)
    accepted = await event_adapter.send_event(
        object(),
        "nasa",
        "https://nitter.example",
        [long_tweet],
    )
    assert accepted is True
    assert event_sender._send_event_chain.await_count >= 2
    for call in event_sender._send_event_chain.await_args_list:
        chain = call.args[1]
        assert chain.use_markdown_ is True
        assert len(_plain_text(chain)) <= limit

    # 3. Oversized summary splits cleanly within limit.
    summary_text = "\n".join(f"- 摘要行 {i}: " + ("s" * 200) for i in range(25))
    summary_messages = SimpleNamespace(send_group=AsyncMock(return_value={"id": "ok"}))
    summary_adapter = _official_umo_adapter(
        _sender(images=False, videos=False),
        messages=summary_messages,
    )
    summary_outcome = await summary_adapter.send_summary_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        summary_text,
    )
    assert summary_outcome.success is True
    assert summary_messages.send_group.await_count >= 2
    assert all(
        len(call.kwargs["markdown"]["content"]) <= limit
        for call in summary_messages.send_group.await_args_list
    )


@pytest.mark.asyncio
async def test_qq_official_umo_without_client_falls_back_to_plain_chain():
    sender = _sender(images=False, videos=False)
    profile = SimpleNamespace(
        message_type="GroupMessage",
        session_id="group-openid",
        platform=None,
        should_split_qq_direct_images=True,
        should_split_qq_direct_videos=True,
    )
    adapter = QQOfficialDeliveryAdapter(sender, profile)
    context = SimpleNamespace(send_message=AsyncMock(return_value=True))

    async def send_context(context, umo, chain, label):
        handled = await adapter.send_context_chain(context, umo, chain, label)
        return handled or SendAttempt(success=True)

    sender._send_context_message = AsyncMock(side_effect=send_context)

    outcome = await adapter.send_to_umo(
        context,
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [_qq_tweet()],
    )

    assert outcome.success is True
    context.send_message.assert_awaited_once()
    chain = context.send_message.await_args.args[1]
    assert chain.use_markdown_ is False
    assert _plain_text(chain).startswith("@nasa")
    assert "**" not in _plain_text(chain)


@pytest.mark.asyncio
async def test_qq_official_umo_media_sends_markdown_body_before_media():
    sender = _sender(images=True, videos=False)
    api = SimpleNamespace(
        post_group_message=AsyncMock(return_value={"id": "text"}),
    )
    adapter = _official_umo_adapter(sender, api)
    tweet = _qq_tweet(
        media=[
            TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg")),
            TweetMedia("image", "https://pbs.example/2.jpg", Path("2.jpg")),
        ]
    )

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [tweet],
    )

    assert outcome.success is True
    api.post_group_message.assert_awaited_once()
    payload = api.post_group_message.await_args.kwargs
    assert payload["msg_type"] == 2
    assert payload["markdown"]["content"].startswith("**@nasa**")
    assert sender._send_context_message.await_count == 3
    assert sender._send_context_message.await_args_list[0].args[2].use_markdown_ is True
    assert all(
        "image" in type(_chain_components(call.args[2])[0]).__name__.lower()
        for call in sender._send_context_message.await_args_list[1:]
    )


@pytest.mark.asyncio
async def test_qq_official_media_event_sends_markdown_body_before_media():
    sender = _sender(images=True, videos=False)
    adapter = _qq_adapter(sender)
    tweet = _qq_tweet(
        media=[
            TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg")),
            TweetMedia("image", "https://pbs.example/2.jpg", Path("2.jpg")),
        ]
    )

    accepted = await adapter.send_event(
        object(),
        "nasa",
        "https://nitter.example",
        [tweet],
    )

    assert accepted is True
    assert sender._send_event_chain.await_count == 3
    text_chain = sender._send_event_chain.await_args_list[0].args[1]
    first_image_chain = sender._send_event_chain.await_args_list[1].args[1]
    second_image_chain = sender._send_event_chain.await_args_list[2].args[1]
    assert text_chain.use_markdown_ is True
    assert _plain_text(text_chain).startswith("**@nasa**")
    assert all(
        "image" in type(_chain_components(chain)[0]).__name__.lower()
        and chain.use_markdown_ is False
        for chain in (first_image_chain, second_image_chain)
    )


@pytest.mark.asyncio
async def test_qq_official_media_only_event_escapes_author_markdown():
    sender = _sender(images=True, videos=False)
    adapter = _qq_adapter(sender)
    tweet = TweetItem(
        text="",
        link="https://x.com/nasa_user/status/1",
        published="2026-08-10 12:00:00",
        media=[TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg"))],
    )

    accepted = await adapter.send_event(
        object(),
        "nasa_user",
        "https://nitter.example",
        [tweet],
        media_only=True,
    )

    assert accepted is True
    assert sender._send_event_chain.await_count == 2
    text_chain = sender._send_event_chain.await_args_list[0].args[1]
    assert text_chain.use_markdown_ is True
    assert _plain_text(text_chain) == "**@nasa\\_user**"


@pytest.mark.asyncio
async def test_qq_official_media_only_counts_delivered_video_after_image_failure():
    sender = _sender(images=True, videos=True)
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(success=True),
            SendAttempt(success=False, retryable=False, error="image failed"),
            SendAttempt(success=True),
        ]
    )
    adapter = _qq_adapter(sender)
    tweet = _qq_tweet(
        media=[
            TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg")),
            TweetMedia("video", "https://pbs.example/1.mp4", Path("1.mp4")),
        ]
    )

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [tweet],
        media_only=True,
    )

    assert outcome.success is True
    assert outcome.delivery_status == "partial_failed"
    assert outcome.delivery_error == "image failed"
    assert outcome.delivered_status_ids == (tweet.status_id,)


@pytest.mark.asyncio
async def test_qq_official_plain_delivery_keeps_partial_media_success():
    sender = _sender(images=True, videos=True)
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(success=True),
            SendAttempt(success=False, retryable=False, error="image failed"),
            SendAttempt(success=True),
        ]
    )
    adapter = _qq_adapter(sender)
    tweet = _qq_tweet(
        media=[
            TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg")),
            TweetMedia("video", "https://pbs.example/1.mp4", Path("1.mp4")),
        ]
    )

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [tweet],
    )

    assert outcome.success is True
    assert outcome.delivery_status == "partial_failed"
    assert outcome.delivery_error == "image failed"


@pytest.mark.asyncio
async def test_qq_official_recovered_body_retry_clears_old_error():
    sender = _sender(images=True, videos=False)
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(success=False, retryable=True, error="text failed"),
            SendAttempt(success=True),
            SendAttempt(success=True),
        ]
    )
    adapter = _qq_adapter(sender)
    tweet = _qq_tweet(
        media=[TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg"))]
    )

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [tweet],
    )

    assert outcome.success is True
    assert outcome.delivery_status == "success"
    assert outcome.error == ""
    assert outcome.delivery_error == ""
    assert sender._send_context_message.await_count == 3


def test_qq_official_markdown_keeps_sentence_punctuation_out_of_urls():
    escaped = TweetMessageRenderer.qq_official_markdown_text(
        "见 (https://example.com) 结束"
    )

    # The closing paren belongs to the sentence, not to the link.
    assert "https://example.com%29" not in escaped
    assert "https://example.com) 结束" in escaped

    # A paren that balances one inside the URL stays part of the link.
    balanced = TweetMessageRenderer.qq_official_markdown_text(
        "https://en.wikipedia.org/wiki/Foo_(bar)"
    )
    assert balanced == "https://en.wikipedia.org/wiki/Foo_%28bar%29"

    # Other sentence punctuation is split off the URL too; it escapes to the
    # same characters, so assert on the split itself.
    split = TweetMessageRenderer._split_url_trailing_punctuation
    assert split("https://example.com/a,") == ("https://example.com/a", ",")
    assert split("https://example.com/a。") == ("https://example.com/a", "。")
    assert split("https://example.com/a") == ("https://example.com/a", "")


def test_qq_official_markdown_escapes_syntax_but_leaves_html_literal():
    escaped = TweetMessageRenderer.qq_official_markdown_text(
        "<b>bold</b> ![img](http://evil.example/x.png)"
    )

    # HTML is not rendered by QQ's Markdown subset, so it stays literal.
    assert "<b>bold</b>" in escaped
    # Brackets and parens stay bare: a backslash in front of either builds one
    # of QQ's LaTeX delimiters, which swallows the text between the markers.
    assert "\\[" not in escaped
    assert "\\(" not in escaped
    # The link is defused by severing the "](" seam with a zero-width space,
    # which renders as nothing but stops the syntax from being recognised.
    assert "](http" not in escaped
    assert "![img]" + "\u200b" + "(http://evil.example/x.png)" in escaped

    strike = TweetMessageRenderer.qq_official_markdown_text("~~strike~~")
    assert strike == "\\~\\~strike\\~\\~"


def test_qq_official_markdown_link_label_cannot_break_out():
    """A label holding "](" must not close the link and open an attacker's."""

    link = TweetMessageRenderer.qq_official_markdown_link(
        "a](https://evil.example) b", "https://ok.example"
    )

    # Exactly one link is formed, and it points where we put it.
    assert link.count("](") == 1
    assert link.endswith("](https://ok.example)")
    assert "](https://evil.example)" not in link


def test_qq_official_markdown_escapes_indented_block_markers():
    """QQ reads a four-space indent as list nesting, so indented markers escape."""

    escaped = TweetMessageRenderer.qq_official_markdown_text(
        "text\n    - item\n    > quote\n    # head\n    1. first"
    )

    # The marker is escaped but its indent survives, so layout is preserved.
    assert "\n    \\- item" in escaped
    assert "\n    \\> quote" in escaped
    assert "\n    \\# head" in escaped
    assert "\n    1\\. first" in escaped


def test_qq_official_markdown_leaves_non_marker_punctuation_alone():
    """The lookahead keeps ordinary text from being treated as a list marker."""

    assert TweetMessageRenderer.qq_official_markdown_text("-5°C") == "-5°C"
    assert TweetMessageRenderer.qq_official_markdown_text("  -5°C") == "  -5°C"
    assert TweetMessageRenderer.qq_official_markdown_text("1.5x") == "1.5x"
    assert TweetMessageRenderer.qq_official_markdown_text("a - b") == "a - b"


def test_qq_official_markdown_preserves_inline_text_after_urls():
    escape = TweetMessageRenderer.qq_official_markdown_text

    assert escape("a https://x.com - item") == "a https://x.com - item"
    assert escape("a https://x.com # title") == "a https://x.com # title"
    assert escape("a https://x.com 1. item") == "a https://x.com 1. item"
    assert escape("https://x.com\n- item") == "https://x.com\n\\- item"


@pytest.mark.asyncio
async def test_qq_official_force_media_splits_despite_disabled_media_flags():
    """force_media copies the sender, so both media checks see the same flags."""

    from delivery.sender import TweetSender

    sender = TweetSender(
        {"send_image_attachments": False, "send_video_attachments": False}
    )
    sender._send_event_chain = AsyncMock(return_value=SendAttempt(success=True))
    profile = SimpleNamespace(
        should_split_qq_direct_images=True,
        should_split_qq_direct_videos=True,
    )
    observed: list = []

    def adapter_for(bound_sender, _profile):
        observed.append(bound_sender)
        return QQOfficialDeliveryAdapter(bound_sender, profile)

    sender.delivery_registry = SimpleNamespace(adapter_for=adapter_for)
    sender.platform_resolver = SimpleNamespace(from_event=lambda event: profile)
    tweet = _qq_tweet(
        media=[
            TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg")),
            TweetMedia("image", "https://pbs.example/2.jpg", Path("2.jpg")),
        ]
    )

    accepted = await sender.send(
        object(),
        "nasa",
        "https://nitter.example",
        [tweet],
        force_media=True,
    )

    assert accepted is True
    # The adapter must be bound to the forced copy, not the shared sender.
    forced_sender = observed[0]
    assert forced_sender is not sender
    assert forced_sender.send_image_attachments is True
    assert QQOfficialDeliveryAdapter._has_attached_media(forced_sender, [tweet]) is True
    # The Markdown body is sent first, then each image is split off.
    assert sender._send_event_chain.await_count == 3
    first_components = _chain_components(
        sender._send_event_chain.await_args_list[0].args[1]
    )
    assert all(
        type(component).__name__.endswith("Plain") and hasattr(component, "text")
        for component in first_components
    )
    assert sender._send_event_chain.await_args_list[0].args[1].use_markdown_ is True
    assert (
        "image"
        in type(
            _chain_components(sender._send_event_chain.await_args_list[1].args[1])[0]
        ).__name__.lower()
    )
    # The shared sender keeps its original flags.
    assert sender.send_image_attachments is False


@pytest.mark.asyncio
async def test_qq_official_media_only_needs_all_images_when_no_video():
    sender = _sender(images=True, videos=False)
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(success=True),
            SendAttempt(success=True),
            SendAttempt(success=False, retryable=False, error="second image failed"),
        ]
    )
    adapter = _qq_adapter(sender)
    tweet = _qq_tweet(
        media=[
            TweetMedia("image", "https://pbs.example/1.jpg", Path("1.jpg")),
            TweetMedia("image", "https://pbs.example/2.jpg", Path("2.jpg")),
        ]
    )

    outcome = await adapter.send_to_umo(
        object(),
        "official:GroupMessage:group-openid",
        "nasa",
        "https://nitter.example",
        [tweet],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "partial_failed"
    assert outcome.delivery_error == "second image failed"
    assert outcome.delivered_status_ids == ()


# 图片拒收与失败提示

NTEVENT_TIMEOUT = (
    "Timeout: NTEvent serviceAndMethod:NodeIKernelMsgService/sendMsg "
    "ListenerName:NodeIKernelMsgListener/onMsgInfoListUpdate EventRet:\n"
    '{\n    "result": 0,\n    "errMsg": ""\n}\n'
)


class _FakeActionFailed(Exception):
    def __init__(self, retcode=1200, message=""):
        self.retcode = retcode
        self.message = message
        super().__init__(message)


def test_ntevent_timeout_is_content_rejected():
    assert TweetSender._is_content_rejected_error(
        _FakeActionFailed(1200, NTEVENT_TIMEOUT)
    )


def test_res_id_failure_is_content_rejected():
    assert TweetSender._is_content_rejected_error(
        _FakeActionFailed(1200, "发送转发消息（res_id：abc 失败")
    )


def test_enoent_is_not_content_rejected():
    # 本地文件读不到是传输问题，必须放行无损编码梯度重试。
    assert not TweetSender._is_content_rejected_error(
        _FakeActionFailed(
            1200,
            "Error: ENOENT: no such file or directory, copyfile '/a.jpg' -> '/b.jpg'",
        )
    )


def test_ordinary_failure_is_not_content_rejected():
    assert not TweetSender._is_content_rejected_error(Exception("connection reset"))
    assert not TweetSender._is_content_rejected_error(None)


def test_rejected_attempt_stops_same_byte_retry_but_keeps_degradation(make_sender):
    sender = make_sender()
    attempt = sender._send_exception_attempt(
        _FakeActionFailed(1200, NTEVENT_TIMEOUT), "img", "group:1"
    )
    assert attempt.success is False
    assert attempt.rejected is True
    # rejected 只表达「同样的字节别再发一遍」：传输梯度和组件级重试据此停手。
    # retryable 必须保持 True，否则 sender_forward/sender_merged 里
    # `if not attempt.retryable: return` 会把去视频、拆分、降级直发和纯文本
    # 兜底整条链一起跳过——那些换的是内容而不是字节，拒收不代表它们发不出去。
    assert attempt.retryable is True


def test_plain_failure_stays_retryable(make_sender):
    sender = make_sender()
    attempt = sender._send_exception_attempt(Exception("boom"), "img", "group:1")
    assert attempt.rejected is False
    assert attempt.retryable is True


def _tweet_with_image() -> TweetItem:
    tweet = TweetItem(
        text="hi",
        link="https://x.com/nasa/status/5",
        published="",
    )
    media = TweetMedia(kind="image", url="https://pbs.twimg.com/media/a.jpg")
    media.path = "a.jpg"
    tweet.media = [media]
    return tweet


def test_notice_mentions_risk_control_and_keeps_link():
    renderer = TweetMessageRenderer()
    comps = renderer.build_image_send_failed_notice_components(
        [_tweet_with_image()], rejected=True, omit_status_url=False
    )
    text = getattr(comps[0], "text", "")
    assert "风控" in text
    assert "https://x.com/nasa/status/5" in text


def test_notice_respects_omit_status_url():
    # 独立的失败提示也不能绕过去除原帖入口的设置。
    renderer = TweetMessageRenderer()
    comps = renderer.build_image_send_failed_notice_components(
        [_tweet_with_image()], rejected=True, omit_status_url=True
    )
    text = getattr(comps[0], "text", "")
    assert "风控" in text
    assert "http" not in text


def test_notice_without_reject_signature_avoids_risk_control_wording():
    renderer = TweetMessageRenderer()
    comps = renderer.build_image_send_failed_notice_components(
        [_tweet_with_image()], rejected=False
    )
    text = getattr(comps[0], "text", "")
    assert "图片发送失败" in text
    assert "风控" not in text


def test_notice_empty_without_downloaded_image():
    renderer = TweetMessageRenderer()
    tweet = TweetItem(text="hi", link="https://x.com/nasa/status/5", published="")
    assert renderer.build_image_send_failed_notice_components([tweet]) == []


def _rejection_adapter(attempts):
    sender = SimpleNamespace(
        renderer=SimpleNamespace(
            build_direct_components=MagicMock(return_value=[]),
            build_direct_image_items=MagicMock(
                return_value=[(SimpleNamespace(path=None, url=""), "image")]
            ),
            build_direct_video_items=MagicMock(return_value=[]),
            build_video_omitted_notice_components=MagicMock(return_value=[]),
            build_image_send_failed_notice_components=MagicMock(
                return_value=["NOTICE"]
            ),
        ),
        _send_context_message=AsyncMock(side_effect=attempts),
    )
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())
    adapter._message_chain = MagicMock(side_effect=lambda components, **kw: components)
    return adapter, sender


@pytest.mark.asyncio
async def test_scheduled_image_rejection_sends_notice_with_flag():
    adapter, sender = _rejection_adapter(
        [
            SendAttempt(success=True),
            SendAttempt(success=False, retryable=False, rejected=True, error="blocked"),
            SendAttempt(success=True),
        ]
    )

    await adapter._send_split_direct_videos_to_umo(
        object(),
        "aiocqhttp:GroupMessage:1",
        "user",
        "instance",
        [_tweet_with_image()],
        media_only=False,
    )

    builder = sender.renderer.build_image_send_failed_notice_components
    builder.assert_called_once()
    assert builder.call_args.kwargs.get("rejected") is True
    # 正文 + 图片 + 提示
    assert sender._send_context_message.await_count == 3


@pytest.mark.asyncio
async def test_media_only_skips_notice_because_batch_is_retried():
    adapter, sender = _rejection_adapter(
        [
            SendAttempt(success=True),
            SendAttempt(success=False, retryable=False, rejected=True, error="blocked"),
        ]
    )

    await adapter._send_split_direct_videos_to_umo(
        object(),
        "aiocqhttp:GroupMessage:1",
        "user",
        "instance",
        [_tweet_with_image()],
        media_only=True,
    )

    sender.renderer.build_image_send_failed_notice_components.assert_not_called()
    assert sender._send_context_message.await_count == 2


@pytest.mark.asyncio
async def test_successful_image_sends_no_notice():
    adapter, sender = _rejection_adapter(
        [SendAttempt(success=True), SendAttempt(success=True)]
    )

    await adapter._send_split_direct_videos_to_umo(
        object(),
        "aiocqhttp:GroupMessage:1",
        "user",
        "instance",
        [_tweet_with_image()],
        media_only=False,
    )

    sender.renderer.build_image_send_failed_notice_components.assert_not_called()
