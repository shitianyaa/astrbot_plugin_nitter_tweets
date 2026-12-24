"""合并转发的分块、重试与送达判定。"""

from __future__ import annotations

import asyncio
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from delivery import TweetSender
from delivery.onebot import OneBotDeliveryAdapter
from delivery.outcomes import (
    MergedSendOutcome,
    SendAttempt,
    SendOutcome,
    delivery_history_status,
)
from delivery.platforms import PlatformProfile
from media_support.service import MediaService
from rendering.tweets import TweetMessageRenderer
from shared import TweetItem
from shared.delivery_trace import take_delivery_trace, trace_delivery_task
from shared.push_control import (
    PushStopped,
    platform_checkpoint,
    platform_chunk_completed,
    platform_tweet_ids,
)
from shared.utils import TweetMedia
from tests.conftest import make_sender
from tests.scheduler_test_helpers import make_tweet

# 合并转发与拆分重试


class _FakeActionFailed(Exception):
    def __init__(self, retcode=1200, message="发送转发消息（res_id：abc 失败"):
        self.retcode = retcode
        self.message = message
        super().__init__(message)


def _tweets(n: int) -> list[TweetItem]:
    items = []
    for i in range(n):
        items.append(
            TweetItem(
                text=f"t{i}",
                link=f"https://x.com/u/status/{1000 + i}",
                published="2026-07-24",
            )
        )
    return items


def _event_sender(monkeypatch) -> TweetSender:
    import delivery.sender as sender_mod

    monkeypatch.setattr(sender_mod, "ActionFailed", _FakeActionFailed)
    sender = make_sender(FORWARD_SPLIT_MIN_TWEETS=1, renderer=MagicMock())
    sender.renderer.build_nodes = MagicMock(return_value="nodes")
    sender.renderer.build_onebot_nodes = MagicMock(return_value=[{"n": 1}])
    sender._is_uncertain_delivery_error = MagicMock(return_value=False)
    sender._event_target = MagicMock(return_value="g:1")
    return sender


@pytest.mark.asyncio
async def test_onebot_singular_forward_signature_counts_one_submission():
    calls = []
    nodes = [{"type": "node"}]

    async def call_action(action, *, group_id, message):
        calls.append((action, group_id, message))

    checkpoint = MagicMock()
    token = platform_checkpoint.set(checkpoint)
    try:
        await OneBotDeliveryAdapter.call_forward_action(
            call_action, "send_group_forward_msg", {"group_id": 123}, nodes
        )
    finally:
        platform_checkpoint.reset(token)

    assert calls == [("send_group_forward_msg", 123, nodes)]
    assert [call.kwargs for call in checkpoint.call_args_list] == [
        {"submission": False},
        {"submission": True},
    ]


@pytest.mark.asyncio
async def test_onebot_forward_type_error_inside_adapter_counts_both_attempts():
    calls = []
    nodes = [{"type": "node"}]

    async def call_action(action, **params):
        calls.append(params)
        if "messages" in params:
            raise TypeError("this wrapper requires message")

    checkpoint = MagicMock()
    token = platform_checkpoint.set(checkpoint)
    try:
        await OneBotDeliveryAdapter.call_forward_action(
            call_action, "send_group_forward_msg", {"group_id": 123}, nodes
        )
    finally:
        platform_checkpoint.reset(token)

    assert calls == [
        {"group_id": 123, "messages": nodes},
        {"group_id": 123, "message": nodes},
    ]
    assert [call.kwargs["submission"] for call in checkpoint.call_args_list] == [
        False,
        True,
        False,
        True,
    ]


@pytest.mark.asyncio
async def test_onebot_forward_does_not_count_an_incompatible_runtime_retry():
    async def call_action(action, *, group_id, messages):
        raise TypeError("adapter failure")

    checkpoint = MagicMock()
    token = platform_checkpoint.set(checkpoint)
    try:
        with pytest.raises(TypeError, match="adapter failure"):
            await OneBotDeliveryAdapter.call_forward_action(
                call_action, "send_group_forward_msg", {"group_id": 123}, []
            )
    finally:
        platform_checkpoint.reset(token)

    assert [call.kwargs["submission"] for call in checkpoint.call_args_list] == [
        False,
        True,
    ]


def test_is_forward_payload_rejected_error_retcode_1200(monkeypatch):
    import delivery.sender as sender_mod

    monkeypatch.setattr(sender_mod, "ActionFailed", _FakeActionFailed)
    assert TweetSender._is_forward_payload_rejected_error(_FakeActionFailed(1200))
    assert not TweetSender._is_forward_payload_rejected_error(
        _FakeActionFailed(1, "other")
    )
    assert TweetSender._is_forward_payload_rejected_error(
        Exception("发送转发消息（res_id：xyz 失败")
    )
    assert not TweetSender._is_forward_payload_rejected_error(
        Exception("timeout connecting")
    )


def test_is_forward_payload_rejected_error_allows_transport_retry_on_enoent_1200(
    monkeypatch,
):
    import delivery.sender as sender_mod

    monkeypatch.setattr(sender_mod, "ActionFailed", _FakeActionFailed)
    # NapCat 因读不到本地媒体文件（ENOENT copyfile）回的 1200 是传输问题，
    # 不是 payload 体积拒绝，应放行无损编码重试。
    assert not TweetSender._is_forward_payload_rejected_error(
        _FakeActionFailed(
            1200,
            "发送伪造合并转发消息失败: Error: ENOENT: no such file or directory, "
            "copyfile '/AstrBot/x.mp4' -> '/app/y.mp4'",
        )
    )
    assert not TweetSender._is_forward_payload_rejected_error(
        Exception("retcode=1200 copyfile ENOENT no such file")
    )


def test_split_tweets_for_forward_retry_halves():
    sender = make_sender(FORWARD_SPLIT_MIN_TWEETS=1)
    parts = sender._split_tweets_for_forward_retry(_tweets(5))
    assert parts is not None
    assert len(parts) == 2
    assert len(parts[0]) + len(parts[1]) == 5
    assert sender._split_tweets_for_forward_retry(_tweets(1)) is None


