"""媒体传输编码、仅媒体模式与投递降级。

核心不变量：传输降级是**无损的**（同一份媒体换一种线上编码），内容降级是**有损的**
（丢视频、退纯文本）。所以路径档失败时必须先换编码重试，视频不该被丢、也不该退纯文本。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import delivery.lark as lark_module
from delivery import DefaultDeliveryAdapter, TweetSender
from delivery.lark import LarkDeliveryAdapter
from delivery.lark_support import LarkSendAttempt, _lark_post_title
from delivery.media_transport import (
    MediaEncoding,
    MediaTransportPolicy,
    TransportConfig,
    TransportMemo,
    apply_memo,
    is_backend_fetchable_url,
    onebot_segment,
)
from delivery.onebot import OneBotDeliveryAdapter
from delivery.outcomes import SendAttempt, SendOutcome
from delivery.platforms import PlatformProfile
from rendering import TweetMessageRenderer
from shared import TweetItem, TweetMedia
from shared.delivery_trace import take_delivery_trace, trace_delivery_task
from tests.scheduler_test_helpers import (
    SQLiteSchedulerCase,
    _RecordingTranslator,
    _SchedulerNitter,
    _Sender,
    _StatusMedia,
    make_tweet,
)

# 媒体编码与降级顺序

TWIMG_VIDEO = "https://video.twimg.com/ext_tw_video/1/vid/1280x720/abc.mp4"
TWIMG_IMAGE = "https://pbs.twimg.com/media/abc.jpg"
XDOWN_VIDEO = "https://xdown.app/download?token=abc123"


def _write(tmp_path: Path, name: str, size: int) -> Path:
    path = tmp_path / name
    path.write_bytes(b"x" * size)
    return path


def _image(tmp_path: Path, size: int = 1024, url: str = TWIMG_IMAGE) -> TweetMedia:
    return TweetMedia(kind="image", url=url, path=_write(tmp_path, "a.jpg", size))


def _video(tmp_path: Path, size: int = 1024, url: str = TWIMG_VIDEO) -> TweetMedia:
    return TweetMedia(kind="video", url=url, path=_write(tmp_path, "a.mp4", size))


def _policy(**config) -> MediaTransportPolicy:
    return MediaTransportPolicy(TransportConfig(**config))


def _onebot_profile() -> PlatformProfile:
    return PlatformProfile(
        platform_id="aiocqhttp",
        message_type="GroupMessage",
        session_id="1",
        platform_types=("aiocqhttp",),
        call_action=AsyncMock(),
    )


# ---------------------------------------------------------------------------
# 梯度组成
# ---------------------------------------------------------------------------


def test_small_image_ladder(tmp_path):
    """内定 auto：路径 → base64 → URL（白名单主机）。"""
    ladder = _policy().ladder_for(_image(tmp_path))
    assert ladder == (MediaEncoding.PATH, MediaEncoding.BASE64, MediaEncoding.URL)


def test_large_image_drops_base64_rung(tmp_path):
    # 上限 1MB，图片 2MB：base64 档不该出现，但 URL 档仍在。
    policy = _policy(base64_max_bytes=1024 * 1024)
    ladder = policy.ladder_for(_image(tmp_path, size=2 * 1024 * 1024))
    assert ladder == (MediaEncoding.PATH, MediaEncoding.URL)


def test_small_video_ladder(tmp_path):
    """内定 auto：路径 → base64 → URL → 放弃。"""
    ladder = _policy().ladder_for(_video(tmp_path))
    assert ladder == (
        MediaEncoding.PATH,
        MediaEncoding.BASE64,
        MediaEncoding.URL,
        MediaEncoding.SKIP,
    )


def test_large_video_never_offers_base64(tmp_path):
    """默认 8MB 上限把视频挡在 base64 之外，路径之后直接 URL 和放弃。"""
    ladder = _policy().ladder_for(_video(tmp_path, size=9 * 1024 * 1024))
    assert ladder == (MediaEncoding.PATH, MediaEncoding.URL, MediaEncoding.SKIP)


def test_image_never_gets_skip_rung(tmp_path):
    """图片没有对应的省略提示文案，失败交给既有的内容降级链。"""
    assert MediaEncoding.SKIP not in _policy().ladder_for(_image(tmp_path))


def test_allow_base64_false_suppresses_rung(tmp_path):
    ladder = _policy().ladder_for(_image(tmp_path), allow_base64=False)
    assert ladder == (MediaEncoding.PATH, MediaEncoding.URL)


def test_missing_path_has_no_base64_rung():
    media = TweetMedia(kind="image", url=TWIMG_IMAGE, path=None)
    assert _policy().ladder_for(media) == (MediaEncoding.PATH, MediaEncoding.URL)


# ---------------------------------------------------------------------------
# URL 档
# ---------------------------------------------------------------------------


def test_url_rung_present_for_twimg(tmp_path):
    """内定 url_fallback=True：白名单主机的 URL 档直接进梯度。"""
    assert MediaEncoding.URL in _policy().ladder_for(_video(tmp_path))


def test_url_rung_absent_for_non_allowlisted_host(tmp_path):
    """xdown 直链带 token、时效短且对 Referer 敏感，不交给后端。"""
    media = _video(tmp_path, url=XDOWN_VIDEO)
    assert MediaEncoding.URL not in _policy().ladder_for(media)


@pytest.mark.parametrize(
    "url,expected",
    [
        (TWIMG_VIDEO, True),
        (TWIMG_IMAGE, True),
        ("https://cdn.video.twimg.com/x.mp4", True),
        (XDOWN_VIDEO, False),
        ("https://evil-twimg.com/x.mp4", False),
        ("ftp://video.twimg.com/x.mp4", False),
        ("", False),
    ],
)
def test_backend_fetchable_host_allowlist(url, expected):
    assert is_backend_fetchable_url(url) is expected


# ---------------------------------------------------------------------------
# 消息段形状
# ---------------------------------------------------------------------------


def test_path_segment_is_file_uri(tmp_path):
    segment = onebot_segment(_image(tmp_path), MediaEncoding.PATH)
    assert segment["type"] == "image"
    assert segment["data"]["file"].startswith("file:///")


def test_video_path_segment_uses_video_type(tmp_path):
    assert onebot_segment(_video(tmp_path), MediaEncoding.PATH)["type"] == "video"


def test_base64_segment_uses_base64_scheme(tmp_path):
    segment = onebot_segment(_image(tmp_path), MediaEncoding.BASE64, "base64://QUJD")
    assert segment == {"type": "image", "data": {"file": "base64://QUJD"}}


def test_base64_segment_without_payload_is_unrepresentable(tmp_path):
    assert onebot_segment(_image(tmp_path), MediaEncoding.BASE64) is None


def test_url_segment_passes_source_url(tmp_path):
    segment = onebot_segment(_video(tmp_path), MediaEncoding.URL)
    assert segment["data"]["file"] == TWIMG_VIDEO


def test_skip_encoding_has_no_segment(tmp_path):
    assert onebot_segment(_video(tmp_path), MediaEncoding.SKIP) is None


# ---------------------------------------------------------------------------
# 编码记忆
# ---------------------------------------------------------------------------


def test_memo_moves_remembered_rung_to_front_keeping_earlier_rungs():
    ladder = (MediaEncoding.PATH, MediaEncoding.BASE64, MediaEncoding.URL)
    # 记忆是起步提示而非限制：path 仍留在 base64 之后继续兜底。
    assert apply_memo(ladder, MediaEncoding.BASE64) == (
        MediaEncoding.BASE64,
        MediaEncoding.PATH,
        MediaEncoding.URL,
    )


def test_memo_of_unknown_or_first_rung_is_a_noop():
    ladder = (MediaEncoding.PATH, MediaEncoding.BASE64)
    assert apply_memo(ladder, MediaEncoding.PATH) == ladder
    assert apply_memo(ladder, MediaEncoding.URL) == ladder
    assert apply_memo(ladder, "") == ladder


def test_memo_is_per_platform_and_per_kind():
    memo = TransportMemo()
    memo.record_success("aiocqhttp", "image", MediaEncoding.BASE64)
    assert memo.preferred("aiocqhttp", "image") == MediaEncoding.BASE64
    assert memo.preferred("aiocqhttp", "video") == ""
    assert memo.preferred("telegram", "image") == ""


def test_memo_never_records_skip():
    memo = TransportMemo()
    memo.record_success("aiocqhttp", "video", MediaEncoding.SKIP)
    assert memo.preferred("aiocqhttp", "video") == ""


def test_memo_forget_clears_entry():
    memo = TransportMemo()
    memo.record_success("aiocqhttp", "image", MediaEncoding.BASE64)
    memo.forget("aiocqhttp", "image")
    assert memo.preferred("aiocqhttp", "image") == ""


# ---------------------------------------------------------------------------
# 合并转发 payload 预算
# ---------------------------------------------------------------------------


def _tweet_with(media: TweetMedia) -> TweetItem:
    return TweetItem(
        text="t", link="https://x.com/u/status/1", published="", media=[media]
    )


def test_forward_allows_base64_for_small_payload(tmp_path):
    assert _policy().forward_allows_base64([_tweet_with(_image(tmp_path))]) is True


def test_forward_base64_budget_blocks_oversized_payload(tmp_path):
    tweets = [_tweet_with(_video(tmp_path, size=4 * 1024 * 1024))]
    # 预算 1MB：4MB 视频加上 base64 膨胀必然超标。
    assert _policy().forward_allows_base64(tweets, budget=1024 * 1024) is False


# ---------------------------------------------------------------------------
# 适配器接线
# ---------------------------------------------------------------------------


def test_default_adapter_stays_path_only_even_with_policy(tmp_path):
    """Lark / Telegram / QQ Official 都在 AstrBot 进程内从本地路径上传，不参与梯度。"""
    sender = TweetSender({})
    adapter = DefaultDeliveryAdapter(sender, PlatformProfile(platform_id="lark"))
    assert adapter.media_transport_ladder(_image(tmp_path)) == (MediaEncoding.PATH,)


def test_onebot_adapter_uses_sender_policy(tmp_path):
    sender = TweetSender({})
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    assert adapter.media_transport_ladder(_image(tmp_path)) == (
        MediaEncoding.PATH,
        MediaEncoding.BASE64,
        MediaEncoding.URL,
    )


def test_onebot_adapter_without_policy_falls_back_to_path_only(tmp_path, make_sender):
    """显式禁用传输策略时只使用路径。"""
    sender = make_sender(transport_policy=None)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    assert adapter.media_transport_ladder(_image(tmp_path)) == (MediaEncoding.PATH,)


# ---------------------------------------------------------------------------
# 顺序不变量：无损的传输降级跑在有损的内容降级之前
# ---------------------------------------------------------------------------


def _umo_sender(config=None):
    sender = TweetSender(config or {})
    sender._send_context_message = AsyncMock(return_value=SendAttempt(success=True))
    return sender


class _RecordingCallAction:
    """记录每次 call_action 收到的 file 值，并按脚本决定成功还是抛错。"""

    def __init__(self, fail_prefixes=("file://",), error=None):
        self.fail_prefixes = fail_prefixes
        self.error = error or RuntimeError("cannot read file")
        self.files: list[str] = []

    async def __call__(self, action, **payload):
        file_value = next(
            segment["data"]["file"]
            for segment in payload["message"]
            if segment["type"] in {"image", "video"}
        )
        self.files.append(file_value)
        if file_value.startswith(tuple(self.fail_prefixes)):
            raise self.error


async def _send_media_only(sender, adapter, media):
    return await _send(sender, adapter, media, media_only=True)


async def _send(sender, adapter, media, *, media_only: bool = False):
    return await adapter._send_split_direct_videos_to_umo(
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        "user",
        "https://nitter.example",
        [_tweet_with(media)],
        media_only=media_only,
    )


@pytest.mark.asyncio
async def test_path_failure_retries_as_base64_without_dropping_video(tmp_path):
    """路径档失败后换 base64 成功：视频送达，没有退到省略提示。

    用 media_only=False，省略提示分支才是真正可达的，断言才有意义。
    """
    sender = _umo_sender({"send_video_attachments": True})
    call_action = _RecordingCallAction()
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    sender.renderer.build_video_omitted_notice_components = MagicMock(return_value=[])

    outcome = await _send(sender, adapter, _video(tmp_path))

    assert outcome.success is True
    assert len(call_action.files) == 2
    assert call_action.files[0].startswith("file:///")
    assert call_action.files[1].startswith("base64://")
    # 视频送达了，不该再发省略提示。
    sender.renderer.build_video_omitted_notice_components.assert_not_called()


@pytest.mark.asyncio
async def test_exhausted_video_ladder_emits_the_existing_omitted_notice(tmp_path):
    """梯度耗尽后视频放弃附件，复用既有的「视频未发送」提示，而不是整条失败。"""
    sender = _umo_sender({"send_video_attachments": True})
    call_action = _RecordingCallAction()
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    sender.renderer.build_video_omitted_notice_components = MagicMock(
        return_value=["notice"]
    )

    # 9MB 超出 base64 上限；用非白名单 URL 避开 URL 档，路径档失败后只剩放弃。
    media = _video(tmp_path, size=9 * 1024 * 1024, url=XDOWN_VIDEO)
    outcome = await _send(sender, adapter, media)

    assert outcome.success is True
    sender.renderer.build_video_omitted_notice_components.assert_called_once()


@pytest.mark.asyncio
async def test_image_path_failure_retries_as_base64(tmp_path):
    sender = _umo_sender()
    call_action = _RecordingCallAction()
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())

    outcome = await _send_media_only(sender, adapter, _image(tmp_path))

    assert outcome.success is True
    assert call_action.files[-1].startswith("base64://")


@pytest.mark.asyncio
async def test_oversized_video_skips_instead_of_sending_base64(tmp_path):
    """超过 base64 上限的视频在路径失败后放弃附件，走既有的省略提示。"""
    sender = _umo_sender({"send_video_attachments": True})
    call_action = _RecordingCallAction()
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())

    # 用非白名单 URL 避开 URL 档，只测 path→skip。
    media = _video(tmp_path, size=9 * 1024 * 1024, url=XDOWN_VIDEO)
    outcome = await _send_media_only(sender, adapter, media)

    assert outcome.success is False
    # 只试过路径档，绝不把 9MB 视频塞进 base64。
    assert len(call_action.files) == 1
    assert not any(f.startswith("base64://") for f in call_action.files)


@pytest.mark.asyncio
async def test_uncertain_delivery_does_not_advance_ladder(tmp_path):
    """超时可能已送达，换编码重发会造成重复投递。"""
    sender = _umo_sender()
    call_action = _RecordingCallAction(error=TimeoutError("websocket api call timeout"))
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())

    await _send_media_only(sender, adapter, _image(tmp_path))

    assert len(call_action.files) == 1


@pytest.mark.asyncio
async def test_content_rejection_does_not_advance_ladder(tmp_path):
    """内容被拒时换编码没有意义：base64 与路径是同一份字节。"""
    sender = _umo_sender()
    call_action = _RecordingCallAction(
        error=RuntimeError(
            "Timeout: NTEvent serviceAndMethod:NodeIKernelMsgService/sendMsg "
            "ListenerName:NodeIKernelMsgListener/onMsgInfoListUpdate"
        )
    )
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())

    await _send_media_only(sender, adapter, _image(tmp_path))

    assert len(call_action.files) == 1


@pytest.mark.asyncio
async def test_successful_encoding_is_remembered_for_next_send(tmp_path):
    sender = _umo_sender()
    call_action = _RecordingCallAction()
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())

    await _send_media_only(sender, adapter, _image(tmp_path))
    assert sender.transport_memo.preferred("aiocqhttp", "image") == MediaEncoding.BASE64

    call_action.files.clear()
    await _send_media_only(sender, adapter, _image(tmp_path))

    # 第二次直接从记住的 base64 起步，不再白试一次路径档。
    assert len(call_action.files) == 1
    assert call_action.files[0].startswith("base64://")


@pytest.mark.asyncio
async def test_remembered_encoding_still_falls_back_to_path(tmp_path):
    """记忆是起步提示而非限制：base64 失效后仍要退回路径档。"""
    sender = _umo_sender()
    sender.transport_memo.record_success("aiocqhttp", "image", MediaEncoding.BASE64)
    call_action = _RecordingCallAction(fail_prefixes=("base64://",))
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())

    outcome = await _send_media_only(sender, adapter, _image(tmp_path))

    assert outcome.success is True
    assert call_action.files[0].startswith("base64://")
    assert call_action.files[1].startswith("file:///")


@pytest.mark.asyncio
async def test_cached_file_stays_readable_through_the_ladder(tmp_path):
    """cleanup_after_send 在整个发送流程之后才跑，梯度全程文件必须还在。"""
    sender = _umo_sender()
    media = _image(tmp_path)
    seen_sizes: list[int] = []

    class _Watching(_RecordingCallAction):
        async def __call__(self, action, **payload):
            seen_sizes.append(Path(media.path).stat().st_size)
            await super().__call__(action, **payload)

    call_action = _Watching()
    sender._onebot_call_action_for_umo = MagicMock(return_value=call_action)
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())

    await _send_media_only(sender, adapter, media)

    assert len(seen_sizes) == 2
    assert all(size > 0 for size in seen_sizes)


@pytest.mark.asyncio
async def test_adapter_without_raw_channel_keeps_component_path(tmp_path):
    """取不到 call_action 时退回组件链，不因为传输层而失败。"""
    sender = _umo_sender()
    sender._onebot_call_action_for_umo = MagicMock(return_value=None)
    profile = _onebot_profile()
    profile.call_action = None
    adapter = OneBotDeliveryAdapter(sender, profile)

    outcome = await _send_media_only(sender, adapter, _image(tmp_path))

    assert outcome.success is True
    assert sender._send_context_message.await_count == 1
    components = sender._send_context_message.call_args.args[2].chain
    assert any(type(component).__name__ == "Image" for component in components)


# ---------------------------------------------------------------------------
# 渲染层注入
# ---------------------------------------------------------------------------


def test_renderer_uses_injected_segment_builder(tmp_path):
    sender = TweetSender({})
    media = _image(tmp_path)
    segment = sender.renderer.raw_media(
        media, lambda m: onebot_segment(m, MediaEncoding.BASE64, "base64://QUJD")
    )
    assert segment["data"]["file"] == "base64://QUJD"


def test_renderer_falls_back_to_path_when_builder_returns_none(tmp_path):
    sender = TweetSender({})
    segment = sender.renderer.raw_media(_image(tmp_path), lambda _m: None)
    assert segment["data"]["file"].startswith("file:///")


def test_direct_media_items_carry_their_media(tmp_path):
    sender = TweetSender({"send_video_attachments": True})
    image = _image(tmp_path)
    video = _video(tmp_path)
    tweet = TweetItem(
        text="t",
        link="https://x.com/u/status/1",
        published="",
        media=[image, video],
    )

    image_items = sender.renderer.build_direct_image_items([tweet])
    video_items = sender.renderer.build_direct_video_items([tweet])

    assert [media for media, _component in image_items] == [image]
    assert [media for media, _component in video_items] == [video]
    # 旧的 components 接口仍然等价。
    assert len(sender.renderer.build_direct_image_components([tweet])) == 1


def test_transport_config_reads_grouped_media_config():
    """传输参数采用内置值，旧 Base64 上限配置忽略。"""
    config = {
        "media": {
            "media_transport_base64_max_mb": 2.0,
        }
    }
    resolved = TransportConfig.from_config(config)
    assert resolved.mode == "auto"
    assert resolved.base64_max_bytes == 8 * 1024 * 1024
    assert resolved.url_fallback is True


def test_transport_config_defaults():
    resolved = TransportConfig.from_config({})
    assert resolved.mode == "auto"
    assert resolved.base64_max_bytes == 8 * 1024 * 1024
    assert resolved.url_fallback is True


def test_media_transport_log_fields_are_allowlisted():
    """safe_log 会静默丢弃未登记的字段，传输日志必须登记。"""
    from shared.observability import ALLOWED_DIAGNOSTIC_FIELDS

    assert {"media_kind", "encoding", "size_bucket"} <= ALLOWED_DIAGNOSTIC_FIELDS


# ---------------------------------------------------------------------------
# 合并转发：整份 payload 按编码重建
# ---------------------------------------------------------------------------


def test_forward_ladder_lists_non_path_rungs(tmp_path):
    sender = TweetSender({"send_video_attachments": True})
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    tweets = [_tweet_with(_image(tmp_path))]

    assert sender._forward_transport_ladder(adapter, tweets) == (
        MediaEncoding.BASE64,
        MediaEncoding.URL,
    )


def test_forward_ladder_is_empty_without_media():
    sender = TweetSender({})
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    bare = TweetItem(text="t", link="https://x.com/u/status/1", published="")

    assert sender._forward_transport_ladder(adapter, [bare]) == ()


def test_forward_ladder_is_empty_for_non_onebot_adapter(tmp_path):
    sender = TweetSender({})
    adapter = DefaultDeliveryAdapter(sender, PlatformProfile(platform_id="lark"))

    assert (
        sender._forward_transport_ladder(adapter, [_tweet_with(_image(tmp_path))]) == ()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", ["cannot read file", "retcode=100 ENOENT copyfile no message receipt"]
)
async def test_forward_retry_rebuilds_nodes_with_base64(tmp_path, error):
    sender = TweetSender({})
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    tweets = [_tweet_with(_image(tmp_path))]
    seen = []

    async def rebuild_and_send(builder, encoding):
        seen.append((builder(tweets[0].media[0]), encoding))
        return True

    result = await sender._retry_forward_with_transport(
        lambda: adapter,
        tweets,
        rebuild_and_send=rebuild_and_send,
        last_error=RuntimeError(error),
    )

    assert result is True
    [(segment, encoding)] = seen
    assert encoding == MediaEncoding.BASE64
    assert segment["data"]["file"].startswith("base64://")


@pytest.mark.asyncio
async def test_forward_retry_is_inert_without_policy(tmp_path, make_sender):
    """显式禁用传输策略时不解析适配器，也不重建节点。"""
    sender = make_sender(transport_policy=None)
    adapter_factory = MagicMock()
    rebuild_and_send = AsyncMock(return_value=True)

    result = await sender._retry_forward_with_transport(
        adapter_factory,
        [_tweet_with(_image(tmp_path))],
        rebuild_and_send=rebuild_and_send,
        last_error=None,
    )

    assert result is None
    adapter_factory.assert_not_called()
    rebuild_and_send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("send failed retcode=1200"),
        RuntimeError("retcode=1200 res_id failed"),
        RuntimeError("retcode=100 no message receipt"),
        RuntimeError("Timeout: NTEvent serviceAndMethod:sendMsg"),
        SendAttempt(False, retryable=True, rejected=True, error="content rejected"),
    ],
)
async def test_rejection_skips_transport_retry(tmp_path, failure):
    sender = TweetSender({})
    send = AsyncMock()
    reason = "last_attempt" if isinstance(failure, SendAttempt) else "last_error"
    result = await sender._retry_forward_with_transport(
        lambda: OneBotDeliveryAdapter(sender, _onebot_profile()),
        [_tweet_with(_image(tmp_path))],
        rebuild_and_send=send,
        **{reason: failure},
    )
    assert result is None
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,attempt",
    [
        ("failed", SendAttempt(success=False)),
        (
            "uncertain",
            SendAttempt(
                success=False, retryable=False, uncertain=True, error="timed out"
            ),
        ),
        ("rejected", SendAttempt(success=False, rejected=True)),
        (
            "rejected",
            SendAttempt(
                success=False,
                retryable=True,
                rejected=True,
                forward_rejected=True,
                error="retcode=100 no message receipt",
            ),
        ),
    ],
    ids=["failure", "uncertain", "rejection", "forward-rejection"],
)
async def test_forward_retry_terminal_result_and_log(
    tmp_path, monkeypatch, kind, attempt
):
    sender = TweetSender({})
    adapter = OneBotDeliveryAdapter(sender, _onebot_profile())
    log = MagicMock()
    monkeypatch.setattr("delivery.sender_transport.safe_log", log)
    send = AsyncMock(return_value=attempt)
    result = await sender._retry_forward_with_transport(
        lambda: adapter,
        [_tweet_with(_image(tmp_path))],
        rebuild_and_send=send,
        last_error=RuntimeError("cannot read file"),
    )
    assert log.call_args.kwargs["status"] == kind
    assert result is attempt
    send.assert_awaited_once()
    assert send.await_args.args[1] == MediaEncoding.BASE64


@pytest.mark.asyncio
async def test_forward_url_builder_gates_each_media_host():
    """URL 档是整份 payload 共用的，但白名单必须逐个媒体再判一次。

    只要有一个媒体的 URL 在白名单内，URL 档就会进入梯度；payload 里混着的
    非白名单地址（例如 xdown 兜底后换成的 snapcdn 代理）不能跟着被交给协议端。
    """
    sender = _umo_sender()
    builder = await sender._forward_segment_builder([], MediaEncoding.URL)

    allowed = SimpleNamespace(
        url="https://pbs.twimg.com/media/a.jpg", path="a.jpg", is_video=False
    )
    blocked = SimpleNamespace(
        url="https://snapcdn.app/dl?token=abc", path="b.jpg", is_video=False
    )

    assert builder(allowed) is not None
    assert builder(blocked) is None


@pytest.mark.asyncio
async def test_forward_base64_filters_each_file_before_reading(tmp_path, monkeypatch):
    sender = TweetSender({})
    sender.transport_policy = _policy(base64_max_bytes=1024)
    image = _image(tmp_path, size=1024)
    video = _video(tmp_path, size=1025)
    tweets = [_tweet_with(image), _tweet_with(video)]
    read = MagicMock(return_value="base64://YWJj")
    monkeypatch.setattr("delivery.sender_transport.read_base64_payload", read)
    builder = await sender._forward_segment_builder(tweets, MediaEncoding.BASE64)
    read.assert_called_once_with(str(image.path))
    assert builder(image)["data"]["file"] == "base64://YWJj"
    assert builder(video) is None
    assert sender.renderer.raw_media(video, builder)["data"]["file"].startswith(
        "file://"
    )


def test_policy_diagnostics_explain_skips_without_urls(tmp_path, monkeypatch):
    adapter = OneBotDeliveryAdapter(TweetSender({}), _onebot_profile())
    log = MagicMock()
    monkeypatch.setattr("delivery.sender_transport.safe_log", log)
    adapter.media_transport_ladder(
        _video(tmp_path, size=9 * 1024 * 1024, url=XDOWN_VIDEO)
    )
    assert [c.kwargs["status"] for c in log.call_args_list] == [
        "over_limit",
        "not_allowed",
    ]
    assert XDOWN_VIDEO not in str(log.mock_calls)


# 仅媒体模式、拆分回执与飞书投递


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


class MediaOnlyDeliveryTest(SQLiteSchedulerCase):
    async def test_pure_media_keeps_merge_routing_and_suppresses_summary(self):
        class PureSender(_Sender):
            without_media_text = TweetSender.without_media_text

            async def send_to_umo_with_outcome(self, *args, **kwargs):
                assert self.renderer.hide_media_text
                return await super().send_to_umo_with_outcome(*args, **kwargs)

            async def send_merged_to_umo(self, *args, **kwargs):
                assert self.renderer.hide_media_text
                return await super().send_merged_to_umo(*args, **kwargs)

        events = []
        qq, tg = "aiocqhttp:GroupMessage:1", "telegram:FriendMessage:2"
        sender = PureSender(merge_targets={qq}, events=events)
        sender.renderer = TweetMessageRenderer()
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [
                            make_tweet("NASA", "102"),
                            make_tweet("NASA", "101"),
                        ],
                        "scanned_status_ids": ["102", "101", "100"],
                        "anchor_status_ids": ["102", "101", "100"],
                    }
                ]
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "send_batch_summary_enabled": True,
                "merge_tweet_threshold": 2,
                "tweet_groups": [
                    {
                        "group_id": "pure",
                        "enabled": True,
                        "translate_enabled": True,
                        "notify_no_updates": True,
                        "watch_users": ["NASA"],
                        "push_targets": [qq, tg],
                        "media_only_enabled": "仅媒体（不含文字）",
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
            media=_StatusMedia(
                {"101": ("ready", Path("101.jpg")), "102": ("ready", Path("102.jpg"))},
                events,
            ),
            translator=_RecordingTranslator(events),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("pure", "NASA", ["100"])
        result = await scheduler.run_check(reason="test_pure", group_name="pure")
        self.assertEqual(result.push_mode, "mixed")
        self.assertEqual([call[0] for call in sender.sent], [tg, tg])
        self.assertEqual([call[0] for call in sender.merged_sent], [qq])
        self.assertEqual(sender.merged_batch_summaries, [(qq, "")])
        self.assertEqual(sender.summary_sends, [])
        self.assertFalse(any(event.startswith("translate:") for event in events))
        self.assertFalse(sender.renderer.hide_media_text)
        self.assertEqual(
            set(await scheduler.storage.get_seen_ids("pure", "NASA")),
            {"100", "101", "102"},
        )
        notice_calls = []

        async def record_notice(*args, **kwargs):
            notice_calls.append((args, kwargs))

        scheduler._send_no_update_notice = record_notice
        await scheduler.run_check(
            reason="test_pure_again", group_name="pure", notify_no_updates=True
        )
        self.assertEqual(notice_calls, [])

    async def test_media_only_ready_sends_without_translation_or_body(self):
        events = []
        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "anchor_status_ids": ["101", "100"],
                    }
                ]
            }
        )
        media = _StatusMedia({"101": ("ready", Path("101.jpg"))}, events)
        translator = _RecordingTranslator(events)
        sender = _Sender(events=events)
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "max_media_per_tweet": 4,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                        "media_only_enabled": True,
                        "translate_enabled": True,
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
            translator=translator,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        result = await scheduler.run_check(
            reason="test_media_only_ready", group_name="media"
        )

        self.assertEqual(result.new_tweet_count, 1)
        self.assertEqual(sender.media_only_flags, [True])
        self.assertEqual(
            [event.split(":", 1)[0] for event in events],
            [
                "media",
                "send",
                "cleanup",
            ],
        )
        self.assertFalse(any(event.startswith("translate:") for event in events))
        self.assertEqual(
            await scheduler.storage.get_seen_ids("media", "NASA"), ["101", "100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["101", "100"]},
        )
        self.assertEqual(len(sender.summary_sends), 1)
        self.assertIn("1 位博主", sender.summary_sends[0][1])
        self.assertIn("1 条新推文", sender.summary_sends[0][1])

    async def test_media_only_policy_skip_advances_seen_without_sending(self):
        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "anchor_status_ids": ["101", "100"],
                    }
                ]
            }
        )
        sender = _Sender()
        media = _StatusMedia({"101": ("policy_skipped", None)})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "max_media_per_tweet": 4,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                        "media_only_enabled": True,
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        result = await scheduler.run_check(
            reason="test_media_only_policy", group_name="media"
        )

        self.assertEqual(result.media_only_skipped, 1)
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("media", "NASA"), ["101", "100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["101", "100"]},
        )

    async def test_media_only_non_ready_retries_without_advancing_seen(self):
        cases = (
            ("transient_failure", True),
            ("transient_failure", "仅媒体（不含文字）"),
            ("no_candidate", True),
            ("no_candidate", "仅媒体（不含文字）"),
        )
        for index, (status, mode) in enumerate(cases):
            with self.subTest(status=status, mode=mode):
                if index > 0:
                    await self.asyncTearDown()
                    await self.asyncSetUp()
                await self._assert_media_only_failure_retries(status, mode)

    async def _assert_media_only_failure_retries(self, status, mode):
        class RetrySender(_Sender):
            without_media_text = TweetSender.without_media_text

        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "anchor_status_ids": ["101", "100"],
                    }
                ]
            }
        )
        sender = RetrySender()
        sender.renderer = TweetMessageRenderer()
        media = _StatusMedia({"101": (status, None)})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "max_media_per_tweet": 4,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                        "media_only_enabled": mode,
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        first = await scheduler.run_check(
            reason="test_media_only_retry_first", group_name="media"
        )

        self.assertEqual(first.media_only_skipped, 0)
        self.assertEqual(first.media_only_retrying, 1)
        self.assertEqual(sender.sent, [])
        self.assertIn("cleanup:101", media.events)
        self.assertEqual(await scheduler.storage.get_seen_ids("media", "NASA"), ["100"])
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["100"]},
        )

        media.statuses["101"] = ("ready", Path("101.jpg"))
        second = await scheduler.run_check(
            reason="test_media_only_retry_second", group_name="media"
        )

        self.assertEqual(second.new_tweet_count, 1)
        self.assertEqual([item[3] for item in sender.sent], [["101"]])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("media", "NASA"), ["101", "100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["101", "100"]},
        )

    async def test_media_only_default_event_fallback_keeps_author_only(self):
        sender = TweetSender({})
        adapter = DefaultDeliveryAdapter(
            sender,
            SimpleNamespace(
                should_split_qq_direct_videos=False,
                should_split_qq_direct_images=False,
            ),
        )
        sent_chains = []

        async def fake_send_event_chain(event, chain, label):
            del event, label
            sent_chains.append(chain)
            return SendAttempt(success=True)

        sender._send_event_chain = fake_send_event_chain
        tweet = make_tweet("NASA", "101")
        tweet.text = "secret body"
        tweet.translation = "secret translation"

        result = await adapter._send_event_fallback(
            object(),
            "NASA",
            "https://nitter.test",
            [tweet],
            media_only=True,
        )

        self.assertTrue(result)
        self.assertEqual(len(sent_chains), 1)
        chain = sent_chains[0]
        components = getattr(chain, "components", getattr(chain, "chain", []))
        rendered = repr([getattr(component, "text", "") for component in components])
        self.assertIn("@NASA", rendered)
        self.assertNotIn("secret body", rendered)
        self.assertNotIn("secret translation", rendered)
        self.assertNotIn("https://x.com", rendered)
