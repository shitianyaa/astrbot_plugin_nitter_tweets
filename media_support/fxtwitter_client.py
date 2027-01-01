"""FxTwitter API client for user timelines."""

from __future__ import annotations

import datetime as dt
import errno
import json
import socket
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request

try:
    from ..config import (
        DEFAULT_FXTWITTER_BASE_URL,
        config_get,
        fetch_proxy_url,
        normalize_fxtwitter_base_url,
    )
    from ..shared.utils import (
        TweetItem,
        format_tweet_published,
    )
    from .network import build_request_headers, safe_urlopen
    from .timeline_scan import (
        MAX_INCREMENTAL_PAGES,
        SCHEDULER_SCAN_LIMIT,
        timeline_boundary,
    )
    from .status_resolve import (
        _candidates_from_fxtwitter,
        _extract_status_text,
        _fx_status_url,
        _fx_username,
        _is_fxtwitter_repost,
        _media_from_fxtwitter,
        _quote_from_fxtwitter,
    )
except ImportError:
    from config import (
        DEFAULT_FXTWITTER_BASE_URL,
        config_get,
        fetch_proxy_url,
        normalize_fxtwitter_base_url,
    )
    from media_support.network import build_request_headers, safe_urlopen
    from media_support.timeline_scan import (
        MAX_INCREMENTAL_PAGES,
        SCHEDULER_SCAN_LIMIT,
        timeline_boundary,
    )
    from media_support.status_resolve import (
        _candidates_from_fxtwitter,
        _extract_status_text,
        _fx_status_url,
        _fx_username,
        _is_fxtwitter_repost,
        _media_from_fxtwitter,
        _quote_from_fxtwitter,
    )
    from shared.utils import (
        TweetItem,
        format_tweet_published,
    )

from astrbot.api import logger

__all__ = [
    "DEFAULT_FXTWITTER_BASE_URL",
    "FxTwitterClient",
    "FxTwitterError",
    "FxTwitterNotFoundError",
    "logger",
]

MAX_RESPONSE_BYTES = 5_000_000


def _is_connection_failure(exc: Exception) -> bool:
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, (TimeoutError, ConnectionError, socket.gaierror)):
        return True
    return isinstance(reason, OSError) and reason.errno in {
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
    }


