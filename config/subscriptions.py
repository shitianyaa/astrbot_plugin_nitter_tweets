from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

try:
    from ..shared import normalize_username
    from ..shared.group_ids import (
        DEFAULT_GROUP_ALIASES,
        DEFAULT_GROUP_ID,
        DEFAULT_GROUP_NAME,
        normalize_group_id,
    )
    from ..shared.observability import safe_log, sanitize_diagnostic
    from ..shared.scheduler_access import check_lock, ensure_storage_ready
    from ..shared.watch_query import encode_watch_query
    from .compat import (
        TWEET_GROUP_TEMPLATE_KEY,
        TWEET_GROUP_TEMPLATE_KEY_FIELD,
        config_get,
        config_set,
    )
except ImportError:
    from config.compat import (
        TWEET_GROUP_TEMPLATE_KEY,
        TWEET_GROUP_TEMPLATE_KEY_FIELD,
        config_get,
        config_set,
    )
    from shared import normalize_username
    from shared.group_ids import (
        DEFAULT_GROUP_ALIASES,
        DEFAULT_GROUP_ID,
        DEFAULT_GROUP_NAME,
        normalize_group_id,
    )
    from shared.observability import safe_log, sanitize_diagnostic
    from shared.scheduler_access import check_lock, ensure_storage_ready
    from shared.watch_query import encode_watch_query

if TYPE_CHECKING:
    try:
        from ..scheduler import ScheduleGroup
    except ImportError:
        from scheduler import ScheduleGroup


def normalize_import_username(value: str) -> str:
    value = str(value or "").strip()
    if value.startswith("@"):
        value = value[1:].strip()
    if value.startswith(("http://", "https://")) or "/" in value:
        return ""
    return normalize_username(value)


def default_import_group(config_reader) -> ScheduleGroup:
    """Resolve the default group without inserting it for a no-op request."""
    return config_reader.schedule_group(
        DEFAULT_GROUP_ID, log_invalid_targets=False
    ) or config_reader.global_group(log_invalid_targets=False)


def ensure_default_import_group(config, config_reader) -> ScheduleGroup:
    group = config_reader.schedule_group(DEFAULT_GROUP_ID, log_invalid_targets=False)
    if group is not None:
        return group

    raw_groups = config_get(config, "tweet_groups", []) or []
    if isinstance(raw_groups, dict):
        raw_groups = [raw_groups]
    elif not isinstance(raw_groups, list):
        raw_groups = []

    default_group = {
        TWEET_GROUP_TEMPLATE_KEY_FIELD: TWEET_GROUP_TEMPLATE_KEY,
        "name": DEFAULT_GROUP_NAME,
        "group_id": DEFAULT_GROUP_ID,
        "aliases": list(DEFAULT_GROUP_ALIASES),
        "enabled": False,
        "watch_users": [],
        "push_targets": [],
    }
    raw_groups.insert(0, default_group)
    config_set(config, "tweet_groups", raw_groups)

    parsed = config_reader.parse_schedule_group(
        default_group, 1, log_invalid_targets=False
    )
    if parsed is None:
        raise RuntimeError("无法创建默认分组配置")
    return parsed


def _find_import_group(config, config_reader, group: ScheduleGroup):
    raw_groups = config_get(config, "tweet_groups", []) or []
    items = [raw_groups] if isinstance(raw_groups, dict) else raw_groups
    target = normalize_group_id(group.group_id)
    if isinstance(items, list):
        for index, raw in enumerate(items, 1):
            parsed = config_reader.parse_schedule_group(
                raw, index, log_invalid_targets=False
            )
            if parsed and normalize_group_id(parsed.group_id) == target:
                return raw_groups, raw, parsed
    raise RuntimeError(f"未找到分组配置：{group.name} ({group.group_id})")


def set_import_group_users(
    config,
    config_reader,
    group: ScheduleGroup | None,
    users: list[str],
) -> None:
    if group is None or group.group_id == DEFAULT_GROUP_ID:
        if users:
            group = ensure_default_import_group(config, config_reader)
        else:
            group = config_reader.schedule_group(
                DEFAULT_GROUP_ID, log_invalid_targets=False
            )
            if group is None:
                return

    groups, raw, parsed = _find_import_group(config, config_reader, group)
    if not parsed.is_blogger_group:
        raise RuntimeError("仅博主分组支持导入或删除关注账号")
    # 批量增删只编辑有效项，保留隔离的无效条目供后续修复。
    raw["watch_users"] = [*users, *parsed.users_info.invalid_entries]
    config_set(config, "tweet_groups", groups)


