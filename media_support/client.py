from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import re
import ssl
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from html import unescape
from html.parser import HTMLParser
from itertools import islice
from typing import TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request
from xml.etree import ElementTree as ET

from astrbot.api import logger

try:
    from ..config import config_get, fetch_proxy_url, parse_config_bool
    from ..shared import (
        TweetItem,
        TweetQuote,
        clamp_float,
        clean_text,
        load_instances,
        normalize_username,
        redact_instance_urls,
        restore_nitter_links,
        safe_block_log,
    )
except ImportError:
    from config import config_get, fetch_proxy_url, parse_config_bool
    from shared import (
        TweetItem,
        TweetQuote,
        clamp_float,
        clean_text,
        load_instances,
        normalize_username,
        redact_instance_urls,
        restore_nitter_links,
        safe_block_log,
    )

try:
    from .fxtwitter_client import FxTwitterClient
    from .host_score import HostScoreBook
    from .network import build_request_headers, compat_urlopen
    from .rss_run_skip import RssRunHostSkip
    from .status_link import parse_nitter_status_link
except ImportError:
    from fxtwitter_client import FxTwitterClient
    from host_score import HostScoreBook
    from network import build_request_headers, compat_urlopen
    from rss_run_skip import RssRunHostSkip
    from media_support.status_link import parse_nitter_status_link


class TransientFetchError(RuntimeError):
    pass


class EmptyFeedError(RuntimeError):
    """A valid RSS response contained no items at all."""


_ScanResult = TypeVar("_ScanResult")


# RSS 视频有时只有缩略图。引用和 Article 封面也可能用相同路径，
# 由 _AuthorMediaDetector 先排除对应的 HTML 容器。
_PROXY_MEDIA_RE = re.compile(r"(?i)/pic/(?:media|[a-z0-9_]+_video_thumb)(?:/|%2f)")
_PBS_MEDIA_RE = re.compile(
    r"(?i)(?:media|amplify_video_thumb|ext_tw_video_thumb|tweet_video_thumb)/.+"
)
_ENCODED_PIC_RE = re.compile(r"/pic/enc/([A-Za-z0-9_-]{1,4096}={0,2})$")
_ARTICLE_LINK_RE = re.compile(r"(?i)/i/article/")
_RSS_REPOST_PREFIX_RE = re.compile(r"(?:RT by @[A-Za-z0-9_]+:\s*)+")
_RSS_QUOTE_RE = re.compile(
    r"<blockquote\b[^>]*>\s*<b>[^<]*\(@[A-Za-z0-9_]+\)</b>(?P<body>.*?)"
    r"""<footer\b[^>]*>\s*—\s*<cite>\s*<a\s+href=(?:"(?P<href>[^"]+)"|'(?P<single>[^']+)')"""
    r"[^>]*>[^<]*</a>\s*(?:</cite>\s*)?</footer>\s*</blockquote>\s*$",
    re.DOTALL | re.IGNORECASE,
)


def _split_rss_quote(description: str, instance: str) -> tuple[str, TweetQuote | None]:
    match = _RSS_QUOTE_RE.search(description)
    if match is None:
        return description, None
    status = parse_nitter_status_link(
        unescape(match["href"] or match["single"]), instance
    )
    if status is None:
        return description, None
    quote_html = re.split(
        r"<blockquote\b", match["body"], maxsplit=1, flags=re.IGNORECASE
    )[0]
    quote_text = restore_nitter_links(clean_text(quote_html), instance)
    return description[: match.start()], TweetQuote(
        status.username, quote_text, status.canonical_url
    )


# ElementTree blocks external entities by default but still permits DTD-defined
# entities; reject both declarations before parsing so the plugin needs no new
# runtime dependency just to process untrusted RSS responses.
_UNSAFE_XML_DECLARATION_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_HTML_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


def _is_author_image_src(src: str) -> bool:
    try:
        url = urlsplit(src.strip())
    except ValueError:
        return False
    if url.netloc.lower() == "pbs.twimg.com" and url.scheme in ("https", "http", ""):
        return bool(_PBS_MEDIA_RE.match(url.path.removeprefix("/")))
    if _PROXY_MEDIA_RE.search(url.path):
        return True

    # Shitter/Nitter 的 base64Media 模式会编码原始的相对媒体路径，
    # 包括卡片和头像，因此不能仅根据 /pic/enc/ 前缀判断。
    match = _ENCODED_PIC_RE.search(url.path)
    if not match:
        return False
    encoded = match[1]
    try:
        raw = base64.b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
        target = raw.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return bool(_PBS_MEDIA_RE.match(target.removeprefix("https://pbs.twimg.com/")))


