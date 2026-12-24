"""手动查询、搜索与热搜命令。"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from command_handlers import manual, manual_probe, manual_query, manual_search
from command_handlers.manual import ManualCommandMixin
from config.compat import (
    resolve_hide_original_when_translated,
    resolve_manual_send_interval,
    resolve_show_original_when_translated,
)
from main import NitterTweetsPlugin
from media_support.fxtwitter_client import FxTwitterError, FxTwitterNotFoundError
from media_support.search_session_buffer import (
    SearchSessionStore,
    SessionSearchBuffer,
    tweet_item_key,
)
from rendering.tweets import format_twitter_trends
from shared.utils import TweetItem, TweetMedia

# 手动查询与搜索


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
        (manual_search, "_cmd_tweet_search_impl"),
        (manual_search, "_parse_search_args"),
        (manual_search, "_cmd_tweet_trends_impl"),
        (manual_search, "_search_session_id"),
        (manual_search, "_search_query_key"),
        (manual_search, "_get_search_session_store"),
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


def test_resolve_manual_send_interval_clamp():
    assert resolve_manual_send_interval(_Cfg()) == 0.0
    assert resolve_manual_send_interval(_Cfg({"manual_send_interval": 1.5})) == 1.5
    assert (
        resolve_manual_send_interval(_Cfg({"push": {"manual_send_interval": 99}}))
        == 60.0
    )
    assert resolve_manual_send_interval(_Cfg({"manual_send_interval": -1})) == 0.0


@pytest.mark.asyncio
async def test_manual_sequential_sleeps_between_tweets(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(float(seconds))

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    class Host(ManualCommandMixin):
        def __init__(self):
            self.config = _Cfg(
                {
                    "manual_send_interval": 1.25,
                    "show_original_when_translated": True,
                }
            )
            self.sender = MagicMock()
            self.sender.should_merge_for_event = MagicMock(return_value=False)
            self.sender.send = AsyncMock(return_value=True)
            self.media = MagicMock()
            self.media.cleanup_after_send = MagicMock()
            self.translator = MagicMock()
            self.translator.attach_translations = AsyncMock(return_value=None)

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
        for i in range(1, 4)
    ]
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:1"

    await host._send_tweets_response(event, "u", "https://nitter.example", tweets)

    assert sleeps == [1.25, 1.25]
    assert host.sender.send.await_count == 3
    # hide_original forwarded (global show → False)
    for call in host.sender.send.await_args_list:
        assert call.kwargs.get("hide_original_when_translated") is False


@pytest.mark.asyncio
async def test_manual_global_hide_original_passed(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    class Host(ManualCommandMixin):
        def __init__(self):
            self.config = _Cfg({"show_original_when_translated": False})
            self.sender = MagicMock()
            self.sender.should_merge_for_event = MagicMock(return_value=False)
            self.sender.send = AsyncMock(return_value=True)
            self.media = MagicMock()
            self.media.cleanup_after_send = MagicMock()

        async def _prepare_manual_tweets(self, *args, **kwargs):
            return []

    host = Host()
    tweet = SimpleNamespace(
        text="hi",
        link="https://x.com/u/status/1",
        published="",
        media=[],
        translation="你好",
        media_warnings=[],
        ai_warnings=[],
    )
    event = MagicMock()
    event.unified_msg_origin = "telegram:GroupMessage:1"
    await host._send_tweets_response(event, "u", "https://nitter.example", [tweet])
    assert host.sender.send.await_args.kwargs["hide_original_when_translated"] is True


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
async def test_manual_sequential_returns_confirmed_prefix_on_send_failure(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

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
@pytest.mark.parametrize(
    "merged,origin,error,match",
    [
        (False, "telegram:GroupMessage:1", asyncio.CancelledError, None),
        (True, "aiocqhttp:GroupMessage:1", RuntimeError, "second chunk failed"),
    ],
    ids=["sequential-cancel", "merged-error"],
)
async def test_manual_search_keeps_only_unsent_suffix(
    monkeypatch, merged, origin, error, match
):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    tweets = [
        SimpleNamespace(
            status_id=sid,
            link=f"https://x.com/u/status/{sid}",
            text=text,
            media=[],
            translation="",
            media_warnings=[],
            ai_warnings=[],
        )
        for sid, text in [("1", "one"), ("2", "two")]
    ]

    class Host(ManualCommandMixin):
        def __init__(self):
            self.config = _Cfg()
            self.default_limit = self.search_default_limit = 2
            self.search_max_limit = 10
            self.search_cooldown_seconds = 0
            self._cooldowns = {}
            self._search_session_store = SearchSessionStore()
            self.sender = MagicMock()
            self.sender.should_merge_for_event.return_value = merged
            self.media = MagicMock()
            self.nitter = SimpleNamespace(
                search=lambda query, limit, max_pages=3, **kw: (
                    "https://nitter.example",
                    tweets,
                )
            )

        async def _prepare_manual_tweets(self, *args, **kwargs):
            return []

    async def fail_second_chunk(*args, **kwargs):
        kwargs["on_sent_progress"](1)
        raise RuntimeError("second chunk failed")

    host = Host()
    host._send_manual_tweets_with_fallback = AsyncMock(
        side_effect=fail_second_chunk if merged else [True, asyncio.CancelledError()]
    )
    event = MagicMock()
    event.unified_msg_origin = origin
    event.send = AsyncMock()
    event.plain_result.side_effect = lambda value: value

    with pytest.raises(error, match=match):
        await host._cmd_tweet_search_impl(event, "#foo 2")

    buffer = host._search_session_store.get(origin, "#foo")
    assert buffer is not None
    assert [item.status_id for item in buffer.items.values()] == ["2"]


@pytest.mark.asyncio
async def test_manual_none_send_result_remains_legacy_success(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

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


# 热搜命令


class TestFormatTwitterTrends:
    def test_empty_or_invalid_trends(self):
        assert format_twitter_trends([]) == "暂无实时 Twitter/X 热搜趋势，请稍后再试。"
        assert (
            format_twitter_trends(None) == "暂无实时 Twitter/X 热搜趋势，请稍后再试。"
        )
        assert (
            format_twitter_trends([{}]) == "暂无实时 Twitter/X 热搜趋势，请稍后再试。"
        )
        assert (
            format_twitter_trends([{"name": ""}])
            == "暂无实时 Twitter/X 热搜趋势，请稍后再试。"
        )

    def test_format_with_null_ranks_and_contexts(self):
        """Must use enumerate(trends, 1) defensively when rank is None or missing."""
        trends = [
            {
                "name": "Harry Shum Jr",
                "rank": None,
                "context": "Entertainment · Trending",
            },
            {
                "name": "George Marciniw",
                "rank": None,
                "context": "Trending in United States",
            },
            {
                "name": "SpaceX",
                "rank": None,
                "context": "",
            },
        ]
        result = format_twitter_trends(trends)

        # Header with fire icon
        assert "🔥 Twitter/X 实时趋势热搜榜" in result

        # 1-based index numbers
        assert "1. Harry Shum Jr (Entertainment · Trending)" in result
        assert "2. George Marciniw (Trending in United States)" in result
        assert "3. SpaceX" in result

        # Data source disclaimer
        assert "数据来源：FxTwitter / X" in result

    def test_format_with_intermittent_empty_items_preserves_consecutive_ranks(self):
        """Must produce consecutive 1-based ranks even if middle items are null or empty."""
        trends = [
            {"name": "Topic 1", "rank": None, "context": "Gaming"},
            {},
            {"name": ""},
            {"name": "Topic 2", "rank": None, "context": ""},
        ]
        result = format_twitter_trends(trends)
        assert "1. Topic 1 (Gaming)" in result
        assert "2. Topic 2" in result
        assert "3." not in result


class _Host(ManualCommandMixin):
    def __init__(self, cooldown_seconds: float = 0.0):
        self.cooldown_seconds = cooldown_seconds
        self._cooldowns: dict[str, float] = {}
        self.fxtwitter = MagicMock()


def _make_event(sender_id: str = "u1", group_id: str = "g1") -> MagicMock:
    event = MagicMock()
    event.stop_event = MagicMock()
    event.get_sender_id = MagicMock(return_value=sender_id)
    event.get_group_id = MagicMock(return_value=group_id)
    event.plain_result = MagicMock(side_effect=lambda text: f"MSG:{text}")
    event.send = AsyncMock()
    return event


class TestManualTrendsCommand:
    @pytest.mark.asyncio
    async def test_cmd_tweet_trends_success(self, monkeypatch):
        host = _Host(cooldown_seconds=0.0)
        sample_trends = [
            {"name": "Topic 1", "rank": None, "context": "Category A"},
            {"name": "Topic 2", "rank": None, "context": "Category B"},
        ]
        host.fxtwitter.fetch_trends = MagicMock(return_value=sample_trends)

        logged_tasks: list[dict] = []

        def mock_log_task(title, **kwargs):
            logged_tasks.append({"title": title, **kwargs})

        monkeypatch.setattr(host, "_log_manual_send_task", mock_log_task)

        event = _make_event()
        await host._cmd_tweet_trends_impl(event)

        event.stop_event.assert_called_once()
        host.fxtwitter.fetch_trends.assert_called_once()
        event.send.assert_awaited_once()

        # Check sent message
        sent_arg = event.send.await_args[0][0]
        assert "🔥 Twitter/X 实时趋势热搜榜" in sent_arg
        assert "1. Topic 1 (Category A)" in sent_arg
        assert "2. Topic 2 (Category B)" in sent_arg

        # Check audit log
        assert len(logged_tasks) == 1
        assert logged_tasks[0]["title"] == "推特热搜查询"
        assert logged_tasks[0]["operation"] == "trends"
        assert logged_tasks[0]["instance"] == "FxTwitter"
        assert logged_tasks[0]["tweet_count"] == 2
        assert logged_tasks[0]["sent_count"] == 2

    @pytest.mark.asyncio
    async def test_cmd_tweet_trends_cooldown(self):
        host = _Host(cooldown_seconds=60.0)
        host.fxtwitter.fetch_trends = MagicMock(
            return_value=[{"name": "Topic", "rank": None, "context": ""}]
        )

        event = _make_event(sender_id="spammer", group_id="g1")

        # First request passes
        await host._cmd_tweet_trends_impl(event)
        assert host.fxtwitter.fetch_trends.call_count == 1
        first_call_msg = event.send.await_args[0][0]
        assert "🔥 Twitter/X 实时趋势热搜榜" in first_call_msg

        # Second request intercepted by cooldown
        event.send.reset_mock()
        await host._cmd_tweet_trends_impl(event)

        # fetch_trends must NOT be called again
        assert host.fxtwitter.fetch_trends.call_count == 1
        event.send.assert_awaited_once()
        cooldown_msg = event.send.await_args[0][0]
        assert "请求太快啦" in cooldown_msg

    @pytest.mark.asyncio
    async def test_cmd_tweet_trends_empty_fallback(self, monkeypatch):
        host = _Host(cooldown_seconds=0.0)
        host.fxtwitter.fetch_trends = MagicMock(return_value=[])

        logged_tasks: list[dict] = []
        monkeypatch.setattr(
            host,
            "_log_manual_no_send_task",
            lambda title, **kwargs: logged_tasks.append({"title": title, **kwargs}),
        )

        event = _make_event()
        await host._cmd_tweet_trends_impl(event)

        event.stop_event.assert_called_once()
        event.send.assert_awaited_once()
        msg = event.send.await_args[0][0]
        assert "暂无数据" in msg

        assert len(logged_tasks) == 1
        assert logged_tasks[0]["status"] == "无数据"
        assert logged_tasks[0]["instance"] == "FxTwitter"
        assert logged_tasks[0]["warning"] is True

    @pytest.mark.asyncio
    async def test_cmd_tweet_trends_exception_fallback(self, monkeypatch):
        host = _Host(cooldown_seconds=0.0)
        host.fxtwitter.fetch_trends = MagicMock(
            side_effect=RuntimeError("Connection timeout")
        )

        logged_tasks: list[dict] = []
        monkeypatch.setattr(
            host,
            "_log_manual_no_send_task",
            lambda title, **kwargs: logged_tasks.append({"title": title, **kwargs}),
        )

        event = _make_event()
        # Must not raise exception to user
        await host._cmd_tweet_trends_impl(event)

        event.stop_event.assert_called_once()
        event.send.assert_awaited_once()
        msg = event.send.await_args[0][0]
        assert "失败" in msg

        assert len(logged_tasks) == 1
        assert logged_tasks[0]["status"] == "抓取失败"
        assert logged_tasks[0]["instance"] == "FxTwitter"
        assert logged_tasks[0]["error_detail"] == "Connection timeout"
        assert logged_tasks[0]["warning"] is True


class TestPluginCommandRegistration:
    def test_cmd_tweet_trends_registered_on_plugin(self):
        from main import NitterTweetsPlugin

        assert hasattr(NitterTweetsPlugin, "cmd_tweet_trends")
        cmd_fn = getattr(NitterTweetsPlugin, "cmd_tweet_trends")
        assert callable(cmd_fn)
        assert "查看 Twitter/X 实时趋势热搜榜" in (cmd_fn.__doc__ or "")


# 搜索会话缓存


def _t(sid: str, text: str = "hi") -> SimpleNamespace:
    return SimpleNamespace(
        status_id=sid, link=f"https://x.com/u/status/{sid}", text=text
    )


def test_tweet_item_key_prefers_status_id():
    assert tweet_item_key(_t("123")) == "123"
    assert (
        tweet_item_key(SimpleNamespace(status_id="", link="https://x.com/a"))
        == "https://x.com/a"
    )


def test_buffer_stores_all_and_take_preserves_order():
    buf = SessionSearchBuffer()
    added = buf.add_tweets(
        [_t("1"), _t("2"), _t("3"), _t("1")], instance="https://nitter.example"
    )
    assert added == 3
    assert len(buf) == 3
    assert buf.instance.endswith("example")
    batch = buf.take(2)
    assert [x.status_id for x in batch] == ["1", "2"]
    assert len(buf) == 1
    assert buf.take(5)[0].status_id == "3"
    assert len(buf) == 0


def test_known_ids_skip_refetch_duplicates():
    buf = SessionSearchBuffer()
    buf.add_tweets([_t("1"), _t("2")])
    buf.take(2)
    # A repeated page stays empty; a mixed page queues only new IDs.
    assert buf.add_tweets([_t("1"), _t("2")]) == 0
    assert len(buf) == 0
    assert buf.add_tweets([_t("1"), _t("2"), _t("3")]) == 1
    assert [x.status_id for x in buf.take(10)] == ["3"]


def test_store_keys_by_session_and_query():
    store = SearchSessionStore()
    a = store.get_or_create("sess-a", "#tag")
    b = store.get_or_create("sess-a", "phrase")
    c = store.get_or_create("sess-b", "#tag")
    a.add_tweets([_t("1")])
    assert len(b) == 0
    assert len(c) == 0
    assert len(store.get("sess-a", "#tag")) == 1


def test_finalize_invalid_send_count_restores_all_items():
    buf = SessionSearchBuffer()
    buf.add_tweets([_t("1"), _t("2")])
    token, reserved = buf.reserve(2)
    assert [item.status_id for item in reserved] == ["1", "2"]

    buf.finalize(token, None)

    assert [item.status_id for item in buf.take(10)] == ["1", "2"]


def test_out_of_order_reservations_restore_original_order():
    buf = SessionSearchBuffer()
    buf.add_tweets([_t("1"), _t("2"), _t("3"), _t("4")])
    first_token, first = buf.reserve(2)
    second_token, second = buf.reserve(2)
    assert [item.status_id for item in first] == ["1", "2"]
    assert [item.status_id for item in second] == ["3", "4"]

    # The second send can finish first; the queue must still be 2, 4 rather
    # than being reversed by front insertion.
    buf.finalize(second_token, 1)
    buf.finalize(first_token, 1)

    assert [item.status_id for item in buf.take(10)] == ["2", "4"]


def test_prepopulated_items_get_stable_fetch_order_for_rollback():
    buf = SessionSearchBuffer(items={"1": _t("1"), "2": _t("2"), "3": _t("3")})
    token, reserved = buf.reserve(2)
    assert [item.status_id for item in reserved] == ["1", "2"]
    buf.finalize(token, 1)
    assert [item.status_id for item in buf.take(10)] == ["2", "3"]


def test_known_id_pruning_keeps_ids_in_active_reservations():
    buf = SessionSearchBuffer()
    buf.add_tweets([_t(str(i)) for i in range(100)])
    token, reserved = buf.reserve(1)
    reserved_id = reserved[0].status_id
    buf.add_tweets([_t(f"new-{i}") for i in range(100)])

    # A refetch of the reserved item must not be accepted as a duplicate copy
    # while the first reservation is still in flight.
    assert buf.add_tweets([_t(reserved_id)]) == 0
    buf.rollback(token)


def test_finalize_drops_failed_items_and_restores_unsent_suffix():
    buf = SessionSearchBuffer()
    buf.add_tweets([_t("1"), _t("2"), _t("3")])
    token, reserved = buf.reserve(3)
    assert [item.status_id for item in reserved] == ["1", "2", "3"]

    # 1 sent, 1 failed (tweet "2"), 1 unsent (tweet "3")
    buf.finalize(token, sent_count=1, failed_count=1)

    # Tweet "2" should be dropped; "3" should be restored
    remaining = buf.take(10)
    assert [item.status_id for item in remaining] == ["3"]
    # Tweet "2" must remain in known_ids to prevent re-fetching/re-adding
    assert "2" in buf.known_ids
    assert buf.add_tweets([_t("2")]) == 0


def test_rollback_drops_failed_items_and_restores_unsent_suffix():
    buf = SessionSearchBuffer()
    buf.add_tweets([_t("1"), _t("2"), _t("3")])
    token, reserved = buf.reserve(3)
    assert [item.status_id for item in reserved] == ["1", "2", "3"]

    # Aborted send with first item failed
    buf.rollback(token, failed_count=1)

    # Tweet "1" should be dropped; "2" and "3" should be restored
    remaining = buf.take(10)
    assert [item.status_id for item in remaining] == ["2", "3"]
    # Tweet "1" must remain in known_ids
    assert "1" in buf.known_ids
    assert buf.add_tweets([_t("1")]) == 0
