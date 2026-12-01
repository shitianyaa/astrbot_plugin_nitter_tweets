"""Storage adapter for SQLite storage and legacy KV migration."""

from __future__ import annotations

import asyncio
from pathlib import Path

from astrbot.api import logger

try:
    from ..shared.group_ids import (
        DEFAULT_GROUP_ID,
        LEGACY_GLOBAL_GROUP_ID,
        normalize_stable_group_id,
    )
    from .seen import KV_KEY_SEEN_BY_TARGET, SeenStore
    from .sqlite import (
        PushHistoryGroupSummary,
        PushHistoryRecord,
        SQLiteStorage,
    )
except ImportError:
    from shared.group_ids import (
        DEFAULT_GROUP_ID,
        LEGACY_GLOBAL_GROUP_ID,
        normalize_stable_group_id,
    )
    from storage.seen import KV_KEY_SEEN_BY_TARGET, SeenStore
    from storage.sqlite import (
        PushHistoryGroupSummary,
        PushHistoryRecord,
        SQLiteStorage,
    )


PLUGIN_NAME = "astrbot_plugin_nitter_tweets"


def _plugin_data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME))
    except Exception:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        except Exception:
            return Path("data") / "plugin_data" / PLUGIN_NAME


class StorageAdapter:
    """SQLite runtime storage with legacy KV used only as a migration source."""

    def __init__(self, owner, config, context):
        self.owner = owner
        self.config = config
        self.context = context

        logger.info("[NitterTweets] 使用 SQLite 存储后端")
        self.sqlite: SQLiteStorage | None = self._init_sqlite()
        self.seen_store = SeenStore(owner)
        self._legacy_global_aliases_default = False

    def _init_sqlite(self) -> SQLiteStorage:
        """Initialize SQLite storage."""
        db_path = _plugin_data_dir() / "nitter_tweets.db"
        return SQLiteStorage(db_path)

    async def _ensure_sqlite_connected(self) -> SQLiteStorage:
        """Return SQLite storage with an initialized connection."""
        assert self.sqlite is not None
        await self.sqlite.connect()
        return self.sqlite

    async def migrate_and_sync(self, schedule_groups: list) -> None:
        """Migrate legacy KV seen IDs once and sync configured groups."""
        sqlite = await self._ensure_sqlite_connected()
        configured_group_ids = {
            normalize_stable_group_id(group.group_id) for group in schedule_groups
        }
        self._legacy_global_aliases_default = (
            DEFAULT_GROUP_ID in configured_group_ids
            and LEGACY_GLOBAL_GROUP_ID not in configured_group_ids
        )

        grouped_seen_map = await self.seen_store.get_grouped_seen_map()
        has_legacy_seen = self._has_seen_data(grouped_seen_map.groups)
        await asyncio.to_thread(sqlite.migrate_kv_seen_data, grouped_seen_map.groups)
        if has_legacy_seen:
            await self.delete_legacy_seen_kv()

        await asyncio.to_thread(sqlite.sync_config_groups, schedule_groups)

    async def get_group_seen_map(self, group_id: str) -> dict[str, list[str]]:
        """Get seen IDs for every user in a group."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.get_group_seen_map, self._storage_group_id(group_id)
        )

    async def put_group_seen_map(
        self, group_id: str, seen_map: dict[str, list[str]]
    ) -> None:
        """Save a group's seen map into SQLite."""
        sqlite = await self._ensure_sqlite_connected()
        storage_group_id = self._storage_group_id(group_id)
        for username, status_ids in seen_map.items():
            if status_ids:
                await asyncio.to_thread(
                    sqlite.add_seen_ids, storage_group_id, username, status_ids
                )

    async def put_scan_baseline(
        self,
        group_id: str,
        username: str,
        status_ids: list[str],
        *,
        recovered_at: int = 0,
        observed_ids: list[str] | None = None,
    ) -> None:
        """Persist one source's baseline IDs and watermark in one transaction."""
        sqlite = await self._ensure_sqlite_connected()
        await asyncio.to_thread(
            sqlite.put_scan_baseline,
            self._storage_group_id(group_id),
            username,
            status_ids,
            recovered_at=recovered_at,
            observed_ids=observed_ids,
        )

    async def get_push_pauses(self) -> tuple[bool, set[str]]:
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(sqlite.get_push_pauses)

    async def set_push_pause(
        self, group_id: str, paused: bool, reset_groups: list[str]
    ) -> None:
        sqlite = await self._ensure_sqlite_connected()
        await asyncio.to_thread(
            sqlite.set_push_pause,
            self._storage_group_id(group_id) if group_id else "",
            paused,
            [self._storage_group_id(group) for group in reset_groups],
        )

    async def sync_push_switch(self, enabled: bool, groups: list[str]) -> None:
        sqlite = await self._ensure_sqlite_connected()
        await asyncio.to_thread(
            sqlite.sync_push_switch,
            enabled,
            [self._storage_group_id(group) for group in groups],
        )

    async def reset_push_baselines(self, groups: list[str]) -> None:
        sqlite = await self._ensure_sqlite_connected()
        await asyncio.to_thread(
            sqlite.reset_push_baselines,
            [self._storage_group_id(group) for group in groups],
        )

    async def _schedule_call(self, method, group_id, *args):
        sqlite = await self._ensure_sqlite_connected()
        work = asyncio.create_task(
            asyncio.to_thread(method, sqlite, self._storage_group_id(group_id), *args)
        )
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            # Reconcile only after the transaction has committed or rolled back.
            await work
            raise

    async def get_schedule_sources(self, group_id):
        return await self._schedule_call(SQLiteStorage.get_schedule_sources, group_id)

    async def record_source_success(self, group_id, username, checked_at):
        await self._schedule_call(
            SQLiteStorage.record_source_success, group_id, username, checked_at
        )

    async def expire_source_baseline(self, group_id, username):
        await self._schedule_call(
            SQLiteStorage.expire_source_baseline, group_id, username
        )

    async def get_source_recovery_ids(self, group_id, username, status_ids):
        return await self._schedule_call(
            SQLiteStorage.get_source_recovery_ids, group_id, username, status_ids
        )

    async def get_schedule_tweet_states(self, group_id, status_ids):
        return await self._schedule_call(
            SQLiteStorage.get_schedule_tweet_states, group_id, status_ids
        )

    async def mark_schedule_tweets(self, group_id, username, status_ids, state):
        await self._schedule_call(
            SQLiteStorage.mark_schedule_tweets, group_id, username, status_ids, state
        )

    async def get_prepare_retries(self, group_id):
        return await self._schedule_call(SQLiteStorage.get_prepare_retries, group_id)

    async def record_prepare_retry(
        self, group_id, username, tweet, instance, targets, error, limit
    ):
        return await self._schedule_call(
            SQLiteStorage.record_prepare_retry,
            group_id,
            username,
            tweet,
            instance,
            targets,
            error,
            limit,
        )

    async def get_schedule_deliveries(self, group_id, target, status_ids):
        return await self._schedule_call(
            SQLiteStorage.get_schedule_deliveries, group_id, target, status_ids
        )

    async def begin_schedule_delivery(self, group_id, target, items, submitted=True):
        await self._schedule_call(
            SQLiteStorage.begin_schedule_delivery, group_id, target, items, submitted
        )

    async def recover_schedule_deliveries(
        self, group_id="", target="", status_ids=None
    ) -> dict[str, int]:
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.recover_schedule_deliveries,
            self._storage_group_id(group_id) if group_id else "",
            target,
            status_ids,
        )

    async def settle_schedule_delivery(self, group_id, target, rows, unsent=()):
        await self._schedule_call(
            SQLiteStorage.settle_schedule_delivery, group_id, target, rows, unsent
        )

    async def get_seen_ids(self, group_id: str, username: str) -> list[str]:
        """Get seen IDs for a group/user pair."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.get_seen_ids, self._storage_group_id(group_id), username
        )

    async def add_seen_ids(
        self,
        group_id: str,
        username: str,
        status_ids: list[str],
        *,
        handled: bool = False,
    ) -> None:
        """Add seen IDs for a group/user pair."""
        sqlite = await self._ensure_sqlite_connected()
        await asyncio.to_thread(
            sqlite.add_seen_ids,
            self._storage_group_id(group_id),
            username,
            status_ids,
            handled=handled,
        )

    async def get_group_handled_seen_map(self, group_id: str) -> dict[str, list[str]]:
        """Get terminally handled seen IDs for cross-source recovery."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.get_group_handled_seen_map, self._storage_group_id(group_id)
        )

    async def apply_baseline_reset(self, group_id: str, token: str) -> None:
        sqlite = await self._ensure_sqlite_connected()
        await asyncio.to_thread(
            sqlite.apply_baseline_reset, self._storage_group_id(group_id), token
        )

    async def get_pending_baselines(self, group_id: str) -> set[str]:
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.get_pending_baselines, self._storage_group_id(group_id)
        )

    async def get_group_scan_watermarks(self, group_id: str) -> dict[str, list[str]]:
        """Get initialized scan anchor windows for every user in a group."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.get_group_scan_watermarks,
            self._storage_group_id(group_id),
        )

    async def set_scan_watermark(
        self,
        group_id: str,
        username: str,
        status_ids: list[str] | str | None = None,
    ) -> None:
        """Set one user's scan anchor window and mark the source initialized."""
        sqlite = await self._ensure_sqlite_connected()
        await asyncio.to_thread(
            sqlite.set_scan_watermark,
            self._storage_group_id(group_id),
            username,
            status_ids,
        )

    async def clear_seen_records(self, group_id: str | None = None) -> int:
        """Clear SQLite seen records for a group, or all groups when omitted."""
        sqlite = await self._ensure_sqlite_connected()
        storage_group_id = self._storage_group_id(group_id) if group_id else None
        return await asyncio.to_thread(sqlite.clear_seen_tweets, storage_group_id)

    async def count_seen_records_by_group(self) -> dict[str, int]:
        """Return read-only per-group seen tweet counts."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(sqlite.count_seen_tweets_by_group)

    async def delete_legacy_seen_kv(self) -> bool:
        """Delete legacy KV seen data so it cannot resurrect after reinstall."""
        delete_kv_data = getattr(self.owner, "delete_kv_data", None)
        if not callable(delete_kv_data):
            logger.warning(
                "[NitterTweets] 检测到旧 KV seen 数据，但 owner 不支持 delete_kv_data()"
            )
            return False

        try:
            for key in (self.seen_store.key, KV_KEY_SEEN_BY_TARGET):
                await delete_kv_data(key)
        except Exception as exc:
            logger.warning(f"[NitterTweets] 删除旧 KV seen 数据失败: {exc}")
            return False
        return True

    async def delete_group_runtime_data(self, group_id: str) -> dict[str, int]:
        """Delete one group's runtime rows from SQLite."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.delete_group_runtime_data, self._storage_group_id(group_id)
        )

    async def delete_orphan_group_runtime_data(self, group_id: str) -> dict[str, int]:
        """Delete raw orphan group rows without legacy global aliasing."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.delete_group_runtime_data,
            normalize_stable_group_id(group_id),
        )

    async def record_push_history(
        self,
        group_id: str,
        username: str,
        tweet,
        target_umo: str,
        source: str,
        instance: str = "",
        delivery_status: str = "success",
        delivery_error: str = "",
    ) -> int:
        """Record one successful or partially delivered push."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(
            sqlite.record_push_history,
            self._storage_group_id(group_id),
            username,
            tweet,
            target_umo,
            source,
            instance,
            None,
            delivery_status,
            delivery_error,
        )

    async def get_push_history(
        self,
        group_id: str = "",
        username: str = "",
        limit: int = 50,
        offset: int = 0,
        status: str = "",
    ) -> list[PushHistoryRecord]:
        """Return recent push history for all delivery outcomes."""
        sqlite = await self._ensure_sqlite_connected()
        storage_group_id = self._storage_group_id(group_id) if group_id else ""
        return await asyncio.to_thread(
            sqlite.get_push_history,
            storage_group_id,
            username,
            limit,
            offset,
            status,
        )

    async def count_push_history(
        self, group_id: str = "", username: str = "", status: str = ""
    ) -> int:
        """Return count of grouped push history records."""
        sqlite = await self._ensure_sqlite_connected()
        storage_group_id = self._storage_group_id(group_id) if group_id else ""
        return await asyncio.to_thread(
            sqlite.count_push_history,
            storage_group_id,
            username,
            status,
        )

    async def get_push_history_group_summaries(self) -> list[PushHistoryGroupSummary]:
        """Return push history counts by stable group id."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(sqlite.get_push_history_group_summaries)

    async def get_push_history_record(self, record_id: int) -> PushHistoryRecord | None:
        """Return one push history record."""
        sqlite = await self._ensure_sqlite_connected()
        return await asyncio.to_thread(sqlite.get_push_history_record, record_id)

    def initial_seen_ids(self, ids: list[str]) -> list[str]:
        """Build an initial limited seen ID list."""
        return self.seen_store.initial_seen_ids(ids)

    def merge_seen_ids(self, new_ids: list[str], old_ids: list[str]) -> list[str]:
        """Merge seen IDs with the legacy-compatible limit/order helper."""
        return self.seen_store.merge_seen_ids(new_ids, old_ids)

    def close(self) -> None:
        """Close the SQLite connection."""
        if self.sqlite:
            self.sqlite.close()

    def _storage_group_id(self, group_id: str | None) -> str:
        normalized = normalize_stable_group_id(group_id or "")
        if self._legacy_global_aliases_default and normalized == LEGACY_GLOBAL_GROUP_ID:
            return DEFAULT_GROUP_ID
        return normalized

    @staticmethod
    def _has_seen_data(grouped_seen_map: dict[str, dict[str, list[str]]]) -> bool:
        return any(
            bool(status_ids)
            for seen_map in grouped_seen_map.values()
            for status_ids in seen_map.values()
        )