class _AuthorMediaDetector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_author_media = False
        self._ignored_stack: list[tuple[str, bool]] = []

    @property
    def _inside_ignored_container(self) -> bool:
        return bool(self._ignored_stack and self._ignored_stack[-1][1])

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        ignored = (
            self._inside_ignored_container
            or tag == "blockquote"
            or self._is_ignored_container(attrs)
            or self._is_article_link(tag, attrs)
        )
        if not ignored:
            self._detect_media(tag, attrs)
        if tag in _HTML_VOID_TAGS:
            return
        self._ignored_stack.append((tag, ignored))

    def handle_startendtag(self, tag: str, attrs):
        tag = tag.lower()
        if (
            self._inside_ignored_container
            or tag == "blockquote"
            or self._is_ignored_container(attrs)
            or self._is_article_link(tag, attrs)
        ):
            return
        self._detect_media(tag, attrs)

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in _HTML_VOID_TAGS:
            return
        for index in range(len(self._ignored_stack) - 1, -1, -1):
            if self._ignored_stack[index][0] == tag:
                del self._ignored_stack[index:]
                return

    def _detect_media(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag == "video":
            self.has_author_media = True
            return
        if tag != "img":
            return
        src = self._first_attr_value(attrs, "src")
        if _is_author_image_src(src):
            self.has_author_media = True

    @staticmethod
    def _is_ignored_container(attrs) -> bool:
        class_text = " ".join(_AuthorMediaDetector._attr_values(attrs, "class"))
        classes = {item.lower() for item in class_text.replace("_", "-").split()}
        return any("quote" in item for item in classes)

    @staticmethod
    def _is_article_link(tag: str, attrs) -> bool:
        if tag.lower() != "a":
            return False
        href = _AuthorMediaDetector._first_attr_value(attrs, "href")
        return bool(_ARTICLE_LINK_RE.search(href))

    @staticmethod
    def _first_attr_value(attrs, name: str) -> str:
        return next(iter(_AuthorMediaDetector._attr_values(attrs, name)), "")

    @staticmethod
    def _attr_values(attrs, name: str) -> list[str]:
        normalized_name = name.lower()
        return [
            str(value or "")
            for attr_name, value in attrs
            if str(attr_name or "").lower() == normalized_name
        ]


def _has_author_media(description: str) -> bool:
    if not description:
        return False
    detector = _AuthorMediaDetector()
    detector.feed(description)
    detector.close()
    return detector.has_author_media


@dataclass(slots=True)
class InstanceFetchResult:
    tweets: list[TweetItem]
    saw_items: bool = False
    plain_text_filtered: int = 0


@dataclass(slots=True)
class SchedulerFetchResult:
    tweets: list[TweetItem]
    scanned_status_ids: list[str]
    anchor_status_ids: list[str] = field(default_factory=list)
    latest_status_id: str = ""
    plain_text_filtered: int = 0
    reposts_filtered: int = 0
    complete: bool = False
    reached_watermark: bool = False


@dataclass(slots=True)
class RssPageResult:
    tweets: list[TweetItem]
    next_cursor: str = ""
    scanned_status_ids: list[str] = field(default_factory=list)
    raw_item_count: int = 0
    plain_text_filtered: int = 0


@dataclass(slots=True)
class FetchAttemptBudget:
    """Optional per-instance retry budget shared by all paginated RSS pages.

    When ``remaining`` is ``None``, each page gets its own normal retry count.
    When it is an integer, every page attempt consumes from the same budget so
    one slow/broken instance cannot spend more than the configured total.
    """

    remaining: int | None = None

    @property
    def exhausted(self) -> bool:
        return self.remaining is not None and self.remaining <= 0

    def attempts_for_page(self, default_attempts: int) -> int:
        if self.remaining is None:
            return default_attempts
        return max(1, self.remaining)

    def consume(self) -> bool:
        if self.remaining is None:
            return True
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


class NitterClient:
    SCHEDULER_SCAN_LIMIT = 300
    MERGED_RSS_MAX_PAGES = 3
    RSS_RESPONSE_LIMIT = 2_000_000

    def __init__(self, config):
        raw_instances = config_get(config, "instances")
        self.instances = load_instances(raw_instances)
        self.ignored_legacy_instances = {
            key: load_instances(self._legacy_instance_value(config, key))
            for key in (
                "search_instances",
                "blogger_html_instances",
                "concurrent_fetch_instances",
            )
            if self._legacy_instance_value(config, key)
        }
        self.timeout = clamp_float(
            config_get(config, "request_timeout", 12.0), 3.0, 60.0
        )
        self.retry_attempts = 2
        self.retry_delay_seconds = 5.0
        self.filter_reposts_enabled = parse_config_bool(
            config_get(config, "filter_reposts_enabled", True), True
        )
        # In-memory instance scores; NitterService shares this book with HTML.
        self.host_scores = HostScoreBook()
        self.proxy_url = fetch_proxy_url(config, "nitter")
        self.fxtwitter = FxTwitterClient(
            timeout=self.timeout, proxy_url=fetch_proxy_url(config, "api")
        )
        # S2=A: set only for one check/command via begin_run_host_skip().
        # Context-local state prevents overlapping manual and scheduled tasks
        # from marking one another's mirror set.  A property below preserves
        # the old private attribute used by a few tests/integrations.
        self._run_host_skip_var = contextvars.ContextVar(
            f"nitter_run_host_skip_{id(self)}", default=None
        )
        self._run_host_skip_stack_var = contextvars.ContextVar(
            f"nitter_run_host_skip_stack_{id(self)}", default=()
        )

    @staticmethod
    def _legacy_instance_value(config, key: str):
        """Read deleted instance fields for diagnostics without migrating them.

        Legacy instance keys lived under different groups before deletion
        (``search_instances``/``blogger_html_instances`` in ``basic``,
        ``concurrent_fetch_instances`` in ``performance``).  Check each group
        so the startup warning surfaces every ignored value instead of
        silently dropping those stored under ``performance``.
        """
        if not hasattr(config, "get"):
            return None
        for group in ("basic", "performance"):
            section = config.get(group, {})
            if isinstance(section, dict) and key in section:
                return section.get(key)
        return config.get(key)

    @property
    def _run_host_skip(self) -> RssRunHostSkip | None:
        variable = getattr(self, "_run_host_skip_var", None)
        if variable is not None:
            return variable.get()
        return getattr(self, "_legacy_run_host_skip", None)

    @_run_host_skip.setter
    def _run_host_skip(self, value: RssRunHostSkip | None) -> None:
        variable = getattr(self, "_run_host_skip_var", None)
        if variable is not None:
            variable.set(value)
        else:  # tolerate lightweight __new__ instances in tests
            self._legacy_run_host_skip = value

    def begin_run_host_skip(self) -> RssRunHostSkip:
        """Start a per-run skip set (caller must end_run_host_skip).

        Nested begin/end restores the previous set so overlapping manual and
        scheduled checks do not permanently wipe each other.
        """
        previous = self._run_host_skip
        token = RssRunHostSkip()
        stack_var = getattr(self, "_run_host_skip_stack_var", None)
        if stack_var is not None:
            stack_var.set((*stack_var.get(), previous))
        else:
            stack = getattr(self, "_legacy_run_host_skip_stack", [])
            stack.append(previous)
            self._legacy_run_host_skip_stack = stack
        self._run_host_skip = token
        return token

    def end_run_host_skip(self) -> None:
        stack_var = getattr(self, "_run_host_skip_stack_var", None)
        if stack_var is not None:
            stack = stack_var.get()
            if stack:
                self._run_host_skip = stack[-1]
                stack_var.set(stack[:-1])
            else:
                self._run_host_skip = None
        else:
            stack = getattr(self, "_legacy_run_host_skip_stack", [])
            if stack:
                self._run_host_skip = stack.pop()
            else:
                self._run_host_skip = None

    def _active_run_host_skip(self) -> RssRunHostSkip | None:
        return self._run_host_skip

    def _mark_run_host_skip(self, instance: str, error) -> None:
        """Mark host skipped for rest of run on retryable/transient failures."""
        skip = self._active_run_host_skip()
        if skip is None:
            return
        if isinstance(error, EmptyFeedError):
            return
        text = str(error or "").lower()
        if isinstance(error, TransientFetchError) or any(
            token in text
            for token in (
                "http 408",
                "http 429",
                "http 500",
                "http 502",
                "http 503",
                "http 504",
                "http 520",
                "http 522",
                "http 523",
                "http 524",
                "timed out",
                "timeout",
                "temporarily",
            )
        ):
            skip.mark(instance)

    def _instances_for_run(self, instances: list[str]) -> list[str]:
        skip = self._active_run_host_skip()
        if skip is None or not skip:
            candidates = list(instances)
        else:
            filtered = skip.filter_instances(instances)
            # S2=A means a host that already failed this run is not retried
            # merely because every configured mirror is currently skipped.
            # Returning an empty candidate list lets the caller report a
            # bounded run failure; the next check gets a fresh skip set.
            candidates = filtered
        # Availability-first: higher success score first; ties keep input order.
        return self.host_scores.order(candidates)

    async def fetch_tweets(
        self,
        username: str,
        limit: int,
        skip_plain_text: bool = False,
        filter_reposts: bool | None = None,
    ) -> tuple[str, list[TweetItem]]:
        instance, tweets, _ = await self.fetch_tweets_with_stats(
            username,
            limit,
            skip_plain_text=skip_plain_text,
            filter_reposts=filter_reposts,
        )
        return instance, tweets

    async def fetch_tweets_with_stats(
        self,
        username: str,
        limit: int,
        skip_plain_text: bool = False,
        filter_reposts: bool | None = None,
    ) -> tuple[str, list[TweetItem], int]:
        return await self._fetch_tweets_with_stats_from_instances(
            username,
            limit,
            self.instances,
            skip_plain_text=skip_plain_text,
            retry_attempts=self.retry_attempts,
            filter_reposts=filter_reposts,
        )

    async def fetch_tweets_with_stats_from_instances(
        self,
        username: str,
        limit: int,
        instances: list[str],
        start_index: int = 0,
        skip_plain_text: bool = False,
        retry_attempts: int = 3,
        filter_reposts: bool | None = None,
    ) -> tuple[str, list[TweetItem], int]:
        """Fetch using an instance pool rotated by ``start_index``.

        ``retry_attempts`` is the total attempt budget for each instance in this
        pool, shared across first-page and pagination requests. This
        differs from ``fetch_tweets_with_stats()``, where the default instance
        list gives each RSS page its own retry allowance.
        """

        ordered_instances = self._rotate_instances(instances, start_index)
        if not ordered_instances:
            raise RuntimeError("未配置 Nitter 实例")
        return await self._fetch_tweets_with_stats_from_instances(
            username,
            limit,
            ordered_instances,
            skip_plain_text=skip_plain_text,
            retry_attempts=retry_attempts,
            total_retry_attempts_per_instance=True,
            filter_reposts=filter_reposts,
        )

    async def fetch_tweets_for_scheduler(
        self,
        username: str,
        anchor_ids: list[str] | None,
        skip_plain_text: bool = False,
        filter_reposts: bool | None = None,
        *,
        path_override: str = "",
    ) -> tuple[str, SchedulerFetchResult]:
        return await self._fetch_tweets_for_scheduler_from_instances(
            username,
            anchor_ids,
            self.instances,
            skip_plain_text=skip_plain_text,
            retry_attempts=self.retry_attempts,
            filter_reposts=filter_reposts,
            path_override=path_override,
        )

    async def fetch_tweets_for_scheduler_from_instances(
        self,
        username: str,
        anchor_ids: list[str] | None,
        instances: list[str],
        start_index: int = 0,
        skip_plain_text: bool = False,
        retry_attempts: int = 3,
        filter_reposts: bool | None = None,
        *,
        path_override: str = "",
    ) -> tuple[str, SchedulerFetchResult]:
        """Fetch a complete scheduler scan from an instance pool.

        Scheduler pagination can legitimately span many successful pages, so
        ``retry_attempts`` applies to each page. The separate 300-item scan
        limit bounds the total work without making healthy scans stop after
        only a few pages.
        """

        ordered_instances = self._rotate_instances(instances, start_index)
        if not ordered_instances:
            raise RuntimeError("未配置 Nitter 实例")
        return await self._fetch_tweets_for_scheduler_from_instances(
            username,
            anchor_ids,
            ordered_instances,
            skip_plain_text=skip_plain_text,
            retry_attempts=retry_attempts,
            total_retry_attempts_per_instance=False,
            filter_reposts=filter_reposts,
            path_override=path_override,
        )

    async def fetch_list_for_scheduler(
        self,
        list_id: str,
        anchor_ids: list[str] | None,
        skip_plain_text: bool = False,
        filter_reposts: bool | None = None,
    ) -> tuple[str, SchedulerFetchResult]:
        """Fetch a Twitter List timeline via RSS (``/i/lists/<id>/rss``).

        Reuses the same scan loop as blogger RSS. The list path is passed
        as ``path_override`` so the URL targets the list RSS endpoint.
        List rows use the RSS title marker for reposts because the list ID
        does not identify a single author.
        """
        return await self._fetch_tweets_for_scheduler_from_instances(
            list_id,
            anchor_ids,
            self.instances,
            skip_plain_text=skip_plain_text,
            retry_attempts=self.retry_attempts,
            filter_reposts=filter_reposts,
            path_override=f"i/lists/{quote(str(list_id).strip(), safe='')}",
        )

    async def _fetch_tweets_for_scheduler_from_instances(
        self,
        username: str,
        anchor_ids: list[str] | None,
        instances: list[str],
        skip_plain_text: bool = False,
        retry_attempts: int | None = None,
        total_retry_attempts_per_instance: bool = False,
        filter_reposts: bool | None = None,
        *,
        path_override: str = "",
    ) -> tuple[str, SchedulerFetchResult]:
        def scan(instance: str) -> SchedulerFetchResult:
            return self._fetch_for_scheduler_from_instance(
                instance,
                username,
                anchor_ids,
                skip_plain_text,
                1,
                total_retry_attempts_per_instance,
                filter_reposts,
                path_override=path_override,
            )

        instance, result, attempt_index = await self._run_scheduler_scan(
            username, instances, scan, retry_attempts
        )
        if result is None:
            result = SchedulerFetchResult([], [], complete=True)
        self._log_instance_fetch_success(
            attempt_index,
            instance,
            username,
            len(result.tweets),
            is_list=path_override.startswith("i/lists/"),
        )
        return instance, result

    async def _run_scheduler_scan(
        self,
        username: str,
        instances: list[str],
        scan: Callable[[str], _ScanResult],
        retry_attempts: int | None,
    ) -> tuple[str, _ScanResult | None, int]:
        errors: list[str] = []
        empty_instances: list[str] = []
        run_instances = self._instances_for_run(instances)
        if not run_instances:
            # 区分静态配置为空 vs 运行时全部跳过
            skip = self._active_run_host_skip()
            if not instances:
                raise RuntimeError("未配置 Nitter 实例")
            elif skip and len(skip) > 0:
                skipped_count = len(skip)
                raise RuntimeError(
                    f"本轮所有 Nitter 实例均不可用（已跳过 {skipped_count} 个实例，"
                    f"原因：限流或临时故障）"
                )
            else:
                raise RuntimeError("未配置 Nitter 实例")

        max_rounds = self._retry_attempt_count(retry_attempts)
        delay = max(0.0, float(self.retry_delay_seconds))

        for round_num in range(max_rounds):
            for index, instance in enumerate(run_instances):
                attempt_label = f"轮次 {round_num + 1}/{max_rounds}"
                try:
                    result = await asyncio.to_thread(scan, instance)
                except EmptyFeedError as exc:
                    if instance not in empty_instances:
                        empty_instances.append(instance)
                    self.host_scores.record_success(instance, soft=True)
                    error_msg = f"#{index + 1}: {exc} ({attempt_label})"
                    if error_msg not in errors:
                        errors.append(error_msg)
                    self._log_instance_fetch_failure_with_round(
                        index,
                        instance,
                        username,
                        exc,
                        run_instances,
                        round_num,
                        max_rounds,
                    )
                    continue
                except Exception as exc:
                    error_msg = f"#{index + 1}: {exc} ({attempt_label})"
                    if error_msg not in errors:
                        errors.append(error_msg)
                    self.host_scores.record_failure(instance)
                    self._mark_run_host_skip(instance, exc)
                    self._log_instance_fetch_failure_with_round(
                        index,
                        instance,
                        username,
                        exc,
                        run_instances,
                        round_num,
                        max_rounds,
                    )
                    continue
                self.host_scores.record_success(instance)
                effective_index = round_num * len(run_instances) + index
                return instance, result, effective_index

            if round_num + 1 < max_rounds and delay > 0:
                await asyncio.sleep(delay)

        if (
            empty_instances
            and len(empty_instances) == len(instances)
            and len(run_instances) == len(instances)
        ):
            return empty_instances[0], None, 0
        raise RuntimeError(
            self._format_fetch_errors(errors, total_count=len(run_instances))
        )

    async def _fetch_tweets_with_stats_from_instances(
        self,
        username: str,
        limit: int,
        instances: list[str],
        skip_plain_text: bool = False,
        retry_attempts: int | None = None,
        total_retry_attempts_per_instance: bool = False,
        filter_reposts: bool | None = None,
    ) -> tuple[str, list[TweetItem], int]:
        """Try instances with rotation-first retry strategy.

        Rotates through all instances before retrying, repeating for
        ``retry_attempts`` rounds. This finds working instances faster than
        retrying each instance N times before moving to the next.
        """

        errors: list[str] = []
        run_instances = self._instances_for_run(instances)
        if not run_instances:
            # 区分静态配置为空 vs 运行时全部跳过
            skip = self._active_run_host_skip()
            if not instances:
                raise RuntimeError("未配置 Nitter 实例")
            elif skip and len(skip) > 0:
                skipped_count = len(skip)
                raise RuntimeError(
                    f"本轮所有 Nitter 实例均不可用（已跳过 {skipped_count} 个实例，"
                    f"原因：限流或临时故障）"
                )
            else:
                raise RuntimeError("未配置 Nitter 实例")

        max_rounds = self._retry_attempt_count(retry_attempts)
        delay = max(0.0, float(self.retry_delay_seconds))

        for round_num in range(max_rounds):
            for index, instance in enumerate(run_instances):
                attempt_label = f"轮次 {round_num + 1}/{max_rounds}"
                try:
                    result = await asyncio.to_thread(
                        self._fetch_from_instance,
                        instance,
                        username,
                        limit,
                        skip_plain_text,
                        1,
                        total_retry_attempts_per_instance,
                        filter_reposts,
                    )
                except Exception as exc:
                    error_msg = f"#{index + 1}: {exc} ({attempt_label})"
                    if error_msg not in errors:
                        errors.append(error_msg)
                    self.host_scores.record_failure(instance)
                    self._mark_run_host_skip(instance, exc)
                    self._log_instance_fetch_failure_with_round(
                        index,
                        instance,
                        username,
                        exc,
                        run_instances,
                        round_num,
                        max_rounds,
                    )
                    continue
                if result.tweets or result.saw_items:
                    self.host_scores.record_success(instance)
                    effective_index = round_num * len(run_instances) + index
                    self._log_instance_fetch_success(
                        effective_index, instance, username, len(result.tweets)
                    )
                    return instance, result.tweets, result.plain_text_filtered
                self.host_scores.record_success(instance, soft=True)
                error_msg = f"#{index + 1}: empty feed ({attempt_label})"
                if error_msg not in errors:
                    errors.append(error_msg)
                self._log_instance_fetch_failure_with_round(
                    index,
                    instance,
                    username,
                    "empty feed",
                    run_instances,
                    round_num,
                    max_rounds,
                )

            if round_num + 1 < max_rounds and delay > 0:
                await asyncio.sleep(delay)
        raise RuntimeError(
            self._format_fetch_errors(errors, total_count=len(run_instances))
        )

    def _log_instance_fetch_failure_with_round(
        self,
        index: int,
        instance: str,
        username: str,
        error,
        instances: list[str] | None = None,
        round_num: int = 0,
        max_rounds: int = 1,
    ) -> None:
        instances = instances or self.instances
        total = len(instances)
        if total <= 1:
            return

        is_last_in_round = index + 1 >= total
        is_last_round = round_num + 1 >= max_rounds

        if not is_last_in_round:
            logger.warning(
                "[NitterTweets] RSS 实例失败，尝试下一个实例: "
                f"instance=#{index + 1}, next_instance=#{index + 2}, "
                f"username={username}, round={round_num + 1}/{max_rounds}, error={error}"
            )
            return

        if not is_last_round:
            logger.warning(
                "[NitterTweets] RSS 本轮最后实例失败，准备下一轮: "
                f"instance=#{index + 1}, username={username}, "
                f"round={round_num + 1}/{max_rounds}, error={error}"
            )
            return

        logger.warning(
            "[NitterTweets] RSS 实例失败，已无更多实例可尝试: "
            f"instance=#{index + 1}, username={username}, error={error}"
        )

    def _log_instance_fetch_success(
        self,
        index: int,
        instance: str,
        username: str,
        tweet_count: int,
        *,
        is_list: bool = False,
    ) -> None:
        if index <= 0:
            return

        safe_block_log(
            "debug",
            "[NitterTweets] RSS 实例成功，已完成实例切换: "
            f"instance=#{index + 1}, {'list_id' if is_list else 'username'}={username}, tweets={tweet_count}",
        )

    async def fetch_tweets_from_instance(
        self,
        instance: str,
        username: str,
        limit: int,
        skip_plain_text: bool = False,
        filter_reposts: bool | None = None,
    ) -> tuple[str, list[TweetItem]]:
        normalized = load_instances([instance])[0]
        result = await asyncio.to_thread(
            self._fetch_from_instance,
            normalized,
            username,
            limit,
            skip_plain_text,
            filter_reposts=filter_reposts,
        )
        if not result.tweets and not result.saw_items:
            raise RuntimeError("empty feed")
        return normalized, result.tweets

    def _format_fetch_errors(
        self, errors: list[str], total_count: int | None = None
    ) -> str:
        if not errors:
            return "未配置 Nitter 实例"

        shown_errors = [redact_instance_urls(error) for error in errors[-3:]]
        hidden_count = len(errors) - len(shown_errors)
        total_count = total_count if total_count is not None else len(self.instances)
        if len(errors) > total_count:
            summary = (
                f"已尝试 {total_count} 个 Nitter 实例共 {len(errors)} 次请求"
                "（含重试），未获得可用 RSS"
            )
        else:
            summary = (
                f"已尝试 {len(errors)}/{total_count} 个 Nitter 实例，未获得可用 RSS"
            )
        if hidden_count > 0:
            summary += (
                f"；仅显示最后 {len(shown_errors)} 个错误（已省略前 {hidden_count} 个）"
            )
        else:
            summary += "；错误"
        return f"{summary}: {'; '.join(shown_errors)}"

    def _fetch_from_instance(
        self,
        instance: str,
        username: str,
        limit: int,
        skip_plain_text: bool = False,
        retry_attempts: int | None = None,
        total_retry_attempts_per_instance: bool = False,
        filter_reposts: bool | None = None,
    ) -> InstanceFetchResult:
        if limit <= 0:
            return InstanceFetchResult([])

        tweets: list[TweetItem] = []
        seen: set[str] = set()
        seen_cursors: set[str] = set()
        cursor = ""
        saw_items = False
        plain_text_filtered_total = 0
        # Dedicated concurrent pools cap retries per instance across pagination;
        # the default pool keeps the older per-page retry behavior.
        attempt_budget = FetchAttemptBudget(
            self._retry_attempt_count(retry_attempts)
            if total_retry_attempts_per_instance
            else None
        )

        while len(tweets) < limit:
            if attempt_budget.exhausted:
                break
            try:
                page = self._fetch_page_with_retries(
                    instance,
                    username,
                    cursor,
                    limit,
                    skip_plain_text,
                    retry_attempts,
                    attempt_budget,
                    filter_reposts,
                )
            except Exception:
                if not tweets:
                    raise
                logger.warning(
                    "[NitterTweets] RSS 分页抓取在已有部分结果后失败: "
                    f"username={username}, fetched={len(tweets)}"
                )
                break

            # 只有"真正空页"（既无推文也无被过滤的 item）才结束分页；
            # 整页被纯文本/转发过滤掉时仍要继续翻页，否则会漏掉后面的带媒体推文。
            if not page.tweets and page.plain_text_filtered == 0:
                break

            saw_items = True
            plain_text_filtered_total += page.plain_text_filtered
            page_tweets, page_filtered_reposts = self._filter_reposts(
                page.tweets, username, enabled=filter_reposts
            )
            # 本页 RSS 有 item 但全被过滤（纯文本或转发），过滤后 page_tweets 为空
            page_all_filtered = (
                page.plain_text_filtered > 0 or page_filtered_reposts > 0
            ) and not page_tweets

            added = 0
            for tweet in page_tweets:
                key = self._tweet_identity(tweet)
                if key in seen:
                    continue
                seen.add(key)
                tweets.append(tweet)
                added += 1
                if len(tweets) >= limit:
                    break

            if len(tweets) >= limit:
                break
            if not page.next_cursor or page.next_cursor in seen_cursors:
                break
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
            if added == 0 and not page_all_filtered:
                break

        return InstanceFetchResult(
            tweets=tweets,
            saw_items=saw_items,
            plain_text_filtered=plain_text_filtered_total,
        )

    def _iter_scheduler_pages(
        self,
        instance: str,
        username: str,
        skip_plain_text: bool,
        retry_attempts: int | None,
        filter_reposts: bool | None,
        *,
        total_retry_attempts_per_instance: bool = False,
        path_override: str = "",
    ) -> Iterator[RssPageResult]:
        cursor = ""
        seen_cursors: set[str] = set()
        attempt_budget = FetchAttemptBudget(
            self._retry_attempt_count(retry_attempts)
            if total_retry_attempts_per_instance
            else None
        )
        while True:
            if attempt_budget.exhausted:
                raise RuntimeError("后台 RSS 扫描未完成：实例请求次数已耗尽")
            page = self._fetch_page_with_retries(
                instance,
                username,
                cursor,
                0,
                skip_plain_text,
                retry_attempts,
                attempt_budget,
                filter_reposts,
                path_override=path_override,
            )
            if page.raw_item_count == 0 and page.plain_text_filtered == 0:
                if not cursor:
                    raise EmptyFeedError("empty feed")
                return
            yield page
            if page.raw_item_count == 0 or not page.next_cursor:
                return
            if page.next_cursor in seen_cursors:
                raise RuntimeError("后台 RSS 扫描未完成：分页游标重复")
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor

    def _fetch_for_scheduler_from_instance(
        self,
        instance: str,
        username: str,
        anchor_ids: list[str] | None,
        skip_plain_text: bool = False,
        retry_attempts: int | None = None,
        total_retry_attempts_per_instance: bool = False,
        filter_reposts: bool | None = None,
        *,
        path_override: str = "",
    ) -> SchedulerFetchResult:
        initial_scan = anchor_ids is None
        normalized_anchor_ids = (
            [anchor_ids] if isinstance(anchor_ids, str) else (anchor_ids or [])
        )
        boundary_ids = {
            str(status_id).strip()
            for status_id in normalized_anchor_ids
            if str(status_id or "").strip()
        }
        tweets: list[TweetItem] = []
        seen_tweets: set[str] = set()
        scanned_status_ids: list[str] = []
        seen_status_ids: set[str] = set()
        scanned_item_count = 0
        plain_text_filtered_total = 0
        reposts_filtered_total = 0
        reached_watermark = False
        next_anchor_ids: list[str] = []
        repost_author = self._rss_repost_author(username, path_override)
        pages = self._iter_scheduler_pages(
            instance,
            username,
            skip_plain_text,
            retry_attempts,
            filter_reposts,
            total_retry_attempts_per_instance=total_retry_attempts_per_instance,
            path_override=path_override,
        )

        for page in pages:
            scanned_item_count += page.raw_item_count
            if scanned_item_count > self.SCHEDULER_SCAN_LIMIT:
                raise RuntimeError(
                    f"后台 RSS 扫描未完成：超过安全上限 {self.SCHEDULER_SCAN_LIMIT} 条"
                )

            page_status_ids = page.scanned_status_ids
            if not next_anchor_ids:
                next_anchor_ids = list(
                    dict.fromkeys(
                        str(status_id)
                        for status_id in page_status_ids
                        if str(status_id)
                    )
                )[:20]
            watermark_index = None
            if boundary_ids:
                watermark_index = next(
                    (
                        index
                        for index, status_id in enumerate(page_status_ids)
                        if status_id in boundary_ids
                    ),
                    None,
                )
            if watermark_index is not None:
                # The RSS page also contains rows older than the boundary.
                # Keep only the prefix through the exact baseline so those
                # historical rows are not mistaken for new tweets.
                page_status_ids = page_status_ids[: watermark_index + 1]

            for status_id in page_status_ids:
                if status_id in seen_status_ids:
                    continue
                seen_status_ids.add(status_id)
                scanned_status_ids.append(status_id)

            plain_text_filtered_total += page.plain_text_filtered
            page_tweets, page_reposts_filtered = self._filter_reposts(
                page.tweets,
                repost_author,
                enabled=filter_reposts,
            )
            if watermark_index is not None:
                allowed_status_ids = set(page_status_ids)
                page_tweets = [
                    tweet
                    for tweet in page_tweets
                    if tweet.status_id in allowed_status_ids
                ]
            reposts_filtered_total += page_reposts_filtered
            for tweet in page_tweets:
                key = self._tweet_identity(tweet)
                if key in seen_tweets:
                    continue
                seen_tweets.add(key)
                tweets.append(tweet)

            # For a fresh source, seed the first page with eligible anchors.
            # An existing empty watermark still scans through to the feed end.
            reached_watermark = watermark_index is not None
            if reached_watermark or (
                initial_scan and (next_anchor_ids or not page.next_cursor)
            ):
                break

        only_filtered_reposts = 0 < reposts_filtered_total == scanned_item_count
        if boundary_ids and not reached_watermark and not only_filtered_reposts:
            raise RuntimeError("后台 RSS 扫描未完成：未找到任何已记录基准 ID")

        return SchedulerFetchResult(
            tweets=tweets,
            scanned_status_ids=scanned_status_ids,
            anchor_status_ids=next_anchor_ids,
            latest_status_id=self._latest_status_id(scanned_status_ids),
            plain_text_filtered=plain_text_filtered_total,
            reposts_filtered=reposts_filtered_total,
            complete=True,
            reached_watermark=reached_watermark,
        )

    def _filter_reposts(
        self,
        tweets: list[TweetItem],
        username: str,
        *,
        enabled: bool | None = None,
    ) -> tuple[list[TweetItem], int]:
        use = self.filter_reposts_enabled if enabled is None else bool(enabled)
        if not use:
            return tweets, 0

        kept: list[TweetItem] = []
        filtered = 0
        for tweet in tweets:
            if self._is_repost(tweet, username):
                filtered += 1
                continue
            kept.append(tweet)
        return kept, filtered

    @staticmethod
    def _is_repost(tweet: TweetItem, username: str) -> bool:
        return tweet.is_retweet or NitterClient._is_repost_link(tweet.link, username)

    @staticmethod
    def _rss_repost_author(username: str, path: str) -> str:
        return "" if path.startswith("i/lists/") else username

    @staticmethod
    def _is_repost_link(link: str, username: str) -> bool:
        watched = str(username or "").strip().lstrip("@").lower()
        author = TweetItem(text="", link=link, published="").username
        author = str(author or "").strip().lstrip("@").lower()
        return bool(watched and author and author != watched)

    def _fetch_page_with_retries(
        self,
        instance: str,
        username: str,
        cursor: str,
        limit: int,
        skip_plain_text: bool = False,
        retry_attempts: int | None = None,
        attempt_budget: FetchAttemptBudget | None = None,
        filter_reposts: bool | None = None,
        *,
        path_override: str = "",
    ) -> RssPageResult:
        attempts = self._retry_attempt_count(retry_attempts)
        if attempt_budget is not None:
            attempts = attempt_budget.attempts_for_page(attempts)
        delay = max(0.0, float(self.retry_delay_seconds))
        last_error: TransientFetchError | None = None

        for attempt in range(1, attempts + 1):
            if attempt_budget is not None and not attempt_budget.consume():
                break
            try:
                return self._fetch_page_from_instance(
                    instance,
                    username,
                    cursor,
                    limit,
                    skip_plain_text,
                    filter_reposts,
                    path_override=path_override,
                )
            except TransientFetchError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                safe_block_log(
                    "debug",
                    "[NitterTweets] RSS 抓取失败，准备重试: "
                    f"username={username}, "
                    f"attempt={attempt}/{attempts}, delay={delay:g}s, error={exc}",
                )
                if delay > 0:
                    time.sleep(delay)

        if last_error is not None:
            raise last_error
        raise RuntimeError("RSS 抓取失败")

    def _retry_attempt_count(self, retry_attempts: int | None = None) -> int:
        value = self.retry_attempts if retry_attempts is None else retry_attempts
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return max(1, int(self.retry_attempts))

    def _fetch_page_from_instance(
        self,
        instance: str,
        username: str,
        cursor: str,
        limit: int,
        skip_plain_text: bool = False,
        filter_reposts: bool | None = None,
        *,
        path_override: str = "",
    ) -> RssPageResult:
        rss_url = self._rss_url(instance, username, cursor, path=path_override)
        request = Request(
            rss_url,
            headers=build_request_headers(
                accept=(
                    "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8"
                )
            ),
        )
        try:
            with compat_urlopen(
                request, self.timeout, proxy_url=self.proxy_url
            ) as response:
                data = response.read(self.RSS_RESPONSE_LIMIT + 1)
                next_cursor = self._header_value(response.headers, "Min-Id")
        except HTTPError as exc:
            message = f"HTTP {exc.code}"
            if self._is_retryable_http_status(exc.code):
                raise TransientFetchError(message) from exc
            raise RuntimeError(message) from exc
        except URLError as exc:
            raise TransientFetchError(str(getattr(exc, "reason", exc))) from exc
        except (TimeoutError, ssl.SSLError) as exc:
            raise TransientFetchError(str(exc)) from exc
        tweets, plain_text_filtered, scanned_status_ids, raw_item_count = (
            self._parse_rss(
                data,
                instance,
                0,
                skip_plain_text,
                self._rss_repost_author(username, path_override),
                filter_reposts,
            )
        )
        return RssPageResult(
            tweets=tweets,
            next_cursor=next_cursor,
            scanned_status_ids=scanned_status_ids,
            raw_item_count=raw_item_count,
            plain_text_filtered=plain_text_filtered,
        )

    @staticmethod
    def _is_retryable_http_status(status_code: int) -> bool:
        return status_code in {408, 429, 500, 502, 503, 504, 520, 522, 523, 524}

    @staticmethod
    def _rss_url(
        instance: str, username: str, cursor: str = "", *, path: str = ""
    ) -> str:
        segment = path or quote(username)
        rss_url = f"{instance.rstrip('/')}/{segment}/rss"
        if cursor:
            rss_url = f"{rss_url}?{urlencode({'cursor': cursor})}"
        return rss_url

    @staticmethod
    def _list_rss_url(instance: str, list_id: str, cursor: str = "") -> str:
        return NitterClient._rss_url(
            instance, "", cursor, path=f"i/lists/{quote(list_id, safe='')}"
        )

    @staticmethod
    def _merged_rss_url(instance: str, usernames: list[str], cursor: str = "") -> str:
        """Build merged multi-user RSS URL: ``/{user1,user2,...}/rss``.

        Usernames are validated to contain only ``[A-Za-z0-9_]`` so raw
        commas are safe in the path segment (no percent-encoding needed).
        """
        joined = ",".join(str(u).strip().lstrip("@") for u in usernames if u)
        return NitterClient._rss_url(instance, "", cursor, path=joined)

    # Safety margin below the ~280-char path-segment limit observed on
    # self-hosted Nitter.  Exceeding it returns HTTP 404.
    MERGED_RSS_MAX_PATH = 250

    @staticmethod
    def batch_usernames_by_path_length(
        usernames: list[str], max_length: int = 250
    ) -> list[list[str]]:
        """Split usernames into batches whose comma-joined path stays safe."""
        batches: list[list[str]] = []
        current: list[str] = []
        current_len = 0
        for raw in usernames:
            user = str(raw or "").strip().lstrip("@")
            if not user:
                continue
            addition = len(user) + (1 if current else 0)  # +1 for comma
            if current and current_len + addition > max_length:
                batches.append(current)
                current = [user]
                current_len = len(user)
            else:
                current.append(user)
                current_len += addition
        if current:
            batches.append(current)
        return batches

    async def fetch_merged_for_scheduler(
        self,
        usernames: list[str],
        watermarks: dict[str, list[str] | None],
        *,
        skip_plain_text: bool = False,
        filter_reposts: bool | None = None,
        media: bool = False,
    ) -> tuple[str, dict[str, "SchedulerFetchResult"]]:
        """Scan a bounded merged timeline and confirm each account's own watermark."""
        if not usernames:
            raise ValueError("no usernames for merged fetch")

        merged_path = ",".join(usernames)
        if media:
            merged_path = f"{merged_path}/media"

        scan = partial(
            self._scan_merged_rss_from_instance,
            path=merged_path,
            watermarks={username: watermarks.get(username) for username in usernames},
            skip_plain_text=skip_plain_text,
        )
        instance, results, attempt_index = await self._run_scheduler_scan(
            merged_path,
            self.instances,
            scan,
            self.retry_attempts,
        )
        if results is None:
            return instance, {
                username: SchedulerFetchResult([], []) for username in usernames
            }
        self._log_instance_fetch_success(
            attempt_index,
            instance,
            merged_path,
            sum(len(result.tweets) for result in results.values()),
        )
        return instance, results

    def _scan_merged_rss_from_instance(
        self,
        instance: str,
        *,
        path: str,
        watermarks: dict[str, list[str] | None],
        skip_plain_text: bool,
    ) -> dict[str, SchedulerFetchResult]:
        results = {username: SchedulerFetchResult([], []) for username in watermarks}
        skipped_ids: dict[str, set[str]] = {username: set() for username in watermarks}
        matched_anchors: dict[str, int] = {}
        usernames_by_author = {username.lower(): username for username in watermarks}
        initial_users = {
            username for username, ids in watermarks.items() if ids is None
        }
        anchors = {
            username: {
                status_id
                for value in (ids or [])
                if (status_id := str(value).strip()).isdigit()
            }
            for username, ids in watermarks.items()
        }
        pages = self._iter_scheduler_pages(
            instance, path, skip_plain_text, 1, False, path_override=path
        )
        scanned_item_count = 0
        for page_number, page in enumerate(islice(pages, self.MERGED_RSS_MAX_PAGES), 1):
            scanned_item_count += page.raw_item_count
            if scanned_item_count > self.SCHEDULER_SCAN_LIMIT:
                break
            for tweet in page.tweets:
                # Nitter links reposts to the original author and status ID.
                username = usernames_by_author.get(tweet.username.lower())
                status_id = tweet.status_id
                if username is None or not status_id:
                    continue
                if tweet.is_retweet:
                    skipped_ids[username].add(status_id)
                    continue
                result = results[username]
                if username in initial_users and (
                    page_number > 1 or len(result.scanned_status_ids) >= 20
                ):
                    continue
                if status_id in result.scanned_status_ids:
                    continue
                result.scanned_status_ids.append(status_id)
                result.tweets.append(tweet)
                if status_id in anchors[username] and username not in matched_anchors:
                    matched_anchors[username] = int(status_id)
            if all(
                username in matched_anchors for username, ids in anchors.items() if ids
            ):
                break

        for username, result in results.items():
            ids = result.scanned_status_ids
            result.anchor_status_ids = ids[:20]
            result.latest_status_id = ids[0] if ids else ""
            anchor = matched_anchors.get(username)
            result.reached_watermark = anchor is not None
            if anchor is not None:
                # Nitter may emit only the repost row for an otherwise unseen original.
                result.complete = not any(
                    int(status_id) > anchor
                    for status_id in skipped_ids[username].difference(ids)
                )
            else:
                result.complete = username in initial_users and bool(ids)
        return results

    @staticmethod
    def _rotate_instances(instances: list[str], start_index: int = 0) -> list[str]:
        normalized: list[str] = []
        for instance in instances:
            text = str(instance or "").strip().rstrip("/")
            if not text:
                continue
            if not text.startswith(("http://", "https://")):
                text = f"https://{text}"
            if text not in normalized:
                normalized.append(text)
        if not normalized:
            return []
        offset = int(start_index or 0) % len(normalized)
        return normalized[offset:] + normalized[:offset]

    @staticmethod
    def _header_value(headers, name: str) -> str:
        value = headers.get(name) if hasattr(headers, "get") else ""
        if value:
            return str(value).strip()
        for key in getattr(headers, "keys", list)():
            if str(key).lower() == name.lower():
                return str(headers[key]).strip()
        return ""

    @staticmethod
    def _tweet_identity(tweet: TweetItem) -> str:
        return tweet.status_id or tweet.link or f"{tweet.published}:{tweet.text}"

    @staticmethod
    def _latest_status_id(status_ids: list[str]) -> str:
        # RSS is newest-first; preserve that feed boundary instead of taking
        # the numeric maximum, because repost links can reference an older ID.
        return next(
            (str(status_id) for status_id in status_ids if str(status_id).isdigit()),
            "",
        )

    def _parse_rss(
        self,
        data: bytes,
        instance: str,
        limit: int,
        skip_plain_text: bool = False,
        username: str = "",
        filter_reposts: bool | None = None,
    ) -> tuple[list[TweetItem], int, list[str], int]:
        if len(data) > self.RSS_RESPONSE_LIMIT:
            raise ValueError(f"RSS 响应超过安全上限 {self.RSS_RESPONSE_LIMIT} 字节")
        if _UNSAFE_XML_DECLARATION_RE.search(data):
            raise ValueError("RSS XML 包含禁止的 DTD 或实体声明")
        root = ET.fromstring(data)
        channel = root.find("channel") if root.tag.lower().endswith("rss") else root
        if channel is None:
            return [], 0, [], 0
        tweets: list[TweetItem] = []
        scanned_status_ids: list[str] = []
        plain_text_filtered = 0
        use_filter_reposts = (
            bool(getattr(self, "filter_reposts_enabled", True))
            if filter_reposts is None
            else bool(filter_reposts)
        )
        items = channel.findall("item")
        for item in items:
            title = self._node_text(item, "title")
            description = self._node_text(item, "description")
            link = self._normalize_link(self._node_text(item, "link"), instance)
            published = self._format_pub_date(self._node_text(item, "pubDate"))
            # Nitter prepends the repost marker to the title, leaving the body intact.
            repost_prefix = _RSS_REPOST_PREFIX_RE.match(title)
            retweeter = ""
            if repost_prefix and (
                not description
                or not " ".join(clean_text(description).split()).startswith(
                    " ".join(repost_prefix[0].split())
                )
            ):
                retweeter = repost_prefix[0].partition("@")[2].partition(":")[0]
                title = title[repost_prefix.end() :]
            body, quoted_tweet = _split_rss_quote(description, instance)
            text = clean_text(body if description else title)
            if not text and not link and quoted_tweet is None:
                continue
            watched = normalize_username(username)
            is_retweet = bool(retweeter) or (
                bool(watched) and self._is_repost_link(link, watched)
            )
            tweet = TweetItem(
                text=restore_nitter_links(text, instance) or "(无正文)",
                link=link,
                published=published,
                is_retweet=is_retweet,
                reposted_by=retweeter or (watched if is_retweet else ""),
                quote=quoted_tweet,
            )
            if use_filter_reposts and self._is_repost(tweet, username):
                # Keep the row for the repost counter, but never use it as an anchor.
                tweets.append(tweet)
            else:
                if tweet.status_id:
                    scanned_status_ids.append(tweet.status_id)
                # Inspect the raw HTML for author media, including when text is empty.
                if skip_plain_text and not _has_author_media(description):
                    plain_text_filtered += 1
                    continue
                tweets.append(tweet)
            if limit > 0 and len(tweets) >= limit:
                break
        return tweets, plain_text_filtered, scanned_status_ids, len(items)

    @staticmethod
    def _node_text(node: ET.Element, name: str) -> str:
        child = node.find(name)
        return (child.text or "").strip() if child is not None else ""

    @staticmethod
    def _format_pub_date(raw: str) -> str:
        try:
            from ..shared.utils import format_tweet_published
        except ImportError:  # pragma: no cover
            from shared.utils import format_tweet_published

        return format_tweet_published(raw)

    @staticmethod
    def _normalize_link(link: str, instance: str) -> str:
        if not link:
            return ""
        if link.startswith("/"):
            return f"{instance.rstrip('/')}{link}"
        return link
