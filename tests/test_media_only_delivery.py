"""Unified media-only, pure-media, split retry, and Lark delivery contracts."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import delivery.lark as lark_module
from shared.delivery_trace import trace_delivery_task, take_delivery_trace
from delivery import TweetSender
from delivery.default import DefaultDeliveryAdapter
from delivery.lark import LarkDeliveryAdapter
from delivery.lark_support import LarkSendAttempt, _lark_post_title
from delivery.outcomes import SendAttempt, SendOutcome
from shared import TweetItem, TweetMedia


def _media(*, is_video: bool = True):
    return SimpleNamespace(path=None, url="", is_image=not is_video, is_video=is_video)


def _tweet(status_id: str = "1") -> TweetItem:
    return TweetItem(
        text=f"tweet {status_id}",
        link=f"https://x.com/user/status/{status_id}",
        published="",
    )


def _split_adapter(*, images, videos, attempts):
    sender = SimpleNamespace(
        renderer=SimpleNamespace(
            build_direct_components=MagicMock(return_value=[]),
            build_direct_image_items=MagicMock(
                return_value=[(_media(is_video=False), c) for c in images]
            ),
            build_direct_video_items=MagicMock(
                return_value=[(_media(), c) for c in videos]
            ),
            build_video_omitted_notice_components=MagicMock(return_value=[]),
            build_image_send_failed_notice_components=MagicMock(return_value=[]),
        ),
        _send_context_message=AsyncMock(side_effect=attempts),
    )
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())
    adapter._message_chain = MagicMock(
        side_effect=lambda components, **kwargs: components
    )
    return adapter, sender


def _lark_adapter() -> tuple[LarkDeliveryAdapter, SimpleNamespace]:
    renderer = SimpleNamespace(
        hide_media_text=False, build_direct_components=MagicMock(return_value=[])
    )
    sender = SimpleNamespace(
        renderer=renderer,
        _platform_inst_from_context=MagicMock(return_value=None),
        _is_uncertain_delivery_error=MagicMock(return_value=False),
        _log_uncertain_delivery=MagicMock(),
        _send_event_chain=AsyncMock(),
        _send_context_message=AsyncMock(),
        _send_default_direct_event=AsyncMock(return_value=True),
        _send_default_direct_to_umo=AsyncMock(return_value=SendOutcome(success=True)),
        UNCERTAIN_DELIVERY_WARNING="uncertain",
    )
    return LarkDeliveryAdapter(sender, SimpleNamespace()), sender


def _patch_lark_manual_target(monkeypatch) -> None:
    monkeypatch.setattr(lark_module, "lark_client_from_event", lambda *args: object())
    monkeypatch.setattr(lark_module, "lark_reply_message_id", lambda event: "")
    monkeypatch.setattr(
        lark_module,
        "lark_event_target",
        lambda event: ("chat_id", "chat-1"),
    )
    monkeypatch.setattr(lark_module, "plain_text_from_components", lambda value: "text")
    monkeypatch.setattr(lark_module, "video_components", lambda value: ["video"])
    monkeypatch.setattr(lark_module, "media_components", lambda value: ["media"])


def _patch_lark_umo_target(
    monkeypatch,
    *,
    plain: str = "@user",
    videos: list | None = None,
    media: list | None = None,
    post_attempt: LarkSendAttempt | None = None,
) -> None:
    monkeypatch.setattr(
        lark_module,
        "lark_client_and_target",
        lambda *args: (object(), "chat_id", "chat-1"),
    )
    monkeypatch.setattr(lark_module, "plain_text_from_components", lambda value: plain)
    monkeypatch.setattr(
        lark_module,
        "video_components",
        lambda value: ["video"] if videos is None else list(videos),
    )
    monkeypatch.setattr(
        lark_module,
        "media_components",
        lambda value: list(media) if media is not None else [],
    )
    monkeypatch.setattr(
        lark_module,
        "send_lark_post",
        AsyncMock(return_value=post_attempt or LarkSendAttempt(success=True)),
    )
    monkeypatch.setattr(
        lark_module,
        "send_lark_text",
        AsyncMock(return_value=LarkSendAttempt(success=True)),
    )
    monkeypatch.setattr(
        lark_module,
        "send_lark_umo_media_with_retry",
        AsyncMock(return_value=LarkSendAttempt(success=True)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform", ["telegram", "qq_official", "aiocqhttp", "weixin_oc"]
)
async def test_pure_media_direct_never_sends_a_text_or_empty_chain(tmp_path, platform):
    image = tmp_path / "a.jpg"
    image.write_bytes(b"image fixture")
    sender = TweetSender(
        {"send_image_attachments": True, "send_video_attachments": True}
    ).without_media_text()
    context = SimpleNamespace(send_message=AsyncMock(return_value=True))
    tweet = TweetItem(
        text="body",
        link="https://x.com/nasa/status/1",
        published="2026-11-05",
        translation="translation",
        media=[TweetMedia("image", "https://pbs.twimg.com/media/a.jpg", image)],
    )
    outcome = await sender.send_to_umo_with_outcome(
        context,
        f"{platform}:GroupMessage:1",
        "nasa",
        "",
        [tweet],
        media_only=True,
        header_text="header",
        batch_summary="summary",
    )
    assert outcome.success
    assert context.send_message.await_count == 1
    for call in context.send_message.await_args_list:
        components = call.args[1].chain
        assert components
        assert all(
            "image" in type(component).__name__.lower() for component in components
        )


@pytest.mark.asyncio
async def test_pure_media_send_failure_does_not_fall_back_to_text(tmp_path):
    image = tmp_path / "a.jpg"
    image.write_bytes(b"image fixture")
    sender = TweetSender({"send_image_attachments": True}).without_media_text()
    context = SimpleNamespace(send_message=AsyncMock(return_value=False))
    tweet = TweetItem(
        text="body",
        link="https://x.com/nasa/status/1",
        published="",
        media=[TweetMedia("image", "https://pbs.twimg.com/media/a.jpg", image)],
    )
    outcome = await sender.send_to_umo_with_outcome(
        context, "telegram:GroupMessage:1", "nasa", "", [tweet], media_only=True
    )
    assert not outcome.success
    assert context.send_message.await_count
    assert all(
        call.args[1].chain and all(not hasattr(c, "text") for c in call.args[1].chain)
        for call in context.send_message.await_args_list
    )


@pytest.mark.asyncio
async def test_default_scheduled_media_only_plain_fallback_stays_failed():
    sender = SimpleNamespace(
        send_video_attachments=False,
        send_image_attachments=False,
        renderer=SimpleNamespace(
            build_direct_components=MagicMock(return_value=[]),
            format_plain=MagicMock(return_value="@user"),
        ),
        _send_context_message=AsyncMock(
            side_effect=[
                SendAttempt(success=False, retryable=True, error="media failed"),
                SendAttempt(success=True),
            ]
        ),
        _has_attached_videos=MagicMock(return_value=False),
    )
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())

    outcome = await adapter.send_to_umo(
        object(),
        "telegram:GroupMessage:1",
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "failed"
    assert outcome.delivery_error == "media failed"
    assert sender._send_context_message.await_count == 1


@pytest.mark.asyncio
async def test_default_media_only_skips_no_video_retry():
    sender = SimpleNamespace(
        send_video_attachments=True,
        send_image_attachments=False,
        renderer=SimpleNamespace(
            build_direct_components=MagicMock(return_value=[]),
        ),
        _send_context_message=AsyncMock(
            return_value=SendAttempt(
                success=False,
                retryable=True,
                error="media failed",
            )
        ),
        _has_attached_videos=MagicMock(return_value=True),
    )
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())

    outcome = await adapter.send_to_umo(
        object(),
        "telegram:GroupMessage:1",
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "failed"
    assert outcome.delivery_error == "media failed"
    assert sender._send_context_message.await_count == 1


@pytest.mark.asyncio
async def test_default_split_media_only_uncertain_header_still_sends_video():
    adapter, sender = _split_adapter(
        images=[],
        videos=["video"],
        attempts=[
            SendAttempt(
                success=False,
                retryable=False,
                uncertain=True,
                warning="header uncertain",
            ),
            SendAttempt(success=False, retryable=False, error="video failed"),
        ],
    )

    outcome = await adapter._send_split_direct_videos_to_umo(
        object(),
        "aiocqhttp:GroupMessage:1",
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_error == "video failed"
    assert sender._send_context_message.await_count == 2


@pytest.mark.asyncio
async def test_default_manual_media_only_uncertain_header_still_sends_video():
    sender = SimpleNamespace(
        renderer=SimpleNamespace(
            build_direct_components=MagicMock(return_value=[]),
            build_direct_image_items=MagicMock(return_value=[]),
            build_direct_video_items=MagicMock(return_value=[(_media(), "video")]),
            build_video_omitted_notice_components=MagicMock(return_value=[]),
        ),
        _send_event_chain=AsyncMock(
            side_effect=[
                SendAttempt(success=False, retryable=False, uncertain=True),
                SendAttempt(success=False, retryable=False, error="video failed"),
            ]
        ),
    )
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())
    adapter._message_chain = MagicMock(
        side_effect=lambda components, **kwargs: components
    )

    accepted = await adapter._send_split_direct_videos_event(
        object(),
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert accepted is False
    assert sender._send_event_chain.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "images,videos,media_only,image_failed,expected",
    [
        pytest.param(
            ["image"],
            [],
            True,
            True,
            {"success": False, "delivery_error": "image failed"},
            id="media-only-image-failed",
        ),
        pytest.param(
            ["image"],
            ["video"],
            True,
            True,
            {
                "success": True,
                "delivery_status": "partial_failed",
                "delivery_error": "image failed",
            },
            id="video-delivered-image-failed",
        ),
        pytest.param(
            ["image"],
            [],
            False,
            True,
            {"success": True, "delivery_status": "partial_failed"},
            id="text-delivered-image-failed",
        ),
        pytest.param([], [], True, False, {"success": False}, id="empty-media-only"),
        pytest.param([], [], False, False, {"success": True}, id="empty-with-text"),
        pytest.param(
            ["image"],
            ["video"],
            True,
            False,
            {"success": True, "delivery_status": "success", "delivery_error": ""},
            id="all-media-delivered",
        ),
    ],
)
async def test_split_media_completion(
    images, videos, media_only, image_failed, expected
):
    attempts = [SendAttempt(success=True)]
    attempts.extend(
        SendAttempt(success=False, retryable=False, error="image failed")
        if image_failed
        else SendAttempt(success=True)
        for _ in images
    )
    attempts.extend(SendAttempt(success=True) for _ in videos)
    adapter, sender = _split_adapter(images=images, videos=videos, attempts=attempts)

    outcome = await adapter._send_split_direct_videos_to_umo(
        object(),
        "aiocqhttp:GroupMessage:1",
        "user",
        "instance",
        [_tweet()],
        media_only=media_only,
    )

    for field, value in expected.items():
        assert getattr(outcome, field) == value, field
    assert sender._send_context_message.await_count == len(attempts)


@pytest.mark.asyncio
async def test_event_media_only_without_any_media_component_is_not_success():
    sender = SimpleNamespace(
        renderer=SimpleNamespace(
            build_direct_components=MagicMock(return_value=[]),
            build_direct_image_items=MagicMock(return_value=[]),
            build_direct_video_items=MagicMock(return_value=[]),
            build_video_omitted_notice_components=MagicMock(return_value=[]),
            build_image_send_failed_notice_components=MagicMock(return_value=[]),
        ),
        _send_event_chain=AsyncMock(return_value=SendAttempt(success=True)),
    )
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())
    adapter._message_chain = MagicMock(
        side_effect=lambda components, **kwargs: components
    )

    assert (
        await adapter._send_split_direct_videos_event(
            object(), "user", "instance", [_tweet()], media_only=True
        )
        is False
    )
    assert (
        await adapter._send_split_direct_videos_event(
            object(), "user", "instance", [_tweet()], media_only=False
        )
        is True
    )


@pytest.mark.asyncio
@trace_delivery_task
async def test_lark_manual_post_media_failure_does_not_trigger_plain_fallback(
    monkeypatch,
):
    adapter, sender = _lark_adapter()
    _patch_lark_manual_target(monkeypatch)
    monkeypatch.setattr(
        lark_module,
        "send_lark_post",
        AsyncMock(return_value=LarkSendAttempt(success=True)),
    )
    monkeypatch.setattr(
        lark_module,
        "send_lark_event_media_with_retry",
        AsyncMock(return_value=LarkSendAttempt(success=False, error="media failed")),
    )

    accepted = await adapter.send_event(object(), "user", "instance", [_tweet()])

    assert take_delivery_trace().warnings == {"部分内容未送达"}
    assert accepted is True
    sender._send_default_direct_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_lark_manual_media_only_uncertain_post_video_outcome(monkeypatch):
    for video_ok, expected in ((False, False), (True, True)):
        adapter, sender = _lark_adapter()
        sender.renderer.build_direct_components.return_value = ["video"]
        _patch_lark_manual_target(monkeypatch)
        monkeypatch.setattr(
            lark_module,
            "send_lark_post",
            AsyncMock(
                return_value=LarkSendAttempt(
                    success=False,
                    uncertain=True,
                    warning="post uncertain",
                )
            ),
        )
        media_send = AsyncMock(
            return_value=LarkSendAttempt(
                success=video_ok, error="" if video_ok else "video failed"
            )
        )
        monkeypatch.setattr(lark_module, "send_lark_event_media_with_retry", media_send)

        accepted = await adapter.send_event(
            object(),
            "user",
            "instance",
            [_tweet()],
            media_only=True,
        )

        assert accepted is expected
        media_send.assert_awaited_once()
        sender._send_default_direct_event.assert_not_awaited()


@pytest.mark.asyncio
@trace_delivery_task
async def test_lark_manual_text_media_failure_does_not_duplicate_text(monkeypatch):
    adapter, sender = _lark_adapter()
    _patch_lark_manual_target(monkeypatch)
    monkeypatch.setattr(
        lark_module,
        "send_lark_post",
        AsyncMock(return_value=LarkSendAttempt(success=False, error="post failed")),
    )
    monkeypatch.setattr(
        lark_module,
        "send_lark_text",
        AsyncMock(return_value=LarkSendAttempt(success=True)),
    )
    monkeypatch.setattr(
        lark_module,
        "send_lark_event_media_with_retry",
        AsyncMock(return_value=LarkSendAttempt(success=False, error="media failed")),
    )

    accepted = await adapter.send_event(object(), "user", "instance", [_tweet()])

    assert take_delivery_trace().warnings == {"部分内容未送达"}
    assert accepted is True
    sender._send_default_direct_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_lark_scheduled_media_failure_keeps_delivered_text_complete(monkeypatch):
    adapter, _sender = _lark_adapter()
    _patch_lark_umo_target(monkeypatch, plain="text")
    monkeypatch.setattr(
        lark_module,
        "send_lark_umo_media_with_retry",
        AsyncMock(return_value=LarkSendAttempt(success=False, error="media failed")),
    )

    outcome = await adapter.send_to_umo(
        object(),
        "lark:GroupMessage:chat-1",
        "user",
        "instance",
        [_tweet()],
    )

    assert outcome.success is True
    assert outcome.delivery_status == "partial_failed"
    assert outcome.error == "media failed"


@pytest.mark.asyncio
async def test_lark_scheduled_media_only_failure_stays_retryable(monkeypatch):
    adapter, _sender = _lark_adapter()
    _patch_lark_umo_target(monkeypatch)
    monkeypatch.setattr(
        lark_module,
        "send_lark_umo_media_with_retry",
        AsyncMock(return_value=LarkSendAttempt(success=False, error="media failed")),
    )

    outcome = await adapter.send_to_umo(
        object(),
        "lark:GroupMessage:chat-1",
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "partial_failed"
    assert outcome.error == "media failed"


@pytest.mark.asyncio
async def test_lark_media_only_uncertain_post_still_sends_video(monkeypatch):
    adapter, sender = _lark_adapter()
    sender.renderer.build_direct_components.return_value = ["video"]
    _patch_lark_umo_target(
        monkeypatch,
        post_attempt=LarkSendAttempt(
            success=False, uncertain=True, warning="post uncertain"
        ),
    )
    media_send = AsyncMock(
        return_value=LarkSendAttempt(success=False, error="video failed")
    )
    monkeypatch.setattr(lark_module, "send_lark_umo_media_with_retry", media_send)

    outcome = await adapter.send_to_umo(
        object(),
        "lark:GroupMessage:chat-1",
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_error == "video failed"
    media_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_pure_media_lark_post_has_no_generated_title(monkeypatch):
    adapter, sender = _lark_adapter()
    sender.renderer.hide_media_text = True
    _patch_lark_umo_target(monkeypatch, videos=[], media=["image"])

    outcome = await adapter.send_to_umo(
        object(),
        "lark:GroupMessage:chat-1",
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert outcome.success
    title = lark_module.send_lark_post.await_args.args[1]
    assert title is None
    assert _lark_post_title(title) == ""
    assert _lark_post_title("") == "Nitter 推文"


@pytest.mark.asyncio
async def test_scheduled_plain_mode_without_media_stays_success(monkeypatch):
    adapter, _sender = _lark_adapter()
    _patch_lark_umo_target(monkeypatch, videos=[], media=[])

    outcome = await adapter.send_to_umo(
        object(),
        "lark:GroupMessage:chat-1",
        "user",
        "instance",
        [_tweet()],
        media_only=False,
    )

    assert outcome.success is True


@pytest.mark.asyncio
@pytest.mark.parametrize("post_ok", [False, True], ids=["fallback", "post"])
@pytest.mark.parametrize("media", [[], ["image"]], ids=["empty", "delivered"])
async def test_scheduled_media_only_requires_delivered_media(
    monkeypatch, post_ok, media
):
    adapter, _sender = _lark_adapter()
    _patch_lark_umo_target(
        monkeypatch,
        videos=[],
        media=media,
        post_attempt=LarkSendAttempt(
            success=post_ok, error="" if post_ok else "post failed"
        ),
    )

    outcome = await adapter.send_to_umo(
        object(),
        "lark:GroupMessage:chat-1",
        "user",
        "instance",
        [_tweet()],
        media_only=True,
    )

    assert outcome.success is bool(media)


@pytest.mark.asyncio
@trace_delivery_task
async def test_lark_exhausted_video_attempts_are_unconfirmed():
    from delivery.lark_support import Video, send_media_with_video_retry

    send = AsyncMock(return_value=LarkSendAttempt(success=False, retryable=True))
    result = await send_media_with_video_retry(
        [Video(file="clip.mp4")], "video", send, "retry"
    )
    assert result.uncertain and send.await_count == 2
    assert take_delivery_trace().warnings == {"送达待核实"}
