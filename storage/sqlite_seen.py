"""已见推文、扫描水位与旧 KV 数据迁移。"""

from __future__ import annotations

import json
import time

from astrbot.api import logger

try:
    from ..shared import normalize_seen_account_key
    from ..shared.group_ids import normalize_stable_group_id
    from ..shared.observability import safe_log
    from .seen import SEEN_LIMIT_PER_USER
except ImportError:
    from shared import normalize_seen_account_key
    from shared.group_ids import normalize_stable_group_id
    from shared.observability import safe_log
    from storage.seen import SEEN_LIMIT_PER_USER


ORPHAN_SEEN_RETENTION_DAYS = 30


class SQLiteSeenMixin:
    """已见记录和扫描水位由 SQLiteStorage 统一加锁和管理事务。"""

    def get_seen_ids(self, group_id: str, username: str) -> list[str]:
        """获取指定分组和用户的已见推文 ID 列表."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        normalized_username = normalize_seen_account_key(username)

        if not normalized_username:
            return []

        rows = self.conn.execute(
            """
            SELECT status_id FROM seen_tweets
            WHERE group_id = ? AND username = ?
            ORDER BY seen_at DESC, rowid DESC
            LIMIT ?
            """,
            (normalized_group_id, normalized_username, SEEN_LIMIT_PER_USER),
        ).fetchall()

        return [row[0] for row in rows]

    def _add_seen_ids_unlocked(
        self,
        group_id: str,
        username: str,
        status_ids: list[str],
        *,
        handled: bool = False,
    ) -> None:
        """添加已见推文 ID（批量）."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        normalized_username = normalize_seen_account_key(username)

        if not normalized_username or not status_ids:
            return

        now = int(time.time())
        if handled:
            self._mark_schedule_tweets_unlocked(
                normalized_group_id, normalized_username, status_ids, "handled"
            )

        # 批量插入或更新时间戳（REPLACE = DELETE + INSERT）。输入列表是
        # newest-first，因此反向写入，让同秒记录按 rowid DESC 读取时仍
        # 保持原顺序，同时保证后续调用写入的新 ID 不会被限额清理误删。
        # 基线和配额跳过也复用此入口，重写时保留已有 handled 标记。
        self.conn.executemany(
            """
            REPLACE INTO seen_tweets (group_id, username, status_id, seen_at, handled)
            VALUES (?, ?, ?, ?, MAX(?, COALESCE(
                (SELECT handled FROM seen_tweets
                 WHERE group_id = ? AND username = ? AND status_id = ?), 0)))
            """,
            [
                (
                    normalized_group_id,
                    normalized_username,
                    sid,
                    now,
                    int(handled),
                    normalized_group_id,
                    normalized_username,
                    sid,
                )
                for sid in reversed(status_ids)
                if sid
            ],
        )

        # 清理超过限制的旧记录
        self.conn.execute(
            """
            DELETE FROM seen_tweets
            WHERE group_id = ? AND username = ?
              AND rowid NOT IN (
                  SELECT rowid FROM seen_tweets
                  WHERE group_id = ? AND username = ?
                  ORDER BY seen_at DESC, rowid DESC
                  LIMIT ?
              )
            """,
            (
                normalized_group_id,
                normalized_username,
                normalized_group_id,
                normalized_username,
                SEEN_LIMIT_PER_USER,
            ),
        )

    def get_group_handled_seen_map(self, group_id: str) -> dict[str, list[str]]:
        """Return only seen IDs that reached a terminal processing outcome."""
        assert self.conn is not None
        rows = self.conn.execute(
            "SELECT username, status_id FROM seen_tweets "
            "WHERE group_id = ? AND handled = 1",
            (normalize_stable_group_id(group_id),),
        ).fetchall()
        handled_map: dict[str, list[str]] = {}
        for row in rows:
            handled_map.setdefault(str(row[0]), []).append(str(row[1]))
        return handled_map

    def get_group_seen_map(self, group_id: str) -> dict[str, list[str]]:
        """获取指定分组的所有用户 seen map."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)

        rows = self.conn.execute(
            """
            SELECT username, status_id FROM seen_tweets
            WHERE group_id = ?
            ORDER BY username, seen_at DESC, rowid DESC
            """,
            (normalized_group_id,),
        ).fetchall()

        seen_map: dict[str, list[str]] = {}
        for row in rows:
            username = row[0]
            status_id = row[1]
            if username not in seen_map:
                seen_map[username] = []
            if len(seen_map[username]) < SEEN_LIMIT_PER_USER:
                seen_map[username].append(status_id)

        return seen_map

    def get_pending_baselines(self, group_id: str) -> set[str]:
        assert self.conn is not None
        return {
            str(row[0])
            for row in self.conn.execute(
                "SELECT username FROM scan_watermarks "
                "WHERE group_id = ? AND initialized = 0",
                (normalize_stable_group_id(group_id),),
            ).fetchall()
        }

    def get_group_scan_watermarks(self, group_id: str) -> dict[str, list[str]]:
        """获取分组中已初始化账号的最近扫描基准组。"""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        rows = self.conn.execute(
            """
            SELECT username, status_ids
            FROM scan_watermarks
            WHERE group_id = ? AND initialized = 1
            ORDER BY username
            """,
            (normalized_group_id,),
        ).fetchall()
        return {str(row[0]): self._decode_scan_anchor_ids(row[1]) for row in rows}

    def _set_scan_watermark_unlocked(
        self,
        group_id: str,
        username: str,
        status_ids: list[str] | str | None = None,
    ) -> None:
        """设置一个分组账号的最近扫描基准组并标记为已初始化。"""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        normalized_username = normalize_seen_account_key(username)
        if not normalized_username:
            return

        normalized_status_ids = self._normalize_scan_anchor_ids(status_ids)
        self.conn.execute(
            """
            INSERT INTO scan_watermarks
            (group_id, username, initialized, status_ids, updated_at)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(group_id, username) DO UPDATE SET
                initialized = 1,
                status_ids = excluded.status_ids,
                updated_at = excluded.updated_at
            """,
            (
                normalized_group_id,
                normalized_username,
                json.dumps(normalized_status_ids, ensure_ascii=False),
                int(time.time()),
            ),
        )

    def add_seen_ids(
        self,
        group_id: str,
        username: str,
        status_ids: list[str],
        *,
        handled: bool = False,
    ) -> None:
        """添加已见推文 ID（批量）."""
        self._add_seen_ids_unlocked(group_id, username, status_ids, handled=handled)

    def put_group_seen_map(self, group_id: str, seen_map: dict[str, list[str]]) -> None:
        """Persist every account in one transaction, preserving per-account limits."""
        for username, status_ids in seen_map.items():
            if status_ids:
                self._add_seen_ids_unlocked(group_id, username, status_ids)

    def set_scan_watermark(
        self,
        group_id: str,
        username: str,
        status_ids: list[str] | str | None = None,
    ) -> None:
        """设置一个分组账号的最近扫描基准组并标记为已初始化。"""
        self._set_scan_watermark_unlocked(group_id, username, status_ids)

    def put_scan_baseline(
        self,
        group_id: str,
        username: str,
        status_ids: list[str],
        *,
        recovered_at: int = 0,
        observed_ids: list[str] | None = None,
    ) -> None:
        """在同一事务中写入单个订阅源的已观察 ID 和扫描水位。"""
        seen_ids = list(dict.fromkeys([*status_ids, *(observed_ids or [])]))
        if seen_ids:
            self._add_seen_ids_unlocked(group_id, username, seen_ids)
        self._set_scan_watermark_unlocked(group_id, username, status_ids)
        if recovered_at:
            assert self.conn is not None
            self.conn.executemany(
                "INSERT OR IGNORE INTO schedule_recovery_seen VALUES (?, ?, ?)",
                [
                    (
                        normalize_stable_group_id(group_id),
                        normalize_seen_account_key(username),
                        sid,
                    )
                    for sid in seen_ids
                    if sid
                ],
            )
            self._record_source_success_unlocked(
                normalize_stable_group_id(group_id),
                normalize_seen_account_key(username),
                recovered_at,
                recovered_at,
            )

    def count_seen_tweets_by_group(self) -> dict[str, int]:
        """按分组统计 seen 记录条数(只读,不含 scan_watermarks)."""
        assert self.conn is not None
        rows = self.conn.execute(
            "SELECT group_id, COUNT(*) AS count FROM seen_tweets GROUP BY group_id"
        ).fetchall()
        return {str(row["group_id"]): int(row["count"] or 0) for row in rows}

    def clear_seen_tweets(self, group_id: str | None = None) -> int:
        """清理 seen 记录；group_id 为空时清理全部分组."""
        assert self.conn is not None

        if group_id:
            normalized_group_id = normalize_stable_group_id(group_id)
            cursor = self.conn.execute(
                "DELETE FROM seen_tweets WHERE group_id = ?",
                (normalized_group_id,),
            )
            self.conn.execute(
                "DELETE FROM scan_watermarks WHERE group_id = ?",
                (normalized_group_id,),
            )
        else:
            cursor = self.conn.execute("DELETE FROM seen_tweets")
            self.conn.execute("DELETE FROM scan_watermarks")
        self._clear_schedule_runtime(normalized_group_id if group_id else None)
        return int(cursor.rowcount or 0)

    def cleanup_orphan_seen_tweets(self) -> int:
        """清理长期不在订阅配置中的 seen 和扫描水位记录."""
        assert self.conn is not None

        cutoff = int(time.time()) - ORPHAN_SEEN_RETENTION_DAYS * 86400
        cursor = self.conn.execute(
            """
            DELETE FROM seen_tweets
            WHERE seen_at < ?
              AND NOT EXISTS (
                  SELECT 1 FROM group_users
                  WHERE group_users.group_id = seen_tweets.group_id
                    AND group_users.username = seen_tweets.username
              )
            """,
            (cutoff,),
        )
        self.conn.execute(
            """
            DELETE FROM scan_watermarks
            WHERE updated_at < ?
              AND NOT EXISTS (
                  SELECT 1 FROM group_users
                  WHERE group_users.group_id = scan_watermarks.group_id
                    AND group_users.username = scan_watermarks.username
              )
            """,
            (cutoff,),
        )
        return int(cursor.rowcount or 0)

    def migrate_kv_seen_data(
        self,
        grouped_seen_map: dict[str, dict[str, list[str]]],
    ) -> None:
        """从 KV 存储迁移 seen 数据到 SQLite."""
        assert self.conn is not None

        # 检查是否已迁移
        migrated_at = self.get_meta("kv_seen_migrated_at")
        if migrated_at:
            logger.info("[NitterTweets] KV seen 数据已迁移，跳过")
            return

        logger.info("[NitterTweets] 开始迁移 KV seen 数据...")

        cursor = self.conn.cursor()
        try:
            total_users = 0
            total_ids = 0
            now = int(time.time())

            for group_id, seen_map in grouped_seen_map.items():
                normalized_group_id = normalize_stable_group_id(group_id)

                for username, status_ids in seen_map.items():
                    normalized_username = normalize_seen_account_key(username)
                    if not normalized_username:
                        continue

                    # 只迁移最近 SEEN_LIMIT_PER_USER 条
                    limited_ids = status_ids[:SEEN_LIMIT_PER_USER]

                    if limited_ids:
                        cursor.executemany(
                            """
                            INSERT OR IGNORE INTO seen_tweets
                            (group_id, username, status_id, seen_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            [
                                (normalized_group_id, normalized_username, sid, now)
                                for sid in reversed(limited_ids)
                                if sid
                            ],
                        )
                        total_users += 1
                        total_ids += len(limited_ids)

            # KV 导入发生在 schema v8 迁移之后，因此为新导入的 seen
            # 同步建立扫描水位，避免首次启动后重复初始化账号。
            self._backfill_scan_watermarks(cursor)

            # 标记迁移完成
            cursor.execute(
                """
                INSERT INTO meta (key, value, updated_at)
                VALUES (?, ?, ?)
                """,
                ("kv_seen_migrated_at", str(now), now),
            )

            logger.info(
                f"[NitterTweets] KV seen 数据迁移完成: "
                f"{total_users} users, {total_ids} status IDs"
            )

        except Exception as exc:
            safe_log("error", "KV seen 数据迁移失败", error=exc)
            raise
        finally:
            cursor.close()
