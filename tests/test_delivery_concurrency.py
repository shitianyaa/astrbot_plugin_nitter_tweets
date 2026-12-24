"""共享 TweetSender 的调用隔离和定时拆包回执。"""

import ast
import asyncio
from contextlib import asynccontextmanager
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api.all import Image, Plain

from command_handlers.link_preview import LinkPreviewMixin
from command_handlers.manual import ManualCommandMixin
from delivery import DeliveryResult, TweetSender
from main import NitterTweetsPlugin
from scheduler.models import PendingTweetBatch, ScheduledCheckResult
from scheduler.runner_control import ActivePushCheck, SchedulerControlMixin
from scheduler.runner_send import SchedulerSendMixin
from shared import TweetItem, TweetMedia
from shared.push_control import (
    platform_checkpoint,
    platform_chunk_completed,
    platform_submitting,
    platform_tweet_ids,
)


class _Pause:
    """先让发送到达指定位置，再在测试主体内执行并发操作。"""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def wait(self):
        self.entered.set()
        await self.release.wait()

    @asynccontextmanager
    async def during(self, send):
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(send)
            await self.entered.wait()
            yield task
            self.release.set()


def _tweet(sid="101"):
    return TweetItem(
        text=f"tweet {sid}", link=f"https://x.com/u/status/{sid}", published=""
    )


def _event(*effects):
    return SimpleNamespace(
        unified_msg_origin="discord:FriendMessage:1",
        send=AsyncMock(side_effect=effects or None),
        stop_event=Mock(),
        plain_result=str,
        get_sender_id=lambda: "1",
        get_self_id=lambda: "2",
    )


def _rejection():
    return RuntimeError("retcode=1200 res_id failed")


def test_sender_and_scheduler_tests_always_run_the_constructor():
    violations = []
    root = Path(__file__).parent
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        if "__new__" not in source:
            continue
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            if node.func.attr != "__new__":
                continue
            owner = ast.unparse(node.func.value).split(".")[-1]
            target = ast.unparse(node.args[0]).split(".")[-1] if node.args else ""
            constructor = target if owner == "object" else owner
            if constructor in {"TweetSender", "NitterTweetScheduler"}:
                violations.append(
                    f"{path.relative_to(root)}:{node.lineno} {constructor}"
                )
    assert not violations, f"Use make_sender() or make_scheduler() at {violations}"


def test_sender_factory_and_copy_bindings(make_sender):
    config = {"media": {"send_image_attachments": True}}
    sender = make_sender(
        config, send_image_attachments=False, send_video_attachments=False
    )
    other = make_sender(config)
    assert TweetSender.__bases__ == (object,)
    assert other.renderer.send_image_attachments
    assert sender._send_rejection is not other._send_rejection
    for attr in (
        "renderer",
        "platform_resolver",
        "delivery_registry",
        "transport_policy",
        "transport_memo",
    ):
        assert getattr(sender, attr) is not getattr(other, attr)

    def check_bindings(current):
        for coordinator in (
            current._direct,
            current._forward,
            current._merged,
            current._transport,
        ):
            assert coordinator.sender is current
        assert current._delivery_adapter_for_event(_event()).sender is current
        assert (
            current._delivery_adapter_for_umo(None, "discord:FriendMessage:1").sender
            is current
        )

    # 先访问原实例，确保浅复制不会继承预先绑定的协作者。
    check_bindings(sender)
    forced = sender._sender_for_media(True)
    check_bindings(forced)
    hidden = forced.without_media_text()
    check_bindings(hidden)
    assert sender.renderer is not forced.renderer
    assert forced.renderer is not hidden.renderer
    assert (
        not sender.renderer.send_image_attachments
        and not sender.renderer.send_video_attachments
    )
    assert (
        hidden.renderer.send_image_attachments
        and hidden.renderer.send_video_attachments
    )
    assert (
        forced.renderer.send_batch_summary_enabled
        and not forced.renderer.hide_media_text
    )
    assert (
        hidden.renderer.hide_media_text
        and not hidden.renderer.send_batch_summary_enabled
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["direct", "forward", "merged"])
async def test_copied_senders_render_their_own_media_during_parallel_sends(
    route, make_sender, tmp_path
):
    sender = make_sender(send_image_attachments=False, merge_tweet_threshold=1)
    forced = sender._sender_for_media(True)
    hidden = forced.without_media_text()
    image = tmp_path / "image.jpg"
    image.write_bytes(b"image")
    tweet = _tweet()
    tweet.media = [TweetMedia("image", "https://example.test/image.jpg", image)]
    target = (
        "discord:FriendMessage:1" if route == "direct" else "aiocqhttp:GroupMessage:1"
    )
    pause = _Pause()

    async def render(current):
        async def send_message(umo, chain):
            if current is hidden:
                await pause.wait()
            return True

        context = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))
        if route == "merged":
            result = await current.send_merged_to_umo_with_outcome(
                context, target, [("u", "", [tweet])], media_only=True
            )
        else:
            result = await current.send_to_umo_with_outcome(
                context, target, "u", "", [tweet], media_only=True
            )
        assert result.success
        context.send_message.assert_awaited_once()
        components = context.send_message.await_args.args[1].chain
        if route != "direct":
            components = components[0].nodes[-1].content
        return [type(component) for component in components]

    async with pause.during(render(hidden)) as task:
        assert await render(sender) == [Plain]
        assert await render(forced) == [Plain, Image]
    assert task.result() == [Image]


