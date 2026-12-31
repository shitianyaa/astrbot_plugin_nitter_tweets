"""WebUI 推送历史、日志与总览统计。

历史筛选按每个目标的最新送达结果汇总，与分组徽章一致。
媒体标记从历史记录中的推文读取，不依赖额外的表字段。
"""

from __future__ import annotations

import asyncio
import logging
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from quart import Quart

from plugin_api.api_history import WebAPIHistoryMixin
from plugin_api.api_logs import WebAPILogsMixin
from plugin_api.api_overview import WebAPIOverviewMixin
from shared import log_buffer
from shared.observability import safe_log, safe_task_log
from shared.utils import TweetItem, TweetMedia
from storage import SQLiteStorage, StorageAdapter
from storage.records import PushHistoryRecord, history_author

# 推送历史与重推

GROUP = "default"
USER = "nasa"
LINK = "https://x.com/nasa/status/101"


def make_tweet(with_media: bool = False) -> TweetItem:
    media = [
        TweetMedia(kind="image", url="http://nitter:8080/pic/a.jpg"),
        TweetMedia(kind="video", url="http://nitter:8080/video/b.mp4"),
    ]
    return TweetItem(
        text="hello", link=LINK, published="", media=media if with_media else []
    )


async def record_samples(storage: SQLiteStorage) -> None:
    # 推文 101:两个目标均送达成功;推文 102:唯一目标失败;推文 103:混合(一成功一失败)。
    samples = [
        ("https://x.com/nasa/status/101", "aiocqhttp:GroupMessage:1", "success", ""),
        ("https://x.com/nasa/status/101", "telegram:FriendMessage:2", "success", ""),
        ("https://x.com/nasa/status/102", "aiocqhttp:GroupMessage:1", "failed", "boom"),
        ("https://x.com/nasa/status/103", "aiocqhttp:GroupMessage:1", "success", ""),
        (
            "https://x.com/nasa/status/103",
            "telegram:FriendMessage:2",
            "failed",
            "boom2",
        ),
    ]
    for link, target, status, error in samples:
        tweet = TweetItem(text="hello", link=link, published="")
        await asyncio.to_thread(
            storage.record_push_history,
            GROUP,
            USER,
            tweet,
            target,
            "blogger",
            "",
            None,
            status,
            error,
        )


class WebHistoryFilterTest(unittest.TestCase):
    def test_status_filter_matches_group_level_delivery_status(self):
        with TemporaryDirectory() as temp_dir:
            storage = SQLiteStorage(Path(temp_dir) / "nitter_tweets.db")
            asyncio.run(self._run(storage))

    async def _run(self, storage: SQLiteStorage) -> None:
        await storage.connect()
        try:
            await record_samples(storage)

            def rows(**kwargs):
                return storage.get_push_history(GROUP, USER, 50, 0, **kwargs)

            def count(**kwargs):
                return storage.count_push_history(GROUP, USER, **kwargs)

            # 无筛选:三张分组卡,共 5 条原始目标行
            self._assert_unfiltered(rows)
            # failed:只有推文 102(全部目标失败)命中 → 1 行
            failed_rows = rows(status="failed")
            assert len(failed_rows) == 1, failed_rows
            assert failed_rows[0].delivery_status == "failed"
            assert count(status="failed") == 1
            # success:只有推文 101(全部目标成功)命中 → 2 行
            success_rows = rows(status="success")
            assert len(success_rows) == 2, success_rows
            assert all(r.delivery_status == "success" for r in success_rows)
            assert count(status="success") == 1
            # partial_failed:只有推文 103(混合结果)命中 → 2 行
            partial_rows = rows(status="partial_failed")
            assert len(partial_rows) == 2, partial_rows
            assert {r.delivery_status for r in partial_rows} == {"success", "failed"}
            assert count(status="partial_failed") == 1
            # 非法状态值按空处理(全量返回,不回退成 SQL 注入)
            assert len(rows(status="all; DROP TABLE push_history")) == 5
        finally:
            storage.close()

    def test_status_filter_uses_latest_delivery_per_target(self):
        with TemporaryDirectory() as temp_dir:
            storage = SQLiteStorage(Path(temp_dir) / "nitter_tweets.db")
            asyncio.run(self._run_latest_per_target(storage))

    async def _run_latest_per_target(self, storage: SQLiteStorage) -> None:
        await storage.connect()
        try:
            tweet = TweetItem(text="hello", link=LINK, published="")
            target = "aiocqhttp:GroupMessage:1"
            # 同一推文同一目标重推两次:先失败后成功 → 分组状态以最新一次为准(success)。
            await asyncio.to_thread(
                storage.record_push_history,
                GROUP,
                USER,
                tweet,
                target,
                "replay",
                "",
                1000,
                "failed",
                "boom",
            )
            await asyncio.to_thread(
                storage.record_push_history,
                GROUP,
                USER,
                tweet,
                target,
                "replay",
                "",
                2000,
                "success",
                "",
            )
            # success 命中该分组,返回其全部原始行(含已被最新结果覆盖语义的失败行)。
            rows = storage.get_push_history(GROUP, USER, 50, 0, status="success")
            assert len(rows) == 2, rows
            assert storage.count_push_history(GROUP, USER, status="success") == 1
            assert (
                storage.get_push_history(GROUP, USER, 50, 0, status="partial_failed")
                == []
            )
            assert storage.count_push_history(GROUP, USER, status="partial_failed") == 0
            assert storage.count_push_history(GROUP, USER, status="failed") == 0
        finally:
            storage.close()

    def _assert_unfiltered(self, rows_func) -> None:
        unfiltered = rows_func()
        # 推文 101(2)+ 推文 102(1)+ 推文 103(2)= 5 条原始目标行
        assert len(unfiltered) == 5, unfiltered
        assert sum(1 for r in unfiltered if r.delivery_status == "success") == 3
        assert sum(1 for r in unfiltered if r.delivery_status == "failed") == 2


