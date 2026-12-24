"""分组配置同步、订阅关系与基线重置。"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing
from typing import Any

from astrbot.api import logger

try:
    from ..shared import normalize_seen_account_key
    from ..shared.group_ids import (
        DEFAULT_GROUP_ID,
        LEGACY_GLOBAL_GROUP_ID,
        normalize_stable_group_id,
    )
except ImportError:
    from shared import normalize_seen_account_key
    from shared.group_ids import (
        DEFAULT_GROUP_ID,
        LEGACY_GLOBAL_GROUP_ID,
        normalize_stable_group_id,
    )


class SQLiteGroupsMixin:
    """分组配置和运行数据由 SQLiteStorage 统一加锁和管理事务。"""

    def _apply_baseline_reset_unlocked(
        self, group_id: str, token: str, *, force: bool = False
    ) -> bool:
        assert self.conn is not None
        marker_key = f"group_baseline_reset:{group_id}"
        previous = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (marker_key,)
        ).fetchone()
        requested = bool(token) and (previous is None or previous[0] != token)
        if not force and not requested:
            return False
        now = int(time.time())
        self.conn.execute(
            """
            INSERT INTO scan_watermarks
                (group_id, username, initialized, status_ids, updated_at)
            SELECT group_id, username, 0, '[]', ?
            FROM seen_tweets WHERE group_id = ?
            GROUP BY group_id, username
            ON CONFLICT(group_id, username) DO UPDATE SET
                initialized = 0, updated_at = excluded.updated_at
            """,
            (now, group_id),
        )
        self.conn.execute(
            "UPDATE scan_watermarks SET initialized = 0, updated_at = ? "
            "WHERE group_id = ?",
            (now, group_id),
        )
        self.conn.execute(
            "UPDATE schedule_tweets SET state = 'recovery_skipped', tweet_data = '' "
            "WHERE group_id = ? AND state = 'retry'",
            (group_id,),
        )
        if token:
            self.conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (marker_key, token, now),
            )
        return True

    def apply_baseline_reset(self, group_id: str, token: str) -> None:
        """Atomically consume a durable reset request once."""
        normalized_group_id = normalize_stable_group_id(group_id)
        if self._apply_baseline_reset_unlocked(normalized_group_id, token):
            # A check may consume the request after a failed Pages sync.
            # Acknowledge enabled together with the request to prevent a later
            # snapshot sync from applying the same transition a second time.
            self.conn.execute(
                "UPDATE groups SET enabled = 1 WHERE group_id = ?",
                (normalized_group_id,),
            )

    def upsert_group(
        self,
        group_id: str,
        name: str,
        enabled: bool,
        check_on_startup: bool,
        interval_check_enabled: bool,
        check_interval_minutes: int,
        daily_check_enabled: bool,
        daily_check_times: list[tuple[int, int]],
        scheduled_fetch_limit: int,
        send_target_interval: float,
        send_user_interval: float,
        notify_no_updates: bool,
        aliases: list[str],
        baseline_reset_token: str = "",
    ) -> None:
        """插入或更新分组配置."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        now = int(time.time())

        # 检查是否存在
        row = self.conn.execute(
            "SELECT created_at, enabled FROM groups WHERE group_id = ?",
            (normalized_group_id,),
        ).fetchone()

        created_at = row[0] if row else now
        if enabled:
            self._apply_baseline_reset_unlocked(
                normalized_group_id,
                baseline_reset_token,
                force=row is not None and not bool(row[1]),
            )

        self.conn.execute(
            """
            INSERT INTO groups (
                group_id, name, enabled, check_on_startup,
                interval_check_enabled, check_interval_minutes,
                daily_check_enabled, daily_check_times,
                scheduled_fetch_limit, send_target_interval,
                send_user_interval, notify_no_updates, aliases,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                name = excluded.name,
                enabled = excluded.enabled,
                check_on_startup = excluded.check_on_startup,
                interval_check_enabled = excluded.interval_check_enabled,
                check_interval_minutes = excluded.check_interval_minutes,
                daily_check_enabled = excluded.daily_check_enabled,
                daily_check_times = excluded.daily_check_times,
                scheduled_fetch_limit = excluded.scheduled_fetch_limit,
                send_target_interval = excluded.send_target_interval,
                send_user_interval = excluded.send_user_interval,
                notify_no_updates = excluded.notify_no_updates,
                aliases = excluded.aliases,
                updated_at = excluded.updated_at
            """,
            (
                normalized_group_id,
                name,
                1 if enabled else 0,
                1 if check_on_startup else 0,
                1 if interval_check_enabled else 0,
                check_interval_minutes,
                1 if daily_check_enabled else 0,
                json.dumps(daily_check_times),
                scheduled_fetch_limit,
                send_target_interval,
                send_user_interval,
                1 if notify_no_updates else 0,
                json.dumps(aliases),
                created_at,
                now,
            ),
        )

    def set_group_users(self, group_id: str, usernames: list[str]) -> None:
        """设置分组的订阅账号列表（替换现有）."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        now = int(time.time())

        # 删除旧的
        self.conn.execute(
            "DELETE FROM group_users WHERE group_id = ?",
            (normalized_group_id,),
        )

        # 插入新的
        normalized_usernames = list(
            dict.fromkeys(
                normalized
                for u in usernames
                if (normalized := normalize_seen_account_key(u))
            )
        )

        if normalized_usernames:
            self.conn.executemany(
                """
                INSERT INTO group_users (group_id, username, added_at)
                VALUES (?, ?, ?)
                """,
                [(normalized_group_id, u, now) for u in normalized_usernames],
            )

    def get_group_users(self, group_id: str) -> list[str]:
        """获取分组的订阅账号列表."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        rows = self.conn.execute(
            "SELECT username FROM group_users WHERE group_id = ? ORDER BY username",
            (normalized_group_id,),
        ).fetchall()

        return [row[0] for row in rows]

    def set_group_targets(self, group_id: str, target_umos: list[str]) -> None:
        """设置分组的推送目标列表（替换现有）."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        now = int(time.time())

        # 删除旧的
        self.conn.execute(
            "DELETE FROM group_targets WHERE group_id = ?",
            (normalized_group_id,),
        )

        # 插入新的
        if target_umos:
            self.conn.executemany(
                """
                INSERT INTO group_targets (group_id, target_umo, added_at)
                VALUES (?, ?, ?)
                """,
                [(normalized_group_id, umo, now) for umo in target_umos],
            )

    def get_group_targets(self, group_id: str) -> list[str]:
        """获取分组的推送目标列表."""
        assert self.conn is not None

        normalized_group_id = normalize_stable_group_id(group_id)
        rows = self.conn.execute(
            "SELECT target_umo FROM group_targets WHERE group_id = ? ORDER BY target_umo",
            (normalized_group_id,),
        ).fetchall()

        return [row[0] for row in rows]

    def get_all_groups(self) -> list[dict[str, Any]]:
        """获取所有分组配置."""
        assert self.conn is not None

        rows = self.conn.execute("SELECT * FROM groups ORDER BY group_id").fetchall()

        groups = []
        for row in rows:
            groups.append(
                {
                    "group_id": row["group_id"],
                    "name": row["name"],
                    "enabled": bool(row["enabled"]),
                    "check_on_startup": bool(row["check_on_startup"]),
                    "interval_check_enabled": bool(row["interval_check_enabled"]),
                    "check_interval_minutes": row["check_interval_minutes"],
                    "daily_check_enabled": bool(row["daily_check_enabled"]),
                    "daily_check_times": json.loads(row["daily_check_times"]),
                    "scheduled_fetch_limit": row["scheduled_fetch_limit"],
                    "send_target_interval": row["send_target_interval"],
                    "send_user_interval": row["send_user_interval"],
                    "notify_no_updates": bool(row["notify_no_updates"]),
                    "aliases": json.loads(row["aliases"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            )

        return groups

    def delete_group_runtime_data(self, group_id: str) -> dict[str, int]:
        """Delete one group's runtime rows."""
        assert self.conn is not None
        normalized_group_id = normalize_stable_group_id(group_id)
        self._clear_schedule_runtime(normalized_group_id)
        self.conn.execute(
            "DELETE FROM meta WHERE key = ?", (f"push_pause:{normalized_group_id}",)
        )
        self.conn.execute(
            "DELETE FROM meta WHERE key = ?",
            (f"group_baseline_reset:{normalized_group_id}",),
        )
        summary = {
            "groups_deleted": 0,
            "users_deleted": 0,
            "targets_deleted": 0,
            "seen_deleted": 0,
            "scan_watermarks_deleted": 0,
            "push_history_deleted": 0,
        }
        summary["seen_deleted"] = int(
            self.conn.execute(
                "DELETE FROM seen_tweets WHERE group_id = ?",
                (normalized_group_id,),
            ).rowcount
            or 0
        )
        summary["scan_watermarks_deleted"] = int(
            self.conn.execute(
                "DELETE FROM scan_watermarks WHERE group_id = ?",
                (normalized_group_id,),
            ).rowcount
            or 0
        )
        summary["push_history_deleted"] = int(
            self.conn.execute(
                "DELETE FROM push_history WHERE group_id = ?",
                (normalized_group_id,),
            ).rowcount
            or 0
        )
        summary["users_deleted"] = int(
            self.conn.execute(
                "DELETE FROM group_users WHERE group_id = ?",
                (normalized_group_id,),
            ).rowcount
            or 0
        )
        summary["targets_deleted"] = int(
            self.conn.execute(
                "DELETE FROM group_targets WHERE group_id = ?",
                (normalized_group_id,),
            ).rowcount
            or 0
        )
        summary["groups_deleted"] = int(
            self.conn.execute(
                "DELETE FROM groups WHERE group_id = ?",
                (normalized_group_id,),
            ).rowcount
            or 0
        )
        return summary

    def sync_config_groups(self, schedule_groups: list) -> None:
        """从配置同步分组到数据库."""
        assert self.conn is not None

        # 计算配置指纹
        configured_group_ids = {
            normalize_stable_group_id(group.group_id) for group in schedule_groups
        }
        if (
            DEFAULT_GROUP_ID in configured_group_ids
            and LEGACY_GLOBAL_GROUP_ID not in configured_group_ids
        ):
            with closing(self.conn.cursor()) as cursor:
                self._migrate_global_group_to_default(cursor)

        fingerprint_data = []
        for group in schedule_groups:
            account_keys = list(
                getattr(group, "account_keys", None) or getattr(group, "users", [])
            )
            fingerprint_data.append(
                {
                    "group_id": group.group_id,
                    "name": group.name,
                    "enabled": group.enabled,
                    "baseline_reset_token": getattr(group, "baseline_reset_token", ""),
                    "check_interval_minutes": group.check_interval_minutes,
                    "daily_check_enabled": group.daily_check_enabled,
                    "daily_check_times": group.daily_check_times,
                    "scheduled_fetch_limit": group.scheduled_fetch_limit,
                    "send_target_interval": group.send_target_interval,
                    "send_user_interval": group.send_user_interval,
                    "notify_no_updates": group.notify_no_updates,
                    "aliases": sorted(group.aliases),
                    # Tag groups use q:<casefold query> as their runtime account
                    # key.  Include the effective keys so query edits refresh the
                    # active-subscription table and orphan cleanup remains safe.
                    "account_keys": sorted(account_keys),
                    "targets": sorted(group.targets),
                }
            )

        config_fingerprint = hashlib.sha256(
            json.dumps(fingerprint_data, sort_keys=True).encode()
        ).hexdigest()[:32]  # 128 bits for lower collision risk

        # Consume the last pre-3.0 switch state even if the group list is unchanged.
        # A disabled group will reset its own baseline when it is enabled again.
        legacy_switch = self.get_meta("push_switch")
        if legacy_switch is not None:
            if legacy_switch == "0":
                self._reset_push_baselines_unlocked(
                    [
                        normalize_stable_group_id(g.group_id)
                        for g in schedule_groups
                        if g.enabled
                    ]
                )
            self.conn.execute("DELETE FROM meta WHERE key = 'push_switch'")

        stored_fingerprint = self.get_meta("config_groups_fingerprint")

        if stored_fingerprint == config_fingerprint:
            logger.debug("[NitterTweets] 配置分组未变化，跳过同步")
            return

        logger.info("[NitterTweets] 正在同步配置分组到数据库...")

        for group in schedule_groups:
            account_keys = list(
                getattr(group, "account_keys", None) or getattr(group, "users", [])
            )
            # 同步分组配置
            self.upsert_group(
                group_id=group.group_id,
                name=group.name,
                enabled=group.enabled,
                check_on_startup=False,
                interval_check_enabled=group.check_interval_minutes > 0,
                check_interval_minutes=group.check_interval_minutes,
                daily_check_enabled=group.daily_check_enabled,
                daily_check_times=group.daily_check_times,
                scheduled_fetch_limit=group.scheduled_fetch_limit,
                send_target_interval=group.send_target_interval,
                send_user_interval=group.send_user_interval,
                notify_no_updates=group.notify_no_updates,
                aliases=group.aliases,
                baseline_reset_token=getattr(group, "baseline_reset_token", ""),
            )

            # 同步订阅账号
            self.set_group_users(group.group_id, account_keys)

            # 同步推送目标
            self.set_group_targets(group.group_id, group.targets)

        deleted_seen = self.cleanup_orphan_seen_tweets()
        if deleted_seen:
            logger.info(f"[NitterTweets] 已清理 {deleted_seen} 条孤立 seen 推文记录")

        # 更新指纹
        self.set_meta("config_groups_fingerprint", config_fingerprint)

        logger.info(f"[NitterTweets] 已同步 {len(schedule_groups)} 个分组到数据库")