@pytest.mark.parametrize("method", ["send", "send_to_target", "send_to_umo"])
def test_result_and_bool_signatures_match(method):
    facade = getattr(TweetSender, method)
    detailed = getattr(TweetSender, method + "_with_result")
    assert signature(facade).parameters == signature(detailed).parameters


@pytest.mark.asyncio
@pytest.mark.parametrize("first_rejected", [True, False])
async def test_event_result_and_plain_fallback_are_per_call(first_rejected):
    sender = TweetSender()
    first = _event(_rejection() if first_rejected else RuntimeError("offline"), None)
    second = _event(None if first_rejected else _rejection())
    pause = _Pause()
    send_chain = sender._send_event_chain
    calls = []

    async def send(event, chain, label):
        calls.append((event is first, label))
        attempt = await send_chain(event, chain, label)
        if event is first and label == "manual direct tweets":
            # 已完成异常分类，尚未进入 DefaultDeliveryAdapter 的纯文本降级。
            await pause.wait()
        return attempt

    sender._send_event_chain = send
    async with pause.during(
        sender.send_with_result(first, "u", "", [_tweet()])
    ) as task:
        assert sender.last_send_rejected is False
        other = await sender.send_with_result(second, "u", "", [_tweet("102")])
        assert other == DeliveryResult(first_rejected, not first_rejected)
    assert task.result() == DeliveryResult(not first_rejected, first_rejected)
    assert sender.last_send_rejected is first_rejected
    assert [
        owner for owner, label in calls if label == "manual direct tweet fallback"
    ] == ([] if first_rejected else [True])


@pytest.mark.asyncio
@pytest.mark.parametrize("first_rejected", [True, False])
async def test_manual_uses_returned_result_after_another_send_finishes(first_rejected):
    host = ManualCommandMixin()
    host.sender = TweetSender()
    pause = _Pause()
    first = (
        _event(_rejection(), None)
        if first_rejected
        else _event(RuntimeError("offline"), RuntimeError("offline"), None)
    )
    second = _event(None) if first_rejected else _event(_rejection(), None)
    send = host.sender.send_with_result

    async def pause_after_result(event, *args, **kwargs):
        result = await send(event, *args, **kwargs)
        if event is first:
            await pause.wait()
        return result

    host.sender.send_with_result = pause_after_result
    manual = host._send_manual_tweets_with_fallback
    async with pause.during(manual(first, "u", "", [_tweet()])) as task:
        assert await manual(second, "u", "", [_tweet("102")]) is first_rejected
        assert host.sender.last_send_rejected is not first_rejected
    assert task.result() is not first_rejected
    rejected = first if first_rejected else second
    assert rejected.send.await_count == 2
    assert rejected.send.await_args.args == ("⚠️ 内容触发平台风控，已自动略过。",)
    if first_rejected:
        second.send.assert_awaited_once()
    else:
        assert first.send.await_count == 3
        assert "tweet 101" in first.send.await_args.args[0].chain[0].text