@pytest.mark.asyncio
@trace_delivery_task
async def test_event_forward_remainder_only_direct_after_partial_split(monkeypatch):
    """First half succeeds; second fails → direct fallback gets only remainder."""
    sender = _event_sender(monkeypatch)

    event = MagicMock()
    event.chain_result = MagicMock(side_effect=lambda x: x)
    event.send = AsyncMock(side_effect=RuntimeError("event.send failed"))

    # full(4) fail → left(2) ok → right(2) fail → direct remainder only
    results = iter([False, True, False])

    async def onebot(_ev, _raw):
        try:
            return next(results)
        except StopIteration:
            return False

    sender._send_onebot_forward = AsyncMock(side_effect=onebot)

    direct_payloads: list[list[TweetItem]] = []

    async def send_event(_event, _user, _inst, tweets, **_kwargs):
        direct_payloads.append(list(tweets))
        return True

    adapter = MagicMock()
    adapter.name = "onebot"
    adapter.send_event = AsyncMock(side_effect=send_event)
    sender._delivery_adapter_for_event = MagicMock(return_value=adapter)

    tweets = _tweets(4)
    ok = await sender._send_event_forward_chunk(
        event, "u", "https://nitter.example", tweets
    )
    assert ok is True
    assert "OneBot 直发" in take_delivery_trace().routes
    # Right half may recursively split further (1+1 directs); union must be remainder only.
    sent_links = [t.link for batch in direct_payloads for t in batch]
    assert sent_links == [t.link for t in tweets[2:]]
    assert all(len(batch) < 4 for batch in direct_payloads)


@pytest.mark.asyncio
async def test_event_forward_recursive_split_all_ok(monkeypatch):
    sender = _event_sender(monkeypatch)

    event = MagicMock()
    event.chain_result = MagicMock(side_effect=lambda x: x)
    event.send = AsyncMock(side_effect=RuntimeError("event.send failed"))

    calls = {"onebot": 0}

    async def onebot_counted(_ev, _raw):
        calls["onebot"] += 1
        return calls["onebot"] > 1

    sender._send_onebot_forward = AsyncMock(side_effect=onebot_counted)
    adapter = MagicMock()
    adapter.send_event = AsyncMock(return_value=True)
    sender._delivery_adapter_for_event = MagicMock(return_value=adapter)

    ok = await sender._send_event_forward_chunk(
        event, "u", "https://nitter.example", _tweets(4)
    )
    assert ok is True
    assert adapter.send_event.await_count == 0
    assert calls["onebot"] >= 3


@pytest.mark.asyncio
async def test_event_forward_recursive_failure_skips_delivered_child_prefix(
    monkeypatch,
):
    sender = _event_sender(monkeypatch)

    event = MagicMock()
    event.chain_result = MagicMock(side_effect=lambda x: x)
    event.send = AsyncMock(side_effect=_FakeActionFailed(1200))
    sender._send_onebot_forward = AsyncMock(return_value=False)

    tweets = _tweets(4)
    nested_calls: list[int] = []
    direct_payloads: list[list[TweetItem]] = []
    delivered_deltas: list[int] = []

    async def nested(_event, _user, _inst, part, *, on_delivered=None, **_kwargs):
        nested_calls.append(len(part))
        if len(nested_calls) == 1:
            on_delivered(len(part))
            return True
        on_delivered(1)
        return False

    async def send_event(_event, _user, _inst, part, **_kwargs):
        direct_payloads.append(list(part))
        return False

    sender._send_event_forward_chunk = nested  # type: ignore[method-assign]
    adapter = MagicMock()
    adapter.send_event = AsyncMock(side_effect=send_event)
    sender._delivery_adapter_for_event = MagicMock(return_value=adapter)

    ok = await TweetSender._send_event_forward_chunk(
        sender,
        event,
        "u",
        "https://nitter.example",
        tweets,
        on_delivered=delivered_deltas.append,
    )

    assert ok is False
    assert nested_calls == [2, 2]
    assert delivered_deltas == [2, 1]
    assert len(direct_payloads) == 1
    assert [tweet.link for tweet in direct_payloads[0]] == [tweets[3].link]


@pytest.mark.asyncio
async def test_send_reports_chunk_prefix_before_later_chunk_cancelled():
    sender = make_sender(FORWARD_TWEET_CHUNK_SIZE=2)
    adapter = MagicMock()
    adapter.name = "onebot"
    adapter.supports_merged_forward = True
    sender._delivery_adapter_for_event = MagicMock(return_value=adapter)
    sender._should_use_merge_for_count = MagicMock(return_value=True)

    calls = 0

    async def send_chunk(
        _event,
        _username,
        _instance,
        chunk,
        *,
        on_delivered=None,
        **_kwargs,
    ):
        nonlocal calls
        calls += 1
        if calls == 1:
            on_delivered(len(chunk))
            return True
        raise asyncio.CancelledError()

    sender._send_event_forward_chunk = send_chunk  # type: ignore[method-assign]
    progress: list[int] = []

    with pytest.raises(asyncio.CancelledError):
        await sender.send(
            MagicMock(),
            "u",
            "https://nitter.example",
            _tweets(4),
            on_sent_progress=progress.append,
        )

    assert calls == 2
    assert progress == [2]


@pytest.mark.asyncio
async def test_umo_forward_skips_split_on_non_reject_error():
    sender = make_sender(FORWARD_SPLIT_MIN_TWEETS=1, renderer=MagicMock())
    sender.renderer.format_plain = MagicMock(return_value="plain text")
    sender.renderer.build_nodes_for_uin = MagicMock(return_value="nodes")

    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(success=False, retryable=True, error="timeout connecting"),
            SendAttempt(success=True),
        ]
    )
    sender._send_direct_to_umo = AsyncMock(
        return_value=SendOutcome(success=False, error="direct fail")
    )
    sender._split_tweets_for_forward_retry = MagicMock(
        side_effect=AssertionError("must not split on timeout")
    )

    outcome = await TweetSender._send_forward_chunk_to_umo(
        sender,
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        "u",
        "https://nitter.example",
        _tweets(4),
    )
    assert outcome.success is True
    sender._split_tweets_for_forward_retry.assert_not_called()
    assert sender._send_context_message.await_count == 2


