from __future__ import annotations

import copy
import re

try:
    from ..shared.group_ids import (
        DEFAULT_GROUP_ALIASES,
        DEFAULT_GROUP_ID,
        DEFAULT_GROUP_NAME,
        infer_legacy_group_id_from_name,
        normalize_group_id,
        normalize_stable_group_id,
    )
except ImportError:
    from shared.group_ids import (
        DEFAULT_GROUP_ALIASES,
        DEFAULT_GROUP_ID,
        DEFAULT_GROUP_NAME,
        infer_legacy_group_id_from_name,
        normalize_group_id,
        normalize_stable_group_id,
    )

LEGACY_CONFIG_MIGRATION_KEY = "_legacy_grouped_config_migrated"
DEFAULT_GROUP_CONFIG_MIGRATION_KEY = "_default_group_config_migrated"
GROUP_SCHEDULE_MIGRATION_KEY = "_group_schedule_migrated"
GROUP_CONTENT_POLICY_MIGRATION_KEY = "_group_content_policy_migrated"
# Keep the 0.16 cleanup pass independent from the older send-delete migration
# so users who completed the old migration still receive the current cleanup.
MEDIA_CACHE_CLEANUP_MIGRATION_KEY = "_media_cache_cleanup_v16_migrated"
# Keep the old key available for existing configs and callers. It is no
# longer used as the guard for the current cleanup pass.
MEDIA_CACHE_SEND_DELETE_MIGRATION_KEY = "_media_cache_send_delete_migrated"
MAX_VIDEO_DURATION_GROUP_MIGRATION_KEY = "_max_video_duration_grouped_config_migrated"
VIDEO_RESOLUTION_PREFERENCE_MIGRATION_KEY = "_video_resolution_preference_migrated"
DEFAULT_MAX_VIDEO_DURATION_MINUTES = 8.0
TARGET_BLOCKED_USERS_LIST_MIGRATION_KEY = "_target_blocked_users_list_migrated"
TWEET_GROUP_TEMPLATE_KEY_FIELD = "__template_key"
# Legacy single template name used by pre-tag-group configs.
TWEET_GROUP_TEMPLATE_KEY_LEGACY = "group"
TWEET_GROUP_TEMPLATE_KEY_BLOGGER = "blogger"
TWEET_GROUP_TEMPLATE_KEY_TAG = "tag"
TWEET_GROUP_TEMPLATE_KEY_LIST = "list"
# Default template for pure blogger / unspecified groups (incl. old "用户分组").
TWEET_GROUP_TEMPLATE_KEY = TWEET_GROUP_TEMPLATE_KEY_BLOGGER
TWEET_GROUP_TEMPLATE_KEYS = frozenset(
    {
        TWEET_GROUP_TEMPLATE_KEY_BLOGGER,
        TWEET_GROUP_TEMPLATE_KEY_TAG,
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

CONFIG_GROUP_BY_KEY = {
    "instances": "basic",
    "default_limit": "basic",
    "request_timeout": "basic",
    "cooldown_seconds": "basic",
    "filter_reposts_enabled": "basic",
    "filter_manual_and_preview_sensitive_enabled": "basic",
    "auto_parse_tweet_links_enabled": "basic",
    "link_preview_group_mode": "basic",
    "link_preview_groups": "basic",
    "link_preview_preferred_source": "basic",
    "link_preview_arbiter_enabled": "basic",
    "search_cooldown_seconds": "basic",
    "search_default_limit": "basic",
    "search_max_limit": "basic",
    "search_sort": "basic",
    "html_max_pages": "basic",
    "html_request_timeout": "basic",
    "fetch_backend": "basic",
    "http_proxy_scope": "basic",
    "http_proxy_url": "basic",
    "send_image_attachments": "media",
    "send_video_attachments": "media",
    "media_quality": "media",
    "max_video_duration_minutes": "media",
    "max_media_per_tweet": "media",
    "media_timeout": "media",
    "media_max_size_mb": "media",
    "translate_enabled": "ai_translation",
    "translation_provider_id": "ai_translation",
    "translate_thinking_mode": "ai_translation",
    "translate_batch_enabled": "ai_translation",
    "translate_batch_size": "ai_translation",
    "translate_batch_max_tokens": "ai_translation",
    "translate_max_chars": "ai_translation",
    "translate_prompt": "ai_translation",
    "translate_system_prompt": "ai_translation",
    "translate_prompt_template": "ai_translation",
    "show_original_when_translated": "ai_translation",
    "schedule_enabled": "schedule",
    "notify_no_updates": "schedule",
    "interval_check_enabled": "schedule",
    "check_interval_minutes": "schedule",
    "daily_check_enabled": "schedule",
    "daily_check_times": "schedule",
    "send_batch_summary_enabled": "push",
    "merge_tweet_threshold": "push",
    "forward_reject_plain_fallback_enabled": "push",
    "merge_scheduled_updates": "push",
    "send_target_interval": "push",
    "send_user_interval": "push",
    "manual_send_interval": "push",
    "target_blocked_users": "push",
    "tweet_groups": "push",
    "platform_id": "basic",
}

MIGRATABLE_CONFIG_KEYS = {
    "instances",
    "default_limit",
    "request_timeout",
    "cooldown_seconds",
    "auto_parse_tweet_links_enabled",
    "link_preview_group_mode",
    "link_preview_groups",
    "link_preview_preferred_source",
    "link_preview_arbiter_enabled",
    "search_cooldown_seconds",
    "search_default_limit",
    "search_max_limit",
    "search_sort",
    "html_max_pages",
    "html_request_timeout",
    "send_image_attachments",
    "send_video_attachments",
    "media_quality",
    "max_media_per_tweet",
    "media_timeout",
    "media_max_size_mb",
    "translate_enabled",
    "translation_provider_id",
    "translate_thinking_mode",
    "translate_batch_enabled",
    "translate_batch_size",
    "translate_batch_max_tokens",
    "translate_max_chars",
    "translate_prompt",
    "show_original_when_translated",
    "schedule_enabled",
    "notify_no_updates",
    "interval_check_enabled",
    "check_interval_minutes",
    "daily_check_enabled",
    "daily_check_times",
    "merge_tweet_threshold",
    "send_target_interval",
    "send_user_interval",
    "manual_send_interval",
    "tweet_groups",
}

# 宿主启动时按 schema 保留旧值，迁移后清空，避免下次加载重新补键。
LEGACY_SUBSCRIPTION_KEYS = ("watch_users", "push_targets")

DEFAULT_GROUP_MIGRATION_KEYS = {
    "interval_check_enabled",
    "daily_check_enabled",
    "daily_check_times",
    "filter_plain_text_enabled",
}

LIST_MERGE_KEYS = {
    "watch_users",
    "push_targets",
    "daily_check_times",
    "aliases",
}


def config_get(config, key: str, default=None):
    group_name = CONFIG_GROUP_BY_KEY.get(key)
    if group_name:
        group = _dict_get(config, group_name, {})
        if isinstance(group, dict) and key in group:
            return group.get(key, default)
    return _dict_get(config, key, default)


def fetch_proxy_url(config, source: str) -> str | None:
    """Return None for the existing route, or a URL to validate before fetching."""
    scope = str(config_get(config, "http_proxy_scope", "off")).strip().lower()
    if scope == "off" or (scope in {"api", "nitter"} and scope != source):
        return None
    if scope not in {"all", "api", "nitter"}:
        return ""
    return str(config_get(config, "http_proxy_url", "") or "")


def parse_config_bool(value, default: bool = False) -> bool:
    """Parse bool values consistently across migrated and WebUI configs."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {
            "1",
            "true",
            "yes",
            "on",
            "enable",
            "enabled",
            "是",
            "开",
            "开启",
        }:
            return True
        if normalized in {
            "0",
            "false",
            "no",
            "off",
            "disable",
            "disabled",
            "否",
            "关",
            "关闭",
        }:
            return False
        return default
    return bool(value)


def resolve_send_image_attachments(config) -> bool:
    """Resolve effective image-attachment delivery, including legacy fallbacks."""
    image_setting = config_get(config, "send_image_attachments", None)
    if image_setting is None:
        return parse_config_bool(
            config_get(config, "download_media", True), True
        ) and parse_config_bool(config_get(config, "download_images", True), True)
    return parse_config_bool(image_setting, True)


def resolve_send_video_attachments(config) -> bool:
    """Resolve effective video/GIF-attachment delivery."""
    return parse_config_bool(config_get(config, "send_video_attachments", False), False)


def resolve_media_transport_base64_max_mb(config) -> float:
    """Built-in per-file ceiling for base64 delivery, in MB."""
    return 8.0


def resolve_show_original_when_translated(config) -> bool:
    """Global AI toggle: show original body when a translation exists."""
    return parse_config_bool(
        config_get(config, "show_original_when_translated", True), True
    )


def resolve_hide_original_when_translated(config) -> bool:
    """Original-body policy for manual queries and link previews."""
    return not resolve_show_original_when_translated(config)


def resolve_manual_send_interval(config) -> float:
    """Seconds between sequential manual tweet messages (0 = no delay)."""
    try:
        value = float(config_get(config, "manual_send_interval", 0.0) or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    return max(0.0, min(60.0, value))


MEDIA_ONLY_MODES = ("完整推文", "仅媒体（保留作者）", "仅媒体（不含文字）")


def resolve_media_only_mode(value) -> str:
    """Accept legacy booleans and the current content-mode dropdown values."""
    if isinstance(value, str):
        value = value.strip()
        if value in MEDIA_ONLY_MODES:
            return value
    return MEDIA_ONLY_MODES[1 if parse_config_bool(value, False) else 0]


def media_only_unavailable_reason(
    config,
    *,
    media_only_enabled: bool = True,
) -> str:
    """Return why media-only mode cannot take effect.

    Default media_only_enabled=True reports global media availability only
    (used by WebUI so drafts can warn before the group toggle is saved).
    Pass media_only_enabled=False to short-circuit for a disabled group toggle
    (scheduler path). A non-empty reason alone does not mean the group enabled
    media-only; combine with the saved toggle / media_only_effective.
    """
    if not media_only_enabled:
        return ""
    image_enabled = resolve_send_image_attachments(config)
    video_enabled = resolve_send_video_attachments(config)
    if not (image_enabled or video_enabled):
        return "global_media_disabled"
    return ""


def sanitize_removed_feature_config(config) -> bool:
    """Remove configuration left by deleted or retired features."""
    return _sanitize_removed_feature_value(config)


def sanitize_removed_feature_group(group: dict) -> bool:
    """Remove deleted and ignored fields before a tweet group is persisted."""
    changed = _sanitize_removed_feature_value(group)
    if _sanitize_ignored_tweet_group_config(group):
        changed = True
    return changed


def migrate_legacy_grouped_config(config) -> bool:
    changed = sanitize_removed_feature_config(config)
    if parse_config_bool(_dict_get(config, DEFAULT_GROUP_CONFIG_MIGRATION_KEY, False)):
        # 旧迁移会保留原始字段，不能用它们覆盖之后的订阅修改。
        if _clear_legacy_subscription_keys(config):
            changed = True
    for raw_groups in (
        _dict_get(config, "tweet_groups", []),
        config_get(config, "tweet_groups", []),
    ):
        groups = [raw_groups] if isinstance(raw_groups, dict) else raw_groups
        if isinstance(groups, list):
            for group in groups:
                if isinstance(group, dict) and "media_only_enabled" in group:
                    mode = resolve_media_only_mode(group["media_only_enabled"])
                    if group["media_only_enabled"] != mode:
                        group["media_only_enabled"] = mode
                        changed = True
    if _migrate_video_resolution_preference(config):
        changed = True
    if _migrate_max_video_duration_grouped_config(config):
        changed = True
    if _migrate_target_blocked_users_to_list(config):
        changed = True
    if parse_config_bool(_dict_get(config, LEGACY_CONFIG_MIGRATION_KEY, False), False):
        save_config = getattr(config, "save_config", None)
        if changed and callable(save_config):
            save_config()
        return changed

    for key in MIGRATABLE_CONFIG_KEYS:
        group_name = CONFIG_GROUP_BY_KEY[key]
        if not _dict_has(config, key):
            continue

        legacy_value = _dict_get(config, key)
        group = _dict_get(config, group_name, {})
        if not isinstance(group, dict):
            group = {}
            changed = True

        if group.get(key) != legacy_value:
            group[key] = legacy_value
            config[group_name] = group
            changed = True

    config[LEGACY_CONFIG_MIGRATION_KEY] = True
    changed = True

    save_config = getattr(config, "save_config", None)
    if changed and callable(save_config):
        save_config()
    return changed


def _sanitize_removed_feature_value(value) -> bool:
    changed = False
    if isinstance(value, dict):
        for key in list(value):
            if key in REMOVED_FEATURE_CONFIG_NAMES:
                del value[key]
                changed = True
                continue
            if _sanitize_removed_feature_value(value[key]):
                changed = True
    elif isinstance(value, list):
        for item in value:
            if _sanitize_removed_feature_value(item):
                changed = True
    return changed


def _sanitize_ignored_tweet_group_config(group: dict) -> bool:
    changed = False
    for key in IGNORED_TWEET_GROUP_CONFIG_KEYS:
        if key in group:
            del group[key]
            changed = True
    return changed


def _migrate_max_video_duration_grouped_config(config) -> bool:
    if parse_config_bool(
        _dict_get(config, MAX_VIDEO_DURATION_GROUP_MIGRATION_KEY, False), False
    ):
        return False

    key = "max_video_duration_minutes"
    media = _dict_get(config, "media", {})
    if not isinstance(media, dict):
        media = {}

    if _dict_has(config, key):
        legacy_value = _dict_get(config, key)
        grouped_is_default = key not in media or _numeric_equals(
            media.get(key), DEFAULT_MAX_VIDEO_DURATION_MINUTES
        )
        legacy_is_custom = not _numeric_equals(
            legacy_value, DEFAULT_MAX_VIDEO_DURATION_MINUTES
        )
        if grouped_is_default and legacy_is_custom:
            media[key] = legacy_value

    config["media"] = media
    config[MAX_VIDEO_DURATION_GROUP_MIGRATION_KEY] = True
    return True


def _migrate_video_resolution_preference(config) -> bool:
    if parse_config_bool(
        _dict_get(config, VIDEO_RESOLUTION_PREFERENCE_MIGRATION_KEY, False), False
    ):
        return False

    media = _dict_get(config, "media", {})
    if not isinstance(media, dict):
        media = {}

    legacy_value = None
    if "video_resolution_preference" in media:
        legacy_value = media.get("video_resolution_preference")
    elif _dict_has(config, "video_resolution_preference"):
        legacy_value = _dict_get(config, "video_resolution_preference")

    if legacy_value is not None:
        preference = str(legacy_value).strip().lower()
        if preference in {"highest", "high"}:
            quality = "high"
        elif preference in {"lowest", "low"}:
            quality = "low"
        elif re.search(r"\d{3,4}\s*p?", preference):
            quality = "medium"
        else:
            quality = "high"
        if not media.get("media_quality") or media.get("media_quality") == "high":
            media["media_quality"] = quality

    if "video_resolution_preference" in media:
        del media["video_resolution_preference"]
    if _dict_has(config, "video_resolution_preference"):
        try:
            del config["video_resolution_preference"]
        except (KeyError, TypeError):
            pass

    config["media"] = media
    config[VIDEO_RESOLUTION_PREFERENCE_MIGRATION_KEY] = True
    return True


def _numeric_equals(value, expected: float) -> bool:
    try:
        return float(value) == expected
    except (TypeError, ValueError):
        return False


def migrate_default_group_config(config, *, save: bool = True) -> bool:
    if parse_config_bool(_dict_get(config, DEFAULT_GROUP_CONFIG_MIGRATION_KEY, False)):
        return ensure_tweet_group_template_keys(config, save=save)

    raw_groups = config_get(config, "tweet_groups", []) or []
    if isinstance(raw_groups, dict):
        groups = [raw_groups]
        changed = True
    elif isinstance(raw_groups, list):
        groups = raw_groups
        changed = False
    else:
        groups = []
        changed = bool(raw_groups)

    default_group = None
    merged_groups: list = []
    for group in groups:
        if not isinstance(group, dict):
            merged_groups.append(group)
            continue
        group_id = normalize_group_id(group.get("group_id") or group.get("name") or "")
        if group_id == DEFAULT_GROUP_ID:
            if default_group is None:
                default_group = group
                merged_groups.append(default_group)
            else:
                _merge_default_group_into(default_group, group)
                changed = True
                continue
            if _is_legacy_default_name(default_group.get("name")):
                default_group["name"] = DEFAULT_GROUP_NAME
                changed = True
        else:
            merged_groups.append(group)
    if len(merged_groups) != len(groups):
        groups = merged_groups
        changed = True

    legacy_subscriptions = {
        key: _normalize_list(_dict_get(config, key)) for key in LEGACY_SUBSCRIPTION_KEYS
    }
    if any(legacy_subscriptions.values()):
        if default_group is None:
            default_group = {
                TWEET_GROUP_TEMPLATE_KEY_FIELD: TWEET_GROUP_TEMPLATE_KEY_BLOGGER,
                "name": DEFAULT_GROUP_NAME,
                "group_id": DEFAULT_GROUP_ID,
            }
            groups.insert(0, default_group)
        subscription_group = default_group
        if (
            resolve_tweet_group_template_key(default_group)
            != TWEET_GROUP_TEMPLATE_KEY_BLOGGER
        ):
            subscription_group = {
                TWEET_GROUP_TEMPLATE_KEY_FIELD: TWEET_GROUP_TEMPLATE_KEY_BLOGGER,
                "name": "旧版博主订阅",
            }
            groups.append(subscription_group)
        for key, value in legacy_subscriptions.items():
            if value:
                subscription_group[key] = _merge_list_values(
                    subscription_group.get(key, []), value
                )
        changed = True

    legacy_values = {
        key: config_get(config, key)
        for key in DEFAULT_GROUP_MIGRATION_KEYS
        if _has_non_empty_config(config, key)
    }
    if default_group is not None:
        if _ensure_tweet_group_template_key(default_group):
            changed = True
        if not str(default_group.get("name") or "").strip():
            default_group["name"] = DEFAULT_GROUP_NAME
            changed = True
        aliases = _merge_list_values(
            default_group.get("aliases", []), DEFAULT_GROUP_ALIASES
        )
        if aliases != _normalize_list(default_group.get("aliases", [])):
            default_group["aliases"] = aliases
            changed = True

        for key, value in legacy_values.items():
            if key in LIST_MERGE_KEYS:
                merged = _merge_list_values(default_group.get(key, []), value)
                if merged != _normalize_list(default_group.get(key, [])):
                    default_group[key] = merged
                    changed = True
            elif key not in default_group or _is_empty_value(default_group.get(key)):
                default_group[key] = value
                changed = True

    if _ensure_tweet_group_template_keys(groups):
        changed = True
    if _ensure_tweet_group_stable_ids(groups):
        changed = True

    if _clear_legacy_subscription_keys(config):
        changed = True

    if not changed:
        return False

    config_set(config, "tweet_groups", groups)
    config[DEFAULT_GROUP_CONFIG_MIGRATION_KEY] = True

    save_config = getattr(config, "save_config", None)
    if save and callable(save_config):
        save_config()
    return changed


def migrate_group_schedule(config) -> bool:
    """Snapshot the old effective settings before retiring the global scheduler."""
    if parse_config_bool(_dict_get(config, GROUP_SCHEDULE_MIGRATION_KEY, False)):
        return False

    enabled = parse_config_bool(config_get(config, "schedule_enabled", False))
    minutes = _clamp_int(config_get(config, "check_interval_minutes", 30), 1, 1440)
    notify = parse_config_bool(config_get(config, "notify_no_updates", False))
    translate = parse_config_bool(config_get(config, "translate_enabled", False))
    original = config_get(config, "tweet_groups", [])
    groups = copy.deepcopy(original or [])
    if isinstance(groups, dict):
        groups = [groups]
    for group in groups:
        if not isinstance(group, dict):
            continue
        interval = parse_config_bool(group.pop("interval_check_enabled", True), True)
        group.update(
            enabled=enabled and parse_config_bool(group.get("enabled"), True),
            check_interval_minutes=minutes if interval else 0,
            notify_no_updates=notify,
            translate_enabled=translate,
        )

    config_set(config, "tweet_groups", groups)
    config[GROUP_SCHEDULE_MIGRATION_KEY] = True
    save_config = getattr(config, "save_config", None)
    if callable(save_config):
        try:
            save_config()
        except Exception:
            config_set(config, "tweet_groups", original)
            config[GROUP_SCHEDULE_MIGRATION_KEY] = False
            raise
    return True


def migrate_group_content_policy(config) -> bool:
    """Preserve effective subscription policy when removing global overrides."""
    if parse_config_bool(_dict_get(config, GROUP_CONTENT_POLICY_MIGRATION_KEY, False)):
        return False
    filter_reposts = parse_config_bool(
        config_get(config, "filter_reposts_enabled", True), True
    )
    show_original = resolve_show_original_when_translated(config)
    groups = config_get(config, "tweet_groups", []) or []
    if isinstance(groups, dict):
        groups = [groups]
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict):
                if not filter_reposts:
                    group["filter_reposts_enabled"] = False
                if not show_original:
                    group["hide_original_when_translated"] = True
    config[GROUP_CONTENT_POLICY_MIGRATION_KEY] = True
    save_config = getattr(config, "save_config", None)
    if callable(save_config):
        save_config()
    return True


def ensure_tweet_group_template_keys(config, *, save: bool = True) -> bool:
    raw_groups = config_get(config, "tweet_groups", []) or []
    if isinstance(raw_groups, dict):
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


def config_set(config, key: str, value) -> None:
    group_name = CONFIG_GROUP_BY_KEY.get(key)
    if not group_name:
        config[key] = value
        return
    group = _dict_get(config, group_name, {})
    if not isinstance(group, dict):
        group = {}
    group[key] = value
    config[group_name] = group


def configured_merge_tweet_threshold(config) -> int:
    value = config_get(config, "merge_tweet_threshold", None)
    if value is None:
        value = 1 if config_get(config, "merge_scheduled_updates", False) else 2
    return _clamp_int(value, 0, 20)


def _dict_get(config, key: str, default=None):
    try:
        return config.get(key, default)
    except AttributeError:
        return default


def _dict_has(config, key: str) -> bool:
    try:
        return key in config
    except TypeError:
        return _dict_get(config, key, None) is not None


def _has_non_empty_config(config, key: str) -> bool:
    if not _dict_has(config, key):
        group_name = CONFIG_GROUP_BY_KEY.get(key)
        group = _dict_get(config, group_name, {}) if group_name else {}
        if not isinstance(group, dict) or key not in group:
            return False
    return not _is_empty_value(config_get(config, key))


def _clear_legacy_subscription_keys(config) -> bool:
    changed = False
    push = _dict_get(config, "push", {})
    for key in LEGACY_SUBSCRIPTION_KEYS:
        if _dict_has(config, key) and _dict_get(config, key) != []:
            config[key] = []
            changed = True
        if isinstance(push, dict) and key in push:
            del push[key]
            changed = True
    return changed


def _is_empty_value(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _normalize_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        items = value.replace("\uff0c", ",").split(",")
    elif isinstance(value, list):
        items = value
    else:
        items = [value]
    return [str(item).strip() for item in items if str(item).strip()]


def _merge_list_values(existing, incoming) -> list:
    result: list[str] = []
    seen: set[str] = set()
    for item in [*_normalize_list(existing), *_normalize_list(incoming)]:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _merge_default_group_into(target: dict, source: dict) -> None:
    for key, value in source.items():
        if key == "group_id":
            continue
        if key == "name" and _is_legacy_default_name(value):
            continue
        if key in LIST_MERGE_KEYS:
            target[key] = _merge_list_values(target.get(key, []), value)
        elif key not in target or _is_empty_value(target.get(key)):
            target[key] = value


def _is_legacy_default_name(value) -> bool:
    text = str(value or "").strip()
    return text in {"", "global", "Global", "GLOBAL", "全局", "全局分组"}


def _ensure_tweet_group_template_keys(groups: list) -> bool:
    changed = False
    for group in groups:
        if not isinstance(group, dict):
            continue
        if _sanitize_ignored_tweet_group_config(group):
            changed = True
        if _ensure_tweet_group_template_key(group):
            changed = True
    return changed


def _ensure_tweet_group_stable_ids(groups: list) -> bool:
    changed = False
    existing: set[str] = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("group_id") or "").strip()
        if group_id:
            existing.add(normalize_stable_group_id(group_id))
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("group_id") or "").strip()
        if group_id:
            continue
        inferred_group_id = infer_legacy_group_id_from_name(group.get("name") or "")
        if inferred_group_id and inferred_group_id not in existing:
            group["group_id"] = inferred_group_id
            existing.add(inferred_group_id)
            changed = True
            continue
        candidate = _next_generated_group_id(existing)
        group["group_id"] = candidate
        existing.add(candidate)
        changed = True
    return changed


def _next_generated_group_id(existing: set[str], start_index: int = 1) -> str:
    counter = max(1, int(start_index or 1))
    while True:
        candidate = f"group_{counter}"
        if candidate not in existing:
            return candidate
        counter += 1


def _clamp_int(value, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = minimum
    return max(minimum, min(maximum, number))


def resolve_tweet_group_template_key(group: dict) -> str:
    """Map stored group to AstrBot template_list key."""
    desired, _preserve_mixed = _resolve_tweet_group_type(group)
    return desired


def _resolve_tweet_group_type(group: dict) -> tuple[str, bool]:
    """Resolve group type and whether mixed subscription lists must be kept."""
    raw_type = str(group.get("group_type") or "").strip().lower()
    raw_key = str(group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD) or "").strip().lower()
    has_users = not _is_empty_value(group.get("watch_users"))
    has_queries = not _is_empty_value(group.get("watch_queries"))
    has_lists = not _is_empty_value(group.get("watch_lists"))
    preserve_mixed = (
        (has_users and has_queries)
        or (has_users and has_lists)
        or (has_queries and has_lists)
    )

    # Infer from data first to avoid clearing valid subscriptions.
    inferred = ""
    if has_lists and not has_users and not has_queries:
        inferred = TWEET_GROUP_TEMPLATE_KEY_LIST
    elif has_queries and not has_users and not has_lists:
        inferred = TWEET_GROUP_TEMPLATE_KEY_TAG
    elif has_users and not has_queries and not has_lists:
        inferred = TWEET_GROUP_TEMPLATE_KEY_BLOGGER
    elif raw_key == TWEET_GROUP_TEMPLATE_KEY_LIST:
        inferred = TWEET_GROUP_TEMPLATE_KEY_LIST
    elif raw_key == TWEET_GROUP_TEMPLATE_KEY_TAG:
        inferred = TWEET_GROUP_TEMPLATE_KEY_TAG
    else:
        # Legacy/unknown/missing template keys remain blogger-compatible.
        inferred = TWEET_GROUP_TEMPLATE_KEY_BLOGGER

    # Respect explicit group_type only if it doesn't contradict data.
    desired = ""
    if raw_type in {TWEET_GROUP_TEMPLATE_KEY_LIST, "lists"}:
        desired = TWEET_GROUP_TEMPLATE_KEY_LIST
    elif raw_type in {TWEET_GROUP_TEMPLATE_KEY_TAG, "search", "query", "keyword"}:
        desired = TWEET_GROUP_TEMPLATE_KEY_TAG
    elif raw_type in {TWEET_GROUP_TEMPLATE_KEY_BLOGGER, "user", "users"}:
        desired = TWEET_GROUP_TEMPLATE_KEY_BLOGGER

    # If explicit type contradicts single-sided data, trust data over label.
    # 两个列表都为空时没有可参考的数据，保留显式声明，否则新建的空标签组会被
    # 改判成博主组并写回 group_type。
    if (
        desired
        and inferred
        and desired != inferred
        and not preserve_mixed
        and (has_users or has_queries or has_lists)
    ):
        desired = inferred

    if not desired:
        desired = inferred

    return desired, preserve_mixed


def _ensure_tweet_group_template_key(group: dict) -> bool:
    """Align __template_key + group_type for blogger/tag/list templates.

    Migrates legacy ``__template_key=group`` (old 用户分组) to blogger.
    """
    changed = False
    desired, preserve_mixed = _resolve_tweet_group_type(group)
    current_key = str(group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD) or "").strip()
    if current_key != desired:
        group[TWEET_GROUP_TEMPLATE_KEY_FIELD] = desired
        changed = True

    current_type = str(group.get("group_type") or "").strip().lower()
    if current_type != desired:
        group["group_type"] = desired
        changed = True

    # Never discard a mixed legacy config during automatic migration. Runtime
    # follows the resolved type; the opposite list remains available for an
    # operator to move or recover explicitly.
    if not preserve_mixed:
        if desired == TWEET_GROUP_TEMPLATE_KEY_LIST:
            if group.get("watch_users"):
                group["watch_users"] = []
                changed = True
            if group.get("watch_queries"):
                group["watch_queries"] = []
                changed = True
        elif desired == TWEET_GROUP_TEMPLATE_KEY_TAG:
            if group.get("watch_users"):
                group["watch_users"] = []
                changed = True
            if group.get("watch_lists"):
                group["watch_lists"] = []
                changed = True
        else:  # blogger
            if group.get("watch_queries"):
                group["watch_queries"] = []
                changed = True
            if group.get("watch_lists"):
                group["watch_lists"] = []
                changed = True
    return changed


def _migrate_target_blocked_users_to_list(config) -> bool:
    """Move target blacklists to the canonical persistable list once.

    AstrBot's `check_config_integrity` prunes dynamic keys from `object`-typed
    config values whose schema `items` is empty, so a UMO-keyed dict would be
    wiped on reload. Prefer an existing canonical value; otherwise promote the
    legacy top-level value before marking the migration complete.
    """
    if parse_config_bool(
        _dict_get(config, TARGET_BLOCKED_USERS_LIST_MIGRATION_KEY, False), False
    ):
        return False

    key = "target_blocked_users"
    group_name = CONFIG_GROUP_BY_KEY[key]
    group = _dict_get(config, group_name, {})
    if isinstance(group, dict) and key in group:
        _migrate_target_blocked_users_value(group, key)
        config[group_name] = group

    if _dict_has(config, key):
        _migrate_target_blocked_users_value(config, key)

    canonical_value = group.get(key) if isinstance(group, dict) else None
    legacy_value = _dict_get(config, key, None)
    if _is_empty_value(canonical_value) and not _is_empty_value(legacy_value):
        if not isinstance(group, dict):
            group = {}
        group[key] = copy.deepcopy(legacy_value)
        config[group_name] = group

    config[TARGET_BLOCKED_USERS_LIST_MIGRATION_KEY] = True
    return True


def _migrate_target_blocked_users_value(container: dict, key: str) -> bool:
    value = container.get(key)
    if not isinstance(value, dict):
        return False
    container[key] = [
        {
            "target_umo": str(target),
            "blocked_users": _normalize_target_blocked_users(users),
        }
        for target, users in value.items()
    ]
    return True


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