@pytest.mark.asyncio
async def test_nested_send_restores_parent_on_success_and_cancel():
    sender = TweetSender()
    other = TweetSender()
    other.last_send_rejected = True

    async def send(event, *args, **kwargs):
        assert not sender.last_send_rejected
        assert other.last_send_rejected
        if event == "inner":
            return 1
        if event == "cancel":
            raise asyncio.CancelledError
        sender.last_send_rejected = True
        assert await sender.send("inner", "u", "", []) is True
        assert sender.last_send_rejected
        with pytest.raises(asyncio.CancelledError):
            await sender.send_with_result("cancel", "u", "", [])
        assert sender.last_send_rejected
        return False

    sender._send_with_current_media_flags = send
    assert await sender.send_with_result("outer", "u", "", []) == DeliveryResult(
        False, True
    )
    assert sender.last_send_rejected is True


@pytest.mark.asyncio
async def test_target_result_overlaps_successful_umo_send():
    sender = TweetSender()
    pause = _Pause()
    target = "discord:FriendMessage:1"
    context = SimpleNamespace(
        send_message=AsyncMock(side_effect=[_rejection(), True, True])
    )
    submit = sender._send_context_message

    async def send(*args):
        attempt = await submit(*args)
        if attempt.rejected:
            await pause.wait()
        return attempt

    sender._send_context_message = send
    args = (context, target, "u", "", [_tweet()])
    async with pause.during(
        sender.send_to_target_with_result(*args, media_only=True)
    ) as task:
        assert await sender.send_to_umo(*args) is True
    assert task.result() == DeliveryResult(False, True)
    assert sender.last_send_rejected is True
    assert await sender.send_to_target(*args) is True
    assert sender.last_send_rejected is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_leaf", [True, False])
async def test_split_parts_and_later_chunks_start_clean(reject_leaf):
    sender = TweetSender({"merge_tweet_threshold": 1})
    sender.FORWARD_TWEET_CHUNK_SIZE = 2
    sender.renderer = Mock()
    event = _event()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:1"
    event.chain_result = lambda nodes: nodes
    states = []
    progress = []

    async def submit(nodes):
        states.append(sender.last_send_rejected)
        if len(states) == 1 or (reject_leaf and len(states) == 2):
            raise _rejection()

    event.send = submit
    result = await sender.send_with_result(
        event,
        "u",
        "",
        [_tweet(str(i)) for i in range(4)],
        on_sent_progress=progress.append,
    )
    assert states == [False, False, False, False]
    assert result == DeliveryResult(not reject_leaf, reject_leaf)
    assert progress == ([1, 3] if reject_leaf else [1, 2, 4])
    assert sender.last_send_rejected is reject_leaf


@pytest.mark.asyncio
async def test_rejected_left_part_does_not_block_recovery_of_right_part():
    sender = TweetSender({"merge_tweet_threshold": 1})
    sender.renderer = Mock()
    event = _event(_rejection(), _rejection(), RuntimeError("offline"))
    event.chain_result = lambda nodes: nodes
    sender._send_onebot_forward = AsyncMock(return_value=False)
    retries = []

    async def direct(event, username, instance, tweets, **options):
        retries.append(
            ([tweet.status_id for tweet in tweets], sender.last_send_rejected)
        )
        return len(retries) == 2

    adapter = SimpleNamespace(supports_merged_forward=True, send_event=direct)
    sender._delivery_adapter_for_event = Mock(return_value=adapter)
    progress = []
    result = await sender.send_with_result(
        event, "u", "", [_tweet("101"), _tweet("102")], on_sent_progress=progress.append
    )
    assert retries == [(["102"], False), (["102"], False)]
    assert progress == [1]
    assert result == DeliveryResult(False, True)


