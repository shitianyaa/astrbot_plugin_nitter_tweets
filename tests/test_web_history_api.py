"""『web/history』状态筛选与『has_media』序列化测试。

覆盖:
1. 存储层 status 筛选 —— 基于「每目标最新送达结果」的分组级语义:
   success=全部目标成功,failed=全部目标失败,partial_failed=存在失败/部分失败但不全是失败
   (与 _group_history_records 徽章一致,含同一目标重推的去重场景)。
2. 序列化层 has_media —— 来自记录 tweet 的 media 数组,零 schema 依赖。
"""

from __future__ import annotations

import asyncio
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from quart import Quart

from plugin_api.api_history import WebAPIHistoryMixin
from shared.utils import TweetItem, TweetMedia
from storage import SQLiteStorage, StorageAdapter
from storage.records import PushHistoryRecord, history_author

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
        for index, key in enumerate(["list:123", "q:#space", "reader", "list:456"], 1):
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
            "UPDATE push_history SET original_link = '' WHERE username='q:#space'"
        )
        db.conn.execute(
            "UPDATE push_history SET original_link = 'https://host/nitter/Sky_Lab/status/1' WHERE username='list:123'"
        )
        assert db.count_push_history(GROUP, "@sKy_l", status="success") == 3
        for source in ["123", "#space", "reader"]:
            assert db.count_push_history(GROUP, source) == 1
        assert db.count_push_history(GROUP, "x.com") == 0
        assert db.count_push_history(GROUP, "%") == 0
        assert db.count_push_history(GROUP, "Sky", status="failed") == 0
        for offset, source in enumerate(["reader", "q:#space", "list:123"]):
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


def test_history_group_exposes_tag_type_for_query_display():
    record = _history_record(
        record_id=1,
        target="telegram:FriendMessage:1",
        pushed_at=100,
        status="success",
    )
    record.username = "q:#Space"

    grouped = WebAPIHistoryMixin._group_history_records(
        [record],
        {},
        {"default": types.SimpleNamespace(targets=[], group_type="tag")},
    )

    assert grouped[0]["group_type"] == "tag"