@pytest.mark.asyncio
async def test_umo_media_only_plain_fallback_does_not_complete_delivery():
    sender = make_sender(FORWARD_SPLIT_MIN_TWEETS=1, renderer=MagicMock())
    sender.renderer.format_plain = MagicMock(return_value="@u")
    sender.renderer.build_nodes_for_uin = MagicMock(return_value="nodes")
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(success=False, retryable=True, error="timeout connecting"),
            SendAttempt(success=True),
        ]
    )
    sender._send_direct_to_umo = AsyncMock(
        return_value=SendOutcome(success=False, error="media failed")
    )

    outcome = await TweetSender._send_forward_chunk_to_umo(
        sender,
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        "u",
        "https://nitter.example",
        _tweets(2),
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "failed"
    assert outcome.delivered_status_ids == ()


@pytest.mark.asyncio
async def test_umo_media_only_skips_no_video_retry():
    sender = make_sender(renderer=MagicMock())
    sender.renderer.build_nodes_for_uin = MagicMock(return_value="nodes")
    tweets = _tweets(1)
    tweets[0].media = [MagicMock(path="video.mp4", is_video=True)]
    sender._send_context_message = AsyncMock(
        return_value=SendAttempt(
            success=False,
            retryable=True,
            error="media failed",
        )
    )
    sender._send_direct_to_umo = AsyncMock(
        return_value=SendOutcome(success=False, error="media fallback failed")
    )

    outcome = await TweetSender._send_forward_chunk_to_umo(
        sender,
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        "u",
        "https://nitter.example",
        tweets,
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "failed"
    assert outcome.delivered_status_ids == ()
    assert sender._send_context_message.await_count == 1


@pytest.mark.asyncio
async def test_merged_media_only_plain_fallback_does_not_complete_delivery():
    sender = make_sender(renderer=MagicMock())
    sender.renderer.build_merged_nodes_for_uin = MagicMock(return_value="nodes")
    sender.renderer.format_merged_plain = MagicMock(return_value="@u")
    sender._count_attached_videos = MagicMock(return_value=0)
    sender._merged_forward_has_video = MagicMock(return_value=False)
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(success=False, retryable=True, error="forward failed"),
            SendAttempt(success=True),
        ]
    )

    outcome = await TweetSender._send_merged_forward_chunk_to_umo(
        sender,
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        [("u", "https://nitter.example", _tweets(2))],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "failed"
    assert outcome.delivery_error == "forward failed"


@pytest.mark.asyncio
async def test_merged_media_only_no_video_uncertain_does_not_complete_delivery():
    sender = make_sender(renderer=MagicMock())
    sender.renderer.build_merged_onebot_nodes_for_uin = MagicMock(return_value=[])
    sender._count_attached_videos = MagicMock(return_value=1)
    sender._merged_forward_has_video = MagicMock(return_value=True)
    sender._onebot_call_action_for_umo = MagicMock(return_value=AsyncMock())
    sender._send_onebot_umo_forward = AsyncMock(
        return_value=SendAttempt(
            success=False,
            retryable=True,
            error="media failed",
        )
    )

    outcome = await TweetSender._send_merged_forward_chunk_to_umo(
        sender,
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        [("u", "https://nitter.example", _tweets(1))],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "failed"
    assert outcome.delivery_error == "media failed"
    assert sender._send_onebot_umo_forward.await_count == 1


@pytest.mark.asyncio
async def test_merged_direct_media_only_no_video_uncertain_stays_failed():
    sender = make_sender(renderer=MagicMock())
    sender.renderer.build_merged_direct_components = MagicMock(return_value=[])
    sender._count_attached_videos = MagicMock(return_value=1)
    sender._send_context_message = AsyncMock(
        return_value=SendAttempt(
            success=False,
            retryable=True,
            error="media failed",
        )
    )

    outcome = await TweetSender._send_merged_direct_to_umo(
        sender,
        MagicMock(),
        "telegram:GroupMessage:1",
        [("u", "https://nitter.example", _tweets(1))],
        media_only=True,
    )

    assert outcome.success is False
    assert outcome.delivery_status == "failed"
    assert outcome.delivery_error == "media failed"
    assert sender._send_context_message.await_count == 1


@pytest.mark.asyncio
async def test_send_merged_to_umo_splits_and_falls_back_only_undelivered_suffix():
    sender = make_sender(
        forward_reject_plain_fallback_enabled=True,
        FORWARD_SPLIT_MIN_TWEETS=1,
        renderer=MagicMock(),
    )
    adapter = MagicMock()
    adapter.name = "onebot"
    adapter.supports_merged_forward = True
    sender._delivery_adapter_for_umo = MagicMock(return_value=adapter)
    sender._should_use_merge_for_count = MagicMock(return_value=True)
    sender._should_chunk_forward_tweets = MagicMock(return_value=False)
    sender._count_attached_videos = MagicMock(return_value=0)
    sender._merged_forward_has_video = MagicMock(return_value=False)
    sender.renderer.build_merged_nodes_for_uin = MagicMock(return_value="nodes")

    fallback_payloads: list[list[str]] = []

    def format_plain(batches, **_kwargs):
        fallback_payloads.append(
            [
                tweet.status_id
                for _username, _instance, tweets in batches
                for tweet in tweets
            ]
        )
        return "plain"

    sender.renderer.format_merged_plain = MagicMock(side_effect=format_plain)
    rejected = SendAttempt(
        success=False,
        retryable=True,
        error="ActionFailed: retcode=1200 res_id failed",
    )
    sender._send_context_message = AsyncMock(
        side_effect=[
            rejected,  # full batch
            SendAttempt(success=True),  # left half
            rejected,  # right half
            SendAttempt(success=False, retryable=False, error="plain failed"),
            SendAttempt(success=True),  # outer suffix fallback
        ]
    )

    tweets = _tweets(2)
    outcome = await sender.send_merged_to_umo(
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        [
            ("left", "https://nitter.example", [tweets[0]]),
            ("right", "https://nitter.example", [tweets[1]]),
        ],
        group_label="group",
        batch_summary="summary",
    )

    assert outcome.success is True
    assert outcome.delivery_status == "partial_failed"
    assert outcome.delivered_status_ids == ("1000", "1001")
    assert fallback_payloads == [["1001"], ["1001"]]
    node_calls = sender.renderer.build_merged_nodes_for_uin.call_args_list
    assert node_calls[1].kwargs["group_label"] == "group"
    assert node_calls[1].kwargs["batch_summary"] == "summary"
    assert node_calls[2].kwargs["group_label"] == ""
    assert node_calls[2].kwargs["batch_summary"] == ""
    assert node_calls[2].kwargs["start_index"] == 2


@pytest.mark.asyncio
async def test_umo_forward_remainder_only_after_partial_split():
    sender = make_sender(FORWARD_SPLIT_MIN_TWEETS=1, renderer=MagicMock())
    sender.renderer.format_plain = MagicMock(return_value="plain")
    sender.renderer.build_nodes_for_uin = MagicMock(return_value="nodes")
    err_1200 = "ActionFailed: retcode=1200 发送转发消息（res_id：x 失败"
    sender._send_context_message = AsyncMock(
        return_value=SendAttempt(success=False, retryable=True, error=err_1200)
    )

    rec_calls: list[int] = []
    direct_payloads: list[list[TweetItem]] = []
    tweets = _tweets(4)

    async def rec(context, umo, username, instance, part, **kw):
        rec_calls.append(len(part))
        if len(rec_calls) == 1:
            return SendOutcome(success=True)
        return SendOutcome(success=False, error="right fail")

    async def capture_direct(context, umo, username, instance, part, **kwargs):
        direct_payloads.append(list(part))
        return SendOutcome(success=True)

    # Nested self-calls use the instance attribute; outer entry uses unbound real body.
    sender._send_forward_chunk_to_umo = rec  # type: ignore[method-assign]
    sender._send_direct_to_umo = AsyncMock(side_effect=capture_direct)

    outcome = await TweetSender._send_forward_chunk_to_umo(
        sender,
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        "u",
        "https://nitter.example",
        tweets,
    )
    assert outcome.success is True
    assert rec_calls == [2, 2]
    assert len(direct_payloads) == 1
    assert [t.link for t in direct_payloads[0]] == [t.link for t in tweets[2:]]
    assert outcome.delivery_status == "partial_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("merged", [False, True])
async def test_recursive_forward_preserves_left_receipt_when_right_stops(merged):
    sender = make_sender(
        send_video_attachments=False, FORWARD_SPLIT_MIN_TWEETS=1, renderer=MagicMock()
    )
    sender.renderer.build_nodes_for_uin.return_value = "nodes"
    sender.renderer.build_merged_nodes_for_uin.return_value = "nodes"
    first, second = _tweets(2)
    rejected = SendAttempt(
        success=False,
        retryable=True,
        error="ActionFailed: retcode=1200 发送转发消息（res_id：x 失败",
    )
    sender._send_context_message = AsyncMock(
        side_effect=[rejected, SendAttempt(success=True), PushStopped("push_paused")]
    )
    observed = []
    token = platform_chunk_completed.set(observed.append)
    ids_token = platform_tweet_ids.set((first.status_id, second.status_id))
    try:
        with pytest.raises(PushStopped):
            if merged:
                await sender._send_merged_forward_chunk_to_umo(
                    MagicMock(),
                    "aiocqhttp:GroupMessage:1",
                    [("u", "", [first, second])],
                    "",
                )
            else:
                await sender._send_forward_chunk_to_umo(
                    MagicMock(), "aiocqhttp:GroupMessage:1", "u", "", [first, second]
                )
    finally:
        platform_tweet_ids.reset(ids_token)
        platform_chunk_completed.reset(token)
    assert len(observed) == 1
    assert observed[0].status_ids == (first.status_id,)
    assert observed[0].tweets == ((first.status_id, "success", "", True),)


@pytest.mark.asyncio
@pytest.mark.parametrize("snowluma", [False, True])
async def test_merged_replay_stops_when_recursive_chunk_is_uncertain(snowluma):
    sender = TweetSender({})
    sender.FORWARD_TWEET_CHUNK_SIZE = 2
    sender.FORWARD_SPLIT_MIN_TWEETS = 1
    sender.renderer = MagicMock()
    sender.renderer.build_merged_nodes_for_uin.return_value = "nodes"
    sender._send_context_message = AsyncMock(
        side_effect=[
            sender._send_exception_attempt(
                _FakeActionFailed(100, "no message receipt"), "replay"
            )
            if snowluma
            else SendAttempt(
                success=False,
                retryable=True,
                rejected=True,
                error="ActionFailed: retcode=1200 res_id failed",
            ),
            SendAttempt(success=True),
            SendAttempt(success=False, uncertain=True, error="timeout"),
        ]
    )
    tweets = _tweets(4)
    observed = []
    token = platform_chunk_completed.set(observed.append)
    try:
        outcome = await sender._send_merged_forward_chunks_to_umo(
            MagicMock(), "aiocqhttp:GroupMessage:1", [("u", "", tweets)], replay=True
        )
    finally:
        platform_chunk_completed.reset(token)

    leaf_receipts = [
        receipt for chunk in observed if not chunk.aggregate for receipt in chunk.tweets
    ]
    assert [(row.status_id, row.status) for row in leaf_receipts] == [
        (tweets[0].status_id, "success"),
        (tweets[1].status_id, "uncertain"),
    ]
    assert sender._send_context_message.await_count == 3
    assert not outcome.success
    assert outcome.delivery_status == "uncertain"
    assert outcome.delivered_status_ids == (tweets[0].status_id,)
    assert outcome.attempted_status_ids == tuple(
        tweet.status_id for tweet in tweets[:2]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize(
    "first, last, expected",
    [
        ("partial_failed", "success", "partial_failed"),
        ("uncertain", "success", "uncertain"),
        ("uncertain", "partial_failed", "uncertain"),
        ("uncertain", "failed", "uncertain"),
    ],
)
async def test_chunk_status_survives_later_receipts(merged, first, last, expected):
    sender = TweetSender({})
    sender.FORWARD_TWEET_CHUNK_SIZE = 1
    kind = MergedSendOutcome if merged else SendOutcome
    send = AsyncMock(
        side_effect=[
            kind(
                True,
                "split_forward",
                delivery_status=first,
                delivery_error="first error",
            ),
            kind(
                last != "failed",
                "split_forward",
                delivery_status=last,
                warning="later warning",
            ),
        ]
    )
    target = "aiocqhttp:GroupMessage:1"
    if merged:
        sender._send_merged_forward_chunk_to_umo = send
        result = await sender._send_merged_forward_chunks_to_umo(
            None, target, [("u", "", _tweets(2))]
        )
    else:
        sender._send_forward_chunk_to_umo = send
        result = await sender._send_forward_chunks_to_umo(
            None, target, "u", "", _tweets(2)
        )
    assert result.delivery_status == expected
    assert result.delivery_error == "first error"
    assert result.warning == "later warning"


@pytest.mark.asyncio
@pytest.mark.parametrize("merged", [False, True])
async def test_split_retains_both_child_warnings(merged):
    sender = TweetSender({})
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(
                False,
                retryable=True,
                forward_rejected=True,
                error="retcode=1200 res_id failed",
            ),
            SendAttempt(
                False, uncertain=True, warning=TweetSender.UNCERTAIN_DELIVERY_WARNING
            ),
            SendAttempt(False, uncertain=True, warning="second warning"),
        ]
    )
    target = "aiocqhttp:GroupMessage:1"
    if merged:
        result = await sender._send_merged_forward_chunk_to_umo(
            None, target, [("u", "", _tweets(2))], ""
        )
    else:
        result = await sender._send_forward_chunk_to_umo(
            None, target, "u", "", _tweets(2)
        )
    assert result.delivery_status == "uncertain"
    assert TweetSender.UNCERTAIN_DELIVERY_WARNING in result.warning
    assert "second warning" in result.warning


@pytest.mark.asyncio
async def test_send_merged_to_umo_reject_omits_plain_fallback_and_marks_seen_when_disabled():
    sender = make_sender(
        forward_reject_plain_fallback_enabled=False,
        FORWARD_SPLIT_MIN_TWEETS=1,
        renderer=MagicMock(),
    )
    adapter = MagicMock()
    adapter.name = "onebot"
    adapter.supports_merged_forward = True
    sender._delivery_adapter_for_umo = MagicMock(return_value=adapter)
    sender._should_use_merge_for_count = MagicMock(return_value=True)
    sender._should_chunk_forward_tweets = MagicMock(return_value=False)
    sender._count_attached_videos = MagicMock(return_value=0)
    sender._merged_forward_has_video = MagicMock(return_value=False)
    sender.renderer.build_merged_nodes_for_uin = MagicMock(return_value="nodes")
    sender.renderer.format_merged_plain = MagicMock()

    rejected = SendAttempt(
        success=False,
        retryable=True,
        error="ActionFailed: retcode=1200 res_id failed",
    )
    sender._send_context_message = AsyncMock(
        side_effect=[
            rejected,  # full batch
            SendAttempt(success=True),  # left half
            rejected,  # right half rejected
        ]
    )

    tweets = _tweets(2)
    outcome = await sender.send_merged_to_umo(
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        [
            ("left", "https://nitter.example", [tweets[0]]),
            ("right", "https://nitter.example", [tweets[1]]),
        ],
        group_label="group",
        batch_summary="summary",
    )

    assert outcome.success is True
    assert outcome.delivery_status == "partial_failed"
    assert outcome.delivered_status_ids == ("1000", "1001")
    sender.renderer.format_merged_plain.assert_not_called()


@pytest.mark.asyncio
async def test_send_forward_chunk_to_umo_reject_omits_plain_fallback_and_marks_seen_when_disabled():
    sender = make_sender(
        forward_reject_plain_fallback_enabled=False,
        FORWARD_SPLIT_MIN_TWEETS=1,
        renderer=MagicMock(),
    )
    sender.renderer.format_plain = MagicMock()
    sender.renderer.build_nodes_for_uin = MagicMock(return_value="nodes")
    sender._count_attached_videos = MagicMock(return_value=0)
    sender._send_direct_to_umo = AsyncMock(
        return_value=SendOutcome(
            success=False,
            error="ActionFailed: retcode=1200 res_id failed",
            delivery_status="failed",
        )
    )

    err_1200 = "ActionFailed: retcode=1200 发送转发消息（res_id：x 失败"
    sender._send_context_message = AsyncMock(
        return_value=SendAttempt(success=False, retryable=True, error=err_1200)
    )

    tweets = _tweets(2)
    outcome = await TweetSender._send_forward_chunk_to_umo(
        sender,
        MagicMock(),
        "aiocqhttp:GroupMessage:1",
        "u",
        "https://nitter.example",
        tweets,
    )

    assert outcome.success is True
    assert outcome.delivery_status == "partial_failed"
    assert outcome.delivered_status_ids == ("1000", "1001")
    sender.renderer.format_plain.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        _FakeActionFailed(1200),
        _FakeActionFailed(100, "group message delivery was not confirmed"),
    ],
)
async def test_manual_forward_reject_continues_other_split_parts(monkeypatch, failure):
    """During split retry, a rejected part does not abort the loop; normal parts still deliver."""
    sender = _event_sender(monkeypatch)
    sender.forward_reject_plain_fallback_enabled = False

    event = MagicMock()
    event.chain_result = MagicMock(side_effect=lambda x: x)
    event.send = AsyncMock(side_effect=RuntimeError("event.send failed"))

    calls = 0

    async def fake_onebot(_ev, _nodes):
        nonlocal calls
        calls += 1
        # 1st call: full batch (2 tweets) -> rejected
        # 2nd call: part 0 (1 tweet) -> rejected
        # 3rd call: part 1 (1 tweet) -> succeeds
        if calls <= 2:
            raise failure
        return True

    sender._send_onebot_forward = AsyncMock(side_effect=fake_onebot)

    adapter = MagicMock()
    adapter.send_event = AsyncMock(return_value=True)
    sender._delivery_adapter_for_event = MagicMock(return_value=adapter)

    tweets = _tweets(2)
    delivered_deltas: list[int] = []
    ok = await sender._send_event_forward_chunk(
        event,
        "u",
        "https://nitter.example",
        tweets,
        on_delivered=delivered_deltas.append,
    )

    assert ok is False
    assert sender.last_send_rejected is True
    assert delivered_deltas == [1]
    adapter.send_event.assert_not_called()
    assert calls == 3