@pytest.mark.asyncio
async def test_history_author_search_keeps_sources_and_pages(tmp_path):
    db = SQLiteStorage(tmp_path / "history.db")
    await db.connect()
    try:
        for index, key in enumerate(["list:123", "list:234", "reader", "list:456"], 1):
            author = "Sky_Lab" if index < 4 else "SkyXLab"
            tweet = TweetItem(
                text="hello",
                link=f"https://x.com/{author}/status/{index}",
                published="",
                is_retweet=key == "reader",
            )
            for target in ["a", "b"]:
                db.record_push_history(
                    GROUP, key, tweet, target, "scheduled", pushed_at=index
                )
        # 旧记录仅在推文快照中保留链接。
        db.conn.execute(
            "UPDATE push_history SET original_link = '' WHERE username='list:234'"
        )
        db.conn.execute(
            "UPDATE push_history SET original_link = 'https://host/nitter/Sky_Lab/status/1' WHERE username='list:123'"
        )
        assert db.count_push_history(GROUP, "@sKy_l", status="success") == 3
        for source in ["123", "234", "reader"]:
            assert db.count_push_history(GROUP, source) == 1
        assert db.count_push_history(GROUP, "x.com") == 0
        assert db.count_push_history(GROUP, "%") == 0
        assert db.count_push_history(GROUP, "Sky", status="failed") == 0
        for offset, source in enumerate(["reader", "list:234", "list:123"]):
            rows = db.get_push_history(
                GROUP, "@sKy_l", limit=1, offset=offset, status="success"
            )
            (item,) = WebAPIHistoryMixin._group_history_records(rows, {}, {})
            assert item["username"] == source
            assert item["author_username"] == "Sky_Lab"
            assert item["target_count"] == 2
        db.conn.execute(
            "UPDATE push_history SET original_link = 'https://x.com/i/web/status/123' WHERE username='list:123'"
        )
        assert db.count_push_history(GROUP, "@web") == 0
        assert db.count_push_history(GROUP, "123") == 1
    finally:
        db.close()


def test_web_is_a_valid_named_author():
    assert history_author("https://x.com/web/status/123") == "web"


@pytest.mark.parametrize("path", ["i/status", "i/web/status", "nitter/I/Web/STATUS"])
def test_history_anonymous_link_falls_back_to_subscription(path):
    record = _history_record(record_id=1, target="a", pushed_at=1, status="success")
    record.original_link = record.tweet.link = f"https://x.com/{path}/123"
    record.username = "list:123"
    (item,) = WebAPIHistoryMixin._group_history_records([record], {}, {})
    assert item["author_username"] == ""
    assert item["subscription_source"] == "List 123"