def set_import_group_queries(
    config,
    config_reader,
    group: ScheduleGroup | None,
    queries: list[Any],
) -> None:
    """Persist tag queries using the schema-compatible reversible strings."""
    if group is None:
        raise RuntimeError("标签订阅必须指定标签分组")
    groups, raw, parsed = _find_import_group(config, config_reader, group)
    if not parsed.is_tag_group:
        raise RuntimeError("标签订阅必须指定标签分组")
    valid = config_reader.parse_watch_queries(queries).queries
    raw["group_type"] = "tag"
    raw["watch_queries"] = [encode_watch_query(item.query, item.type) for item in valid]
    raw["watch_queries"].extend(parsed.queries_info.raw_invalid_entries)
    raw["watch_users"] = []
    config_set(config, "tweet_groups", groups)


async def sync_import_config_groups(scheduler: Any) -> str:
    async with check_lock(scheduler):
        return await _sync_import_config_groups_locked(scheduler)


async def _sync_import_config_groups_locked(scheduler: Any) -> str:
    try:
        if not await ensure_storage_ready(scheduler):
            return "调度存储初始化未完成，请稍后重试"
        schedule_groups = scheduler.config_reader.schedule_groups(
            log_invalid_targets=False
        )
        await scheduler.storage.migrate_and_sync(schedule_groups)
    except Exception as exc:
        error = sanitize_diagnostic(exc) or type(exc).__name__
        safe_log("warning", "subscription_sync_failed", error=error)
        return error
    return ""


def save_subscription_config(config) -> str:
    save_config = getattr(config, "save_config", None)
    if callable(save_config):
        try:
            save_config()
        except Exception as exc:
            error = sanitize_diagnostic(exc) or type(exc).__name__
            safe_log("warning", "subscription_save_failed", error=error)
            return error
        return ""
    return "当前配置对象不支持 save_config()"


class PushConfigEdit:
    """Stage a synchronous push edit, preserving legacy group aliases on rollback."""

    def __init__(self, config):
        self.config = config
        self.original = {
            key: config[key] for key in ("push", "tweet_groups") if key in config
        }
        # A migrated config may share a list between push and the legacy key.
        self.draft = deepcopy(self.original)

    def save(self) -> str:
        if not callable(getattr(self.config, "save_config", None)):
            return "当前配置对象不支持 save_config()"
        saved = False
        try:
            self.config.update(self.draft)
            error = save_subscription_config(self.config)
            saved = not error
            return error
        finally:
            if not saved:
                for key in self.draft:
                    if key in self.original:
                        self.config[key] = self.original[key]
                    else:
                        self.config.pop(key, None)


def save_target_blacklist(config, reader, info, target: str, users: list[str]) -> str:
    """Replace only the selected target, including all of its duplicate entries."""
    entries = [
        (persist_text, raw_users)
        for normalized, persist_text, raw_users in info.raw_entries
        if normalized != target
    ]
    if users:
        entries.append((target, users))
    edit = PushConfigEdit(config)
    config_set(
        edit.draft,
        "target_blocked_users",
        reader.serialize_target_blocked_users(entries),
    )
    return edit.save()


@dataclass(slots=True)
class SubscriptionChange:
    affected: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)
    total_after: int = 0
    saved: bool = False
    save_error: str = ""
    sync_error: str = ""


async def change_subscriptions_locked(
    config, scheduler, group: ScheduleGroup, entries: list[str], *, delete: bool
) -> SubscriptionChange:
    """Caller holds check_lock from group resolution through the final sync."""
    if group.is_tag_group:
        sources = {
            item.account_key: encode_watch_query(item.query, item.type)
            for item in group.queries
        }
    elif group.is_blogger_group:
        sources = {user.lower(): user for user in group.users}
    else:
        raise ValueError("List 分组不支持博主或标签订阅操作")

    result = SubscriptionChange(total_after=len(sources))
    seen: set[str] = set()
    for raw in entries:
        if group.is_tag_group:
            queries = scheduler.config_reader.parse_watch_queries([raw]).queries
            if not queries:
                result.invalid.append(raw)
                continue
            item = queries[0]
            name = item.query
            key = item.account_key
            value = encode_watch_query(name, item.type)
        else:
            name = normalize_import_username(raw)
            key = name.lower()
            value = name
        if not name:
            result.invalid.append(raw)
        elif key in seen or (not delete and key in sources):
            result.duplicates.append(raw)
        else:
            seen.add(key)
            if not delete:
                sources[key] = value
                result.affected.append(value)
            elif key in sources:
                result.affected.append(sources.pop(key))
            else:
                result.missing.append(name)

    if not result.affected:
        return result
    edit = PushConfigEdit(config)
    setter = set_import_group_queries if group.is_tag_group else set_import_group_users
    setter(edit.draft, scheduler.config_reader, group, list(sources.values()))
    result.save_error = edit.save()
    if result.save_error:
        result.affected.clear()
        return result
    result.saved = True
    result.total_after = len(sources)
    result.sync_error = await _sync_import_config_groups_locked(scheduler)
    return result
