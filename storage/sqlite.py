"""SQLite storage backend for Nitter Tweets plugin."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar

try:
    from ..shared import (
        DEFAULT_GROUP_ID,
        LEGACY_GLOBAL_GROUP_ID,
        TweetItem,
        normalize_seen_account_key,
        normalize_stable_group_id,
        safe_log,
    )
    from .records import PushHistoryGroupSummary, PushHistoryRecord, history_author
    from .seen import SEEN_LIMIT_PER_USER
    from .sqlite_groups import SQLiteGroupsMixin
    from .sqlite_history import SQLiteHistoryMixin
    from .sqlite_schedule import SQLiteScheduleMixin
    from .sqlite_schema import (
        PUSH_HISTORY_V6_COLUMN_ADD_STATEMENTS,
        SCAN_ANCHOR_LIMIT,
        SCHEMA_VERSION,
        SQLITE_TABLE_NAMES,
        SQLiteSchemaMixin,
    )
    from .sqlite_seen import ORPHAN_SEEN_RETENTION_DAYS, SQLiteSeenMixin
    from .sqlite_serde import SQLiteSerdeMixin
except ImportError:
    from shared import (
        DEFAULT_GROUP_ID,
        LEGACY_GLOBAL_GROUP_ID,
        TweetItem,
        normalize_seen_account_key,
        normalize_stable_group_id,
        safe_log,
    )
    from storage.records import (
        PushHistoryGroupSummary,
        PushHistoryRecord,
        history_author,
    )
    from storage.seen import SEEN_LIMIT_PER_USER
    from storage.sqlite_groups import SQLiteGroupsMixin
    from storage.sqlite_history import SQLiteHistoryMixin
    from storage.sqlite_schedule import SQLiteScheduleMixin
    from storage.sqlite_schema import (
        PUSH_HISTORY_V6_COLUMN_ADD_STATEMENTS,
        SCAN_ANCHOR_LIMIT,
        SCHEMA_VERSION,
        SQLITE_TABLE_NAMES,
        SQLiteSchemaMixin,
    )
    from storage.sqlite_seen import ORPHAN_SEEN_RETENTION_DAYS, SQLiteSeenMixin
    from storage.sqlite_serde import SQLiteSerdeMixin

# 保留拆分前可从 storage.sqlite 导入的项目符号。
__all__ = [
    "DEFAULT_GROUP_ID",
    "LEGACY_GLOBAL_GROUP_ID",
    "ORPHAN_SEEN_RETENTION_DAYS",
    "PUSH_HISTORY_V6_COLUMN_ADD_STATEMENTS",
    "PushHistoryGroupSummary",
    "PushHistoryRecord",
    "SCAN_ANCHOR_LIMIT",
    "SCHEMA_VERSION",
    "SEEN_LIMIT_PER_USER",
    "SQLITE_TABLE_NAMES",
    "SQLiteScheduleMixin",
    "SQLiteSchemaMixin",
    "SQLiteSerdeMixin",
    "SQLiteStorage",
    "TweetItem",
    "history_author",
    "normalize_seen_account_key",
    "normalize_stable_group_id",
    "safe_log",
    "wait_for_sqlite",
]

_T = TypeVar("_T")


async def wait_for_sqlite(operation: Coroutine[Any, Any, _T]) -> _T:
    """Keep the worker alive until its transaction settles, even on repeated cancellation."""
    work = asyncio.create_task(operation)
    cancelled = None
    while not work.done():
        try:
            # Cancelling wait() never cancels the task it is watching.
            await asyncio.wait({work})
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        raise cancelled from work.exception()
    return work.result()


def _locked_sqlite_method(method, *, write: bool):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._transaction() if write else self._conn_lock:
            return method(self, *args, **kwargs)

    return wrapper


class SQLiteStorage(
    SQLiteSchemaMixin,
    SQLiteSerdeMixin,
    SQLiteScheduleMixin,
    SQLiteGroupsMixin,
    SQLiteSeenMixin,
    SQLiteHistoryMixin,
):
    """SQLite storage backend."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        self._conn_lock = threading.RLock()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Only the owner of BEGIN may commit or roll back the connection."""
        with self._conn_lock:
            conn = self.conn
            assert conn is not None
            if conn.in_transaction:
                yield conn
                return

            # sqlite3 does not implicitly begin a transaction for SELECT or DDL.
            with conn:
                conn.execute("BEGIN")
                yield conn

    async def connect(self) -> None:
        """打开数据库连接并初始化表结构."""
        async with self._lock:
            if self.conn is not None:
                return

            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                str(self.db_path),
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.create_function(
                "history_author", 1, history_author, deterministic=True
            )
            self.conn = connection
            try:
                await wait_for_sqlite(asyncio.to_thread(self._init_schema))
            except BaseException:
                # Schema checks/migrations can fail before the first usable
                # connection is established.  Drop the failed handle so a
                # later lifecycle retry opens a fresh connection instead of
                # treating the half-initialized one as healthy.
                with self._conn_lock:
                    if self.conn is connection:
                        try:
                            connection.close()
                        finally:
                            self.conn = None
                raise

    def close(self) -> None:
        """关闭数据库连接."""
        with self._conn_lock:
            if self.conn:
                self.conn.close()
                self.conn = None

    def set_meta(self, key: str, value: str) -> None:
        """设置 meta 键值."""
        assert self.conn is not None
        self.conn.execute(
            """
            INSERT INTO meta (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, int(time.time())),
        )

    def get_meta(self, key: str) -> str | None:
        """获取 meta 键值."""
        assert self.conn is not None
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?",
            (key,),
        ).fetchone()
        return row[0] if row else None

    # 复合写操作在外层事务中直接调用未包装的方法。
    _record_push_history_unlocked = SQLiteHistoryMixin.record_push_history
    _record_source_success_unlocked = SQLiteScheduleMixin.record_source_success
    _mark_schedule_tweets_unlocked = SQLiteScheduleMixin.mark_schedule_tweets


_READ_METHODS = (
    "get_meta",
    "get_group_users",
    "get_group_targets",
    "get_all_groups",
    "get_seen_ids",
    "count_seen_tweets_by_group",
    "get_group_seen_map",
    "get_group_handled_seen_map",
    "get_group_scan_watermarks",
    "get_pending_baselines",
    "get_push_pauses",
    "get_schedule_sources",
    "get_schedule_tweet_states",
    "get_source_recovery_ids",
    "get_prepare_retries",
    "get_schedule_deliveries",
    "get_push_history",
    "count_push_history",
    "get_push_history_group_summaries",
    "get_push_history_record",
)
_WRITE_METHODS = (
    "set_meta",
    "upsert_group",
    "apply_baseline_reset",
    "set_group_users",
    "set_group_targets",
    "add_seen_ids",
    "put_group_seen_map",
    "set_push_pause",
    "reset_push_baselines",
    "record_source_success",
    "expire_source_baseline",
    "mark_schedule_tweets",
    "record_prepare_retry",
    "begin_schedule_delivery",
    "recover_schedule_deliveries",
    "settle_schedule_delivery",
    "set_scan_watermark",
    "put_scan_baseline",
    "clear_seen_tweets",
    "delete_group_runtime_data",
    "record_push_history",
    "cleanup_orphan_seen_tweets",
    "_migrate_global_group_to_default",
    "migrate_kv_seen_data",
    "sync_config_groups",
)

for _method_name in (*_READ_METHODS, *_WRITE_METHODS):
    setattr(
        SQLiteStorage,
        _method_name,
        _locked_sqlite_method(
            getattr(SQLiteStorage, _method_name), write=_method_name in _WRITE_METHODS
        ),
    )