@pytest.mark.asyncio
async def test_default_adapter_fallback_skips_plain_when_rejected():
    from types import SimpleNamespace

    from delivery.default import DefaultDeliveryAdapter

    sender = MagicMock()
    sender.last_send_rejected = True
    sender.forward_reject_plain_fallback_enabled = False
    sender._send_event_chain = AsyncMock()
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())

    event = MagicMock()
    ok = await adapter._send_event_fallback(
        event, "u", "https://nitter.example", _tweets(2)
    )
    assert ok is False
    sender._send_event_chain.assert_not_called()


@pytest.mark.asyncio
async def test_default_adapter_fallback_allows_plain_when_fallback_enabled():
    from types import SimpleNamespace

    from delivery.default import DefaultDeliveryAdapter

    sender = MagicMock()
    sender.last_send_rejected = True
    sender.forward_reject_plain_fallback_enabled = True
    sender.renderer = MagicMock()
    sender.renderer.format_plain = MagicMock(return_value="plain fallback")
    sender._send_event_chain = AsyncMock(return_value=SendAttempt(success=True))
    adapter = DefaultDeliveryAdapter(sender, SimpleNamespace())

    event = MagicMock()
    ok = await adapter._send_event_fallback(
        event, "u", "https://nitter.example", _tweets(2)
    )
    assert ok is True
    adapter.sender._send_event_chain.assert_called_once()


