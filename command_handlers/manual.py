"""手动命令门面，保留宿主的配置、冷却、日志与方法覆盖点。"""

from __future__ import annotations

import re
import time

from astrbot.api.all import At
from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.filter.command import GreedyStr

try:
    from ..ai import format_ai_tweet_summary
    from ..config import config_get, parse_config_bool
    from ..media_support.fxtwitter_client import FxTwitterClient
    from ..media_support.routing import resolve_fetch_backend, resolve_fxtwitter_client
    from ..shared import safe_call
    from ..shared.delivery_trace import take_delivery_trace
    from ..shared.observability import safe_block_log, safe_task_log
    from . import manual_probe, manual_query, manual_search
except ImportError:
    from ai import format_ai_tweet_summary
    from config import config_get, parse_config_bool
    from media_support.fxtwitter_client import FxTwitterClient
    from media_support.routing import resolve_fetch_backend, resolve_fxtwitter_client
    from shared import safe_call
    from shared.delivery_trace import take_delivery_trace
    from shared.observability import safe_block_log, safe_task_log
    from command_handlers import manual_probe, manual_query, manual_search


_send_manual_with_result = manual_query._send_manual_with_result


class ManualCommandMixin:
    @property
    def fetch_backend(self) -> str:
        return resolve_fetch_backend(getattr(self, "config", None))

    @property
    def search_sort(self) -> str:
        val = (
            str(
                config_get(getattr(self, "config", {}), "search_sort", "latest")
                or "latest"
            )
            .strip()
            .lower()
        )
        return "top" if val == "top" else "latest"

    @property
    def fxtwitter_client(self) -> FxTwitterClient:
        client = resolve_fxtwitter_client(self, cache_on_host=True, source="trends")
        assert client is not None
        return client

    def _get_fxtwitter_client(self) -> FxTwitterClient | None:
        return resolve_fxtwitter_client(self, cache_on_host=True, source="manual")

    @staticmethod
    def _log_manual_send_task(
        title: str,
        *,
        operation: str,
        source: str,
        instance: str,
        tweet_count: int,
        sent_count: int,
        started: float,
        sensitive_filtered: int = 0,
    ) -> None:
        total = max(0, int(tweet_count))
        sent = max(0, min(total, int(sent_count)))
        fully_sent = total > 0 and sent == total
        status = "成功" if fully_sent else "部分完成" if sent else "发送失败"
        safe_task_log(
            "info" if fully_sent else "warning",
            title,
            operation=operation,
            source=source,
            trigger="manual_command",
            instance=instance,
            tweet_count=total,
            sent_count=sent,
            delivery_trace=take_delivery_trace(),
            filtered_count=sensitive_filtered,
            filtered_label="过滤敏感推文",
            target_success_ratio=f"{int(fully_sent)}/1",
            result_status=status,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    @staticmethod
    def _log_manual_no_send_task(
        title: str,
        *,
        operation: str,
        source: str,
        started: float,
        status: str,
        instance: str = "",
        error_detail: str = "",
        warning: bool = False,
        sensitive_filtered: int = 0,
    ) -> None:
        safe_task_log(
            "warning" if warning else "info",
            title,
            operation=operation,
            source=source,
            trigger="manual_command",
            instance=instance,
            tweet_count=0,
            sent_count=0,
            filtered_count=sensitive_filtered,
            filtered_label="过滤敏感推文",
            result_status=status,
            error_detail=error_detail,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    @property
    def _manual_sensitive_filter_enabled(self) -> bool:
        return parse_config_bool(
            config_get(
                self.config, "filter_manual_and_preview_sensitive_enabled", True
            ),
            True,
        )

    @staticmethod
    def _log_manual_ai_summary(
        username, tweet, translation_report, index, total
    ) -> None:
        safe_block_log(
            "debug",
            format_ai_tweet_summary(username, tweet, translation_report, index, total),
        )

    async def _cmd_tweets_impl(
        self,
        event: AstrMessageEvent,
        username: str = "",
        limit: str = "",
        *,
        media_type_arg: str = "",
        is_media_only: bool = False,
    ):
        return await manual_query._cmd_tweets_impl(
            self,
            event,
            username,
            limit,
            media_type_arg=media_type_arg,
            is_media_only=is_media_only,
        )

    async def _send_tweets_response(
        self,
        event: AstrMessageEvent,
        username: str,
        instance: str,
        tweets,
        on_sent_progress=None,
        force_media: bool = False,
    ) -> int:
        return await manual_query._send_tweets_response(
            self,
            event,
            username,
            instance,
            tweets,
            on_sent_progress=on_sent_progress,
            force_media=force_media,
        )

    async def _cleanup_manual_media(self, tweets) -> None:
        return await manual_query._cleanup_manual_media(self, tweets)

    async def _prepare_manual_tweets(
        self,
        tweets,
        umo: str | None,
        username: str = "",
        progress_index: int = 0,
        progress_total: int = 0,
        force_all_media: bool = False,
        plan=None,
    ) -> list[str]:
        return await manual_query._prepare_manual_tweets(
            self,
            tweets,
            umo,
            username=username,
            progress_index=progress_index,
            progress_total=progress_total,
            force_all_media=force_all_media,
            plan=plan,
        )

    def _log_ai_process_results(
        self,
        username: str,
        tweets,
        translation_report=None,
        progress_index: int = 0,
        progress_total: int = 0,
    ) -> None:
        return manual_query._log_ai_process_results(
            self,
            username,
            tweets,
            translation_report=translation_report,
            progress_index=progress_index,
            progress_total=progress_total,
        )

    async def _send_manual_tweets_with_fallback(
        self,
        event: AstrMessageEvent,
        username: str,
        instance: str,
        tweets,
        notices: list[str] | None = None,
        header_text: str = "",
        tweet_start_index: int = 1,
        hide_original_when_translated: bool = False,
        on_sent_progress=None,
        force_media: bool = False,
    ) -> bool:
        return await manual_query._send_manual_tweets_with_fallback(
            self,
            event,
            username,
            instance,
            tweets,
            notices=notices,
            header_text=header_text,
            tweet_start_index=tweet_start_index,
            hide_original_when_translated=hide_original_when_translated,
            on_sent_progress=on_sent_progress,
            force_media=force_media,
        )

    async def _cmd_tweet_search_impl(
        self,
        event: AstrMessageEvent,
        args=GreedyStr,
        *,
        is_media_search: bool = False,
    ):
        return await manual_search._cmd_tweet_search_impl(
            self, event, args, is_media_search=is_media_search
        )

    def _parse_search_args(
        self,
        event: AstrMessageEvent,
        args=GreedyStr,
        *,
        extra_prefixes: tuple[str, ...] = (),
    ):
        return manual_search._parse_search_args(
            self, event, args, extra_prefixes=extra_prefixes
        )

    def _search_session_id(self, event: AstrMessageEvent) -> str:
        return manual_search._search_session_id(self, event)

    def _search_query_key(self, query: str, sort: str = "") -> str:
        return manual_search._search_query_key(self, query, sort)

    def _get_search_session_store(self):
        return manual_search._get_search_session_store(self)

    async def _cmd_tweet_trends_impl(self, event: AstrMessageEvent):
        return await manual_search._cmd_tweet_trends_impl(self, event)

    async def _cmd_mirror_probe_impl(self, event: AstrMessageEvent, args=GreedyStr):
        return await manual_probe._cmd_mirror_probe_impl(self, event, args)

    def _parse_mirror_probe_args(
        self,
        event: AstrMessageEvent,
        args: str,
    ) -> tuple[str, int, str, str]:
        return manual_probe._parse_mirror_probe_args(self, event, args)

    @staticmethod
    def _looks_like_instance(value: str) -> bool:
        return manual_probe._looks_like_instance(value)

    @staticmethod
    def _dedupe_texts(values: list[str]) -> list[str]:
        result = []
        seen = set()
        for value in values:
            if value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    @staticmethod
    def _parse_positive_limit(value, fallback: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return fallback
        return number if number > 0 else fallback

    @staticmethod
    def _parse_command_limit(value: str) -> tuple[int, str]:
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            return 0, "数量需要是整数，例如：/推文 nasa 5"
        if number <= 0:
            return 0, "数量需要大于 0，例如：/推文 nasa 5"
        return number, ""

    @staticmethod
    def _looks_like_limit(value: str) -> bool:
        return bool(re.fullmatch(r"[+-]?\d+", str(value or "").strip()))

    def _command_tokens(self, event: AstrMessageEvent, args: str) -> list[str]:
        return [
            token
            for token in str(args or "").split()
            if not self._is_self_at_argument(event, token)
        ]

    def _strip_self_at_argument(self, event: AstrMessageEvent, value: str) -> str:
        value = str(value or "").strip()
        return "" if self._is_self_at_argument(event, value) else value

    def _is_self_at_argument(self, event: AstrMessageEvent, value: str) -> bool:
        value = str(value or "").strip()
        if not value.startswith("@"):
            return False

        self_id = str(safe_call(event, "get_self_id") or "").strip()
        if not self_id:
            return False

        for component in safe_call(event, "get_messages") or []:
            if not isinstance(component, At):
                continue
            at_id = str(getattr(component, "qq", "") or "").strip()
            at_name = str(getattr(component, "name", "") or "").strip()
            if self_id not in {at_id, at_name}:
                continue
            if value in {f"@{at_id}", f"@{at_name}"}:
                return True
        return False

    def _cooldown_key(self, event: AstrMessageEvent, scope: str = "tweet") -> str:
        sender = safe_call(event, "get_sender_id") or "unknown"
        group = safe_call(event, "get_group_id") or "private"
        return f"{scope}:{group}:{sender}"

    def _cooldown_seconds_for(self, scope: str = "tweet") -> float:
        if scope == "search":
            return float(getattr(self, "search_cooldown_seconds", 30.0) or 0.0)
        return float(getattr(self, "cooldown_seconds", 0.0) or 0.0)

    def _cooldown_left(self, event: AstrMessageEvent, scope: str = "tweet") -> float:
        seconds = self._cooldown_seconds_for(scope)
        if seconds <= 0:
            return 0
        last = self._cooldowns.get(self._cooldown_key(event, scope), 0)
        return max(0.0, seconds - (time.time() - last))

    def _mark_cooldown(self, event: AstrMessageEvent, scope: str = "tweet") -> None:
        self._cooldowns[self._cooldown_key(event, scope)] = time.time()