@pytest.mark.parametrize(
    ("raw_username", "link", "expected_type", "expected_source", "expected_author"),
    [
        (
            "q:#space",
            "https://x.com/Sky_Lab/status/123",
            "tag",
            "搜索「#space」",
            "Sky_Lab",
        ),
        (
            "q:space exploration",
            "https://x.com/i/status/123",
            "tag",
            "搜索「space exploration」",
            "",
        ),
        (
            "Q:space exploration",
            "https://x.com/Sky_Lab/status/123",
            "tag",
            "搜索「space exploration」",
            "Sky_Lab",
        ),
        ("q:   ", "https://x.com/i/status/123", "tag", "-", ""),
        ("list:123", "https://x.com/Sky_Lab/status/123", "list", "List 123", "Sky_Lab"),
        ("nasa", "https://x.com/nasa/status/123", "blogger", "@nasa", "nasa"),
    ],
)
def test_history_group_infers_legacy_tag_type_and_source_without_replay_permission(
    raw_username, link, expected_type, expected_source, expected_author
):
    record = _history_record(
        record_id=1,
        target="telegram:GroupMessage:1",
        pushed_at=100,
        status="success",
    )
    record.group_id = "retired_group"
    record.username = raw_username
    record.original_link = record.tweet.link = link

    (item,) = WebAPIHistoryMixin._group_history_records([record], {}, {})

    assert item["group_id"] == "retired_group"
    assert item["username"] == raw_username
    assert item["group_type"] == expected_type
    assert item["subscription_source"] == expected_source
    assert item["author_username"] == expected_author
    assert item["replay_target_options"] == [
        {
            "umo": "telegram:GroupMessage:1",
            "historical": True,
            "available": False,
        }
    ]


class WebHistorySerializeTest(unittest.TestCase):
    def test_serialize_has_media_matches_tweet(self):
        for with_media in (True, False):
            with self.subTest(with_media=with_media):
                record = PushHistoryRecord(
                    id=1,
                    group_id=GROUP,
                    username=USER,
                    status_id="101",
                    original_link="",
                    target_umo="aiocqhttp:GroupMessage:1",
                    source="blogger",
                    instance="",
                    pushed_at=0,
                    tweet=make_tweet(with_media=with_media),
                )
                item = WebAPIHistoryMixin._serialize_history_record(
                    record, {GROUP: "默认分组"}, "blogger"
                )
                self.assertIs(item["has_media"], with_media)


class _FakeReplayScheduler:
    def __init__(self):
        self.batch_calls = []
        self.single_calls = []

    async def replay_push_history_batch(self, record_ids, targets_by_group):
        self.batch_calls.append((list(record_ids), targets_by_group))
        return {
            "success": True,
            "error": "",
            "triggered": len(record_ids),
            "groups": [],
            "skipped": [],
        }

    async def replay_push_history(self, record_id, target_umos):
        self.single_calls.append((record_id, list(target_umos)))
        return {
            "success": True,
            "error": "",
            "record_id": record_id,
            "success_targets": 1,
            "total_targets": 1,
        }


