"""seen 索引与扫描水位的读写封装。

`NitterTweetScheduler` 的 mixin：只通过 `self` 协作，不 import 宿主类。
seen 的**写入时机**仍由 `runner.py` 的编排决定，这里只提供存取原语。
"""

from __future__ import annotations

import datetime as dt

try:
    from ..shared import TweetItem, safe_block_log
    from ..shared.group_ids import GLOBAL_GROUP_ID
    from ..shared.utils import CN_TZ, format_tweet_published
except ImportError:
    from shared import TweetItem, safe_block_log
    from shared.group_ids import GLOBAL_GROUP_ID
    from shared.utils import CN_TZ, format_tweet_published

from .models import SourceStatus


class SchedulerSeenMixin:
    """seen map / scan watermark 存取。"""

    async def _store_incremental_seen_ids(
        self,
        group_id: str,
        username: str,
        status_ids: list[str],
        seen_map: dict[str, list[str]],
        *,
        handled: bool = False,
    ) -> None:
        ids = [str(item) for item in status_ids if item]
        if not ids:
            return
        current = seen_map.get(username, [])
        if not isinstance(current, list):
            current = []
        await self.storage.add_seen_ids(group_id, username, ids, handled=handled)
        seen_map[username] = self._merge_seen_ids(ids, current)

    async def _get_seen_map(
        self, group_id: str = GLOBAL_GROUP_ID
    ) -> dict[str, list[str]]:
        return await self.storage.get_group_seen_map(group_id)

    async def _get_scan_watermarks(
        self,
        group_id: str,
        seen_map: dict[str, list[str]],
    ) -> dict[str, list[str]]:
        getter = getattr(self.storage, "get_group_scan_watermarks", None)
        if callable(getter):
            stored_watermarks = await getter(group_id)
            pending_getter = getattr(self.storage, "get_pending_baselines", None)
            pending = (
                await pending_getter(group_id) if callable(pending_getter) else set()
            )
            # Older databases and lightweight test adapters may contain seen
            # IDs but no dedicated anchor row yet. Infer only the missing
            # entries; an explicit empty anchor window means the source was
            # initialized with no historical status ID and must be preserved.
            for username, status_ids in seen_map.items():
                if username in stored_watermarks or username in pending:
                    continue
                if not isinstance(status_ids, list):
                    continue
                if status_ids:
                    stored_watermarks[username] = list(status_ids[:20])
            return stored_watermarks

        # Keep older storage fakes and external adapters usable while they add
        # the dedicated scan-anchor API.
        return {
            username: list(status_ids[:20])
            for username, status_ids in seen_map.items()
            if isinstance(status_ids, list) and status_ids
        }

    async def _set_scan_watermark(
        self,
        group_id: str,
        username: str,
        status_ids: list[str] | str | None,
    ) -> None:
        setter = getattr(self.storage, "set_scan_watermark", None)
        if callable(setter):
            if getattr(self, "_active_push", None) is None:
                await setter(group_id, username, status_ids)
            else:
                async with self._push_control_lock:
                    self._push_checkpoint()
                    await setter(group_id, username, status_ids)

    async def _put_seen_map(
        self, group_id: str, seen_map: dict[str, list[str]]
    ) -> None:
        await self.storage.put_group_seen_map(group_id, seen_map)

    @staticmethod
    def _normalize_scan_baseline_ids(status_ids: list[str] | str | None) -> list[str]:
        """Keep only valid numeric status IDs for an automatic baseline."""
        values = [status_ids] if isinstance(status_ids, str) else status_ids or []
        normalized: list[str] = []
        for status_id in values:
            value = str(status_id or "").strip()
            if value and value.isdigit() and value not in normalized:
                normalized.append(value)
        return normalized[:20]

    async def _rebuild_scan_baseline(
        self,
        group_id: str,
        username: str,
        seen_map: dict[str, list[str]],
        baseline_ids: list[str],
        *,
        recovered_at: int = 0,
        observed_ids: list[str] | None = None,
    ) -> int:
        current_seen = seen_map.get(username)
        if not isinstance(current_seen, list):
            current_seen = []
        observed = list(dict.fromkeys([*baseline_ids, *(observed_ids or [])]))
        updated_seen_ids = self._merge_seen_ids(observed, current_seen)
        writer = getattr(self.storage, "put_scan_baseline", None)
        if callable(writer):
            if getattr(self, "_active_push", None) is None:
                await writer(group_id, username, baseline_ids)
            else:
                async with self._push_control_lock:
                    self._push_checkpoint()
                    if recovered_at:
                        await writer(
                            group_id,
                            username,
                            baseline_ids,
                            recovered_at=recovered_at,
                            observed_ids=observed_ids,
                        )
                    else:
                        await writer(group_id, username, baseline_ids)
        else:
            # Legacy writers must still persist seen before the watermark.
            await self._put_seen_map(group_id, {**seen_map, username: updated_seen_ids})
            await self._set_scan_watermark(group_id, username, baseline_ids)
        seen_map[username] = updated_seen_ids
        return len(baseline_ids)

    async def _recover_source(
        self, group, fetched, seen_map, result, anchor_ids, checked_at
    ):
        username = fetched.username
        if not fetched.scan_complete:
            result.source_statuses[username] = SourceStatus.BASELINE_REBUILD_FAILED
            result.baseline_rebuild_failed_users[username] = "恢复扫描未完成，下轮重试"
            return
        baseline = self._normalize_scan_baseline_ids(anchor_ids)
        try:
            count = await self._rebuild_scan_baseline(
                group.group_id,
                username,
                seen_map,
                baseline,
                recovered_at=checked_at,
                observed_ids=fetched.scanned_status_ids,
            )
        except Exception as exc:
            result.source_statuses[username] = SourceStatus.BASELINE_REBUILD_FAILED
            result.baseline_rebuild_failed_users[username] = (
                f"恢复基线写入失败，下轮重试（{type(exc).__name__}）"
            )
            safe_block_log(
                "debug",
                f"[NitterTweets] 恢复基线写入失败: group={group.group_id}, "
                f"source={username}, error={exc}",
            )
            return
        result.baseline_rebuilt_users[username] = count
        result.recovered_baselines += 1
        result.recovery_observed += len(set(fetched.scanned_status_ids))
        result.source_statuses[username] = SourceStatus.BASELINE_REBUILT

    def _merge_seen_ids(self, new_ids: list[str], old_ids: list[str]) -> list[str]:
        return self.storage.merge_seen_ids(new_ids, old_ids)

    @classmethod
    def _select_new_tweets_after_scan_watermark(
        cls,
        tweets: list[TweetItem],
        seen_ids: list[str],
        watermark_ids: list[str] | None,
        *,
        history_cutoff: int = 0,
        retry_ids: set[str] | None = None,
    ) -> tuple[list[TweetItem], list[str]]:
        seen_set = {str(item) for item in seen_ids}
        anchors = set(watermark_ids or [])
        anchor_times = [
            stamp for sid in anchors if (stamp := cls._snowflake_timestamp(sid))
        ]
        # A normal out-of-order result may be slightly older than the anchor.
        # Require both timestamps to predate the entire anchor window by a day.
        recent_floor = min(anchor_times, default=0) - 86400
        new_tweets: list[TweetItem] = []
        historical: list[str] = []

        for tweet in tweets:
            status_id = str(tweet.status_id or "")
            if not status_id or status_id in seen_set or status_id in anchors:
                continue
            if status_id not in (retry_ids or ()):
                published = cls._tweet_timestamp(tweet.published)
                snowflake = cls._snowflake_timestamp(status_id)
                if (
                    published
                    and snowflake
                    and (
                        max(published, snowflake) < recent_floor
                        or (
                            history_cutoff
                            and max(published, snowflake) < history_cutoff
                        )
                    )
                    and not tweet.is_retweet
                ):
                    historical.append(status_id)
                    continue
            new_tweets.append(tweet)

        return new_tweets, historical

    @staticmethod
    def _tweet_timestamp(value: str) -> float:
        try:
            stamp = dt.datetime.fromisoformat(format_tweet_published(value))
            return (stamp if stamp.tzinfo else stamp.replace(tzinfo=CN_TZ)).timestamp()
        except (ValueError, OverflowError, OSError):
            return 0

    @staticmethod
    def _snowflake_timestamp(status_id: str) -> int:
        if not status_id.isdecimal() or not 17 <= len(status_id) <= 19:
            return 0
        return ((int(status_id) >> 22) + 1288834974657) // 1000

    @classmethod
    def _max_numeric_status_id(cls, seen_ids: list[str]) -> int | None:
        numeric_ids = [
            status_number
            for status_id in seen_ids
            if (status_number := cls._parse_numeric_status_id(str(status_id)))
            is not None
        ]
        if not numeric_ids:
            return None
        return max(numeric_ids)

    @staticmethod
    def _parse_numeric_status_id(status_id: str) -> int | None:
        value = str(status_id or "").strip()
        if not value or not value.isdigit():
            return None
        return int(value)