class FxTwitterError(RuntimeError):
    """Base exception for FxTwitter client errors."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        connection_failed: bool = False,
    ):
        super().__init__(message)
        self.http_status = http_status
        self.system_failure = (
            connection_failed
            or http_status == 429
            or (http_status is not None and 500 <= http_status < 600)
        )


class FxTwitterNotFoundError(FxTwitterError):
    """Raised when FxTwitter returns 404."""


class FxTwitterIncompleteError(FxTwitterError):
    """定时扫描无法确认边界，不能更新来源进度。"""


@dataclass(slots=True)
class FxTimelineScan:
    """单次订阅扫描的输入和统计，手动查询不创建此对象。"""

    watermark: list[str] | None
    boundary_id: str = ""
    retweet_filtered: int = 0
    plain_text_filtered: int = 0


class FxTwitterClient:
    """Client for querying FxTwitter API v2 endpoints."""

    def __init__(
        self,
        base_url: str = DEFAULT_FXTWITTER_BASE_URL,
        timeout: float = 15.0,
        *,
        proxy_url: str | None = None,
    ):
        try:
            self.base_url = (
                normalize_fxtwitter_base_url(base_url) or DEFAULT_FXTWITTER_BASE_URL
            )
        except ValueError:
            # 保持启动和其他来源可用，非法配置不能落到默认官方站。
            self.base_url = None
        self.timeout = timeout
        self.proxy_url = proxy_url

    @classmethod
    def from_config(cls, config, *, timeout: float = 15.0) -> FxTwitterClient:
        return cls(
            base_url=config_get(config, "fxtwitter_base_url", ""),
            timeout=timeout,
            proxy_url=fetch_proxy_url(config, "api"),
        )

    @staticmethod
    def _http_error(status: int) -> FxTwitterError:
        error = FxTwitterNotFoundError if status == 404 else FxTwitterError
        return error(f"FxTwitter HTTP error {status}", http_status=status)

    def _fetch_json(self, url: str, *, timeout: float | None = None) -> dict[str, Any]:
        eff_timeout = self.timeout if timeout is None else timeout
        try:
            request = Request(
                url,
                headers=build_request_headers(accept="application/json,text/plain,*/*"),
                method="GET",
            )
            with safe_urlopen(
                request, timeout=eff_timeout, proxy_url=self.proxy_url
            ) as response:
                status = int(getattr(response, "status", 0) or 0)
                if status >= 400:
                    raise self._http_error(status)
                chunks: list[bytes] = []
                total = 0
                while True:
                    piece = response.read(64 * 1024)
                    if not piece:
                        break
                    total += len(piece)
                    if total > MAX_RESPONSE_BYTES:
                        raise FxTwitterError("FxTwitter response too large")
                    chunks.append(piece)
        except HTTPError as exc:
            raise self._http_error(exc.code) from None
        except FxTwitterError:
            raise
        except Exception as exc:
            raise FxTwitterError(
                f"FxTwitter request failed: {type(exc).__name__}",
                connection_failed=_is_connection_failure(exc),
            ) from None

        raw = b"".join(chunks)
        if not raw:
            raise FxTwitterError("empty response")
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            raise FxTwitterError("invalid json response") from None

        if not isinstance(data, dict):
            raise FxTwitterError("invalid json object")

        code = data.get("code")
        if code == 404:
            raise FxTwitterNotFoundError("FxTwitter returned code 404")
        if isinstance(code, int) and code >= 400:
            raise FxTwitterError(f"FxTwitter returned code {code}")

        return data

    @staticmethod
    def _extract_cursor(data: dict[str, Any]) -> str | None:
        cursor = data.get("cursor")
        if isinstance(cursor, dict):
            bottom = cursor.get("bottom")
            return str(bottom).strip() if bottom else None
        if isinstance(cursor, str):
            c = cursor.strip()
            return c or None
        return None

    @staticmethod
    def _extract_results(
        data: dict[str, Any], *, strict: bool = False
    ) -> list[dict[str, Any]]:
        for key in ("results", "tweets", "statuses"):
            rows = data.get(key)
            if isinstance(rows, list):
                items = [item for item in rows if isinstance(item, dict)]
                if strict and len(items) != len(rows):
                    raise FxTwitterError("FxTwitter 时间线条目无效")
                return items
        if strict:
            raise FxTwitterError("FxTwitter 时间线响应缺少结果列表")
        return []

    def _tweet_from_payload(self, data: dict[str, Any]) -> TweetItem | None:
        tw = data.get("tweet") if isinstance(data.get("tweet"), dict) else None
        if tw is None:
            tw = data
        if not isinstance(tw, dict):
            return None

        text = _extract_status_text(tw)
        media = _media_from_fxtwitter(tw)
        candidates = _candidates_from_fxtwitter(tw)
        quote = _quote_from_fxtwitter(tw)
        if not text and not media and not candidates and quote is None:
            return None

        status_url = _fx_status_url(tw)
        if not status_url:
            return None

        # Normalize published time
        raw_time = str(tw.get("created_at") or "").strip()
        if not raw_time and tw.get("created_timestamp"):
            try:
                ts = float(tw["created_timestamp"])
                raw_time = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime(
                    "%a %b %d %H:%M:%S +0000 %Y"
                )
            except (ValueError, TypeError, OSError):
                raw_time = ""
        published = format_tweet_published(raw_time)

        return TweetItem(
            text=text,
            link=status_url,
            published=published,
            media=media,
            is_retweet=_is_fxtwitter_repost(tw),
            reposted_by=_fx_username(tw.get("reposted_by")),
            quote=quote,
            media_candidates=candidates,
            possibly_sensitive=(
                tw["possibly_sensitive"]
                if isinstance(tw.get("possibly_sensitive"), bool)
                else None
            ),
        )

    def fetch_user_timeline(
        self,
        username: str,
        count: int = 10,
        skip_plain_text: bool = False,
        filter_reposts: bool = True,
        cursor: str | None = None,
        max_pages: int = 3,
        media_filter: str = "",
        *,
        allow_partial_fallback: bool = False,
        scan: FxTimelineScan | None = None,
    ) -> tuple[list[TweetItem], str | None]:
        clean_user = username.strip().lstrip("@")
        if not clean_user:
            return [], None

        target_count = max(0, int(count))
        if target_count == 0:
            return [], None

        if self.base_url is None:
            raise FxTwitterError("fxtwitter_base_url 配置无效")
        mf = str(media_filter or "").strip().lower()
        skip_plain_text = skip_plain_text or mf in {"video", "image", "photo"}
        # 保留转推时不能走媒体专线。
        use_media = skip_plain_text and filter_reposts
        profile = f"{self.base_url}/2/profile/{clean_user}"
        endpoint = f"{profile}/media" if use_media else f"{profile}/statuses"
        fallback = False
        collected_ids: set[str] = set()

        if skip_plain_text:
            per_page = max(20, min(target_count * 2, 100))
        else:
            per_page = max(1, min(target_count, 100))

        pages_limit = max(1, int(max_pages or 3))
        # 显式空水位表示已初始化，必须读到时间线末尾才能确认完整增量。
        incremental = scan if scan is not None and scan.watermark is not None else None
        page_budget = MAX_INCREMENTAL_PAGES if incremental else pages_limit
        raw_count = 0
        accumulated: list[TweetItem] = []
        current_cursor = cursor
        seen_cursors: set[str] = set()
        pages_fetched = 0
        last_cursor = None
        cursor_stalled = False

        while pages_fetched < page_budget:
            params: dict[str, Any] = {"count": per_page}
            if incremental:
                params["count"] = min(per_page, SCHEDULER_SCAN_LIMIT - raw_count)
            if current_cursor:
                seen_cursors.add(current_cursor)
                params["cursor"] = current_cursor

            try:
                data = self._fetch_json(f"{endpoint}?{urlencode(params)}")
            except FxTwitterError as exc:
                if (
                    not use_media
                    or fallback
                    or pages_fetched
                    or cursor is not None
                    or exc.http_status != 500
                    or (urlsplit(self.base_url).hostname or "").rstrip(".").lower()
                    == "api.fxtwitter.com"
                ):
                    raise
                # 失败的媒体探测不消耗成功页预算，只切换本次调用。
                endpoint = f"{profile}/statuses"
                fallback = True
                continue
            pages_fetched += 1

            last_cursor = self._extract_cursor(data)
            raw_results = self._extract_results(data, strict=scan is not None)
            cursor_stalled = bool(last_cursor and last_cursor in seen_cursors)
            raw_count += len(raw_results)
            if incremental and raw_count > SCHEDULER_SCAN_LIMIT:
                raise FxTwitterIncompleteError("FxTwitter 超过安全上限，扫描未完整")
            if not raw_results and not fallback and scan is None:
                break

            for raw in raw_results:
                tweet = self._tweet_from_payload(raw)
                if tweet is None:
                    if scan is not None:
                        raise FxTwitterError("FxTwitter 时间线条目无法解析")
                    continue
                # 转推过滤
                if filter_reposts and tweet.is_retweet:
                    if scan is not None:
                        scan.retweet_filtered += 1
                    continue
                # 媒体类型过滤
                if mf == "video":
                    if not any(m.is_video for m in tweet.media):
                        continue
                elif mf in ("image", "photo"):
                    if not any(m.is_image for m in tweet.media):
                        continue
                elif skip_plain_text and not tweet.media:
                    if scan is not None:
                        scan.plain_text_filtered += 1
                    continue
                # 跨页重复项不能凑满降级结果，也不能充当第二个水位锚点。
                if fallback or scan is not None:
                    if tweet.status_id in collected_ids:
                        continue
                    collected_ids.add(tweet.status_id)
                accumulated.append(tweet)

            # 常规预算内仍按双锚点早停。增量积压尚未到界时，不能因凑满
            # 一页就截断结果，也不能把后面的未处理项写入新水位。
            enough = len(accumulated) >= target_count or pages_fetched >= pages_limit
            if incremental:
                incremental.boundary_id, confirmed = timeline_boundary(
                    accumulated, incremental.watermark, has_more=bool(last_cursor)
                )
                if incremental.boundary_id and (
                    enough or (confirmed and filter_reposts and not fallback)
                ):
                    break
                if raw_count >= SCHEDULER_SCAN_LIMIT:
                    break
            elif enough:
                break
            if not last_cursor or cursor_stalled:
                break
            current_cursor = last_cursor

        if fallback:
            # 仍有游标但零命中时，手动查询也视为未完整扫描以便按后端策略回退；
            # 订阅检查在未达到目标数且仍有游标时一律拒绝，避免用部分结果推进基线。
            if last_cursor and (
                not accumulated
                or (not allow_partial_fallback and len(accumulated) < target_count)
            ):
                raise FxTwitterIncompleteError("FxTwitter 媒体降级后时间线扫描未完整")
        if scan is not None:
            if not accumulated and last_cursor:
                raise FxTwitterIncompleteError("FxTwitter 零命中且仍有游标，扫描未完整")
            if scan.watermark and accumulated and not scan.boundary_id:
                raise FxTwitterIncompleteError(
                    "FxTwitter 未确认上次扫描边界，扫描未完整"
                )
            if scan.watermark == [] and last_cursor:
                raise FxTwitterIncompleteError(
                    "FxTwitter 空水位尚未到达时间线末尾，扫描未完整"
                )

        effective_cursor = None if fallback or cursor_stalled else last_cursor
        tweets = accumulated if incremental else accumulated[:target_count]
        return tweets, effective_cursor