class WebHistoryReplayRouteTest(unittest.TestCase):
    """replay_history 的 record_ids 批量分支与 record_id 单条回归。"""

    def _api(self):
        from plugin_api.api import NitterWebAPI

        plugin = types.SimpleNamespace()
        api = NitterWebAPI(plugin)
        plugin.scheduler = _FakeReplayScheduler()
        return api

    def test_record_ids_route_to_batch_with_sanitized_inputs(self):
        api = self._api()
        result = asyncio.run(
            api.replay_history(
                {
                    "record_ids": [5, "7", "bad", 0, 5, True, 12.7],
                    "targets_by_group": {
                        "g1": ["tg:GroupMessage:1", "", "tg:GroupMessage:1"],
                        "": ["skip-me"],
                        "g2": "not-a-list",
                    },
                }
            )
        )
        assert result["success"] is True
        assert result["triggered"] == 2
        # True 会被 int() 转成 1、12.7 截断成 12：两者都必须丢弃。
        assert api.scheduler.batch_calls == [([5, 7], {"g1": ["tg:GroupMessage:1"]})]
        assert api.scheduler.single_calls == []

    def test_explicit_empty_target_group_is_preserved(self):
        api = self._api()
        result = asyncio.run(
            api.replay_history({"record_ids": [5], "targets_by_group": {"g1": []}})
        )
        assert result["success"] is True
        # 显式空选择保留为空列表（runner 侧按「未选择推送目标」跳过），
        # 与「未传该组时回退全部目标」区分开。
        assert api.scheduler.batch_calls == [([5], {"g1": []})]

    def test_record_ids_without_valid_entries_is_rejected(self):
        api = self._api()
        result = asyncio.run(api.replay_history({"record_ids": ["bad", 0]}))
        assert result["success"] is False
        assert api.scheduler.batch_calls == []

    def test_batch_error_payload_is_passed_through(self):
        api = self._api()
        api.scheduler.batch_calls.clear()

        async def failing_batch(record_ids, targets_by_group):
            return {
                "success": False,
                "error": "已有批量重推正在进行，请稍后再试",
                "skipped": [{"record_id": "1", "reason": "未找到推送记录"}],
            }

        api.scheduler.replay_push_history_batch = failing_batch
        result = asyncio.run(api.replay_history({"record_ids": [1]}))
        assert result["success"] is False
        assert result["error"] == "已有批量重推正在进行，请稍后再试"
        assert result["skipped"] == [{"record_id": "1", "reason": "未找到推送记录"}]

    def test_single_record_path_still_routes_to_replay_push_history(self):
        api = self._api()
        result = asyncio.run(
            api.replay_history({"record_id": 3, "target_umos": ["tg:GroupMessage:1"]})
        )
        assert result["success"] is True
        assert api.scheduler.single_calls == [(3, ["tg:GroupMessage:1"])]
        assert api.scheduler.batch_calls == []


@pytest.mark.parametrize(
    ("limit", "status"),
    [(20, ""), (50, ""), (100, ""), (150, ""), (150, "partial_failed")],
)
def test_history_page_size_through_route_and_sqlite(limit, status):
    """Keep page sizes, grouping and lookahead intact through the real query path."""
    from plugin_api.api import NitterWebAPI

    async def run():
        sqlite = SQLiteStorage(Path(":memory:"))
        await sqlite.connect()
        try:
            targets = ["aiocqhttp:GroupMessage:1", "telegram:GroupMessage:2"]
            for index in range(180):
                tweet = TweetItem(
                    text=f"history fixture {index}",
                    link=f"https://x.com/nasa/status/{1000 + index}",
                    published="",
                )
                for target_index, target in enumerate(targets):
                    delivery_status = "failed" if status and target_index else "success"
                    sqlite.record_push_history(
                        GROUP,
                        USER,
                        tweet,
                        target,
                        "scheduled",
                        pushed_at=1_700_000_000 + index,
                        delivery_status=delivery_status,
                    )
            # Supply only the fixture database, without initializing plugin data paths.
            adapter = StorageAdapter.__new__(StorageAdapter)
            adapter.sqlite = sqlite
            adapter._legacy_global_aliases_default = False
            group = types.SimpleNamespace(
                group_id=GROUP, name="默认分组", group_type="blogger", targets=targets
            )
            reader = types.SimpleNamespace(
                schedule_groups=lambda **kwargs: [group],
                schedule_group=lambda group_id, **kwargs: (
                    group if group_id == GROUP else None
                ),
            )
            api = NitterWebAPI(
                types.SimpleNamespace(
                    scheduler=types.SimpleNamespace(
                        storage=adapter, config_reader=reader
                    )
                )
            )
            app = Quart(__name__)
            offsets = []
            status_ids = []
            offset = 0
            while True:
                offsets.append(offset)
                async with app.test_request_context(
                    "/web/history",
                    query_string={
                        "group_id": GROUP,
                        "username": USER,
                        "status": status,
                        "limit": str(limit),
                        "offset": str(offset),
                    },
                ):
                    response = await api.handle_history()
                    data = await response.get_json()
                assert data["success"] is True, data
                assert data["limit"] == limit
                assert data["offset"] == offset
                assert data["page"] == offset // limit + 1
                assert data["total_count"] == 180
                assert data["total_pages"] == (180 + limit - 1) // limit
                assert len(data["records"]) == min(limit, 180 - offset)
                assert data["has_prev"] is (offset > 0)
                assert data["prev_offset"] == max(0, offset - limit)
                has_next = offset + limit < 180
                assert data["has_next"] is has_next
                assert data["next_offset"] == (offset + limit if has_next else offset)
                for record in data["records"]:
                    assert record["target_count"] == 2
                    assert set(record["target_umos"]) == set(targets)
                    assert record["delivery_status"] == (status or "success")
                    status_ids.append(record["status_id"])
                if not has_next:
                    break
                offset = data["next_offset"]
            assert offsets == list(range(0, 180, limit))
            assert status_ids == [str(1000 + index) for index in reversed(range(180))]
        finally:
            sqlite.close()

    asyncio.run(run())


