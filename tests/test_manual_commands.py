"""手动查询命令。"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from command_handlers import manual, manual_probe, manual_query
from command_handlers.manual import ManualCommandMixin
from config.compat import (
    resolve_hide_original_when_translated,
    resolve_show_original_when_translated,
)
from main import NitterTweetsPlugin
from media_support.fxtwitter_client import (
    FxTwitterClient,
    FxTwitterError,
    FxTwitterNotFoundError,
)
from shared.utils import TweetItem, TweetMedia

# 手动查询


def _make_tweet(username: str, status_id: str, is_retweet: bool = False) -> TweetItem:
    return TweetItem(
        text=f"tweet from {username} id {status_id}",
        link=f"https://x.com/{username}/status/{status_id}",
        published="2026-09-16 12:00:00",
        media=[],
        is_retweet=is_retweet,
    )


class DummyManualHost(ManualCommandMixin):
    def __init__(
        self, config: dict, nitter: MagicMock, fxtwitter: MagicMock | None = None
    ):
        self.config = config
        self.default_limit = 5
        self.cooldown_seconds = 0.0
        self._cooldowns: dict = {}
        self.nitter = nitter
        if fxtwitter is not None:
            self.fxtwitter = fxtwitter
        self.sender = MagicMock()
        self.sender.should_merge_for_event = MagicMock(return_value=False)
        self.media = MagicMock()
        self.media.attach_media_with_results = AsyncMock(return_value=[])
        self.media.cleanup_after_send = MagicMock()

    def _cooldown_left(self, event, scope="tweet") -> float:
        return 0.0

    def _mark_cooldown(self, event, scope="tweet") -> None:
        pass

    async def _send_tweets_response(
        self, event, username: str, instance: str, tweets, on_sent_progress=None
    ) -> int:
        return len(tweets)


@pytest.mark.asyncio
async def test_manual_cmd_tweets_mix_fx_success():
    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock()

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(
        return_value=([_make_tweet("nasa", "1001")], None)
    )

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5")

    mock_fx.fetch_user_timeline.assert_called_once()
    mock_nitter.fetch_user.assert_not_called()


@pytest.mark.asyncio
async def test_manual_cmd_tweets_mix_fx_error_falls_back_to_nitter():
    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock(
        return_value=("http://nitter.test", [_make_tweet("nasa", "1001")])
    )

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(
        side_effect=FxTwitterNotFoundError("User not found 404")
    )

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5")

    mock_fx.fetch_user_timeline.assert_called_once()
    mock_nitter.fetch_user.assert_called_once()


@pytest.mark.asyncio
async def test_manual_cmd_tweets_fx_mode_does_not_fallback():
    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock()

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(
        side_effect=FxTwitterError("Rate limited 429")
    )

    host = DummyManualHost({"fetch_backend": "fx"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5")

    mock_fx.fetch_user_timeline.assert_called_once()
    mock_nitter.fetch_user.assert_not_called()
    sent_msgs = [call.args[0] for call in event.send.await_args_list]
    assert any("获取 @nasa 推文失败" in msg for msg in sent_msgs)


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_mix_fx_success(monkeypatch):
    """Verify /推图 passes is_media_only parameters to FX timeline and logs operation='user_media'."""
    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock()

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(
        return_value=([_make_tweet("nasa", "1001")], None)
    )

    logged_tasks = []
    monkeypatch.setattr(
        "command_handlers.manual.safe_task_log",
        lambda level, title, **kwargs: logged_tasks.append({"title": title, **kwargs}),
    )

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await NitterTweetsPlugin.cmd_tweet_pic(host, event, "nasa", "5")

    mock_fx.fetch_user_timeline.assert_called_once_with(
        "nasa",
        count=5,
        skip_plain_text=True,
        filter_reposts=True,
        max_pages=3,
        allow_partial_fallback=True,
    )
    mock_nitter.fetch_user.assert_not_called()
    assert len(logged_tasks) == 1
    assert logged_tasks[0]["operation"] == "user_media"
    assert logged_tasks[0]["source"] == "@nasa"
    assert logged_tasks[0]["instance"] == "FxTwitter"


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_mix_fx_error_falls_back_to_nitter(monkeypatch):
    """Verify /推图 falls back to Nitter with skip_plain_text=True and operation='user_media'."""
    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock(
        return_value=("http://nitter.test", [_make_tweet("nasa", "1001")])
    )

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(
        side_effect=FxTwitterNotFoundError("User not found 404")
    )

    logged_tasks = []
    monkeypatch.setattr(
        "command_handlers.manual.safe_task_log",
        lambda level, title, **kwargs: logged_tasks.append({"title": title, **kwargs}),
    )

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5", is_media_only=True)

    mock_fx.fetch_user_timeline.assert_called_once_with(
        "nasa",
        count=5,
        skip_plain_text=True,
        filter_reposts=True,
        max_pages=3,
        allow_partial_fallback=True,
    )
    mock_nitter.fetch_user.assert_called_once_with(
        "nasa", 5, filter_reposts=True, skip_plain_text=True
    )
    assert len(logged_tasks) == 1
    assert logged_tasks[0]["operation"] == "user_media"
    assert logged_tasks[0]["source"] == "@nasa"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "pages", "expect_nitter", "expected_msg"),
    [
        pytest.param(
            "mix",
            [{"results": [{"id": "1", "text": "plain"}], "cursor": "more"}],
            True,
            None,
            id="mix-zero-hit-incomplete-falls-back-to-nitter",
        ),
        pytest.param(
            "fx",
            [{"results": [{"id": "1", "text": "plain"}], "cursor": "more"}],
            False,
            "获取 @nasa 推文失败，请稍后重试。",
            id="fx-zero-hit-incomplete-fails-without-nitter",
        ),
        pytest.param(
            "mix",
            [{"results": [{"id": "1", "text": "plain"}], "cursor": None}],
            False,
            "没有找到 @nasa 的相册媒体推文。",
            id="mix-exhausted-empty-does-not-fallback",
        ),
        pytest.param(
            "mix",
            [
                {
                    "results": [
                        {
                            "id": "2",
                            "text": "sensitive photo",
                            "possibly_sensitive": True,
                            "media": {
                                "all": [
                                    {
                                        "type": "photo",
                                        "url": "https://pbs.twimg.com/2.jpg",
                                    }
                                ]
                            },
                        }
                    ],
                    "cursor": "more",
                }
            ],
            False,
            "本次查询结果均因敏感标记被过滤。",
            id="mix-partial-sensitive-hit-reports-filtered",
        ),
    ],
)
async def test_manual_cmd_tweet_pic_fx_media_fallback_routing(
    monkeypatch, backend, pages, expect_nitter, expected_msg
):
    fx = FxTwitterClient("http://fx/api")
    failure = FxTwitterError("FxTwitter HTTP error 500", http_status=500)
    monkeypatch.setattr(fx, "_fetch_json", MagicMock(side_effect=[failure, *pages]))

    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock(
        return_value=("http://nitter.test", [_make_tweet("nasa", "9001")])
    )

    host = DummyManualHost(
        {"fetch_backend": backend, "html_max_pages": 1}, mock_nitter, fx
    )
    host._send_tweets_response = AsyncMock(return_value=1)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5", is_media_only=True)

    if expect_nitter:
        mock_nitter.fetch_user.assert_awaited_once()
        host._send_tweets_response.assert_awaited_once()
    else:
        mock_nitter.fetch_user.assert_not_called()
        host._send_tweets_response.assert_not_called()
        sent_msgs = [call.args[0] for call in event.send.await_args_list]
        assert expected_msg in sent_msgs


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_nitter_typeerror_fallback_filters_media(
    monkeypatch,
):
    """Verify /推图 falls back to local media filter when nitter.fetch_user rejects skip_plain_text."""
    media_tweet = TweetItem(
        text="pic tweet",
        link="https://x.com/nasa/status/1001",
        published="2026-09-16 12:00:00",
        media=[TweetMedia(kind="image", url="https://img.test/pic.jpg")],
    )
    plain_tweet = _make_tweet("nasa", "1002")

    mock_nitter = MagicMock()

    async def fake_fetch_user(username, limit, **kwargs):
        if "skip_plain_text" in kwargs:
            raise TypeError("unexpected keyword argument 'skip_plain_text'")
        return "http://nitter.test", [media_tweet, plain_tweet]

    mock_nitter.fetch_user = AsyncMock(side_effect=fake_fetch_user)

    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(
        side_effect=FxTwitterNotFoundError("User not found 404")
    )

    monkeypatch.setattr(
        "command_handlers.manual.safe_task_log",
        lambda *args, **kwargs: None,
    )

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    host._send_tweets_response = AsyncMock(return_value=1)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5", is_media_only=True)

    assert mock_nitter.fetch_user.call_count == 2
    host._send_tweets_response.assert_called_once()
    sent_tweets = host._send_tweets_response.call_args[0][3]
    assert len(sent_tweets) == 1
    assert sent_tweets[0].status_id == "1001"


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_empty_message(monkeypatch):
    mock_nitter = MagicMock()
    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(return_value=([], None))

    logged_tasks = []
    monkeypatch.setattr(
        "command_handlers.manual.safe_task_log",
        lambda level, title, **kwargs: logged_tasks.append({"title": title, **kwargs}),
    )

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5", is_media_only=True)

    sent_msgs = [call.args[0] for call in event.send.await_args_list]
    assert any("没有找到 @nasa 的相册媒体推文。" in msg for msg in sent_msgs)
    assert len(logged_tasks) == 1
    assert logged_tasks[0]["operation"] == "user_media"
    assert logged_tasks[0]["result_status"] == "无公开推文"


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_empty_username():
    host = DummyManualHost({"fetch_backend": "mix"}, MagicMock())
    event = MagicMock()
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "", "", is_media_only=True)

    sent_msgs = [call.args[0] for call in event.send.await_args_list]
    assert any("用法：/推图 用户名 [数量]" in msg for msg in sent_msgs)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_media_only", [False, True])
@pytest.mark.parametrize("setting", [None, False])
async def test_manual_timeline_filters_only_explicit_sensitive_marker(
    is_media_only, setting
):
    marked = _make_tweet("nasa", "1001")
    marked.possibly_sensitive = True
    safe = _make_tweet("nasa", "1002")
    safe.possibly_sensitive = False
    unknown = _make_tweet("nasa", "1003")
    config = {"fetch_backend": "fx"}
    if setting is False:
        config["basic"] = {"filter_manual_and_preview_sensitive_enabled": False}
    fx = MagicMock()
    fx.fetch_user_timeline.return_value = ([marked, safe, unknown], None)
    host = DummyManualHost(config, MagicMock(), fx)
    host._send_tweets_response = AsyncMock(return_value=3 if setting is False else 2)
    event = MagicMock(send=AsyncMock())

    await host._cmd_tweets_impl(event, "nasa", "3", is_media_only=is_media_only)

    sent = host._send_tweets_response.await_args.args[3]
    assert sent == ([marked, safe, unknown] if setting is False else [safe, unknown])


@pytest.mark.asyncio
async def test_manual_cmd_tweets_respects_global_filter_reposts_disabled():
    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(
        return_value=([_make_tweet("nasa", "1001")], None)
    )

    host = DummyManualHost(
        {"fetch_backend": "mix", "filter_reposts_enabled": False},
        MagicMock(),
        mock_fx,
    )
    event = MagicMock(send=AsyncMock(), stop_event=MagicMock())
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5")

    mock_fx.fetch_user_timeline.assert_called_once_with(
        "nasa",
        count=5,
        skip_plain_text=False,
        filter_reposts=False,
        max_pages=3,
        allow_partial_fallback=True,
    )


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_respects_global_filter_reposts_disabled():
    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock(
        return_value=("http://nitter.test", [_make_tweet("nasa", "1001")])
    )

    mock_fx = MagicMock()
    mock_fx.fetch_user_timeline = MagicMock(
        side_effect=FxTwitterNotFoundError("User not found 404")
    )

    host = DummyManualHost(
        {"fetch_backend": "mix", "filter_reposts_enabled": False},
        mock_nitter,
        mock_fx,
    )
    event = MagicMock(send=AsyncMock(), stop_event=MagicMock())
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweets_impl(event, "nasa", "5", is_media_only=True)

    mock_fx.fetch_user_timeline.assert_called_once_with(
        "nasa",
        count=5,
        skip_plain_text=True,
        filter_reposts=False,
        max_pages=3,
        allow_partial_fallback=True,
    )
    mock_nitter.fetch_user.assert_called_once_with(
        "nasa", 5, filter_reposts=False, skip_plain_text=True
    )


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_video_mode_passes_media_filter_and_force_media():
    """Verify /推图 user 5 视频 passes media_filter='video' and force_media=True."""
    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.fetch_user_timeline = MagicMock(
        return_value=([_make_tweet("nasa", "1001")], None)
    )

    host = DummyManualHost({"fetch_backend": "mix"}, MagicMock(), mock_fx)
    event = MagicMock(send=AsyncMock(), stop_event=MagicMock())
    event.plain_result.side_effect = lambda v: v

    captured_kwargs = {}

    async def fake_send_tweets(evt, usr, inst, tws, **kwargs):
        captured_kwargs.update(kwargs)
        return len(tws)

    host._send_tweets_response = fake_send_tweets

    await NitterTweetsPlugin.cmd_tweet_pic(host, event, "nasa", "5", "视频")

    mock_fx.fetch_user_timeline.assert_called_once_with(
        "nasa",
        count=5,
        skip_plain_text=True,
        filter_reposts=True,
        max_pages=3,
        allow_partial_fallback=True,
        media_filter="video",
    )
    assert captured_kwargs.get("force_media") is True


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_nitter_video_and_image_attaches_media_before_filter():
    video_item = TweetMedia(kind="video", url="https://video.twimg.com/1.mp4")
    image_item = TweetMedia(kind="image", url="https://pbs.twimg.com/1.jpg")
    raw_tweet1 = _make_tweet("nasa", "1001")
    raw_tweet2 = _make_tweet("nasa", "1002")

    async def fake_attach(tweets, *, force_all_media=False):
        for t in tweets:
            if t.status_id == "1001":
                t.media = [video_item]
            elif t.status_id == "1002":
                t.media = [image_item]
        return []

    mock_nitter = MagicMock()
    mock_nitter.fetch_user = AsyncMock(
        return_value=("http://nitter.test", [raw_tweet1, raw_tweet2])
    )

    host = DummyManualHost({"fetch_backend": "nitter"}, mock_nitter, None)
    host.media.attach_media_with_results = AsyncMock(side_effect=fake_attach)

    event = MagicMock(send=AsyncMock(), stop_event=MagicMock())
    event.plain_result.side_effect = lambda v: v

    captured_tweets = []

    async def fake_send_tweets(evt, usr, inst, tws, **kwargs):
        captured_tweets.extend(tws)
        return len(tws)

    host._send_tweets_response = fake_send_tweets

    await NitterTweetsPlugin.cmd_tweet_pic(host, event, "nasa", "5", "视频")
    host.media.attach_media_with_results.assert_awaited_with(
        [raw_tweet1, raw_tweet2], force_all_media=True
    )
    assert [t.status_id for t in captured_tweets] == ["1001"]

    captured_tweets.clear()
    host.media.attach_media_with_results.reset_mock()
    raw_tweet1.media = []
    raw_tweet2.media = []
    await NitterTweetsPlugin.cmd_tweet_pic(host, event, "nasa", "5", "图片")
    host.media.attach_media_with_results.assert_awaited_with(
        [raw_tweet1, raw_tweet2], force_all_media=False
    )
    assert [t.status_id for t in captured_tweets] == ["1002"]


# 命令委派


@pytest.mark.parametrize(
    "module,name",
    [
        (manual_query, "_cmd_tweets_impl"),
        (manual_query, "_send_tweets_response"),
        (manual_query, "_prepare_manual_tweets"),
        (manual_query, "_send_manual_tweets_with_fallback"),
        (manual_query, "_cleanup_manual_media"),
        (manual_query, "_log_ai_process_results"),
        (manual_probe, "_cmd_mirror_probe_impl"),
        (manual_probe, "_parse_mirror_probe_args"),
        (manual_probe, "_looks_like_instance"),
    ],
)
@pytest.mark.asyncio
async def test_manual_facade_forwards_every_argument(monkeypatch, module, name):
    class Host(manual.ManualCommandMixin):
        pass

    host = Host()
    method = getattr(Host, name)
    implementation = getattr(module, name)
    signature = inspect.signature(implementation)
    assert inspect.signature(method) == signature
    is_async = inspect.iscoroutinefunction(implementation)
    assert inspect.iscoroutinefunction(method) == is_async

    # 每个参数使用独立标记，漏传默认参数或调换位置都会失败。
    arguments = {key: object() for key in signature.parameters if key != "self"}
    delegate = AsyncMock() if is_async else Mock()
    monkeypatch.setattr(module, name, delegate)
    result = getattr(host, name)(**arguments)
    if is_async:
        result = await result
        delegate.assert_awaited_once()
    delegate.assert_called_once()
    assert result is delegate.return_value
    if name != "_looks_like_instance":
        arguments["self"] = host
    assert (
        signature.bind(*delegate.call_args.args, **delegate.call_args.kwargs).arguments
        == arguments
    )


def test_legacy_sender_helper_is_reexported():
    assert manual._send_manual_with_result is manual_query._send_manual_with_result


# 发送间隔与原文显示


class _Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def test_resolve_show_original_defaults_true():
    assert resolve_show_original_when_translated(_Cfg()) is True
    assert (
        resolve_show_original_when_translated(
            _Cfg({"show_original_when_translated": False})
        )
        is False
    )
    assert (
        resolve_show_original_when_translated(
            _Cfg({"ai_translation": {"show_original_when_translated": False}})
        )
        is False
    )


def test_resolve_hide_uses_manual_policy():
    assert resolve_hide_original_when_translated(_Cfg()) is False
    assert (
        resolve_hide_original_when_translated(
            _Cfg({"show_original_when_translated": False})
        )
        is True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("show_original", [True, False])
async def test_manual_global_hide_original_passed(show_original):

    class Host(ManualCommandMixin):
        def __init__(self):
            self.config = _Cfg({"show_original_when_translated": show_original})
            self.sender = MagicMock()
            self.sender.should_merge_for_event = MagicMock(return_value=False)
            self.sender.send = AsyncMock(return_value=True)
            self.media = MagicMock()
            self.media.cleanup_after_send = MagicMock()

        async def _prepare_manual_tweets(self, *args, **kwargs):
            return []

    host = Host()
    tweets = [_make_tweet("u", str(i)) for i in range(1, 4)]
    for tweet in tweets:
        tweet.translation = "你好"
    event = MagicMock()
    event.unified_msg_origin = "telegram:GroupMessage:1"
    assert (
        await host._send_tweets_response(event, "u", "https://nitter.example", tweets)
        == 3
    )
    assert host.sender.send.await_count == 3
    for call in host.sender.send.await_args_list:
        assert call.kwargs["hide_original_when_translated"] is (not show_original)


@pytest.mark.asyncio
async def test_manual_merged_records_progress_before_media_cleanup():
    progress: list[int] = []

    class Host(ManualCommandMixin):
        def __init__(self):
            self.config = _Cfg()
            self.sender = MagicMock()
            self.sender.should_merge_for_event = MagicMock(return_value=True)

            async def send(_event, _username, _instance, tweets, **kwargs):
                kwargs["on_sent_progress"](len(tweets))
                return True

            self.sender.send = AsyncMock(side_effect=send)
            self.media = MagicMock()

            def cleanup(_tweets):
                assert progress == [2]

            self.media.cleanup_after_send = MagicMock(side_effect=cleanup)

        async def _prepare_manual_tweets(self, *args, **kwargs):
            return []

    host = Host()
    tweets = [
        SimpleNamespace(
            text=f"t{i}",
            link=f"https://x.com/u/status/{i}",
            published="",
            media=[],
            translation="",
            media_warnings=[],
            ai_warnings=[],
        )
        for i in range(1, 3)
    ]
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:1"

    sent = await host._send_tweets_response(
        event,
        "u",
        "https://nitter.example",
        tweets,
        on_sent_progress=progress.append,
    )

    assert sent == 2
    assert progress == [2]
    host.media.cleanup_after_send.assert_called_once_with(tweets)


@pytest.mark.asyncio
async def test_manual_plain_fallback_sends_only_unconfirmed_suffix():
    class Host(ManualCommandMixin):
        def __init__(self):
            self.sender = MagicMock()
            self.sender.renderer = MagicMock()
            self.sender.renderer.format_plain = MagicMock(return_value="fallback")

            async def send(_event, _username, _instance, _tweets, **kwargs):
                kwargs["on_sent_progress"](2)
                return False

            self.sender.send = AsyncMock(side_effect=send)

    host = Host()
    tweets = [
        SimpleNamespace(
            status_id=str(i),
            text=f"t{i}",
            link=f"https://x.com/u/status/{i}",
            published="",
            media=[],
            translation="",
            media_warnings=[],
            ai_warnings=[],
        )
        for i in range(1, 5)
    ]
    event = MagicMock()
    event.send = AsyncMock()
    progress: list[int] = []

    accepted = await host._send_manual_tweets_with_fallback(
        event,
        "u",
        "https://nitter.example",
        tweets,
        notices=["notice"],
        header_text="header",
        tweet_start_index=1,
        on_sent_progress=progress.append,
    )

    assert accepted is True
    assert progress == [2, 4]
    call = host.sender.renderer.format_plain.call_args
    assert [tweet.status_id for tweet in call.args[2]] == ["3", "4"]
    assert call.kwargs["start_index"] == 3
    assert call.kwargs["notices"] == []
    assert call.kwargs["header_text"] == ""


@pytest.mark.asyncio
async def test_manual_sequential_returns_confirmed_prefix_on_send_failure():

    class Host(ManualCommandMixin):
        def __init__(self):
            self.config = _Cfg()
            self.sender = MagicMock()
            self.sender.should_merge_for_event = MagicMock(return_value=False)
            self.media = MagicMock()
            self.media.cleanup_after_send = MagicMock()
            self.calls = 0

        async def _prepare_manual_tweets(self, *args, **kwargs):
            return []

        async def _send_manual_tweets_with_fallback(self, *args, **kwargs):
            self.calls += 1
            return self.calls == 1

    host = Host()
    tweets = [
        SimpleNamespace(
            text=f"t{i}",
            link=f"https://x.com/u/status/{i}",
            published="",
            media=[],
            translation="",
            media_warnings=[],
            ai_warnings=[],
        )
        for i in range(1, 3)
    ]
    event = MagicMock()
    event.unified_msg_origin = "telegram:GroupMessage:1"

    assert (
        await host._send_tweets_response(event, "u", "https://nitter.example", tweets)
        == 1
    )
    assert host.media.cleanup_after_send.call_count == 2


@pytest.mark.asyncio
async def test_manual_none_send_result_remains_legacy_success():

    class Host(ManualCommandMixin):
        def __init__(self):
            self.config = _Cfg()
            self.sender = MagicMock()
            self.sender.should_merge_for_event = MagicMock(return_value=False)
            self.media = MagicMock()
            self.media.cleanup_after_send = MagicMock()

        async def _prepare_manual_tweets(self, *args, **kwargs):
            return []

        async def _send_manual_tweets_with_fallback(self, *args, **kwargs):
            # Pre-reservation overrides returned None on success.
            return None

    host = Host()
    tweet = SimpleNamespace(
        text="hi",
        link="https://x.com/u/status/1",
        published="",
        media=[],
        translation="",
        media_warnings=[],
        ai_warnings=[],
    )
    event = MagicMock()
    event.unified_msg_origin = "telegram:GroupMessage:1"
    assert (
        await host._send_tweets_response(event, "u", "https://nitter.example", [tweet])
        == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "with_media,expected", [(False, "成功（已恢复）"), (True, "部分送达")]
)
async def test_manual_final_status_after_plain_recovery(
    monkeypatch, with_media, expected
):
    from delivery import TweetSender
    from shared import TweetItem, TweetMedia
    from shared.delivery_trace import take_delivery_trace, trace_delivery_task
    from shared.observability import safe_task_log

    log = MagicMock()
    monkeypatch.setattr("shared.observability.logger", log)
    host = ManualCommandMixin()
    host.sender = TweetSender({})
    host.sender._send_with_current_media_flags = AsyncMock(return_value=False)
    event = MagicMock()
    event.send = AsyncMock()
    tweet = TweetItem(
        text="hello",
        published="",
        link="https://x.com/u/status/1",
        media=[TweetMedia(kind="image", url="pic")] if with_media else [],
    )

    @trace_delivery_task
    async def run():
        assert await host._send_manual_tweets_with_fallback(event, "u", "", [tweet])
        safe_task_log(
            "info",
            "手动查询",
            result_status="成功",
            delivery_trace=take_delivery_trace(),
        )

    await run()
    event.send.assert_awaited_once()
    text = (log.warning if with_media else log.info).call_args.args[0]
    assert f"执行状态: {expected}" in text
    assert "纯文本补发" in text and "发送失败" not in text
