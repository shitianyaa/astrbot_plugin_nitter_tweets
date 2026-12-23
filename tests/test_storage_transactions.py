from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scheduler.config import SchedulerConfigReader
from storage import SQLiteStorage, StorageAdapter
from storage.sqlite import SCHEMA_VERSION


@pytest.fixture
def db(tmp_path):
    with closing(SQLiteStorage(tmp_path / "state.db")) as storage:
        asyncio.run(storage.connect())
        yield storage


@pytest.fixture
def adapter(db, monkeypatch):
    monkeypatch.setattr(StorageAdapter, "_init_sqlite", lambda self: db)
    owner = SimpleNamespace(get_kv_data=AsyncMock(return_value={}))
    return StorageAdapter(owner, {}, None)


def _groups(user="alice", target="1"):
    group = {
        "group_id": "default",
        "name": user,
        "enabled": True,
        "watch_users": [user],
        "push_targets": [f"telegram:FriendMessage:{target}"],
    }
    return SchedulerConfigReader({"tweet_groups": [group]}, None).schedule_groups(False)


def _snapshot(db):
    with closing(sqlite3.connect(db.db_path)) as reader:
        return {
            table: reader.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in (
                "groups",
                "group_users",
                "group_targets",
                "meta",
                "scan_watermarks",
                "seen_tweets",
                "schedule_tweets",
            )
        }


@pytest.mark.parametrize(
    ("table", "condition"),
    [
        ("group_users", "NEW.username = 'bob'"),
        ("group_targets", "NEW.target_umo = 'telegram:FriendMessage:2'"),
        ("meta", "NEW.key = 'config_groups_fingerprint'"),
    ],
)
def test_config_sync_rolls_back_all_changes_and_retries(db, table, condition):
    db.sync_config_groups(_groups())
    fingerprint = db.get_meta("config_groups_fingerprint")
    db.put_scan_baseline("default", "alice", ["101"])
    db.put_scan_baseline("global", "legacy", ["102"])
    db.set_push_pause("global", True, [])
    db.set_meta("push_switch", "0")
    with db.conn:
        db.conn.execute("INSERT INTO seen_tweets VALUES ('other', 'old', '1', 1, 0)")
        db.conn.execute(
            "INSERT INTO scan_watermarks VALUES ('other', 'old', 1, '[]', 1)"
        )
        db.conn.execute(
            "INSERT INTO schedule_tweets (group_id, status_id, username, state) "
            "VALUES ('default', '103', 'alice', 'retry')"
        )
    before = _snapshot(db)
    db.conn.execute(f"""
        CREATE TEMP TRIGGER fail_sync BEFORE INSERT ON {table}
        WHEN {condition} BEGIN SELECT RAISE(ABORT, 'sync failed'); END
    """)
    updated = _groups("bob", "2")
    with pytest.raises(sqlite3.IntegrityError, match="sync failed"):
        db.sync_config_groups(updated)
    assert not db.conn.in_transaction
    assert _snapshot(db) == before

    db.conn.execute("DROP TRIGGER fail_sync")
    statements = []
    db.conn.set_trace_callback(statements.append)
    db.sync_config_groups(updated)
    db.conn.set_trace_callback(None)
    assert [
        s.split()[0]
        for s in statements
        if s.startswith(("BEGIN", "COMMIT", "ROLLBACK"))
    ] == ["BEGIN", "COMMIT"]
    assert db.get_all_groups()[0]["name"] == "bob"
    assert db.get_group_users("default") == ["bob"]
    assert db.get_group_targets("default") == ["telegram:FriendMessage:2"]
    assert db.get_meta("config_groups_fingerprint") != fingerprint
    assert db.get_meta("push_switch") is None
    assert db.get_push_pauses() == (False, {"default"})
    assert db.get_pending_baselines("default") == {"alice", "legacy"}
    assert db.get_schedule_tweet_states("default", ["103"]) == {
        "103": "recovery_skipped"
    }
    assert db.get_group_seen_map("other") == {}
    assert db.get_group_scan_watermarks("other") == {}


def test_reads_leave_caller_transaction_open_even_on_error(db):
    db.conn.execute("BEGIN")
    db.conn.execute("INSERT INTO meta VALUES ('pending', 'value', 1)")
    assert db.get_meta("pending") == "value"
    assert db.count_seen_tweets_by_group() == {}
    assert db.get_push_pauses() == (False, set())
    assert db.get_group_seen_map("g") == {}
    assert db.count_push_history() == 0
    with pytest.raises(ValueError):
        db.get_push_history_record("invalid")
    assert db.conn.in_transaction
    assert db.get_meta("pending") == "value"
    db.conn.rollback()
    assert db.get_meta("pending") is None


def test_seen_count_waits_for_other_thread_transaction(db):
    started = threading.Event()

    def count():
        started.set()
        return db.count_seen_tweets_by_group()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db._conn_lock:
            db.conn.execute("INSERT INTO seen_tweets VALUES ('g', 'alice', '1', 1, 0)")
            result = pool.submit(count)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                result.result(timeout=0.1)
            db.conn.rollback()
        assert result.result(timeout=5) == {}


def test_nested_writes_leave_transaction_to_caller(db):
    db.conn.execute("BEGIN")
    db.migrate_kv_seen_data({"g": {"alice": ["100"]}})
    db.put_scan_baseline("g", "bob", ["101"])
    db.set_push_pause("g", True, [])
    assert db.conn.in_transaction
    assert db.get_group_seen_map("g") == {"alice": ["100"], "bob": ["101"]}
    db.conn.rollback()
    assert db.get_meta("kv_seen_migrated_at") is None
    assert db.get_group_seen_map("g") == {}
    assert db.get_group_scan_watermarks("g") == {}
    assert db.get_push_pauses() == (False, set())


