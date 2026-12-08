"""Tests for manual commands (/推文, /推图, /推文搜索, /推文搜图) and session buffers."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from command_handlers.manual import ManualCommandMixin
from main import NitterTweetsPlugin
from media_support.fxtwitter_client import (
    FxTwitterError,
    FxTwitterNotFoundError,
)
from media_support.search_session_buffer import SearchSessionStore
from shared.utils import TweetItem, TweetMedia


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
        self.search_default_limit = 5
        self.search_max_limit = 20
        self.search_cooldown_seconds = 0.0
        self.cooldown_seconds = 0.0
        self._cooldowns: dict = {}
        self._search_session_store = SearchSessionStore()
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
        "nasa", count=5, skip_plain_text=True, filter_reposts=True, max_pages=3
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
        "nasa", count=5, skip_plain_text=True, filter_reposts=True, max_pages=3
    )
    mock_nitter.fetch_user.assert_called_once_with(
        "nasa", 5, filter_reposts=True, skip_plain_text=True
    )
    assert len(logged_tasks) == 1
    assert logged_tasks[0]["operation"] == "user_media"
    assert logged_tasks[0]["source"] == "@nasa"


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
@pytest.mark.parametrize(
    "error",
    [FxTwitterNotFoundError("Search 404"), FxTwitterError("Search 503")],
    ids=["404", "503"],
)
async def test_manual_cmd_tweet_search_mix_fallback(error):
    mock_nitter = MagicMock()
    mock_nitter.search = MagicMock(
        return_value=("http://nitter.test", [_make_tweet("t", "9001")])
    )

    mock_fx = MagicMock()
    mock_fx.search_tweets = MagicMock(side_effect=error)

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.unified_msg_origin = "session:test_search_fallback"
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweet_search_impl(event, "#test 2")

    mock_fx.search_tweets.assert_called_once()
    mock_nitter.search.assert_called_once()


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
@pytest.mark.parametrize("is_media_search", [False, True])
async def test_manual_search_filters_fetched_and_cached_tweets(is_media_search):
    marked = _make_tweet("nasa", "1001")
    marked.possibly_sensitive = True
    cached_marked = _make_tweet("nasa", "1002")
    cached_marked.possibly_sensitive = True
    safe = _make_tweet("nasa", "1003")
    for tweet in (marked, cached_marked, safe):
        tweet.media = [TweetMedia(kind="image", url="https://img.test/a.jpg")]

    config = {"fetch_backend": "fx"}
    fx = MagicMock()
    fx.search_tweets.return_value = ([marked, safe], None)
    host = DummyManualHost(config, MagicMock(), fx)
    host._send_tweets_response = AsyncMock(return_value=1)
    event = MagicMock(send=AsyncMock(), unified_msg_origin="session:sensitive_search")
    query = "nasa filter:media" if is_media_search else "nasa"
    buffer = host._search_session_store.get_or_create(
        event.unified_msg_origin, host._search_query_key(query)
    )
    buffer.add_tweets([cached_marked], instance="FxTwitter")

    await host._cmd_tweet_search_impl(event, "nasa 1", is_media_search=is_media_search)

    fx.search_tweets.assert_called_once()
    assert host._send_tweets_response.await_args.args[3] == [safe]
    assert not buffer.items

    config["basic"] = {"filter_manual_and_preview_sensitive_enabled": False}
    await host._cmd_tweet_search_impl(event, "nasa 1", is_media_search=is_media_search)
    assert host._send_tweets_response.await_args.args[3] == [marked]


@pytest.mark.asyncio
async def test_manual_cmd_tweet_pic_search_passes_is_media():
    mock_nitter = MagicMock()
    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    tw = _make_tweet("pic", "7777")
    tw.media = [TweetMedia(kind="image", url="http://img.test")]
    mock_fx.search_tweets = MagicMock(return_value=([tw], None))

    host = DummyManualHost({"fetch_backend": "mix"}, mock_nitter, mock_fx)
    event = MagicMock()
    event.unified_msg_origin = "session:test_pic_search"
    event.send = AsyncMock()
    event.stop_event = MagicMock()
    event.plain_result.side_effect = lambda v: v

    await host._cmd_tweet_search_impl(event, "#art 1", is_media_search=True)

    mock_fx.search_tweets.assert_called_once()
    call_kwargs = mock_fx.search_tweets.call_args[1]
    assert call_kwargs.get("is_media") is True
    assert call_kwargs.get("feed") == "latest"


@pytest.mark.parametrize(
    ("config", "query", "sort"),
    [
        pytest.param({}, "#news 2 -top", "top", id="explicit-top"),
        pytest.param({"search_sort": "top"}, "#news 2", "top", id="inherited-top"),
        pytest.param({}, "#news 2", "latest", id="default-latest"),
        pytest.param(
            {"search_sort": "top"}, "#news 2 -last", "latest", id="explicit-last"
        ),
    ],
)
@pytest.mark.asyncio
async def test_manual_search_sort_reaches_fx(config, query, sort):
    mock_nitter = MagicMock()
    mock_fx = MagicMock()
    mock_fx.base_url = "https://api.fxtwitter.com"
    mock_fx.search_tweets.return_value = ([_make_tweet("author", "8888")], None)
    host = DummyManualHost({"fetch_backend": "mix", **config}, mock_nitter, mock_fx)
    event = MagicMock()
    event.unified_msg_origin = "session:sort-test"
    event.send = AsyncMock()
    event.plain_result.side_effect = lambda value: value

    await host._cmd_tweet_search_impl(event, query)

    mock_fx.search_tweets.assert_called_once()
    assert mock_fx.search_tweets.call_args.kwargs["feed"] == sort
    mock_nitter.search.assert_not_called()


@pytest.mark.parametrize(
    ("query", "sort"),
    [
        pytest.param("#test 2", "top", id="inherited-top"),
        pytest.param("#test 2 -last", "latest", id="explicit-last"),
    ],
)
@pytest.mark.asyncio
async def test_manual_search_sort_survives_nitter_fallback(query, sort):
    mock_nitter = MagicMock()
    mock_nitter.search.return_value = ("http://nitter.test", [_make_tweet("t", "9002")])
    mock_fx = MagicMock()
    mock_fx.search_tweets.side_effect = FxTwitterNotFoundError("Search 404 SafeSearch")
    host = DummyManualHost(
        {"fetch_backend": "mix", "search_sort": "top"}, mock_nitter, mock_fx
    )
    event = MagicMock()
    event.unified_msg_origin = "session:sort-fallback-test"
    event.send = AsyncMock()
    event.plain_result.side_effect = lambda value: value

    await host._cmd_tweet_search_impl(event, query)

    mock_fx.search_tweets.assert_called_once()
    mock_nitter.search.assert_called_once()
    assert mock_fx.search_tweets.call_args.kwargs["feed"] == sort
    assert mock_nitter.search.call_args.kwargs["sort"] == sort


@pytest.mark.asyncio
async def test_manual_search_buffer_notice_failure_preserves_reserved_tweets():
    host = DummyManualHost({"fetch_backend": "mix"}, MagicMock(), MagicMock())
    event = MagicMock()
    event.unified_msg_origin = "session:test_buffer_fail"
    event.plain_result.side_effect = lambda v: v
    event.stop_event = MagicMock()

    session_id = host._search_session_id(event)
    store = host._get_search_session_store()
    query_key = host._search_query_key("cats", "")
    buf = store.get_or_create(session_id, query_key)
    buf.add_tweets([_make_tweet("user", "1001"), _make_tweet("user", "1002")])
    assert len(buf) == 2

    event.send = AsyncMock(side_effect=RuntimeError("connection dropped"))
    host._send_tweets_response = AsyncMock()

    with pytest.raises(RuntimeError, match="connection dropped"):
        await host._cmd_tweet_search_impl(event, "cats 2")

    host._send_tweets_response.assert_not_called()
    assert len(buf) == 2
    assert [t.status_id for t in buf.take(2)] == ["1001", "1002"]


@pytest.mark.asyncio
async def test_manual_search_buffer_delivery_failure_drops_failed_tweet():
    host = DummyManualHost({"fetch_backend": "mix"}, MagicMock(), MagicMock())
    event = MagicMock()
    event.unified_msg_origin = "session:test_buffer_fail_delivery"
    event.plain_result.side_effect = lambda v: v
    event.send = AsyncMock()
    event.stop_event = MagicMock()

    session_id = host._search_session_id(event)
    store = host._get_search_session_store()
    query_key = host._search_query_key("dogs", "")
    buf = store.get_or_create(session_id, query_key)
    buf.add_tweets([_make_tweet("user", "2001"), _make_tweet("user", "2002")])

    host._send_tweets_response = AsyncMock(side_effect=RuntimeError("delivery failed"))

    with pytest.raises(RuntimeError, match="delivery failed"):
        await host._cmd_tweet_search_impl(event, "dogs 2")

    assert len(buf) == 1
    assert [t.status_id for t in buf.take(2)] == ["2002"]


@pytest.mark.asyncio
async def test_manual_search_buffer_cancelled_before_delivery_preserves_reserved_tweets():
    host = DummyManualHost({"fetch_backend": "mix"}, MagicMock(), MagicMock())
    event = MagicMock()
    event.unified_msg_origin = "session:test_buffer_cancelled"
    event.plain_result.side_effect = lambda v: v
    event.send = AsyncMock()
    event.stop_event = MagicMock()

    session_id = host._search_session_id(event)
    store = host._get_search_session_store()
    query_key = host._search_query_key("birds", "")
    buf = store.get_or_create(session_id, query_key)
    buf.add_tweets([_make_tweet("user", "3001"), _make_tweet("user", "3002")])

    host._send_tweets_response = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await host._cmd_tweet_search_impl(event, "birds 2")

    assert len(buf) == 2
    assert [t.status_id for t in buf.take(2)] == ["3001", "3002"]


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
        "nasa", count=5, skip_plain_text=False, filter_reposts=False, max_pages=3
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
        "nasa", count=5, skip_plain_text=True, filter_reposts=False, max_pages=3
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