@pytest.mark.asyncio
async def test_manual_partial_rejection_sends_option_a_notice():
    from command_handlers.manual import ManualCommandMixin

    class Host(ManualCommandMixin):
        def __init__(self):
            self.sender = MagicMock()
            self.sender.last_send_rejected = True
            self.sender.forward_reject_plain_fallback_enabled = False
            self.sender.renderer = MagicMock()
            self.sender.renderer.format_plain = MagicMock(return_value="plain")

            async def send(_ev, _u, _i, _t, **kwargs):
                on_progress = kwargs.get("on_sent_progress")
                if callable(on_progress):
                    on_progress(2)
                return False

            self.sender.send = AsyncMock(side_effect=send)

    host = Host()
    event = MagicMock()
    event.plain_result = MagicMock(side_effect=lambda msg: f"PLAIN:{msg}")
    event.send = AsyncMock()

    progress: list[int] = []
    tweets = _tweets(4)
    result = await host._send_manual_tweets_with_fallback(
        event,
        "u",
        "https://nitter.example",
        tweets,
        on_sent_progress=progress.append,
    )

    assert result is True
    assert progress == [2]
    host.sender.renderer.format_plain.assert_not_called()
    event.send.assert_awaited_once_with("PLAIN:⚠️ 部分推文触发平台风控，已自动略过。")


