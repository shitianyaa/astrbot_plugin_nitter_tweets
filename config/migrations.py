"""Versioned startup upgrades with rollback and legacy schedule safeguards."""

from __future__ import annotations

import copy
import re

try:
    from ..shared.group_ids import (
        DEFAULT_GROUP_ALIASES,
        is_default_group,
        normalize_group_id,
    )
    from ..shared.observability import safe_log
    from .groups import (
        TWEET_GROUP_TEMPLATE_KEY_FIELD,
        TWEET_GROUP_TEMPLATE_KEY_LEGACY,
        is_retired_group,
        ensure_tweet_group_template_keys,
        sanitize_removed_feature_config,
    )
    from .reader import config_get, parse_config_bool
except ImportError:
    from shared.group_ids import (
        DEFAULT_GROUP_ALIASES,
        is_default_group,
        normalize_group_id,
    )
    from shared.observability import safe_log
    from config.groups import (
        TWEET_GROUP_TEMPLATE_KEY_FIELD,
        TWEET_GROUP_TEMPLATE_KEY_LEGACY,
        is_retired_group,
        ensure_tweet_group_template_keys,
        sanitize_removed_feature_config,
    )
    from config.reader import config_get, parse_config_bool

CONFIG_VERSION_KEY = "_config_version"
CURRENT_CONFIG_VERSION = 1


def _parse_config_version(raw_ver) -> int | None:
    # bool 是 int 的子类，不能把 True 当作已完成升级。
    if isinstance(raw_ver, bool):
        return None
    if isinstance(raw_ver, float) and not raw_ver.is_integer():
        return None
    try:
        return max(0, int(raw_ver))
    except (TypeError, ValueError, OverflowError):
        return None


def config_upgrade_pending(config) -> bool:
    """A failed upgrade must not activate legacy timers on the live config."""
    version = _parse_config_version(config.get(CONFIG_VERSION_KEY, 0))
    return version is None or version < CURRENT_CONFIG_VERSION


def migrate_plugin_config(config) -> bool:
    """Upgrade a plain snapshot and persist only a complete, changed draft."""
    applying = False
    try:
        original = copy.deepcopy(dict(config))
        draft = copy.deepcopy(original)
        version = _parse_config_version(draft.get(CONFIG_VERSION_KEY, 0))
        if version is None:
            safe_log("warning", "配置结构版本 _config_version 无效，按版本 0 迁移")
            version = 0
        if version > CURRENT_CONFIG_VERSION:
            safe_log(
                "warning",
                "配置来自更高版本插件，跳过自动改写，宿主可能已清洗未知键",
                reason=f"_config_version={version} > {CURRENT_CONFIG_VERSION}",
            )
            return False

        disabled = []
        if version < CURRENT_CONFIG_VERSION:
            disabled = _upgrade_config_v1(draft)
            draft[CONFIG_VERSION_KEY] = CURRENT_CONFIG_VERSION

        sanitize_removed_feature_config(draft)
        ensure_tweet_group_template_keys(draft, save=False)
        # Python 字典相等时 True 与 1 无法区分，非法布尔版本仍须写回整数。
        if version == CURRENT_CONFIG_VERSION and draft == original:
            return False

        applying = True
        config.clear()
        config.update(draft)
        save_config = getattr(config, "save_config", None)
        if callable(save_config):
            save_config()
    except Exception as exc:
        if applying:
            config.clear()
            config.update(original)
        safe_log("warning", "配置迁移失败，已回滚，下次启动重试", error=exc)
        return False

    for group in disabled:
        name = str(group.get("name") or "").strip()
        identifier = group["group_id"]
        safe_log(
            "warning",
            "检测到 v2.4 或更早版本的旧分组，为防误推已自动停用并将检查间隔归零、清空每日时间，"
            "请核对后手动启用或使用 v2.6.1 过渡迁移",
            group_id=f"{name} ({identifier})" if name else identifier,
        )
    return True


def _upgrade_config_v1(draft: dict) -> list[dict]:
    """Consume legacy schedule switches exactly once, before structural cleanup."""
    push = draft.get("push")
    if isinstance(push, dict):
        _normalize_target_blocked_users_list(push)
    # 与结构归一化和调度读取使用同一来源，避免漏掉兼容读取的旧组。
    groups = config_get(draft, "tweet_groups", [])
    if isinstance(groups, dict):
        groups = [groups]
    if not isinstance(groups, list):
        return []

    disabled = []
    for group in groups:
        if not isinstance(group, dict) or is_retired_group(group):
            continue
        if _has_legacy_schedule(group):
            group.pop("interval_check_enabled", None)
            group.update(enabled=False, check_interval_minutes=0, daily_check_times=[])
            disabled.append(group)
        elif "daily_check_enabled" in group and not parse_config_bool(
            group.get("daily_check_enabled"), False
        ):
            group["daily_check_times"] = []
        group["daily_check_enabled"] = True
    return disabled


_MODERN_GROUP_SCHEDULE_KEYS = frozenset(
    {
        "enabled",
        "check_interval_minutes",
        "daily_check_enabled",
        "daily_check_times",
        "notify_no_updates",
        "translate_enabled",
        "filter_reposts_enabled",
    }
)
_DEFAULT_GROUP_ALIAS_KEYS = frozenset(
    normalize_group_id(alias) for alias in DEFAULT_GROUP_ALIASES
)


def _is_legacy_v24_default_group(group: dict) -> bool:
    """Detect v2.4 auto-migrated default groups that relied on global schedule."""
    if _MODERN_GROUP_SCHEDULE_KEYS & group.keys():
        return False
    group_id = str(group.get("group_id") or "").strip()
    if group_id and is_default_group(group_id):
        return True
    name = str(group.get("name") or "").strip()
    if name == "旧版博主订阅":
        return True
    raw_aliases = group.get("aliases")
    if isinstance(raw_aliases, (list, tuple, set)):
        alias_keys = {normalize_group_id(str(item or "")) for item in raw_aliases}
        if alias_keys & _DEFAULT_GROUP_ALIAS_KEYS:
            return True
    return False


def _has_legacy_schedule(group: dict) -> bool:
    if "interval_check_enabled" in group:
        return True
    # 仅缺字段也可能是新版导入的精简分组，必须另有旧版特征。
    if {
        "check_interval_minutes",
        "notify_no_updates",
        "translate_enabled",
    } & group.keys():
        return False
    return (
        "check_on_startup" in group
        or "scheduled_fetch_limit" in group
        or "schedule_enabled" in group
        or group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD) == TWEET_GROUP_TEMPLATE_KEY_LEGACY
        or _is_legacy_v24_default_group(group)
    )


def _normalize_target_blocked_users_list(push: dict) -> None:
    value = push.get("target_blocked_users")
    if isinstance(value, dict):
        push["target_blocked_users"] = [
            {
                "target_umo": str(target),
                "blocked_users": _normalize_target_blocked_users(users),
            }
            for target, users in value.items()
        ]


def _normalize_target_blocked_users(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = re.split(r"[\n,\uFF0C]+", value)
    elif isinstance(value, list):
        items = value
    else:
        items = [value]
    return [str(item).strip() for item in items if str(item).strip()]
