from __future__ import annotations

import copy
import re

try:
    from ..shared.group_ids import infer_legacy_group_id_from_name, normalize_group_id
    from ..shared.observability import safe_log
except ImportError:
    from shared.group_ids import infer_legacy_group_id_from_name, normalize_group_id
    from shared.observability import safe_log

CONFIG_VERSION_KEY = "_config_version"
CURRENT_CONFIG_VERSION = 1
DEFAULT_MAX_VIDEO_DURATION_MINUTES = 8.0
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
    "translate_prompt": "ai_translation",
    "translate_system_prompt": "ai_translation",
    "translate_prompt_template": "ai_translation",
    "show_original_when_translated": "ai_translation",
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
        if not isinstance(group, dict):
            continue
        if _has_legacy_schedule(group):
            group.pop("interval_check_enabled", None)
            group.update(enabled=False, check_interval_minutes=0, daily_check_times=[])
            disabled.append(group)
        elif not parse_config_bool(group.get("daily_check_enabled"), True):
            group["daily_check_times"] = []
        group["daily_check_enabled"] = True
    return disabled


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
    )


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
        if not isinstance(group, dict):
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
    existing: set[str] = set()
    pending = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        raw_id = str(group.get("group_id") or "").strip()
        group_id = normalize_group_id(raw_id)
        if raw_id and group_id not in existing:
            existing.add(group_id)
        else:
            pending.append(group)
    for group in pending:
        candidate = infer_legacy_group_id_from_name(group.get("name") or "")
        if not candidate or candidate in existing:
            candidate = _next_generated_group_id(existing)
        group["group_id"] = candidate
        existing.add(candidate)
    return bool(pending)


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


def _has_subscription_data(value: object) -> bool:
    if isinstance(value, (list, tuple, set)):
        return any(not _is_empty_value(item) for item in value)
    return not _is_empty_value(value)


def _resolve_tweet_group_type(group: dict) -> tuple[str, bool]:
    """Return the effective type and whether migration must keep mixed lists."""
    populated = [
        kind
        for field, kind in (
            ("watch_users", TWEET_GROUP_TEMPLATE_KEY_BLOGGER),
            ("watch_queries", TWEET_GROUP_TEMPLATE_KEY_TAG),
            ("watch_lists", TWEET_GROUP_TEMPLATE_KEY_LIST),
        )
        if _has_subscription_data(group.get(field))
    ]
    # Only unambiguous subscriptions override an explicit type or template.
    if len(populated) == 1:
        return populated[0], False

    preserve_mixed = len(populated) > 1
    raw_type = str(group.get("group_type") or "").strip().lower()
    if raw_type in {TWEET_GROUP_TEMPLATE_KEY_BLOGGER, "user", "users"}:
        return TWEET_GROUP_TEMPLATE_KEY_BLOGGER, preserve_mixed
    if raw_type in {TWEET_GROUP_TEMPLATE_KEY_TAG, "search", "query", "keyword"}:
        return TWEET_GROUP_TEMPLATE_KEY_TAG, preserve_mixed
    if raw_type in {TWEET_GROUP_TEMPLATE_KEY_LIST, "lists"}:
        return TWEET_GROUP_TEMPLATE_KEY_LIST, preserve_mixed

    template = str(group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD) or "").strip().lower()
    if template in {TWEET_GROUP_TEMPLATE_KEY_TAG, TWEET_GROUP_TEMPLATE_KEY_LIST}:
        return template, preserve_mixed
    return TWEET_GROUP_TEMPLATE_KEY_BLOGGER, preserve_mixed


def resolve_tweet_group_type(group: dict) -> str:
    """Resolve an unmodified stored group without requiring startup migration."""
    return _resolve_tweet_group_type(group)[0]


def resolve_tweet_group_template_key(group: dict) -> str:
    """Map a stored group to its AstrBot template_list key."""
    return resolve_tweet_group_type(group)


def _ensure_tweet_group_template_key(group: dict) -> bool:
    """Align both type hints without deleting inactive subscription lists."""
    desired = resolve_tweet_group_type(group)
    if group.get(TWEET_GROUP_TEMPLATE_KEY_FIELD) == group.get("group_type") == desired:
        return False
    group[TWEET_GROUP_TEMPLATE_KEY_FIELD] = desired
    group["group_type"] = desired
    return True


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
