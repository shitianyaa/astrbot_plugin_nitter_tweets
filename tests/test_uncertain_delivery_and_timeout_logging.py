from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from delivery.onebot import OneBotDeliveryAdapter
from delivery.platforms import PlatformProfile
from delivery.sender import TweetSender
from media_support.service import MediaService, TweetMedia
from shared import TweetItem


@pytest.mark.parametrize(
    "wording", ["group message delivery was not confirmed", "NO MESSAGE RECEIPT"]
)
def test_snowluma_receipt_rejection(wording):
    sender = TweetSender({})
    exc = Exception("ActionFailed")
    exc.retcode = 100
    exc.wording = wording
    with patch("shared.observability.logger.warning") as warning:
        attempt = sender._send_exception_attempt(exc, "test")
    assert attempt.rejected and attempt.retryable and not attempt.uncertain
    assert attempt.forward_rejected
    assert sender.last_send_rejected
    assert "疑似平台风控" in warning.call_args.args[0]
    assert sender._is_forward_payload_rejected_error(Exception(attempt.error))


def test_ntevent_content_rejection_is_not_forward_split_rejection():
    sender = TweetSender({})
    exc = Exception("Timeout: NTEvent serviceAndMethod:NodeIKernelMsgService/sendMsg")
    attempt = sender._send_exception_attempt(exc, "test")
    assert attempt.rejected and not attempt.forward_rejected
    assert attempt.retryable and not attempt.uncertain


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_onebot_forward_distinguishes_rejection_from_timeout(timeout):
    sender = TweetSender({})
    adapter = OneBotDeliveryAdapter(
        sender, PlatformProfile(platform_id="aiocqhttp", platform_types=("aiocqhttp",))
    )
    error = (
        TimeoutError("timed out")
        if timeout
        else RuntimeError("retcode=100 no message receipt")
    )
    sender._onebot_call_action_for_umo = MagicMock(
        return_value=AsyncMock(side_effect=error)
    )
    attempt = await adapter.send_umo_forward(
        None, "aiocqhttp:GroupMessage:1", [{"type": "node"}], "test"
    )
    assert attempt.uncertain is timeout
    assert attempt.retryable is not timeout
    assert attempt.rejected is not timeout
    assert attempt.forward_rejected is not timeout


@pytest.mark.parametrize(
    "error, expected",
    [
        ("retcode=100 group message delivery was not confirmed", True),
        ('{"retcode": 100, "wording": "no message receipt"}', True),
        ("retcode=100 other", False),
        ("retcode=1000 no message receipt", False),
        ("no message receipt", False),
        ("retcode=100 ENOENT no message receipt", False),
    ],
)
def test_snowluma_requires_code_and_receipt_error(error, expected):
    assert TweetSender._is_forward_payload_rejected_error(Exception(error)) is expected
    assert TweetSender._is_content_rejected_error(Exception(error)) is expected


@pytest.mark.parametrize(
    "error",
    [TimeoutError("websocket api call timeout"), RuntimeError("something else"), None],
)
def test_timeout_advice_only_for_timeouts(error):
    with patch("shared.observability.logger.warning") as warning:
        TweetSender._log_uncertain_delivery(label="test", target="target:1", exc=error)
    message = warning.call_args.args[0]
    for hint in ("大文件/视频发送超时", "media_quality", "media_max_size_mb"):
        assert (hint in message) == isinstance(error, TimeoutError)


def test_handle_send_exception_uncertain():
    sender = TweetSender()
    attempt = sender._send_exception_attempt(
        TimeoutError("timed out"), label="test", target="target:1"
    )
    assert attempt.uncertain is True
    assert attempt.retryable is False
    assert "media_quality" in attempt.warning and "media_max_size_mb" in attempt.warning


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,url",
    [
        ("video", "https://video.twimg.com/vid.mp4"),
        ("image", "https://pbs.twimg.com/pic.jpg"),
    ],
)
async def test_download_timeout_advice_depends_on_media(kind, url):
    service = MediaService({f"send_{kind}_attachments": True})
    tweet = TweetItem(
        text="hi",
        link="https://x.com/user/status/123",
        published="",
        media=[TweetMedia(kind=kind, url=url)],
    )
    with (
        patch.object(
            service, "_download_media_path", side_effect=TimeoutError("timed out")
        ),
        patch("media_support.service.logger.warning") as warning,
    ):
        downloaded, _ = await service._resolve_and_download_with_status(tweet)
    assert not downloaded
    assert warning.called
    assert ("若因视频过大或下载超时" in str(warning.call_args_list)) == (
        kind == "video"
    )


def test_download_with_retries_video_timeout_warning():
    service = MediaService({})
    video_media = TweetMedia(kind="video", url="https://video.twimg.com/vid.mp4")

    with (
        patch.object(
            service,
            "_download",
            side_effect=TimeoutError("The read operation timed out"),
        ) as download,
        patch("media_support.service.time.sleep") as sleep,
        patch("media_support.service.logger.warning") as mock_warn,
    ):
        with pytest.raises(TimeoutError):
            service._download_with_retries(video_media)
        assert download.call_count == service.download_retry_attempts
        assert [call.args for call in sleep.call_args_list] == [
            (service.download_retry_delay_seconds,)
        ] * (service.download_retry_attempts - 1)
        warn_calls = [call.args[0] for call in mock_warn.call_args_list]
        assert any(
            "若因视频过大或下载超时" in msg and "media_quality" in msg
            for msg in warn_calls
        ), warn_calls