def _history_record(
    *, record_id: int, target: str, pushed_at: int, status: str, error: str = ""
):
    return PushHistoryRecord(
        id=record_id,
        group_id="default",
        username="nasa",
        status_id="123",
        original_link="https://x.com/nasa/status/123",
        target_umo=target,
        source="scheduled",
        instance="https://nitter.example",
        pushed_at=pushed_at,
        tweet=make_tweet(),
        delivery_status=status,
        delivery_error=error,
    )


def test_history_group_uses_latest_delivery_status_per_target():
    records = [
        _history_record(
            record_id=3,
            target="telegram:FriendMessage:1",
            pushed_at=200,
            status="success",
        ),
        _history_record(
            record_id=2,
            target="telegram:FriendMessage:1",
            pushed_at=100,
            status="partial_failed",
            error="old media failure",
        ),
    ]

    grouped = WebAPIHistoryMixin._group_history_records(records, {}, {})

    assert grouped[0]["delivery_status"] == "success"
    assert grouped[0]["delivery_error"] == ""


def test_history_group_keeps_partial_status_when_error_text_is_empty():
    records = [
        _history_record(
            record_id=1,
            target="lark:GroupMessage:1",
            pushed_at=100,
            status="partial_failed",
            error="",
        )
    ]

    grouped = WebAPIHistoryMixin._group_history_records(records, {}, {})

    assert grouped[0]["delivery_status"] == "partial_failed"
    assert grouped[0]["delivery_error"] == ""


def test_history_group_exposes_failed_status_and_error():
    record = _history_record(
        record_id=1,
        target="qq:GroupMessage:1",
        pushed_at=100,
        status="failed",
        error="消息内容违规",
    )

    grouped = WebAPIHistoryMixin._group_history_records([record], {}, {})

    assert grouped[0]["delivery_status"] == "failed"
    assert grouped[0]["delivery_error"] == "消息内容违规"


# 日志接口与脱敏


class _LogsAPI(WebAPILogsMixin):
    """最小宿主替身：只提供 mixin 依赖的 _ok。"""

    @staticmethod
    def _ok(**payload):
        return {"success": True, "error": "", **payload}


def build_logs(after_seq: int = 0):
    return asyncio.run(_LogsAPI().build_logs(after_seq))


