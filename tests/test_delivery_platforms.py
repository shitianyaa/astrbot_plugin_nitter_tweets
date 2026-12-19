from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.api.message_components import Plain
from astrbot.core.message.message_event_result import MessageChain
import delivery.telegram as telegram_delivery_module
from delivery import SendOutcome, TweetSender
from delivery.default import DefaultDeliveryAdapter, build_message_chain
from delivery.onebot import OneBotDeliveryAdapter
from delivery.platforms import PlatformDeliveryRegistry, PlatformResolver
from delivery.qq_official import QQOfficialDeliveryAdapter
from delivery.telegram import (
    TelegramDeliveryAdapter,
    _TelegramClientWithoutLinkPreview,
)
from shared import TweetItem, TweetMedia
from shared.delivery_trace import take_delivery_trace, trace_delivery_task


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
    assert getattr(plain_chain, "use_markdown_", False) in (False, None)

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