@pytest.mark.asyncio
async def test_manual_full_rejection_sends_option_a_notice():
    from command_handlers.manual import ManualCommandMixin

    class Host(ManualCommandMixin):
        def __init__(self):
            self.sender = MagicMock()
            self.sender.last_send_rejected = True
            self.sender.forward_reject_plain_fallback_enabled = False
            self.sender.renderer = MagicMock()
            self.sender.renderer.format_plain = MagicMock(return_value="plain")
            self.sender.send = AsyncMock(return_value=False)

    host = Host()
    event = MagicMock()
    event.plain_result = MagicMock(side_effect=lambda msg: f"PLAIN:{msg}")
    event.send = AsyncMock()

    tweets = _tweets(3)
    result = await host._send_manual_tweets_with_fallback(
        event,
        "u",
        "https://nitter.example",
        tweets,
    )

    assert result is False
    host.sender.renderer.format_plain.assert_not_called()
    event.send.assert_awaited_once_with("PLAIN:⚠️ 内容触发平台风控，已自动略过。")


@pytest.mark.asyncio
async def test_manual_rejection_with_fallback_enabled_sends_plain():
    from command_handlers.manual import ManualCommandMixin

    class Host(ManualCommandMixin):
        def __init__(self):
            self.sender = MagicMock()
            self.sender.last_send_rejected = True
            self.sender.forward_reject_plain_fallback_enabled = True
            self.sender.renderer = MagicMock()
            self.sender.renderer.format_plain = MagicMock(return_value="plain text")
            self.sender.send = AsyncMock(return_value=False)

    host = Host()
    event = MagicMock()
    event.plain_result = MagicMock(side_effect=lambda msg: f"PLAIN:{msg}")
    event.send = AsyncMock()

    tweets = _tweets(3)
    result = await host._send_manual_tweets_with_fallback(
        event,
        "u",
        "https://nitter.example",
        tweets,
    )

    assert result is True
    host.sender.renderer.format_plain.assert_called_once()
    sent_arg = event.send.call_args[0][0]
    assert hasattr(sent_arg, "chain") or "plain text" in str(sent_arg)