class _Commands(ManualCommandMixin, LinkPreviewMixin):
    def __init__(self, tweet):
        self.config = {
            "auto_parse_tweet_links_enabled": True,
            "fetch_backend": "nitter",
            "send_image_attachments": False,
            "send_video_attachments": False,
        }
        self.sender = TweetSender(self.config)
        self.default_limit = 1
        self._cooldowns = {}
        self.nitter = SimpleNamespace(fetch_user=AsyncMock(return_value=("", [tweet])))
        self.translator = SimpleNamespace(
            enabled=False, attach_translations=AsyncMock()
        )
        self.media = SimpleNamespace(
            attach_media_with_results=AsyncMock(), cleanup_after_send=Mock()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preview", [True, False], ids=["link-preview", "video-command"]
)
@pytest.mark.parametrize("reject_forced", [True, False])
async def test_forced_media_and_rejection_stay_with_the_command(
    monkeypatch, preview, reject_forced
):
    tweet = _tweet()
    tweet.media = [TweetMedia("video", "https://example.test/video.mp4")]
    host = _Commands(tweet)
    sender = host.sender
    renderer = sender.renderer
    pause = _Pause()
    forced = _event()
    normal = _event(None if reject_forced else _rejection())
    results = {}
    senders = {}
    send = TweetSender._send_with_current_media_flags
    send_result = sender.send_with_result

    async def submit(message):
        if reject_forced and not isinstance(message, str):
            raise _rejection()

    async def observe(self, event, *args, **kwargs):
        senders["forced" if event is forced else "normal"] = self
        accepted = await send(self, event, *args, **kwargs)
        if event is forced:
            await pause.wait()
        return accepted

    async def capture_result(event, *args, **kwargs):
        result = await send_result(event, *args, **kwargs)
        results["forced" if event is forced else "normal"] = result
        return result

    forced.send.side_effect = submit
    monkeypatch.setattr(TweetSender, "_send_with_current_media_flags", observe)
    sender.send_with_result = capture_result
    if preview:
        forced.get_message_str = lambda: tweet.link
        monkeypatch.setattr(
            "command_handlers.link_preview.resolve_status_tweet_async",
            AsyncMock(return_value=tweet),
        )
        command = host._cmd_link_preview_impl(forced)
    else:
        command = NitterTweetsPlugin.cmd_tweet_pic(host, forced, "u", "视频")

    async with pause.during(command):
        local = senders["forced"]
        assert local is not sender and local.renderer is not renderer
        assert local.send_image_attachments and local.send_video_attachments
        assert (
            local.renderer.send_image_attachments
            and local.renderer.send_video_attachments
        )
        assert not sender.send_image_attachments and not sender.send_video_attachments
        assert (
            not renderer.send_image_attachments and not renderer.send_video_attachments
        )
        await sender.send_with_result(
            normal, "u", "", [_tweet("102")], force_media=False
        )
        assert senders["normal"] is sender and sender.renderer is renderer
    assert results["forced"] == DeliveryResult(not reject_forced, reject_forced)
    assert results["normal"] == DeliveryResult(reject_forced, not reject_forced)
    assert sender.last_send_rejected is reject_forced
    assert sender.renderer is renderer
    assert not sender.send_image_attachments and not sender.send_video_attachments
    host.media.attach_media_with_results.assert_awaited_with(
        [tweet], force_all_media=True
    )
    if preview:
        assert (
            host._link_preview_debounce_hit(forced.unified_msg_origin, tweet.status_id)
            is not reject_forced
        )
    elif reject_forced:
        assert forced.send.await_args.args == ("⚠️ 内容触发平台风控，已自动略过。",)


