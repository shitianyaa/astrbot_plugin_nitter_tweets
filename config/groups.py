"""Tweet group templates, stable identifiers and structural cleanup."""

from __future__ import annotations

try:
    from ..shared.group_ids import infer_legacy_group_id_from_name, normalize_group_id
    from ..shared.observability import safe_log
    from .reader import config_get, config_set, resolve_media_only_mode
except ImportError:
    from shared.group_ids import infer_legacy_group_id_from_name, normalize_group_id
    from shared.observability import safe_log
    from config.reader import config_get, config_set, resolve_media_only_mode

TWEET_GROUP_TEMPLATE_KEY_FIELD = "__template_key"
# Legacy single template used before separate subscription templates.
TWEET_GROUP_TEMPLATE_KEY_LEGACY = "group"
TWEET_GROUP_TEMPLATE_KEY_BLOGGER = "blogger"
TWEET_GROUP_TEMPLATE_KEY_LIST = "list"
# Default template for pure blogger / unspecified groups (incl. old "用户分组").
TWEET_GROUP_TEMPLATE_KEY = TWEET_GROUP_TEMPLATE_KEY_BLOGGER
TWEET_GROUP_TEMPLATE_KEYS = frozenset(
    {
        TWEET_GROUP_TEMPLATE_KEY_BLOGGER,
        TWEET_GROUP_TEMPLATE_KEY_LIST,
        TWEET_GROUP_TEMPLATE_KEY_LEGACY,
    }
)
IGNORED_TWEET_GROUP_CONFIG_KEYS = frozenset(
    {
        "scheduled_fetch_limit",
        "check_on_startup",
        "send_target_interval",
        "send_user_interval",
    }
)

REMOVED_FEATURE_CONFIG_GROUPS = frozenset({"ai_comment", "ai_vision", "deferred"})
REMOVED_FEATURE_CONFIG_KEYS = frozenset(
    {
        "html_min_interval",
        "media_transport_base64_max_mb",
        "retry_attempts",
        "retry_delay_seconds",
        "storage_backend",
        "translate_chinese_ratio_threshold",
        "translate_min_chars",
        "brief_log_enabled",
        "concurrent_fetch_enabled",
        "fetch_concurrency",
        "concurrent_prepare_enabled",
        "prepare_concurrency",
        "comment_enabled",
        "comment_provider_id",
        "comment_probability",
        "comment_max_chars",
        "comment_prompt",
        "vision_enabled",
        "vision_provider_id",
        "vision_probability",
        "vision_prompt",
        "vision_max_images",
        "vision_max_total",
        "deferred_publish_enabled",
        "deferred_publish_times",
        "deferred_publish_batch_limit",
        "deferred_prefetch_media",
        "deferred_media_retention_hours",
        "deferred_media_download_interval_seconds",
        "scheduled_fetch_limit",
        "user_agent",
        "media_user_agent",
        "xdown_api_url",
    }
)
REMOVED_FEATURE_CONFIG_NAMES = (
    REMOVED_FEATURE_CONFIG_GROUPS | REMOVED_FEATURE_CONFIG_KEYS
)


def sanitize_removed_feature_config(config) -> bool:
    """Remove configuration left by deleted or retired features."""
    return _sanitize_removed_feature_value(config)


def sanitize_removed_feature_group(group: dict) -> bool:
    """Remove deleted and ignored fields before a tweet group is persisted."""
    if is_retired_group(group):
        return False
    changed = _sanitize_removed_feature_value(group)
    if _sanitize_ignored_tweet_group_config(group):
        changed = True
    return changed


def _sanitize_removed_feature_value(value, *, in_groups: bool = False) -> bool:
    changed = False
    if isinstance(value, dict):
        if in_groups and is_retired_group(value):
            return False
        for key in list(value):
            if key in REMOVED_FEATURE_CONFIG_NAMES:
                del value[key]
                changed = True
                continue
            if _sanitize_removed_feature_value(
                value[key], in_groups=key == "tweet_groups"
            ):
                changed = True
    elif isinstance(value, list):
        for item in value:
            if _sanitize_removed_feature_value(item, in_groups=in_groups):
                changed = True
    return changed


def _sanitize_ignored_tweet_group_config(group: dict) -> bool:
    changed = False
    for key in IGNORED_TWEET_GROUP_CONFIG_KEYS:
        if key in group:
            del group[key]
            changed = True
    return changed


def ensure_tweet_group_template_keys(config, *, save: bool = True) -> bool:
    raw_groups = config_get(config, "tweet_groups", []) or []
    if isinstance(raw_groups, dict):
        if is_retired_group(raw_groups):
            return False
        groups = [raw_groups]
        changed = True
    elif isinstance(raw_groups, list):
        groups = raw_groups
        changed = False
    else:
        return False

    if _ensure_tweet_group_template_keys(groups):
        changed = True
    if _ensure_tweet_group_stable_ids(groups):
        changed = True

    if not changed:
        return False

    config_set(config, "tweet_groups", groups)
    save_config = getattr(config, "save_config", None)
    if save and callable(save_config):
        save_config()
    return True


