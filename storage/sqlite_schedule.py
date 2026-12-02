"""Persistent control and delivery bookkeeping for subscription checks."""

from __future__ import annotations

import sqlite3
from collections import Counter


class SQLiteScheduleMixin:
    @staticmethod
    def _create_schedule_tables(cursor: sqlite3.Cursor) -> None:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schedule_sources (
                group_id TEXT NOT NULL, username TEXT NOT NULL,
                last_success INTEGER NOT NULL DEFAULT 0,
                history_cutoff INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (group_id, username)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schedule_tweets (
                group_id TEXT NOT NULL, status_id TEXT NOT NULL,
                username TEXT NOT NULL, state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                instance TEXT NOT NULL DEFAULT '', tweet_data TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (group_id, status_id)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schedule_recovery_seen (
                group_id TEXT NOT NULL, username TEXT NOT NULL, status_id TEXT NOT NULL,
                PRIMARY KEY (group_id, username, status_id)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schedule_delivery (
                group_id TEXT NOT NULL, status_id TEXT NOT NULL, target TEXT NOT NULL,
                state TEXT NOT NULL,
                username TEXT NOT NULL DEFAULT '', instance TEXT NOT NULL DEFAULT '',
                tweet_data TEXT NOT NULL DEFAULT '',
                history_id INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (group_id, status_id, target)
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_schedule_delivery_sending
            ON schedule_delivery(state) WHERE state = 'sending'
        """)

    def get_push_pauses(self) -> tuple[bool, set[str]]:
        assert self.conn is not None
        keys = {
            row[0].removeprefix("push_pause:")
            for row in self.conn.execute(
                "SELECT key FROM meta WHERE key GLOB 'push_pause:*' AND value = '1'"
            )
        }
        return "" in keys, keys - {""}

    def set_push_pause(
        self, group_id: str, paused: bool, reset_groups: list[str]
    ) -> None:
        assert self.conn is not None
        if paused:
            self.set_meta(f"push_pause:{group_id}", "1")
            return
        if group_id:
            self.conn.execute(
                "DELETE FROM meta WHERE key = ?", (f"push_pause:{group_id}",)
            )
        else:
            self.conn.execute("DELETE FROM meta WHERE key GLOB 'push_pause:*'")
        self._reset_push_baselines_unlocked(reset_groups)

    def reset_push_baselines(self, groups: list[str]) -> None:
        self._reset_push_baselines_unlocked(groups)

    def _reset_push_baselines_unlocked(self, groups: list[str]) -> None:
        for group in groups:
            self._apply_baseline_reset_unlocked(group, "", force=True)

    def sync_push_switch(self, enabled: bool, groups: list[str]) -> None:
        assert self.conn is not None
        previous = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'push_switch'"
        ).fetchone()
        value = "1" if enabled else "0"
        if previous is not None and previous[0] == value:
            return
        if enabled and previous is not None and previous[0] == "0":
            self._reset_push_baselines_unlocked(groups)
        self.set_meta("push_switch", value)

    def get_schedule_sources(self, group_id: str) -> dict[str, tuple[int, int]]:
        assert self.conn is not None
        return {
            row[0]: (row[1], row[2])
            for row in self.conn.execute(
                "SELECT username, last_success, history_cutoff FROM schedule_sources "
                "WHERE group_id = ?",
                (group_id,),
            )
        }

    def record_source_success(
        self, group_id: str, username: str, checked_at: int, cutoff: int = 0
    ) -> None:
        assert self.conn is not None
        self.conn.execute(
            """
            INSERT INTO schedule_sources VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, username) DO UPDATE SET
                last_success = excluded.last_success,
                history_cutoff = MAX(history_cutoff, excluded.history_cutoff)
            """,
            (group_id, username, checked_at, cutoff),
        )

    def expire_source_baseline(self, group_id: str, username: str) -> None:
        assert self.conn is not None
        self.conn.execute(
            "UPDATE scan_watermarks SET initialized = 0 WHERE group_id = ? AND username = ?",
            (group_id, username),
        )
        self.conn.execute(
            "UPDATE schedule_tweets SET state = 'recovery_skipped', tweet_data = '' "
            "WHERE group_id = ? AND username = ? AND state = 'retry'",
            (group_id, username),
        )

    def get_source_recovery_ids(
        self, group_id: str, username: str, status_ids: list[str]
    ) -> set[str]:
        assert self.conn is not None
        seen = set()
        for start in range(0, len(status_ids), 400):
            chunk = status_ids[start : start + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT status_id FROM schedule_recovery_seen "
                f"WHERE group_id = ? AND username = ? AND status_id IN ({placeholders})",
                (group_id, username, *chunk),
            )
            seen.update(row[0] for row in rows)
        return seen

    def get_schedule_tweet_states(
        self, group_id: str, status_ids: list[str]
    ) -> dict[str, str]:
        assert self.conn is not None
        states = {}
        for start in range(0, len(status_ids), 400):
            chunk = status_ids[start : start + 400]
            placeholders = ",".join("?" for _ in chunk)
            states.update(
                self.conn.execute(
                    f"SELECT status_id, state FROM schedule_tweets "
                    f"WHERE group_id = ? AND status_id IN ({placeholders})",
                    (group_id, *chunk),
                ).fetchall()
            )
        return states

    def mark_schedule_tweets(
        self, group_id: str, username: str, status_ids: list[str], state: str
    ) -> None:
        assert self.conn is not None
        self.conn.executemany(
            """
            INSERT INTO schedule_tweets (group_id, status_id, username, state)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, status_id) DO UPDATE SET
                state = excluded.state, tweet_data = ''
            WHERE schedule_tweets.state = 'retry'
            """,
            [(group_id, sid, username, state) for sid in status_ids if sid],
        )

    def get_prepare_retries(self, group_id: str) -> dict:
        assert self.conn is not None
        retries = {}
        for username, instance, data in self.conn.execute(
            "SELECT username, instance, tweet_data FROM schedule_tweets "
            "WHERE group_id = ? AND state = 'retry'",
            (group_id,),
        ):
            retries.setdefault(username, []).append(
                (instance, self._deserialize_tweet(data))
            )
        return retries

    def record_prepare_retry(
        self, group_id, username, tweet, instance, targets, error, limit
    ) -> int:
        assert self.conn is not None
        row = self.conn.execute(
            """
            INSERT INTO schedule_tweets VALUES (?, ?, ?, 'retry', 1, ?, ?)
            ON CONFLICT(group_id, status_id) DO UPDATE SET attempts = attempts + 1
            RETURNING attempts
            """,
            (
                group_id,
                tweet.status_id,
                username,
                instance,
                self._serialize_tweet(tweet),
            ),
        ).fetchone()
        attempts = int(row[0])
        if attempts >= limit:
            self._mark_schedule_tweets_unlocked(
                group_id, username, [tweet.status_id], "prepare_exhausted"
            )
            for target in targets:
                if not self._schedule_delivery_exists(
                    group_id, target, tweet.status_id
                ):
                    self._record_push_history_unlocked(
                        group_id,
                        username,
                        tweet,
                        target,
                        "scheduled",
                        instance,
                        delivery_status="failed",
                        delivery_error=error,
                    )
        return attempts

    def get_schedule_deliveries(
        self, group_id: str, target: str, status_ids: list[str]
    ) -> set[str]:
        assert self.conn is not None
        return {
            sid
            for sid in status_ids
            if self._schedule_delivery_exists(group_id, target, sid)
        }

    def _schedule_delivery_exists(self, group_id: str, target: str, sid: str) -> bool:
        assert self.conn is not None
        return (
            self.conn.execute(
                "SELECT 1 FROM schedule_delivery WHERE group_id = ? AND status_id = ? AND target = ?",
                (group_id, sid, target),
            ).fetchone()
            is not None
        )

    def settle_schedule_delivery(self, group_id, target, rows, unsent=()) -> None:
        """Commit target results and their replay history in the same transaction."""
        self._settle_schedule_rows(group_id, target, rows)
        if unsent:
            self._clear_schedule_intents(group_id, target, unsent)

    def _settle_schedule_rows(self, group_id, target, rows) -> None:
        assert self.conn is not None
        for sid, state, error, record_history in rows:
            intent = self.conn.execute(
                "SELECT * FROM schedule_delivery WHERE group_id = ? AND status_id = ? "
                "AND target = ?",
                (group_id, sid, target),
            ).fetchone()
            if intent is None:
                continue
            history_id = intent["history_id"]
            if record_history and history_id:
                self.conn.execute(
                    "UPDATE push_history SET delivery_status = ?, delivery_error = ? "
                    "WHERE id = ?",
                    (state, error, history_id),
                )
            elif record_history and intent["tweet_data"]:
                history_id = self._record_push_history_unlocked(
                    group_id,
                    intent["username"],
                    self._deserialize_tweet(intent["tweet_data"]),
                    target,
                    "scheduled",
                    intent["instance"],
                    delivery_status=state,
                    delivery_error=error,
                )
            self.conn.execute(
                "UPDATE schedule_delivery SET state = ?, tweet_data = '', history_id = ? "
                "WHERE group_id = ? AND status_id = ? AND target = ?",
                (state, history_id, group_id, sid, target),
            )

    def begin_schedule_delivery(
        self, group_id: str, target: str, items: list, submitted: bool = True
    ) -> None:
        assert self.conn is not None
        self.conn.executemany(
            """
            INSERT INTO schedule_delivery
                (group_id, status_id, target, state, username, instance, tweet_data)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_id, status_id, target) DO UPDATE SET
                state = excluded.state, username = excluded.username,
                instance = excluded.instance, tweet_data = excluded.tweet_data
            """,
            [
                (
                    group_id,
                    tweet.status_id,
                    target,
                    "sending" if submitted else "prepared",
                    username,
                    instance,
                    self._serialize_tweet(tweet),
                )
                for username, instance, tweet in items
            ],
        )

    def recover_schedule_deliveries(
        self, group_id: str = "", target: str = "", status_ids: list[str] | None = None
    ) -> dict[str, int]:
        """Expose unresolved submissions as uncertain history and count them by group."""
        assert self.conn is not None
        if status_ids is None:
            self.conn.execute("DELETE FROM schedule_delivery WHERE state = 'prepared'")
            rows = self.conn.execute(
                "SELECT * FROM schedule_delivery WHERE state = 'sending'"
            ).fetchall()
        else:
            rows = []
            for sid in status_ids:
                row = self.conn.execute(
                    "SELECT * FROM schedule_delivery WHERE group_id = ? AND status_id = ? "
                    "AND target = ? AND state = 'sending'",
                    (group_id, sid, target),
                ).fetchone()
                if row is not None:
                    rows.append(row)
        for row in rows:
            self._settle_schedule_rows(
                row["group_id"],
                row["target"],
                [(row["status_id"], "uncertain", "发送中断，平台投递结果待核实", True)],
            )

        return dict(Counter(row["group_id"] for row in rows))

    def _clear_schedule_intents(
        self, group_id: str, target: str, status_ids: list[str]
    ) -> None:
        assert self.conn is not None
        self.conn.executemany(
            "DELETE FROM schedule_delivery "
            "WHERE group_id = ? AND status_id = ? AND target = ? "
            "AND state IN ('prepared', 'sending')",
            [(group_id, sid, target) for sid in status_ids],
        )

    def _clear_schedule_runtime(self, group_id: str | None) -> None:
        assert self.conn is not None
        for table in (
            "schedule_sources",
            "schedule_tweets",
            "schedule_delivery",
            "schedule_recovery_seen",
        ):
            if group_id is None:
                self.conn.execute(f"DELETE FROM {table}")
            else:
                self.conn.execute(
                    f"DELETE FROM {table} WHERE group_id = ?", (group_id,)
                )