class _ScheduledTarget(SchedulerSendMixin, SchedulerControlMixin):
    """保留调度器的提交和结算逻辑，仅替换存储与平台。"""

    def __init__(self, ids):
        self._active_push = ActivePushCheck(
            "group", "test", ScheduledCheckResult("test")
        )
        self._push_block_reason = Mock(return_value="")
        self.tweets = [_tweet(sid) for sid in ids]
        self.calls = []
        self.storage = SimpleNamespace(
            begin_schedule_delivery=self.begin, settle_schedule_delivery=self.settle
        )

    async def begin(self, group, target, items, submitted=True):
        ids = tuple(item[2].status_id for item in items)
        if submitted:
            assert platform_tweet_ids.get() == ids
            self.calls.append(("submitting", ids))

    async def settle(self, group, target, rows, unsent):
        self.calls.append(
            (
                "settle",
                tuple((row.status_id, row.status) for row in rows),
                tuple(unsent),
            )
        )

    async def run(self, sender, *, merged=False, pause=None):
        target = "aiocqhttp:GroupMessage:1"
        batch = PendingTweetBatch("u", "", self.tweets, [], [])

        async def send_message(umo, chain):
            ids = platform_tweet_ids.get()
            self.calls.append(("platform", ids, sender.last_send_rejected))
            if len(ids) == 2:
                raise _rejection()
            if pause and ids == ("102",):
                await pause.wait()
            return True

        context = SimpleNamespace(send_message=send_message)

        async def send():
            if merged:
                return await sender.send_merged_to_umo(
                    context, target, self._tweet_batches([batch])
                )
            return await sender.send_to_umo_with_outcome(
                context, target, "u", "", self.tweets
            )

        checkpoint = platform_checkpoint.set(self._push_checkpoint)
        try:
            return await self._submit_scheduled_target(
                "group", target, [(batch, self.tweets)], send
            )
        finally:
            platform_checkpoint.reset(checkpoint)
            assert platform_tweet_ids.get() == ()
            assert platform_submitting.get() is None
            assert platform_chunk_completed.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("merged", [False, True], ids=["single-account", "merged"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_split_receipts_during_parallel_delivery_and_cancellation(cancel, merged):
    sender = TweetSender({"merge_tweet_threshold": 1})
    sender.FORWARD_TWEET_CHUNK_SIZE = 2
    pause = _Pause()
    first = _ScheduledTarget(["101", "102", "103"])
    second = _ScheduledTarget(["201"])
    async with pause.during(first.run(sender, merged=merged, pause=pause)) as task:
        assert (await second.run(sender, merged=not merged)).success
        assert not sender.last_send_rejected
        if cancel:
            task.cancel()

    def submission(*ids):
        # 每次实际提交都紧跟对应 ID 的登记，并从独立的拒收状态开始。
        return [("submitting", ids), ("platform", ids, False)]

    left = ("101", "success")
    right = ("102", "success")
    tail = ("103", "success")
    expected = [
        *submission("101", "102"),
        *submission("101"),
        ("settle", (left,), ()),
        *submission("102"),
    ]
    if cancel:
        assert task.cancelled()
        assert sender.last_send_rejected is False
        expected.append(("settle", (left, ("102", "uncertain")), ("103",)))
        assert first._active_push.result.delivery_outcomes == {
            "success": 1,
            "uncertain": 1,
        }
    else:
        assert task.result().delivered_status_ids == ("101", "102", "103")
        expected.extend(
            [
                ("settle", (right,), ()),
                ("settle", (left, right), ()),
                *submission("103"),
                ("settle", (tail,), ()),
                ("settle", (left, right, tail), ()),
            ]
        )
        assert first._active_push.result.delivery_outcomes == {"success": 3}
    assert first.calls == expected
    assert second.calls == [*submission("201"), ("settle", (("201", "success"),), ())]
