"""FxTwitter API client for user timelines."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any
from urllib.error import HTTPError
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


class FxTwitterError(RuntimeError):
    """Base exception for FxTwitter client errors."""

    def __init__(self, message: str, *, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


class FxTwitterNotFoundError(FxTwitterError):
    """Raised when FxTwitter returns 404."""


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
                f"FxTwitter request failed: {type(exc).__name__}"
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
    def _extract_results(data: dict[str, Any]) -> list[dict[str, Any]]:
        results = data.get("results")
        if isinstance(results, list):
            return [item for item in results if isinstance(item, dict)]
        tweets = data.get("tweets")
        if isinstance(tweets, list):
            return [item for item in tweets if isinstance(item, dict)]
        statuses = data.get("statuses")
        if isinstance(statuses, list):
            return [item for item in statuses if isinstance(item, dict)]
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
        fallback_ids: set[str] = set()

        if skip_plain_text:
            per_page = max(20, min(target_count * 2, 100))
        else:
            per_page = max(1, min(target_count, 100))

        pages_limit = max(1, int(max_pages or 3))
        accumulated: list[TweetItem] = []
        current_cursor = cursor
        pages_fetched = 0
        last_cursor = None
        cursor_stalled = False

        while len(accumulated) < target_count and pages_fetched < pages_limit:
            params: dict[str, Any] = {"count": per_page}
            if current_cursor:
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
            raw_results = self._extract_results(data)
            cursor_stalled = bool(last_cursor and last_cursor == current_cursor)
            if not raw_results and not fallback:
                break

            for raw in raw_results:
                tweet = self._tweet_from_payload(raw)
                if tweet is None:
                    continue
                # 转推过滤
                if filter_reposts and tweet.is_retweet:
                    continue
                # 媒体类型过滤
                if mf == "video":
                    if not any(m.is_video for m in tweet.media):
                        continue
                elif mf in ("image", "photo"):
                    if not any(m.is_image for m in tweet.media):
                        continue
                elif skip_plain_text and not tweet.media:
                    continue
                # 同一媒体可能跨页重复，不能用重复项凑满降级结果。
                if fallback:
                    if tweet.status_id in fallback_ids:
                        continue
                    fallback_ids.add(tweet.status_id)
                accumulated.append(tweet)

            if not last_cursor or cursor_stalled or len(accumulated) >= target_count:
                break
            current_cursor = last_cursor

        if fallback:
            # 仍有游标但零命中时，手动查询也视为未完整扫描以便按后端策略回退；
            # 订阅检查在未达到目标数且仍有游标时一律拒绝，避免用部分结果推进基线。
            if last_cursor and (
                not accumulated
                or (not allow_partial_fallback and len(accumulated) < target_count)
            ):
                raise FxTwitterError("FxTwitter 媒体降级后时间线扫描未完整")
            return accumulated[:target_count], None

        effective_cursor = None if cursor_stalled else last_cursor
        return accumulated[:target_count], effective_cursor