@pytest.mark.asyncio
async def test_group_seen_map_rolls_back_previous_accounts(db, adapter):
    db.add_seen_ids("g", "alice", ["100"], handled=True)
    db.conn.execute("""
        CREATE TEMP TRIGGER fail_seen BEFORE INSERT ON seen_tweets
        WHEN NEW.username = 'bob' BEGIN SELECT RAISE(ABORT, 'seen failed'); END
    """)
    batch = {"alice": ["102", "101"], "empty": [], "bob": ["103"]}
    with pytest.raises(sqlite3.IntegrityError, match="seen failed"):
        await adapter.put_group_seen_map("g", batch)
    assert not db.conn.in_transaction
    assert db.get_group_seen_map("g") == {"alice": ["100"]}
    db.conn.execute("DROP TRIGGER fail_seen")
    await adapter.put_group_seen_map("g", batch)
    assert db.get_group_seen_map("g") == {
        "alice": ["102", "101", "100"],
        "bob": ["103"],
    }
    assert db.get_group_handled_seen_map("g") == {"alice": ["100"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_alias", [False, True])
async def test_failed_sync_keeps_previous_alias(
    adapter, db, initial_alias, monkeypatch
):
    adapter._legacy_global_aliases_default = initial_alias
    groups = [] if initial_alias else _groups()

    def fail_sync(groups):
        raise sqlite3.OperationalError("sync failed")

    with monkeypatch.context() as patch:
        patch.setattr(db, "sync_config_groups", fail_sync)
        with pytest.raises(sqlite3.OperationalError, match="sync failed"):
            await adapter.migrate_and_sync(groups)
    assert adapter._legacy_global_aliases_default is initial_alias
    await adapter.migrate_and_sync(groups)
    assert adapter._legacy_global_aliases_default is not initial_alias


async def _cancel_during_write(db, monkeypatch, operation, method, fail):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    write = getattr(db, method)

    def block_write(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        if fail:
            raise sqlite3.OperationalError("write failed")
        return write(*args, **kwargs)

    monkeypatch.setattr(db, method, block_write)
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(started.wait(), 5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await asyncio.wait_for(task, 5)
    if fail:
        assert isinstance(cancelled.value.__cause__, sqlite3.OperationalError)
    assert not db.conn.in_transaction


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_cancel_waits_for_baseline_commit_or_rollback(
    db, adapter, monkeypatch, fail
):
    operation = adapter.put_scan_baseline("g", "alice", ["101"])
    await _cancel_during_write(
        db, monkeypatch, operation, "_set_scan_watermark_unlocked", fail
    )
    snapshot = _snapshot(db)
    assert [row[2] for row in snapshot["seen_tweets"]] == ([] if fail else ["101"])
    assert [row[3] for row in snapshot["scan_watermarks"]] == (
        [] if fail else ['["101"]']
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_cancelled_sync_publishes_only_committed_alias(
    db, adapter, monkeypatch, fail
):
    db.add_seen_ids("global", "alice", ["101"])
    operation = adapter.migrate_and_sync(_groups())
    await _cancel_during_write(db, monkeypatch, operation, "set_meta", fail)
    assert adapter._legacy_global_aliases_default is not fail
    assert db.count_seen_tweets_by_group() == {("global" if fail else "default"): 1}
    assert await adapter.get_seen_ids("global", "alice") == ["101"]


@pytest.mark.parametrize("existing", [None, "new"])
def test_global_reset_marker_moves_without_reconsuming_or_overwriting(db, existing):
    db.set_meta("group_baseline_reset:global", "old")
    if existing:
        db.set_meta("group_baseline_reset:default", existing)
    db.put_scan_baseline("global", "alice", ["101"])
    groups = _groups()
    groups[0].baseline_reset_token = existing or "old"
    db.sync_config_groups(groups)
    assert db.get_meta("group_baseline_reset:global") is None
    assert db.get_meta("group_baseline_reset:default") == (existing or "old")
    assert db.get_group_scan_watermarks("default") == {"alice": ["101"]}


@pytest.mark.asyncio
async def test_v9_failure_restores_old_table_and_can_reopen(tmp_path, monkeypatch):
    path = tmp_path / "v8.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT, updated_at INTEGER);
            INSERT INTO meta VALUES ('schema_version', '8', 1);
            CREATE TABLE scan_watermarks (
                group_id TEXT, username TEXT, initialized INTEGER, status_id TEXT,
                updated_at INTEGER, PRIMARY KEY (group_id, username)
            );
            INSERT INTO scan_watermarks VALUES ('g', 'alice', 1, '101', 42);
        """)

    def fail_after_drop(cursor):
        assert (
            cursor.execute("SELECT status_ids FROM scan_watermarks").fetchone()[0]
            == '["101"]'
        )
        raise sqlite3.OperationalError("backfill failed")

    with closing(SQLiteStorage(path)) as storage:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "_backfill_scan_watermarks", fail_after_drop)
            with pytest.raises(sqlite3.OperationalError, match="backfill failed"):
                await storage.connect()
        assert storage.conn is None
        with closing(sqlite3.connect(path)) as reader:
            assert reader.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone() == ("8",)
            assert (
                reader.execute(
                    "SELECT name FROM sqlite_master WHERE name = 'scan_watermarks_v8'"
                ).fetchone()
                is None
            )
            assert reader.execute(
                "SELECT status_id, updated_at FROM scan_watermarks"
            ).fetchall() == [("101", 42)]
        await storage.connect()
        assert storage.get_meta("schema_version") == str(SCHEMA_VERSION)
        assert storage.get_group_scan_watermarks("g") == {"alice": ["101"]}
