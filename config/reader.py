"""Read and update plugin settings and resolve effective runtime values."""

from __future__ import annotations

try:
    from ..shared.http_url import UnsafeUrlError, validate_http_url
except ImportError:
    from shared.http_url import UnsafeUrlError, validate_http_url

DEFAULT_FXTWITTER_BASE_URL = "https://api.fxtwitter.com"
DEFAULT_MAX_VIDEO_DURATION_MINUTES = 8.0

CONFIG_GROUP_BY_KEY = {
    "instances": "basic",
    "fxtwitter_base_url": "basic",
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
    "html_max_pages": "basic",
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
    "show_original_when_translated": "ai_translation",
    "send_batch_summary_enabled": "push",
    "merge_tweet_threshold": "push",
    "forward_reject_plain_fallback_enabled": "push",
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


def normalize_fxtwitter_base_url(value: object) -> str:
    """空字符串表示默认站。仅在校验通过后移除尾斜杠，保留反代路径。"""
    if not isinstance(value, str):
        raise ValueError("FxTwitter API 基址需要字符串")
    text = value.strip()
    if not text:
        return ""
    if "?" in text or "#" in text:
        raise ValueError("FxTwitter API 基址不能包含查询参数或片段")
    try:
        return validate_http_url(text).rstrip("/")
    except UnsafeUrlError:
        raise ValueError("请填写有效的 HTTP(S) API 基址，不能带账号密码") from None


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
    """Resolve effective image-attachment delivery."""
    return parse_config_bool(config_get(config, "send_image_attachments", True), True)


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


def configured_merge_tweet_threshold(config) -> int:
    value = config_get(config, "merge_tweet_threshold", 2)
    return _clamp_int(2 if value is None else value, 0, 20)


def _dict_get(config, key: str, default=None):
    try:
        return config.get(key, default)
    except AttributeError:
        return default


def _clamp_int(value, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = minimum
    return max(minimum, min(maximum, number))