class TestLogsAPI:
    @pytest.fixture(autouse=True)
    def _reset_buffer(self):
        log_buffer.clear()
        yield
        log_buffer.clear()

    def test_build_logs_can_read_debug_without_including_main(self):
        log_buffer.append("info", ["summary"])
        log_buffer.append("debug", ["process"])
        payload = asyncio.run(_LogsAPI().build_logs(level="debug"))
        assert payload["level"] == "debug"
        assert payload["max_entries"] == log_buffer.MAX_DEBUG_ENTRIES
        assert [e["lines"] for e in payload["entries"]] == [["process"]]
        invalid = asyncio.run(_LogsAPI().build_logs(level="invalid"))
        assert invalid["level"] == "main"
        assert [e["lines"] for e in invalid["entries"]] == [["summary"]]

    def test_handle_logs_forwards_channel_and_cursor(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from plugin_api.api import NitterWebAPI

        api = object.__new__(NitterWebAPI)
        captured = {}

        async def build(after_seq, level):
            captured.update(after_seq=after_seq, level=level)
            return {"success": True}

        async def response(action):
            return await action()

        api.build_logs = build
        api._json_response = response
        request = SimpleNamespace(args={"after_seq": "7", "level": "debug"})
        with patch("plugin_api.api.request", request):
            asyncio.run(api.handle_logs())
        assert captured == {"after_seq": 7, "level": "debug"}

    def test_build_logs_returns_empty_entries_when_buffer_is_empty(self):
        payload = build_logs()
        assert payload["success"] is True
        assert payload["entries"] == []
        assert payload["max_entries"] == log_buffer.MAX_ENTRIES

    def test_build_logs_exposes_appended_entries(self):
        log_buffer.append(logging.INFO, ["任务开始"])
        log_buffer.append(logging.WARNING, ["实例超时"])

        payload = build_logs()
        assert [e["level"] for e in payload["entries"]] == ["info", "warning"]
        assert payload["entries"][0]["lines"] == ["任务开始"]
        assert [e["seq"] for e in payload["entries"]] == [1, 2]

    def test_build_logs_after_seq_only_returns_new_entries(self):
        log_buffer.append(logging.INFO, ["one"])
        log_buffer.append(logging.INFO, ["two"])
        log_buffer.append(logging.INFO, ["three"])

        payload = build_logs(2)
        assert [e["lines"][0] for e in payload["entries"]] == ["three"]

    def test_safe_log_writes_sanitized_single_line(self):
        safe_log(
            logging.INFO, "media_transport", status="ok", unexpected_secret="hunter2"
        )

        entries = log_buffer.snapshot()
        assert len(entries) == 1
        assert entries[0]["level"] == "info"
        line = entries[0]["lines"][0]
        assert line.startswith("[NitterTweets] event=media_transport")
        assert "status=ok" in line
        assert "unexpected_secret" not in line
        assert "hunter2" not in line

    def test_safe_task_log_writes_multiline_block(self):
        safe_task_log(
            logging.INFO,
            "定时检查",
            group_name="测试分组",
            group_id="g1",
            tweet_count=2,
            sent_count=2,
        )

        entry = log_buffer.snapshot()[0]
        assert entry["level"] == "info"
        assert entry["lines"][0] == "[NitterTweets] 定时检查"
        joined = "\n".join(entry["lines"])
        assert "分组名称: 测试分组 (g1)" in joined
        assert "推文统计" in joined

    def test_safe_task_log_redacts_instance_path(self):
        safe_task_log(
            logging.WARNING,
            "定时检查",
            instance="http://nitter.internal:8080/secret-path",
        )

        joined = "\n".join(log_buffer.snapshot()[0]["lines"])
        assert "secret-path" not in joined

    def test_safe_log_accepts_level_name_strings_including_aliases(self):
        """字符串级别与别名归一：运行时模块禁 import logging，调用方传名字串。

        "warn" 归一为 warning；未知名字与宿主侧一致降级为 info，缓冲与宿主
        不允许出现两个不同的级别。
        """
        safe_log("warning", "media_transport", status="ok")
        safe_log("warn", "media_transport", status="ok")
        safe_log("totally-unknown-level", "media_transport", status="ok")

        entries = log_buffer.snapshot()
        assert [e["level"] for e in entries] == ["warning", "warning", "info"]

    def test_emit_integer_critical_reaches_buffer_and_host_consistently(
        self, monkeypatch
    ):
        """整数 50 归一为 critical：缓冲与宿主派发用同一级别名。"""
        from unittest.mock import MagicMock

        from shared.observability import _emit

        mock_logger = MagicMock()
        monkeypatch.setattr("shared.observability.logger", mock_logger)

        _emit(50, " catastrophic ")

        entries = log_buffer.snapshot()
        assert [e["level"] for e in entries] == ["critical"]
        # 宿主要真收到 critical：曾因 _emit 缺 critical 分支而降级成 info，
        # 缓冲与宿主级别对不上
        assert mock_logger.critical.call_count == 1
        assert not mock_logger.info.called

    def test_build_logs_exposes_next_seq_for_cursor_invalidation(self):
        """接口得吐 next_seq：插件重启后 seq 从 1 重数，前端靠它判定游标失效。"""
        log_buffer.clear()
        log_buffer.append(logging.INFO, ["one"])
        log_buffer.append(logging.INFO, ["two"])

        payload = build_logs(0)

        assert payload["next_seq"] == 3
        assert payload["max_entries"] == log_buffer.MAX_ENTRIES
        # 游标追平服务端序号时仍然可用，不该被当成失效
        assert build_logs(2)["entries"] == []
        assert log_buffer.next_seq() == 3

    def test_build_logs_exposes_stable_session_id(self):
        """接口得吐进程级会话标识：插件重启后 seq 从 1 重数，客户端靠它判失效。

        只靠 next_seq 判不出来——重启后若已刷出比旧游标更多的条数，
        next_seq 会大于游标，看起来完全正常，旧游标以下的日志永远拿不到。
        """
        first = build_logs(0)["session_id"]
        second = build_logs(0)["session_id"]

        assert first
        assert first == second
        assert first == log_buffer.session_id()


# 总览统计


class _OverviewAPI(WebAPIOverviewMixin):
    """最小宿主替身：只提供 mixin 依赖的 _ok 与 storage。"""

    def __init__(self, storage=None):
        self.storage = storage

    @staticmethod
    def _ok(**payload):
        return {"success": True, "error": "", **payload}


class _Storage:
    def __init__(self, total: int, success: int, *, boom: bool = False):
        self._total = total
        self._success = success
        self._boom = boom
        self.calls: list[tuple[str, str, str]] = []

    async def count_push_history(self, group_id="", username="", status=""):
        self.calls.append((group_id, username, status))
        if self._boom:
            raise RuntimeError("db locked")
        return self._success if status == "success" else self._total


def push_stats(storage):
    return asyncio.run(_OverviewAPI(storage)._push_stats_snapshot())


def test_push_stats_computes_success_rate():
    storage = _Storage(total=200, success=150)
    assert push_stats(storage) == {"total": 200, "success": 150, "success_rate": 0.75}
    # 两次查询都必须是全量口径（空 group_id / username）
    assert storage.calls == [("", "", ""), ("", "", "success")]


def test_push_stats_rate_is_none_when_no_records():
    stats = push_stats(_Storage(total=0, success=0))
    assert stats == {"total": 0, "success": 0, "success_rate": None}


def test_push_stats_returns_none_on_storage_failure():
    assert push_stats(_Storage(total=1, success=1, boom=True)) is None


class _Scheduler:
    def __init__(self, last_check_at=None):
        self.is_running = True
        self.schedule_enabled = True
        self.last_check_at = last_check_at
        self.config_reader = _ConfigReader()


class _ConfigReader:
    @staticmethod
    def parse_target_blocked_users():
        return type("Blocked", (), {"blocked_users": {}})()


def _make_overview_api(scheduler, storage=None, config=None):
    """构造只够 build_overview 跑通的最小宿主替身。"""

    class _PluginStub:
        class nitter:
            instances: list[str] = []

        class media:
            @staticmethod
            def cache_stats():
                raise RuntimeError("unused")

    class _API(_OverviewAPI):
        def __init__(self):
            self.scheduler = scheduler
            self.storage = storage or _Storage(0, 0)
            self.config = config if config is not None else {}
            self.plugin = _PluginStub()

        def _schedule_groups(self):
            return []

        def _configured_instances(self):
            return []

        async def _maintenance_snapshot(self):
            return {"cache": None, "seen": {"total": 0, "by_group": {}}}

        def _terminology(self):
            return {}

        def _config_summary(self, *args, **kwargs):
            return {}

        def _overview_attention_items(self, *args, **kwargs):
            return []

    return _API()


def test_scheduler_state_exposes_last_check_at():
    """build_overview 把调度器的 last_check_at 透传到 scheduler 段。"""
    payload = asyncio.run(
        _make_overview_api(_Scheduler(last_check_at=1792888220.0)).build_overview()
    )
    assert payload["scheduler"]["last_check_at"] == 1792888220.0
    assert payload["push_stats"] == {"total": 0, "success": 0, "success_rate": None}


def test_push_control_snapshot_failure_keeps_overview_available():
    class BrokenControl(_Scheduler):
        async def push_control_snapshot(self):
            raise OSError("storage busy")

    payload = asyncio.run(_make_overview_api(BrokenControl()).build_overview())
    assert payload["success"]
    assert payload["scheduler"]["push_control"] is None
    assert payload["counts"]["groups"] == 0


def test_scheduler_state_last_check_at_defaults_to_none():
    class _BareScheduler:
        is_running = False
        schedule_enabled = False
        config_reader = _ConfigReader()
        # 刻意不定义 last_check_at：老调度器实例也必须能正常出总览

    payload = asyncio.run(_make_overview_api(_BareScheduler()).build_overview())
    assert payload["scheduler"]["last_check_at"] is None
