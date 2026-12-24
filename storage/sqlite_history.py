"""推送历史写入、筛选与分组统计。"""

from __future__ import annotations

import time
from typing import Any

try:
    from ..shared import TweetItem, normalize_seen_account_key
    from ..shared.group_ids import normalize_stable_group_id
    from .records import PushHistoryGroupSummary, PushHistoryRecord
except ImportError:
    from shared import TweetItem, normalize_seen_account_key
    from shared.group_ids import normalize_stable_group_id
    from storage.records import PushHistoryGroupSummary, PushHistoryRecord


class SQLiteHistoryMixin:
    """推送历史由 SQLiteStorage 统一加锁和管理事务。"""

    def record_push_history(
        self,
        group_id: str,
        username: str,
        tweet: TweetItem,
        target_umo: str,
        source: str,
        instance: str = "",
        pushed_at: int | None = None,
        delivery_status: str = "success",
        delivery_error: str = "",
    ) -> int:
        """Record one tweet/target delivery outcome."""
        assert self.conn is not None
        normalized_group_id = normalize_stable_group_id(group_id)
        normalized_username = (
            normalize_seen_account_key(username) or str(username or "").strip()
        )
        status_id = str(getattr(tweet, "status_id", "") or "").strip()
        if not normalized_group_id or not normalized_username or not status_id:
            return 0
        now = int(pushed_at if pushed_at is not None else time.time())
        cursor = self.conn.execute(
            """
            INSERT INTO push_history (
                group_id, username, status_id, original_link, target_umo,
                source, instance, tweet_data, pushed_at,
                delivery_status, delivery_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalized_group_id,
                normalized_username,
                status_id,
                str(getattr(tweet, "x_url", "") or getattr(tweet, "link", "") or ""),
                str(target_umo or "").strip(),
                str(source or "").strip() or "scheduled",
                str(instance or ""),
                self._serialize_tweet(tweet),
                now,
                self._normalize_delivery_status(delivery_status),
                str(delivery_error or "").strip(),
            ),
        )
        return int(cursor.lastrowid or 0)

    def get_push_history(
        self,
        group_id: str = "",
        username: str = "",
        limit: int = 50,
        offset: int = 0,
        status: str = "",
    ) -> list[PushHistoryRecord]:
        """Return recent push history records for all delivery outcomes."""
        assert self.conn is not None
        where, params = self._push_history_filter(group_id, username)
        having, having_params = self._push_history_having(status)
        # 状态筛选才需要 latest-per-target 去重;无筛选时窗口函数是纯浪费
        # (ponytail: 筛选路径全量扫过滤子集,几十万行后再考虑覆盖索引)
        prefix = f"{self._push_history_latest_sql(where)}," if having else "WITH"
        source = "latest_deliveries WHERE rn = 1" if having else f"push_history {where}"
        params = (
            params
            + having_params
            + [
                # 每页最多 150 条，额外一条探测下一页。
                max(1, min(int(limit or 50), 151)),
                max(0, int(offset or 0)),
            ]
        )
        rows = self.conn.execute(
            f"""
            {prefix}
            display_page AS (
                SELECT
                    group_id,
                    username,
                    status_id,
                    source,
                    original_link,
                    MAX(pushed_at) AS latest_pushed_at,
                    MAX(id) AS latest_id
                FROM {source}
                GROUP BY group_id, username, status_id, source, original_link
                {having}
                ORDER BY latest_pushed_at DESC, latest_id DESC
                LIMIT ? OFFSET ?
            )
            SELECT push_history.*
            FROM push_history
            JOIN display_page
              ON push_history.group_id = display_page.group_id
             AND push_history.username = display_page.username
             AND push_history.status_id = display_page.status_id
             AND push_history.source = display_page.source
             AND push_history.original_link = display_page.original_link
            ORDER BY
                display_page.latest_pushed_at DESC,
                display_page.latest_id DESC,
                push_history.pushed_at DESC,
                push_history.id DESC
            """,
            params,
        ).fetchall()
        return [self._push_history_record_from_row(row) for row in rows]

    def count_push_history(
        self, group_id: str = "", username: str = "", status: str = ""
    ) -> int:
        """Return count of grouped push history records."""
        assert self.conn is not None
        where, params = self._push_history_filter(group_id, username)
        having, having_params = self._push_history_having(status)
        prefix = f"{self._push_history_latest_sql(where)}," if having else "WITH"
        source = "latest_deliveries WHERE rn = 1" if having else f"push_history {where}"
        row = self.conn.execute(
            f"""
            {prefix}
            grouped_history AS (
                SELECT 1
                FROM {source}
                GROUP BY group_id, username, status_id, source, original_link
                {having}
            )
            SELECT COUNT(*) AS count
            FROM grouped_history
            """,
            params + having_params,
        ).fetchone()
        return int(row["count"] if row is not None else 0)

    def get_push_history_group_summaries(self) -> list[PushHistoryGroupSummary]:
        """Return push history counts by stable group id."""
        assert self.conn is not None
        rows = self.conn.execute(
            """
            SELECT
                group_id,
                COUNT(*) AS record_count,
                COUNT(DISTINCT username) AS user_count,
                MAX(pushed_at) AS latest_pushed_at
            FROM push_history
            GROUP BY group_id
            ORDER BY latest_pushed_at DESC, group_id ASC
            """
        ).fetchall()
        return [
            PushHistoryGroupSummary(
                group_id=str(row["group_id"]),
                record_count=int(row["record_count"] or 0),
                user_count=int(row["user_count"] or 0),
                latest_pushed_at=int(row["latest_pushed_at"] or 0),
            )
            for row in rows
        ]

    @staticmethod
    def _push_history_filter(
        group_id: str = "",
        username: str = "",
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        normalized_group_id = normalize_stable_group_id(group_id) if group_id else ""
        username_query = str(username or "").strip().lstrip("@")
        if normalized_group_id:
            clauses.append("group_id = ?")
            params.append(normalized_group_id)
        if username_query:
            escaped_username = (
                username_query.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            # username 是订阅键。仅在原帖地址缺少作者时读取旧记录的推文快照。
            clauses.append(
                r"""(username LIKE ? ESCAPE '\' COLLATE NOCASE OR
                     COALESCE(history_author(original_link),
                              CASE WHEN json_valid(tweet_data)
                                   THEN history_author(json_extract(tweet_data, '$.link')) END)
                     LIKE ? ESCAPE '\' COLLATE NOCASE)"""
            )
            params.extend([f"%{escaped_username}%"] * 2)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        return where, params

    @staticmethod
    def _push_history_latest_sql(where: str) -> str:
        """每个 (分组键, 推送目标) 只保留最新一条送达结果的 CTE。

        与 _group_history_records 的徽章一致：同一目标重推后以最新结果为准；
        仅在带 status 筛选时拼入查询（无筛选时直接 GROUP BY，省一遍窗口排序）。
        """
        return f"""
            WITH latest_deliveries AS (
                SELECT
                    group_id,
                    username,
                    status_id,
                    source,
                    original_link,
                    delivery_status,
                    pushed_at,
                    id,
                    ROW_NUMBER() OVER (
                        PARTITION BY
                            group_id,
                            username,
                            status_id,
                            source,
                            original_link,
                            CASE WHEN target_umo = ''
                                 THEN '__record__:' || id ELSE target_umo END
                        ORDER BY pushed_at DESC, id DESC
                    ) AS rn
                FROM push_history
                {where}
            )
        """

    @staticmethod
    def _push_history_having(status: str) -> tuple[str, list[Any]]:
        """分组级状态筛选：匹配 _group_history_records 的徽章语义。

        输入是 _push_history_latest_sql 去重后的「每目标最新送达结果」：
        - success: 全部目标均送达成功
        - failed: 全部目标均发送失败
        - partial_failed: 存在失败或部分失败,但不全是失败
        """
        if status == "success":
            return "HAVING SUM(delivery_status = ?) = COUNT(*)", ["success"]
        if status == "failed":
            return "HAVING SUM(delivery_status = ?) = COUNT(*)", ["failed"]
        if status == "uncertain":
            return "HAVING SUM(delivery_status = ?) > 0", ["uncertain"]
        if status == "partial_failed":
            return (
                "HAVING SUM(delivery_status IN (?, ?)) > 0 "
                "AND SUM(delivery_status = ?) < COUNT(*) "
                "AND SUM(delivery_status = ?) = 0",
                ["failed", "partial_failed", "failed", "uncertain"],
            )
        return "", []

    def get_push_history_record(self, record_id: int) -> PushHistoryRecord | None:
        """Return one push history record by id."""
        assert self.conn is not None
        row = self.conn.execute(
            "SELECT * FROM push_history WHERE id = ?",
            (int(record_id),),
        ).fetchone()
        if row is None:
            return None
        return self._push_history_record_from_row(row)