def _is_empty_value(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _ensure_tweet_group_template_keys(groups: list) -> bool:
    changed = False
    for group in groups:
        if not isinstance(group, dict) or is_retired_group(group):
            continue
        if _sanitize_ignored_tweet_group_config(group):
            changed = True
        if "media_only_enabled" in group:
            mode = resolve_media_only_mode(group["media_only_enabled"])
            if group["media_only_enabled"] != mode:
                group["media_only_enabled"] = mode
                changed = True
        if _ensure_tweet_group_template_key(group):
            changed = True
    return changed


def _ensure_tweet_group_stable_ids(groups: list) -> bool:
    # 先预留所有显式 ID，避免前面的缺失项抢占后面分组的历史记录。
    existing = {
        normalize_group_id(group["group_id"])
        for group in groups
        if isinstance(group, dict) and is_retired_group(group) and group.get("group_id")
    }
    missing_id: list[dict] = []
    duplicate_id: list[tuple[dict, str]] = []
    for group in groups:
        if not isinstance(group, dict) or is_retired_group(group):
            continue
        raw_id = str(group.get("group_id") or "").strip()
        group_id = normalize_group_id(raw_id)
        if not raw_id:
            missing_id.append(group)
        elif group_id not in existing:
            existing.add(group_id)
        else:
            duplicate_id.append((group, raw_id))

    def assign_id(group: dict) -> str:
        candidate = infer_legacy_group_id_from_name(group.get("name") or "")
        if not candidate or candidate in existing:
            candidate = _next_generated_group_id(existing)
        group["group_id"] = candidate
        existing.add(candidate)
        return candidate

    for group in missing_id:
        assign_id(group)

    for group, old_id in duplicate_id:
        candidate = assign_id(group)
        group["enabled"] = False
        safe_log(
            "warning",
            "检测到重复分组 ID，已重新分配稳定 ID 并默认停用，请核对后手动启用",
            old_group_id=old_id,
            group_id=candidate,
        )

    return bool(missing_id or duplicate_id)


def _next_generated_group_id(existing: set[str], start_index: int = 1) -> str:
    counter = max(1, int(start_index or 1))
    while True:
        candidate = f"group_{counter}"
        if candidate not in existing:
            return candidate
        counter += 1


def _has_subscription_data(value: object) -> bool:
    if isinstance(value, (list, tuple, set)):
        return any(not _is_empty_value(item) for item in value)
    return not _is_empty_value(value)


def is_retired_group(group: dict) -> bool:
    """Keep retired subscriptions out of scheduling and configuration writes."""
    kind = str(group.get("group_type") or "").strip().lower()
    template = str(group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD) or "").strip().lower()
    if kind in {"tag", "search", "query", "keyword"} or template == "tag":
        return True
    return (
        "watch_queries" in group
        and kind not in {"blogger", "user", "users", "list", "lists"}
        and not _has_subscription_data(group.get("watch_users"))
        and not _has_subscription_data(group.get("watch_lists"))
    )


def resolve_tweet_group_type(group: dict) -> str | None:
    """Resolve a stored group without modifying it or reviving retired sources."""
    if is_retired_group(group):
        return None
    kind = str(group.get("group_type") or "").strip().lower()
    if kind in {"blogger", "user", "users"}:
        return TWEET_GROUP_TEMPLATE_KEY_BLOGGER
    if kind in {"list", "lists"}:
        return TWEET_GROUP_TEMPLATE_KEY_LIST
    users = _has_subscription_data(group.get("watch_users"))
    lists = _has_subscription_data(group.get("watch_lists"))
    if users != lists:
        return (
            TWEET_GROUP_TEMPLATE_KEY_LIST if lists else TWEET_GROUP_TEMPLATE_KEY_BLOGGER
        )
    template = str(group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD) or "").strip().lower()
    return (
        TWEET_GROUP_TEMPLATE_KEY_LIST
        if template == "list"
        else TWEET_GROUP_TEMPLATE_KEY_BLOGGER
    )


def resolve_tweet_group_template_key(group: dict) -> str | None:
    """Map a stored group to its AstrBot template_list key."""
    return resolve_tweet_group_type(group)


def _ensure_tweet_group_template_key(group: dict) -> bool:
    """Align both type hints without deleting inactive subscription lists."""
    desired = resolve_tweet_group_type(group)
    if (
        desired is None
        or group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD)
        == group.get("group_type")
        == desired
    ):
        return False
    group[TWEET_GROUP_TEMPLATE_KEY_FIELD] = desired
    group["group_type"] = desired
    return True