@pytest.mark.asyncio
async def test_rejection_prevents_raw_and_direct_resend_and_hides_id(monkeypatch):
    sender = _event_sender(monkeypatch)
    sender.forward_reject_plain_fallback_enabled = False
    sender._is_uncertain_delivery_error.return_value = True
    sender._send_onebot_forward = AsyncMock()
    sender._delivery_adapter_for_event = MagicMock()
    warning = MagicMock()
    monkeypatch.setattr("shared.observability.logger.warning", warning)
    res_id = "0123456789abcdef" * 2
    event = MagicMock()
    event.send = AsyncMock(
        side_effect=_FakeActionFailed(1200, f"发送转发消息（res_id：{res_id} 失败")
    )

    assert not await sender._send_event_forward_chunk(event, "u", "", _tweets(1))
    assert sender.last_send_rejected
    sender._send_onebot_forward.assert_not_called()
    sender._delivery_adapter_for_event.return_value.send_event.assert_not_called()
    assert "被平台拒收" in str(warning.call_args_list)
    assert res_id not in str(warning.call_args_list)


@pytest.mark.asyncio
async def test_event_forward_no_video_retry_builds_raw_nodes_without_video_segments(
    monkeypatch,
):
    """Lossy no-video retry after forward failure must build raw nodes, not crash.

    Regression: build_onebot_nodes did not accept ``exclude_videos`` while
    sender_forward passed it outside any try block, so the whole no-video /
    split / direct degradation chain died with a TypeError whenever the first
    two forward attempts failed with retryable errors on tweets with videos.
    """
    sender = _event_sender(monkeypatch)
    # Real renderer: a MagicMock would silently swallow the bad kwarg.
    sender.renderer = TweetMessageRenderer(send_video_attachments=True)
    sender.forward_reject_plain_fallback_enabled = False

    tweet = _tweets(1)[0]
    tweet.media = [
        TweetMedia("video", "https://example.test/101.mp4", path=Path("101.mp4"))
    ]

    event = MagicMock()
    event.chain_result = MagicMock(side_effect=lambda x: x)
    event.send = AsyncMock(side_effect=RuntimeError("temporary network error"))
    sender._send_onebot_forward = AsyncMock(
        side_effect=[RuntimeError("forward timeout"), True]
    )
    sender._retry_forward_with_transport = AsyncMock(return_value=False)

    ok = await sender._send_event_forward_chunk(
        event, "u", "https://nitter.example", [tweet]
    )

    assert ok is True
    assert sender._send_onebot_forward.await_count == 2
    no_video_nodes = sender._send_onebot_forward.await_args_list[1].args[1]
    assert no_video_nodes, "no-video retry should still send tweet nodes"
    assert all(
        seg.get("type") != "video"
        for node in no_video_nodes
        for seg in node["data"]["content"]
    )


@pytest.mark.asyncio
async def test_event_forward_non_1200_error_calls_onebot_raw_forward(monkeypatch):
    """When event.send fails with an ordinary error, OneBot raw forward rescue is still called."""
    sender = _event_sender(monkeypatch)

    event = MagicMock()
    event.chain_result = MagicMock(side_effect=lambda x: x)
    event.send = AsyncMock(side_effect=RuntimeError("temporary network error"))
    sender._send_onebot_forward = AsyncMock(return_value=True)

    ok = await sender._send_event_forward_chunk(
        event, "u", "https://nitter.example", _tweets(1)
    )

    assert ok is True
    assert sender.last_send_rejected is False
    sender._send_onebot_forward.assert_awaited_once()


def _tweets_with_video(n: int) -> list[TweetItem]:
    tweets = _tweets(n)
    for tweet in tweets:
        tweet.media = [
            TweetMedia(
                kind="video",
                url="https://video.twimg.com/v.mp4",
                path=Path("v.mp4"),
            )
        ]
    return tweets


@pytest.mark.asyncio
async def test_event_forward_preserves_rejection_when_no_video_retry_fails(monkeypatch):
    sender = _event_sender(monkeypatch)
    sender.forward_reject_plain_fallback_enabled = False
    tweets = _tweets_with_video(2)

    event = MagicMock()
    event.chain_result = MagicMock(side_effect=lambda x: x)
    event.send = AsyncMock(
        side_effect=[_FakeActionFailed(1200), RuntimeError("no-video send failed")]
    )
    sender._send_onebot_forward = AsyncMock(
        side_effect=RuntimeError("no-video raw failed")
    )
    nested: list[list[TweetItem]] = []

    async def send_part(_event, _username, _instance, part, **_kwargs):
        nested.append(list(part))
        return True

    sender._send_event_forward_chunk = send_part  # type: ignore[method-assign]

    ok = await TweetSender._send_event_forward_chunk(
        sender, event, "u", "https://nitter.example", tweets
    )

    assert ok is True
    assert [len(part) for part in nested] == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_no_video_acceptance_or_timeout_stops_retry(uncertain):
    sender = TweetSender({})
    sender._send_context_message = AsyncMock(
        side_effect=[
            SendAttempt(False, retryable=True, forward_rejected=True),
            SendAttempt(
                not uncertain,
                uncertain=uncertain,
                warning=TweetSender.UNCERTAIN_DELIVERY_WARNING if uncertain else "",
            ),
        ]
    )
    outcome = await sender._send_forward_chunk_to_umo(
        None, "aiocqhttp:GroupMessage:1", "u", "", _tweets_with_video(2)
    )
    assert outcome.success
    assert outcome.delivery_status == "partial_failed"
    assert delivery_history_status(outcome) == (
        "uncertain" if uncertain else "partial_failed"
    )
    assert sender._send_context_message.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("media_only", [False, True])
