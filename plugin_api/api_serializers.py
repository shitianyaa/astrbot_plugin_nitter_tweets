"""API 响应体的序列化与入参解析。

`NitterWebAPI` 的 mixin：只通过 `self` 协作，不 import 宿主类。
"""

from __future__ import annotations

from typing import Any

try:
    from ..config import config_get, configured_merge_tweet_threshold
    from ..scheduler import ScheduleGroup
    from ..shared import TweetItem, format_subscription_count
except ImportError:
    from config import config_get, configured_merge_tweet_threshold
    from scheduler import ScheduleGroup
    from shared import TweetItem, format_subscription_count


class WebAPISerializersMixin:
    """结果序列化与 data 取值。"""

    @staticmethod
    def _serialize_cache_result(result: Any) -> dict[str, int]:
        return {
            "removed": int(getattr(result, "removed", 0) or 0),
            "failed": int(getattr(result, "failed", 0) or 0),
            "skipped_dirs": int(getattr(result, "skipped_dirs", 0) or 0),
            "removed_images": int(
                getattr(result, "removed_images", getattr(result, "images", 0)) or 0
            ),
            "removed_videos": int(
                getattr(result, "removed_videos", getattr(result, "videos", 0)) or 0
            ),
            "removed_other": int(
                getattr(result, "removed_other", getattr(result, "other", 0)) or 0
            ),
            "skipped_active": int(getattr(result, "skipped_active", 0) or 0),
            "removed_empty_dirs": int(getattr(result, "removed_empty_dirs", 0) or 0),
        }

    @staticmethod
    def _serialize_probe_tweet(tweet: TweetItem) -> dict[str, Any]:
        return {
            "status_id": tweet.status_id,
            "username": tweet.username,
            "link": tweet.x_url,
            "published": tweet.published,
            "text_preview": WebAPISerializersMixin._text_preview(tweet.text),
            "media_count": len(tweet.media),
        }

    @staticmethod
    def _format_times(times: list[tuple[int, int]]) -> list[str]:
        return [f"{hour:02d}:{minute:02d}" for hour, minute in times]

    @staticmethod
    def _text_preview(text: str, limit: int = 160) -> str:
        text = " ".join(str(text or "").split())
        return text if len(text) <= limit else text[: limit - 1] + "…"

    @staticmethod
    def _terminology() -> dict[str, str]:
        return {
            "watch_users": "博主订阅",
            "watch_queries": "搜索订阅",
            "watch_lists": "List",
            "subscription_source": "订阅源",
            "subscription_count": "订阅数量",
            "push_targets": "推送目标",
            "seen": "推送记录",
        }

    @staticmethod
    def _group_label(group: ScheduleGroup | None) -> str:
        if group is None:
            return "全部分组"
        return f"{group.name} ({group.group_id})"

    @staticmethod
    def _group_payload_label(group: ScheduleGroup) -> dict[str, str]:
        return {
            "group_id": group.group_id,
            "name": group.name,
            "subscription_label": format_subscription_count(
                len(group.account_keys), group.group_type
            ),
        }

    @staticmethod
    def _data_text(data: dict[str, Any], key: str) -> str:
        return str(data.get(key, "") or "").strip()

    @staticmethod
    def _data_text_list(data: dict[str, Any], key: str) -> list[str]:
        value = data.get(key, [])
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return []

    @staticmethod
    def _parse_int(
        value: Any,
        fallback: int,
        *,
        minimum: int,
        maximum: int,
    ) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = fallback
        return max(minimum, min(maximum, number))

    def _config_summary(
        self,
        instances: list[str],
        groups: list[ScheduleGroup] | None = None,
        instance_lists: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        effective_group = self._effective_config_group(groups or [])
        return {
            "nitter_instance_count": len(instances),
            "default_limit": self._default_limit(),
            "scheduled_group_count": sum(
                1 for group in groups or [] if group.enabled and group.has_schedule
            ),
            "merge_tweet_threshold": configured_merge_tweet_threshold(self.config),
            "send_target_interval": self._group_value(
                effective_group, "send_target_interval", 1.5
            ),
        }

    def _effective_config_group(
        self, groups: list[ScheduleGroup]
    ) -> ScheduleGroup | None:
        if groups:
            return groups[0]
        reader = getattr(self.scheduler, "config_reader", None)
        parse_group = getattr(reader, "parse_schedule_group", None)
        if callable(parse_group):
            return parse_group(
                {"name": "WebUI", "group_id": "webui"},
                1,
                log_invalid_targets=False,
            )
        return None

    def _default_limit(self) -> int:
        parser = getattr(self.plugin, "_parse_positive_limit", None)
        raw_value = config_get(self.config, "default_limit", 5)
        if callable(parser):
            return int(parser(raw_value, 5))
        try:
            number = int(raw_value)
        except (TypeError, ValueError):
            return 5
        return number if number > 0 else 5

    @staticmethod
    def _group_value(
        group: ScheduleGroup | None,
        name: str,
        fallback: Any,
    ) -> Any:
        if group is None:
            return fallback
        return getattr(group, name, fallback)
