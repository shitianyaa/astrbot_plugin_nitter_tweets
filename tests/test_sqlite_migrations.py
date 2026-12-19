from __future__ import annotations

import asyncio
import sqlite3
import types
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from shared.utils import TweetItem
from storage import SQLiteStorage
from storage.seen import SeenStore


class SQLiteMigrationTest(unittest.IsolatedAsyncioTestCase):
    def test_sensitive_marker_roundtrip_and_legacy_json(self):
        for marker in (True, False, None):
            with self.subTest(marker=marker):
                tweet = TweetItem(
                    "post",
                    "https://x.com/user/status/123",
                    "",
                    possibly_sensitive=marker,
                )
                restored = SQLiteStorage._deserialize_tweet(
                    SQLiteStorage._serialize_tweet(tweet)
                )
                self.assertIs(restored.possibly_sensitive, marker)
        for payload in (
            "{}",
            '{"possibly_sensitive": "true"}',
            '{"possibly_sensitive": 1}',
        ):
            self.assertIsNone(
                SQLiteStorage._deserialize_tweet(payload).possibly_sensitive
            )

    async def test_v11_delivery_migration_preserves_inflight_submission(self):
        temp_dir = self.enterContext(TemporaryDirectory())
        path = Path(temp_dir) / "state.db"
        storage = SQLiteStorage(path)
        await storage.connect()
        tweet = TweetItem("post", "https://x.com/NASA/status/101", "")
        storage.begin_schedule_delivery("g", "target", [("NASA", "", tweet)])
        storage.close()
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("ALTER TABLE schedule_delivery DROP COLUMN history_id")
            conn.execute("UPDATE meta SET value = '11' WHERE key = 'schema_version'")
            conn.commit()
        await storage.connect()
        self.addCleanup(storage.close)
        self.assertEqual(storage.get_meta("schema_version"), "12")
        self.assertEqual(storage.recover_schedule_deliveries(), {"g": 1})
        rows = storage.get_push_history(group_id="g")
        self.assertEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [("101", "uncertain")],
        )

    async def test_retry_receipts_update_one_scheduled_history_record(self):
        temp_dir = self.enterContext(TemporaryDirectory())
        storage = SQLiteStorage(Path(temp_dir) / "state.db")
        await storage.connect()
        self.addCleanup(storage.close)
        tweet = TweetItem("post", "https://x.com/NASA/status/101", "")
        items = [("NASA", "", tweet)]
        storage.begin_schedule_delivery("g", "target", items)
        storage.settle_schedule_delivery(
            "g", "target", [("101", "failed", "rejected", True)]
        )
        history_id = storage.get_push_history(group_id="g")[0].id
        storage.begin_schedule_delivery("g", "target", items)
        storage.settle_schedule_delivery(
            "g", "target", [("101", "partial_failed", "media omitted", True)]
        )
        storage.settle_schedule_delivery(
            "g", "target", [("101", "partial_failed", "media omitted", True)]
        )
        rows = storage.get_push_history(group_id="g")
        self.assertEqual(
            [(row.id, row.delivery_status, row.delivery_error) for row in rows],
            [(history_id, "partial_failed", "media omitted")],
        )
        storage.begin_schedule_delivery("g", "target", items)
        storage.recover_schedule_deliveries()
        rows = storage.get_push_history(group_id="g")
        self.assertEqual(
            [(row.id, row.delivery_status) for row in rows], [(history_id, "uncertain")]
        )

    async def test_unsettled_platform_intent_becomes_uncertain_once(self):
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.db"
            storage = SQLiteStorage(path)
            await storage.connect()
            tweet = TweetItem("post", "https://x.com/NASA/status/101", "")
            target = "telegram:FriendMessage:1"
            storage.begin_schedule_delivery("g", target, [("NASA", "", tweet)])
            storage.close()

            restored = SQLiteStorage(path)
            await restored.connect()
            try:
                restored.recover_schedule_deliveries()
                restored.recover_schedule_deliveries()
                self.assertEqual(
                    restored.get_schedule_deliveries("g", target, ["101"]), {"101"}
                )
                rows = restored.get_push_history(group_id="g")
                self.assertEqual(
                    [(row.status_id, row.delivery_status) for row in rows],
                    [("101", "uncertain")],
                )
            finally:
                restored.close()

    async def test_scheduled_receipts_and_history_roll_back_together(self):
        temp_dir = self.enterContext(TemporaryDirectory())
        storage = SQLiteStorage(Path(temp_dir) / "state.db")
        await storage.connect()
        self.addCleanup(storage.close)
        ids = ("101", "102")
        storage.begin_schedule_delivery(
            "g",
            "target",
            [
                (
                    "NASA",
                    "",
                    TweetItem("post", f"https://x.com/NASA/status/{sid}", ""),
                )
                for sid in ids
            ],
        )
        write_history = storage._record_push_history_unlocked

        def fail_second(*args, **kwargs):
            if args[2].status_id == ids[1]:
                raise sqlite3.OperationalError("disk full")
            return write_history(*args, **kwargs)

        with patch.object(
            storage, "_record_push_history_unlocked", side_effect=fail_second
        ):
            with self.assertRaises(sqlite3.OperationalError):
                storage.settle_schedule_delivery(
                    "g", "target", [(sid, "success", "", True) for sid in ids]
                )
        self.assertFalse(storage.get_push_history(group_id="g"))
        storage.recover_schedule_deliveries()
        self.assertCountEqual(
            [
                (row.status_id, row.delivery_status)
                for row in storage.get_push_history(group_id="g")
            ],
            [(sid, "uncertain") for sid in ids],
        )

    async def test_v10_migration_keeps_legacy_seen_scoped_and_preserves_handled_ids(
        self,
    ):
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "state.db"
            connection = sqlite3.connect(db_path)
            try:
                connection.executescript("""
                    CREATE TABLE meta (
                        key TEXT PRIMARY KEY, value TEXT NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    INSERT INTO meta VALUES ('schema_version', '9', 1);
                    CREATE TABLE seen_tweets (
                        group_id TEXT NOT NULL, username TEXT NOT NULL,
                        status_id TEXT NOT NULL, seen_at INTEGER NOT NULL,
                        PRIMARY KEY (group_id, username, status_id)
                    );
                    INSERT INTO seen_tweets VALUES ('g', 'list:12345', '100', 1);
                """)
            finally:
                connection.close()
            storage = SQLiteStorage(db_path)
            await storage.connect()
            try:
                self.assertEqual(storage.get_meta("schema_version"), "12")
                self.assertEqual(storage.get_seen_ids("g", "list:12345"), ["100"])
                self.assertEqual(storage.get_group_handled_seen_map("g"), {})
                storage.add_seen_ids("g", "list:12345", ["305"], handled=True)
                # Baseline rewrites preserve real handling evidence and the
                # newest-first ordering, without promoting the other seed IDs.
                storage.put_scan_baseline("g", "list:12345", ["306", "305"])
                storage.close()
                await storage.connect()
                self.assertEqual(
                    storage.get_seen_ids("g", "list:12345"), ["306", "305", "100"]
                )
                self.assertEqual(
                    storage.get_group_handled_seen_map("g"), {"list:12345": ["305"]}
                )
                self.assertEqual(storage.get_group_handled_seen_map("other"), {})
                storage.clear_seen_tweets("g")
                self.assertEqual(storage.get_group_handled_seen_map("g"), {})
            finally:
                storage.close()

    async def test_scan_baseline_rolls_back_seen_if_watermark_write_fails(self):
        with TemporaryDirectory() as temp_dir:
            storage = SQLiteStorage(Path(temp_dir) / "state.db")
            await storage.connect()
            try:
                storage.put_scan_baseline("g", "list:12345", ["100"])
                with patch.object(
                    storage,
                    "_set_scan_watermark_unlocked",
                    side_effect=OSError("watermark unavailable"),
                ):
                    with self.assertRaisesRegex(OSError, "watermark unavailable"):
                        storage.put_scan_baseline("g", "list:12345", ["101"])
                self.assertEqual(storage.get_seen_ids("g", "list:12345"), ["100"])
                self.assertEqual(
                    storage.get_group_scan_watermarks("g"), {"list:12345": ["100"]}
                )
            finally:
                storage.close()

    async def test_legacy_tag_seen_key_survives_kv_normalization(self):
        class Owner:
            async def get_kv_data(self, key, default):
                if key == "nitter_seen_status_ids":
                    return {"groups": {"tags": {"q:#Foo": ["101"]}}}
                return default

        grouped = await SeenStore(Owner()).get_grouped_seen_map()

        self.assertEqual(grouped.groups, {"tags": {"q:#foo": ["101"]}})

    async def test_global_group_migration_keeps_push_history_visible(self):
        with TemporaryDirectory() as temp_dir:
            storage = SQLiteStorage(Path(temp_dir) / "nitter_tweets.db")
            await storage.connect()
            try:
                tweet = TweetItem(
                    text="hello",
                    link="https://x.com/nasa/status/101",
                    published="",
                )
                await asyncio.to_thread(
                    storage.record_push_history,
                    "global",
                    "nasa",
                    tweet,
                    "telegram:FriendMessage:1",
                    "scheduled",
                    "https://nitter.example",
                )
                group = types.SimpleNamespace(
                    group_id="default",
                    name="默认分组",
                    enabled=True,
                    check_on_startup=False,
                    interval_check_enabled=True,
                    check_interval_minutes=30,
                    daily_check_enabled=False,
                    daily_check_times=[],
                    scheduled_fetch_limit=20,
                    send_target_interval=0.0,
                    send_user_interval=0.0,
                    notify_no_updates=False,
                    aliases=[],
                    account_keys=["nasa"],
                    users=["nasa"],
                    targets=["telegram:FriendMessage:1"],
                )

                await asyncio.to_thread(storage.sync_config_groups, [group])
                default_history = await asyncio.to_thread(
                    storage.get_push_history, "default", "", 10, 0
                )
                legacy_count = await asyncio.to_thread(
                    storage.count_push_history, "global"
                )
            finally:
                storage.close()

            self.assertEqual([item.status_id for item in default_history], ["101"])
            self.assertEqual(legacy_count, 0)

    async def test_global_group_migration_preserves_handled_on_seen_collisions(self):
        from scheduler.config import SchedulerConfigReader

        with TemporaryDirectory() as temp_dir:
            storage = SQLiteStorage(Path(temp_dir) / "state.db")
            await storage.connect()
            try:
                storage.add_seen_ids("default", "nasa", ["120", "121"])
                storage.add_seen_ids("default", "nasa", ["122"], handled=True)
                storage.add_seen_ids("default", "other", ["120"])
                storage.add_seen_ids("global", "nasa", ["120", "123"], handled=True)
                storage.add_seen_ids("global", "nasa", ["121", "122"])
                storage.record_source_success("default", "nasa", 300, 240)
                storage.record_source_success("global", "nasa", 500, 100)
                reader = SchedulerConfigReader(
                    {
                        "tweet_groups": [
                            {"group_id": "default", "watch_users": ["nasa"]}
                        ]
                    },
                    None,
                )

                storage.sync_config_groups(reader.schedule_groups())

                self.assertEqual(storage.get_group_seen_map("global"), {})
                self.assertEqual(storage.get_schedule_sources("global"), {})
                self.assertEqual(
                    storage.get_schedule_sources("default"), {"nasa": (500, 240)}
                )
                self.assertEqual(
                    set(storage.get_seen_ids("default", "nasa")),
                    {"120", "121", "122", "123"},
                )
                handled = storage.get_group_handled_seen_map("default")
                self.assertEqual(set(handled), {"nasa"})
                self.assertEqual(set(handled["nasa"]), {"120", "122", "123"})
            finally:
                storage.close()

    async def test_retired_switch_consumed_once_without_changing_pauses(self):
        from scheduler.config import SchedulerConfigReader

        with TemporaryDirectory() as temp_dir:
            db = SQLiteStorage(Path(temp_dir) / "state.db")
            await db.connect()
            groups = SchedulerConfigReader(
                {
                    "tweet_groups": [
                        {"group_id": "g", "enabled": True, "watch_users": ["nasa"]}
                    ]
                },
                None,
            ).schedule_groups(False)
            try:
                db.sync_config_groups(groups)
                db.set_push_pause("", True, [])
                db.set_push_pause("g", True, [])
                db.add_seen_ids("g", "nasa", ["100"])
                for switch, expected in (("1", set()), ("0", {"nasa"}), (None, set())):
                    db.set_scan_watermark("g", "nasa", ["100"])
                    if switch is not None:
                        db.set_meta("push_switch", switch)
                    db.sync_config_groups(groups)
                    self.assertEqual(db.get_pending_baselines("g"), expected)
                    self.assertIsNone(db.get_meta("push_switch"))
                    self.assertEqual(db.get_push_pauses(), (True, {"g"}))
                    self.assertEqual(db.get_seen_ids("g", "nasa"), ["100"])
            finally:
                db.close()

    async def test_pending_baselines_survive_reopen_and_seen_backfill(self):
        from scheduler.config import SchedulerConfigReader
        from scheduler.runner_seen import SchedulerSeenMixin
        from storage import StorageAdapter
        from unittest.mock import patch, AsyncMock

        for kind, field, value, key in (
            ("blogger", "watch_users", "nasa", "nasa"),
            ("tag", "watch_queries", "#foo", "q:#foo"),
            ("list", "watch_lists", "12345", "list:12345"),
        ):
            with self.subTest(kind=kind), TemporaryDirectory() as temp_dir:
                db = SQLiteStorage(Path(temp_dir) / "state.db")
                raw = {
                    "group_id": "g",
                    "group_type": kind,
                    field: [value],
                    "enabled": True,
                }
                reader = SchedulerConfigReader({"tweet_groups": [raw]}, None)
                with patch.object(StorageAdapter, "_init_sqlite", return_value=db):
                    adapter = StorageAdapter(
                        types.SimpleNamespace(get_kv_data=AsyncMock(return_value={})),
                        {},
                        None,
                    )
                await adapter.migrate_and_sync(reader.schedule_groups(False))
                await adapter.add_seen_ids("g", key, ["100"])
                await adapter.set_scan_watermark("g", key, ["100"])
                for enabled in (False, True):
                    raw["enabled"] = enabled
                    await adapter.migrate_and_sync(reader.schedule_groups(False))
                adapter.close()
                self.assertEqual(await adapter.get_pending_baselines("g"), {key})
                db._backfill_scan_watermarks(db.conn.cursor())
                self.assertEqual(await adapter.get_pending_baselines("g"), {key})
                harness = types.SimpleNamespace(storage=adapter)
                self.assertEqual(
                    await SchedulerSeenMixin._get_scan_watermarks(
                        harness, "g", await adapter.get_group_seen_map("g")
                    ),
                    {},
                )
                adapter.close()

    async def test_v7_migration_preserves_legacy_pending_tables(self):
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "nitter_tweets.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO meta(key, value, updated_at)
                VALUES ('schema_version', '6', 1);
                CREATE TABLE pending_tweets (
                    id INTEGER PRIMARY KEY,
                    group_id TEXT NOT NULL,
                    status_id TEXT NOT NULL,
                    sent_at INTEGER
                );
                CREATE TABLE pending_media (
                    id INTEGER PRIMARY KEY,
                    pending_tweet_id INTEGER NOT NULL,
                    path TEXT NOT NULL
                );
                INSERT INTO pending_tweets(id, group_id, status_id, sent_at)
                VALUES (7, 'default', 'status-7', NULL);
                INSERT INTO pending_media(id, pending_tweet_id, path)
                VALUES (8, 7, 'cache/staged/default/7/image.jpg');
                CREATE TABLE seen_tweets (
                    group_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    status_id TEXT NOT NULL,
                    seen_at INTEGER NOT NULL,
                    PRIMARY KEY (group_id, username, status_id)
                );
                INSERT INTO seen_tweets(group_id, username, status_id, seen_at)
                VALUES
                    ('default', 'NASA', '99', 10),
                    ('default', 'NASA', '200', 11),
                    ('default', 'NASA', 'not-a-status', 12),
                    ('default', 'OpenAI', 'legacy-id', 13);
                """
            )
            connection.commit()
            connection.close()

            storage = SQLiteStorage(db_path)
            try:
                await storage.connect()
                pending_table = storage.conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'pending_tweets'"
                ).fetchone()
                media_table = storage.conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'pending_media'"
                ).fetchone()
                watermark_rows = await asyncio.to_thread(
                    storage.get_group_scan_watermarks, "default"
                )
                watermark_table = storage.conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'scan_watermarks'"
                ).fetchone()
                version = storage.get_meta("schema_version")
            finally:
                storage.close()

            self.assertIsNotNone(pending_table)
            self.assertIsNotNone(media_table)
            self.assertEqual(
                watermark_rows,
                {"NASA": ["200", "99"], "OpenAI": []},
            )
            self.assertIsNotNone(watermark_table)
            self.assertEqual(version, "12")

    async def test_tag_seen_key_is_active_subscription_for_orphan_cleanup(self):
        with TemporaryDirectory() as temp_dir:
            storage = SQLiteStorage(Path(temp_dir) / "nitter_tweets.db")
            await storage.connect()
            try:
                storage.conn.execute(
                    """
                    INSERT INTO seen_tweets(group_id, username, status_id, seen_at)
                    VALUES ('tags', 'q:#foo', '101', 1)
                    """
                )
                storage.conn.commit()
                group = types.SimpleNamespace(
                    group_id="tags",
                    name="标签",
                    enabled=True,
                    check_on_startup=False,
                    interval_check_enabled=True,
                    check_interval_minutes=30,
                    daily_check_enabled=False,
                    daily_check_times=[],
                    scheduled_fetch_limit=20,
                    send_target_interval=0.0,
                    send_user_interval=0.0,
                    notify_no_updates=False,
                    aliases=[],
                    account_keys=["q:#foo"],
                    users=[],
                    targets=[],
                )
                await asyncio.to_thread(storage.sync_config_groups, [group])
                active = await asyncio.to_thread(storage.get_group_users, "tags")
                seen = await asyncio.to_thread(storage.get_seen_ids, "tags", "q:#foo")
            finally:
                storage.close()

            self.assertEqual(active, ["q:#foo"])
            self.assertEqual(seen, ["101"])

    async def test_failed_schema_initialization_can_retry_with_fresh_connection(self):
        with TemporaryDirectory() as temp_dir:
            storage = SQLiteStorage(Path(temp_dir) / "nitter_tweets.db")
            original_init = storage._init_schema
            attempts = 0

            def fail_once():
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("simulated schema failure")
                return original_init()

            storage._init_schema = fail_once
            with self.assertRaisesRegex(RuntimeError, "simulated schema failure"):
                await storage.connect()
            self.assertIsNone(storage.conn)

            await storage.connect()
            try:
                self.assertIsNotNone(storage.conn)
                self.assertEqual(storage.get_meta("schema_version"), "12")
            finally:
                storage.close()

    async def test_v9_migration_converts_single_status_id_to_anchor_group(self):
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "nitter_tweets.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO meta(key, value, updated_at)
                VALUES ('schema_version', '8', 1);
                CREATE TABLE scan_watermarks (
                    group_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    initialized INTEGER NOT NULL DEFAULT 0,
                    status_id TEXT,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (group_id, username)
                );
                INSERT INTO scan_watermarks(
                    group_id, username, initialized, status_id, updated_at
                ) VALUES
                    ('default', 'NASA', 1, '100', 10),
                    ('default', 'OpenAI', 1, '', 11);
                """
            )
            connection.commit()
            connection.close()

            storage = SQLiteStorage(db_path)
            try:
                await storage.connect()
                columns = {
                    str(row[1])
                    for row in storage.conn.execute(
                        "PRAGMA table_info(scan_watermarks)"
                    ).fetchall()
                }
                watermarks = await asyncio.to_thread(
                    storage.get_group_scan_watermarks, "default"
                )
                version = storage.get_meta("schema_version")
            finally:
                storage.close()

            self.assertIn("status_ids", columns)
            self.assertNotIn("status_id", columns)
            self.assertEqual(
                watermarks,
                {"NASA": ["100"], "OpenAI": []},
            )
            self.assertEqual(version, "12")

    async def test_seen_count_by_group_is_read_only(self):
        with TemporaryDirectory() as tmpdir:
            storage = SQLiteStorage(Path(tmpdir) / "stats.db")
            await storage.connect()
            try:
                rows = [
                    ("default", "nasa", "101", 1000),
                    ("default", "nasa", "102", 1001),
                    ("g2", "spacex", "201", 1002),
                ]
                storage.conn.executemany(
                    "INSERT INTO seen_tweets (group_id, username, status_id, seen_at) "
                    "VALUES (?, ?, ?, ?)",
                    rows,
                )
                storage.conn.commit()

                counts = storage.count_seen_tweets_by_group()
                self.assertEqual(counts, {"default": 2, "g2": 1})

                remaining = storage.conn.execute(
                    "SELECT COUNT(*) AS count FROM seen_tweets"
                ).fetchone()
                self.assertEqual(int(remaining["count"]), 3)
            finally:
                storage.close()


if __name__ == "__main__":
    unittest.main()