async def test_video_rejection_splits_original_tweets(merged, media_only):
    """仅媒体直接拆分，普通推送去视频失败后仍须拆分原始内容。"""
    sender = TweetSender({"send_video_attachments": True})
    tweets = _tweets_with_video(2)
    rejected = SendAttempt(
        False,
        retryable=True,
        rejected=True,
        forward_rejected=True,
        error="retcode=100 no message receipt",
    )
    failed = SendAttempt(False, retryable=True, error="temporary failure")
    attempts = [rejected] if media_only else [rejected, failed]
    send = AsyncMock(side_effect=[*attempts, SendAttempt(True), SendAttempt(True)])
    sender._send_context_message = send
    sender.renderer = MagicMock()
    target = "aiocqhttp:GroupMessage:1"
    if merged:
        sender._onebot_call_action_for_umo = MagicMock(
            return_value=AsyncMock() if media_only else None
        )
        sender._send_onebot_umo_forward = (
            send if media_only else AsyncMock(return_value=failed)
        )
        result = await sender._send_merged_forward_chunk_to_umo(
            None, target, [("u", "", tweets)], "", media_only=media_only
        )
        build = (
            sender.renderer.build_merged_onebot_nodes_for_uin
            if media_only
            else sender.renderer.build_merged_nodes_for_uin
        )
        parts = [call.args[1][0][2] for call in build.call_args_list[-2:]]
    else:
        result = await sender._send_forward_chunk_to_umo(
            None, target, "u", "", tweets, media_only=media_only
        )
        build = sender.renderer.build_nodes_for_uin
        parts = [call.args[3] for call in build.call_args_list[-2:]]
    assert result.success and result.delivery_status == "success"
    assert not result.delivery_error
    assert parts == [[tweets[0]], [tweets[1]]]
    assert all(
        call.kwargs["media_only"] == media_only for call in build.call_args_list[-2:]
    )
    assert all(part[0].media[0].path == Path("v.mp4") for part in parts)


# 送达状态不明与超时日志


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


class ForwardChunksTest(unittest.IsolatedAsyncioTestCase):
    def test_sender_parses_string_media_switches_as_booleans(self):
        sender = TweetSender(
            {
                "send_image_attachments": "false",
                "send_video_attachments": "false",
            }
        )

        self.assertFalse(sender.send_image_attachments)
        self.assertFalse(sender.send_video_attachments)

    async def test_forward_chunks_include_batch_summary_only_once(self):
        sender = TweetSender({})
        tweets = [make_tweet("NASA", str(status_id)) for status_id in range(9)]
        calls = []

        async def fake_send_chunk(
            context,
            umo,
            username,
            instance,
            chunk,
            group_label="",
            header_text="",
            batch_summary="",
            tweet_start_index=1,
            media_only=False,
            **kwargs,
        ):
            del context, umo, username, instance, media_only, kwargs
            calls.append(
                (
                    len(chunk),
                    group_label,
                    header_text,
                    batch_summary,
                    tweet_start_index,
                )
            )
            return SendOutcome(success=True)

        sender._send_forward_chunk_to_umo = fake_send_chunk

        outcome = await sender._send_forward_chunks_to_umo(
            object(),
            "telegram:GroupMessage:1",
            "NASA",
            "https://nitter.test",
            tweets,
            group_label="默认分组",
            header_text="检查摘要",
            batch_summary="批次概括",
        )

        self.assertTrue(outcome.success)
        self.assertEqual(
            calls,
            [
                (8, "默认分组", "检查摘要", "批次概括", 1),
                (1, "", "", "", 9),
            ],
        )

    async def test_forward_split_failure_reports_delivered_status_ids(self):
        sender = make_sender(
            FORWARD_SPLIT_MIN_TWEETS=1,
            renderer=types.SimpleNamespace(
                build_nodes_for_uin=lambda *args, **kwargs: "nodes",
                format_plain=lambda *args, **kwargs: "plain",
            ),
        )
        tweets = [make_tweet("NASA", str(status_id)) for status_id in range(4)]
        reject_error = "retcode=1200 res_id failed"
        attempts = iter(
            [
                SendAttempt(
                    success=False,
                    retryable=True,
                    error=reject_error,
                )
            ]
        )

        async def send_context_message(*args, **kwargs):
            del args, kwargs
            return next(attempts)

        nested_calls = []

        async def send_nested_part(
            context,
            umo,
            username,
            instance,
            part,
            **kwargs,
        ):
            del context, umo, username, instance, kwargs
            nested_calls.append([tweet.status_id for tweet in part])
            if len(nested_calls) == 1:
                return SendOutcome(success=True)
            return SendOutcome(
                success=False,
                error="right split failed",
                delivery_status="partial_failed",
                delivery_error="right split failed",
                delivered_status_ids=("2",),
            )

        direct_calls = []

        async def fail_direct(*args, **kwargs):
            del kwargs
            direct_calls.append([tweet.status_id for tweet in args[4]])
            return SendOutcome(
                success=False,
                error="direct fallback failed",
                delivery_status="partial_failed",
                delivery_error="direct fallback failed",
                delivered_status_ids=("3",),
            )

        sender._send_context_message = send_context_message
        sender._send_forward_chunk_to_umo = send_nested_part
        sender._send_direct_to_umo = fail_direct

        outcome = await TweetSender._send_forward_chunk_to_umo(
            sender,
            object(),
            "aiocqhttp:GroupMessage:1",
            "NASA",
            "https://nitter.test",
            tweets,
        )

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.delivery_status, "partial_failed")
        self.assertEqual(outcome.delivered_status_ids, ("0", "1", "2", "3"))
        self.assertEqual(nested_calls, [["0", "1"], ["2", "3"]])
        self.assertEqual(direct_calls, [["3"]])

    async def test_forward_chunks_preserve_partial_delivery_ids_on_failure(self):
        sender = make_sender(FORWARD_TWEET_CHUNK_SIZE=2)
        tweets = [make_tweet("NASA", str(status_id)) for status_id in range(4)]
        calls = []

        async def send_chunk(
            context,
            umo,
            username,
            instance,
            chunk,
            **kwargs,
        ):
            del context, umo, username, instance, kwargs
            calls.append([tweet.status_id for tweet in chunk])
            if len(calls) == 1:
                return SendOutcome(success=True)
            return SendOutcome(
                success=False,
                error="second chunk failed",
                delivery_status="partial_failed",
                delivery_error="second chunk failed",
                delivered_status_ids=("2",),
            )

        sender._send_forward_chunk_to_umo = send_chunk

        outcome = await sender._send_forward_chunks_to_umo(
            object(),
            "aiocqhttp:GroupMessage:1",
            "NASA",
            "https://nitter.test",
            tweets,
        )

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.delivery_status, "partial_failed")
        self.assertEqual(outcome.delivery_error, "second chunk failed")
        self.assertEqual(outcome.delivered_status_ids, ("0", "1", "2"))
        self.assertEqual(calls, [["0", "1"], ["2", "3"]])
