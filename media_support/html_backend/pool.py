"""Instance pool: ordered hosts, skip cooldowns, shared fetch+parse."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode

try:
    from ...shared.observability import redact_instance_urls, sanitize_sensitive_text
    from ...shared.utils import TweetItem
except ImportError:  # pragma: no cover
    from shared.observability import redact_instance_urls, sanitize_sensitive_text
    from shared.utils import TweetItem

try:
    from ..host_score import HostScoreBook
    from ..network import UnsafeUrlError, validate_http_url
    from ..timeline_scan import (
        MAX_INCREMENTAL_PAGES,
        SCHEDULER_SCAN_LIMIT,
        timeline_boundary,
    )
    from .http_session import HTML_ACCEPT, HttpSession
    from .modes import classify_page
    from .parser import parse_timeline_html
    from .rate_limit import RateLimitConfig, RateLimiter
except ImportError:  # pragma: no cover
    from media_support.host_score import HostScoreBook
    from media_support.html_backend.http_session import HTML_ACCEPT, HttpSession
    from media_support.html_backend.modes import classify_page
    from media_support.html_backend.parser import parse_timeline_html
    from media_support.html_backend.rate_limit import RateLimitConfig, RateLimiter
    from media_support.network import UnsafeUrlError, validate_http_url
    from media_support.timeline_scan import (
        MAX_INCREMENTAL_PAGES,
        SCHEDULER_SCAN_LIMIT,
        timeline_boundary,
    )


@dataclass
class PoolConfig:
    instances: list[str] = field(default_factory=list)
    proxy: str | None = None
    timeout: float = 35.0
    session_dir: str | Path | None = None
    rate: RateLimitConfig = field(default_factory=RateLimitConfig)
    max_pages: int = 1
    filter_reposts: bool = False
    # Global retry configuration
    max_global_retries: int = 2  # Retry all instances N times before giving up
    retry_delay_base: float = 5.0  # Base delay between global retries (seconds)
    retry_delay_on_cooldown: float = 10.0  # Delay when all instances cooling
    media_quality: str = "high"  # pbs.twimg image quality tier (high/medium/low)


class HtmlFetchError(RuntimeError):
    """A mirror request that failed for a reason we can name.

    Subclasses `RuntimeError` so every existing `except RuntimeError` handler
    in the rotation/retry paths keeps working unchanged; the added `status`
    carries the operator-facing label so reporting does not have to reverse
    engineer it out of the message text.
    """

    def __init__(self, message: str, status: str):
        super().__init__(message)
        self.status = status


def _format_host_failure(exc: Exception) -> str:
    """Turn mirror exceptions into a short operator-facing status."""
    if isinstance(exc, HtmlFetchError) and exc.status:
        return exc.status
    # Transport errors and third-party/mocked RuntimeErrors carry no status,
    # so fall back to matching the message we would have formatted ourselves.
    message = str(exc)
    lowered = message.lower()
    if "http 403" in lowered or "httperror 403" in lowered:
        return "HTTP 403"
    if "login/maintenance/error page" in lowered:
        return "登录/维护/错误页"
    return type(exc).__name__


class HtmlListResult(list[TweetItem]):
    """HTML 时间线列表，保留解析统计与扫描完整性。"""

    def __init__(
        self,
        tweets=(),
        *,
        raw_item_count: int = 0,
        retweet_filtered: int = 0,
        scan_complete: bool = True,
        anchor_status_ids: list[str] | str | None = None,
        host_attempts: list[str] | None = None,
    ):
        super().__init__(tweets or ())
        self.raw_item_count = max(0, int(raw_item_count or 0))
        self.retweet_filtered = max(0, int(retweet_filtered or 0))
        self.scan_complete = bool(scan_complete)
        self.host_attempts = [
            str(item).strip() for item in (host_attempts or []) if str(item).strip()
        ]
        source_ids = (
            [getattr(tweet, "status_id", "") for tweet in self]
            if anchor_status_ids is None
            else [anchor_status_ids]
            if isinstance(anchor_status_ids, str)
            else anchor_status_ids
        )
        normalized_ids = []
        for status_id in source_ids:
            value = str(status_id or "").strip()
            if value and value not in normalized_ids:
                normalized_ids.append(value)
        self.anchor_status_ids = normalized_ids[:20]

    def merge_empty_attempt(self, attempt: "HtmlListResult") -> None:
        # A genuinely empty mirror cannot complete another mirror's filtered scan.
        had_rows = bool(self.raw_item_count or self.retweet_filtered)
        has_rows = bool(attempt.raw_item_count or attempt.retweet_filtered)
        if had_rows == has_rows:
            self.scan_complete |= attempt.scan_complete
        elif has_rows:
            self.scan_complete = attempt.scan_complete
        self.raw_item_count += attempt.raw_item_count
        self.retweet_filtered += attempt.retweet_filtered
        self.anchor_status_ids = list(
            dict.fromkeys([*self.anchor_status_ids, *attempt.anchor_status_ids])
        )[:20]

    def limited(self, limit: int) -> HtmlListResult:
        """Return a bounded result while retaining parser statistics."""
        return HtmlListResult(
            self[:limit],
            raw_item_count=self.raw_item_count,
            retweet_filtered=self.retweet_filtered,
            scan_complete=self.scan_complete,
            anchor_status_ids=self.anchor_status_ids,
            host_attempts=self.host_attempts,
        )


class HtmlNitterPool:
    """Ordered self-hosted instances shared by all HTML capabilities."""

    def __init__(
        self,
        config: PoolConfig,
        *,
        log: Callable[[str], None] | None = None,
        shared_limiter: RateLimiter | None = None,
        shared_session: HttpSession | None = None,
        score_book: HostScoreBook | None = None,
    ):
        self.config = config
        self.log = log or (lambda _m: None)
        self.limiter = shared_limiter or RateLimiter(config.rate)
        self.scores = score_book or HostScoreBook()
        self.session = shared_session or HttpSession(
            proxy=config.proxy,
            timeout=config.timeout,
            session_dir=Path(config.session_dir) if config.session_dir else None,
            log=self.log,
        )
        self.instances = []
        for raw in config.instances:
            if not str(raw or "").strip():
                continue
            try:
                self.instances.append(self._norm(raw))
            except UnsafeUrlError as exc:
                self.log(f"skip invalid HTML instance ({type(exc).__name__})")

    @staticmethod
    def _norm(url: str) -> str:
        u = str(url).strip().rstrip("/")
        if not u.lower().startswith(("http://", "https://")):
            u = "https://" + u
        return validate_http_url(u).rstrip("/")

    @staticmethod
    def _page_count(value) -> int:
        try:
            number = int(value or 1)
        except (TypeError, ValueError):
            number = 1
        return max(1, min(5, number))

    @staticmethod
    def _repost_filter_kwargs(filter_reposts: bool | None) -> dict[str, bool]:
        if filter_reposts is None:
            return {}
        return {"filter_reposts": bool(filter_reposts)}

    def _hosts_for_rotation(self, instance: str | None = None) -> list[str]:
        """Ordered hosts for multi-mirror retry (ready first, then cooling).

        Explicit ``instance`` (mirror probe) stays single-host. Ready hosts are
        sorted by in-memory success score (higher first); cooling hosts stay
        last as fallback. On failure the caller continues through the list.
        Returns ``[]`` when every host is cooling so the caller fails fast
        instead of hammering mirrors that are still rate-limited.
        """
        if instance and str(instance).strip():
            base = self._norm(str(instance).strip())
            return [base]

        all_hosts = list(self.instances)
        if not all_hosts:
            return []

        ready: list[str] = []
        cooling: list[str] = []
        for base in all_hosts:
            host = self.session.host_of(base)
            if self.limiter.is_cooling(host):
                cooling.append(base)
                self.log(
                    f"defer cooling remain={self.limiter.cooldown_remaining(host):.0f}s"
                )
            else:
                ready.append(base)

        # Prefer ready mirrors by success score; cooling only as last resort.
        if ready:
            return self.scores.order(ready) + self.scores.order(cooling)
        # 非空 all_hosts 必然全部落进 ready 或 cooling，走到这里即全部冷却中：
        # 返回空列表让调用方快速失败，而不是继续冲击仍在限流的镜像。
        return []

    @contextmanager
    def _session_transaction(self):
        """Serialize requests sharing one CookieJar/session."""
        lock = getattr(self.session, "serial_lock", None)
        if lock is None:
            with nullcontext():
                yield
            return
        with lock:
            yield

    def _get_html(self, base: str, path: str) -> bytes:
        with self._session_transaction():
            return self._get_html_unlocked(base, path)

    def _get_html_unlocked(self, base: str, path: str) -> bytes:
        """Fetch HTML. Score only failures here; caller scores success once."""
        host = self.session.host_of(base)
        scored_failure = False
        try:
            self.limiter.wait(host)
            url = f"{base}{path}"
            resp = self.session.request(url, accept=HTML_ACCEPT)
            page_kind = classify_page(resp.body)
            if resp.code in {429, 503}:
                sec = self.limiter.punish(host)
                self.scores.record_failure(host)
                scored_failure = True
                self.log(f"punish host http={resp.code} cooldown={sec:.0f}s")
                raise HtmlFetchError(f"HTTP {resp.code}", f"HTTP {resp.code}")
            if resp.code != 200:
                self.scores.record_failure(host)
                scored_failure = True
                raise HtmlFetchError(
                    f"HTTP {resp.code}",
                    f"HTTP {resp.code}",
                )
            if page_kind in {"error", "other"}:
                self.scores.record_failure(host)
                scored_failure = True
                reason, status = (
                    ("login/maintenance/error page", "登录/维护/错误页")
                    if page_kind == "error"
                    else ("unexpected HTML page", "异常页面")
                )
                raise HtmlFetchError(reason, status)
            self.limiter.reward(host)
            self.session.save_cookies(host)
            return resp.body
        except Exception:
            # Timeouts/connection errors never hit explicit branches above.
            if not scored_failure:
                self.scores.record_failure(host)
            raise

    def fetch_user(
        self,
        username: str,
        limit: int,
        *,
        instance: str | None = None,
        filter_reposts: bool | None = None,
        anchor_ids: list[str] | None = None,
    ) -> tuple[str, list[TweetItem]]:
        """Fetch user timeline with global retry on total failure."""
        # Skip global retry when targeting a specific instance (probe mode)
        if instance and str(instance).strip():
            return self._fetch_user_once(
                username,
                limit,
                instance=instance,
                anchor_ids=anchor_ids,
                **self._repost_filter_kwargs(filter_reposts),
            )

        max_retries = self.config.max_global_retries
        for attempt in range(max_retries):
            try:
                return self._fetch_user_once(
                    username,
                    limit,
                    instance=instance,
                    anchor_ids=anchor_ids,
                    **self._repost_filter_kwargs(filter_reposts),
                )
            except RuntimeError as exc:
                msg = str(exc)
                is_last_attempt = attempt >= max_retries - 1

                if "all instances in cooldown" in msg:
                    if is_last_attempt:
                        raise
                    delay = self.config.retry_delay_on_cooldown
                    self.log(
                        f"user global retry {attempt + 1}/{max_retries}: "
                        f"all cooling, wait {delay:.0f}s"
                    )
                    time.sleep(delay)
                elif is_last_attempt:
                    raise
                else:
                    delay = self.config.retry_delay_base * (attempt + 1)
                    self.log(
                        f"user global retry {attempt + 1}/{max_retries}: "
                        f"{exc}, wait {delay:.0f}s"
                    )
                    time.sleep(delay)
        # Unreachable (loop always raises on last attempt)
        raise RuntimeError("fetch_user: exhausted retries")

    def _fetch_user_once(
        self,
        username: str,
        limit: int,
        *,
        instance: str | None = None,
        filter_reposts: bool | None = None,
        anchor_ids: list[str] | None = None,
    ) -> tuple[str, list[TweetItem]]:
        user = username.strip().lstrip("@")
        errors: list[str] = []
        # At least one host answered with a parsed empty timeline. Do not treat
        # that as hard failure after rotation; scheduler empty-init depends on it.
        empty_success_base: str | None = None
        hosts = self._hosts_for_rotation(instance)
        if not hosts:
            raise RuntimeError("HTML user fetch unavailable: all instances in cooldown")
        total = len(hosts)
        for index, base in enumerate(hosts, 1):
            host = self.session.host_of(base)
            try:
                self.log(f"user try {index}/{total} user={user}")
                tweets = self._paginate_user(
                    base,
                    user,
                    limit,
                    anchor_ids=anchor_ids,
                    **self._repost_filter_kwargs(filter_reposts),
                )
                if tweets or not getattr(tweets, "scan_complete", True):
                    self.scores.record_success(host)
                    if index > 1:
                        self.log(f"user ok after rotate tried={index}/{total}")
                    return base, tweets if anchor_ids is not None else tweets[:limit]
                empty_success_base = base
                # Alive empty timeline: soft success (aligned with RSS empty feed).
                self.scores.record_success(host, soft=True)
                errors.append(redact_instance_urls(f"#{index}: empty"))
                self.log(
                    f"user empty ({index}/{total}) user={user}, "
                    f"action={'rotate next' if index < total else 'exhausted'}"
                )
            except Exception as exc:
                # Failures scored inside _get_html (including transport errors).
                safe_err = redact_instance_urls(sanitize_sensitive_text(str(exc)))
                errors.append(redact_instance_urls(f"#{index}: {exc}"))
                self.log(
                    f"user fail (#{index}/{total}) user={user}, "
                    f"action={'rotate next' if index < total else 'exhausted'}: {safe_err}"
                )
        if empty_success_base is not None:
            self.log(f"user empty after rotate hosts={total}")
            return empty_success_base, []
        raise RuntimeError("HTML user failed: " + "; ".join(errors[-4:]))

    def fetch_list(
        self,
        list_id: str,
        limit: int,
        *,
        instance: str | None = None,
        filter_reposts: bool | None = None,
        anchor_ids: list[str] | None = None,
    ) -> tuple[str, HtmlListResult]:
        """Fetch Twitter List timeline with global retry."""
        # Skip global retry when targeting a specific instance (probe mode)
        if instance and str(instance).strip():
            return self._fetch_list_once(
                list_id,
                limit,
                instance=instance,
                **self._repost_filter_kwargs(filter_reposts),
                anchor_ids=anchor_ids,
            )

        max_retries = self.config.max_global_retries
        for attempt in range(max_retries):
            try:
                return self._fetch_list_once(
                    list_id,
                    limit,
                    instance=instance,
                    **self._repost_filter_kwargs(filter_reposts),
                    anchor_ids=anchor_ids,
                )
            except RuntimeError as exc:
                msg = str(exc)
                is_last_attempt = attempt >= max_retries - 1

                if "all instances in cooldown" in msg:
                    if is_last_attempt:
                        raise
                    delay = self.config.retry_delay_on_cooldown
                    self.log(
                        f"list global retry {attempt + 1}/{max_retries}: "
                        f"all cooling, wait {delay:.0f}s"
                    )
                    time.sleep(delay)
                elif is_last_attempt:
                    raise
                else:
                    delay = self.config.retry_delay_base * (attempt + 1)
                    self.log(
                        f"list global retry {attempt + 1}/{max_retries}: "
                        f"{exc}, wait {delay:.0f}s"
                    )
                    time.sleep(delay)
            except ValueError:
                # Validation errors should not retry
                raise
        raise RuntimeError("fetch_list: exhausted retries")

    def _fetch_list_once(
        self,
        list_id: str,
        limit: int,
        *,
        instance: str | None = None,
        filter_reposts: bool | None = None,
        anchor_ids: list[str] | None = None,
    ) -> tuple[str, HtmlListResult]:
        """Fetch Twitter List timeline (HTML only, same structure as user timeline)."""
        list_id_str = str(list_id).strip()
        if not list_id_str:
            raise ValueError("empty list_id")

        errors: list[str] = []
        empty_success_base: str | None = None
        attempts: list[str] = []
        empty_success_result = HtmlListResult(
            scan_complete=False,
            anchor_status_ids=[],
        )
        hosts = self._hosts_for_rotation(instance)
        if not hosts:
            raise RuntimeError("HTML list fetch unavailable: all instances in cooldown")

        total = len(hosts)
        for index, base in enumerate(hosts, 1):
            host = self.session.host_of(base)
            try:
                self.log(f"list try {index}/{total} list_id={list_id_str}")
                paginate_kwargs = self._repost_filter_kwargs(filter_reposts)
                if anchor_ids is not None:
                    paginate_kwargs["anchor_ids"] = anchor_ids
                tweets = self._as_list_result(
                    self._paginate_list(
                        base,
                        list_id_str,
                        limit,
                        **paginate_kwargs,
                    )
                )
                if tweets:
                    if attempts:
                        tweets.host_attempts = [*attempts, f"#{index}=成功"]
                    self.scores.record_success(host)
                    if index > 1:
                        self.log(f"list ok after rotate tried={index}/{total}")
                    return (
                        base,
                        tweets.limited(limit) if anchor_ids is None else tweets,
                    )
                empty_success_base = base
                attempts.append(f"#{index}=空结果")
                empty_success_result.merge_empty_attempt(tweets)
                # Empty list: soft success (valid but no content)
                self.scores.record_success(host, soft=True)
                errors.append(redact_instance_urls(f"#{index}: empty"))
                self.log(
                    f"list empty ({index}/{total}) list_id={list_id_str}, "
                    f"action={'rotate next' if index < total else 'exhausted'}"
                )
            except Exception as exc:
                safe_err = redact_instance_urls(sanitize_sensitive_text(str(exc)))
                errors.append(redact_instance_urls(f"#{index}: {exc}"))
                attempts.append(f"#{index}={_format_host_failure(exc)}")
                self.log(
                    f"list fail (#{index}/{total}) list_id={list_id_str}, "
                    f"action={'rotate next' if index < total else 'exhausted'}: {safe_err}"
                )

        if empty_success_base is not None:
            empty_success_result.host_attempts = attempts
            self.log(
                f"list empty after rotate hosts={total}, "
                f"list_id={list_id_str}, "
                f"attempts={'; '.join(attempts)}"
            )
            return empty_success_base, empty_success_result
        raise RuntimeError("HTML list failed: " + "; ".join(errors[-4:]))

    def _paginate_list(
        self,
        base: str,
        list_id: str,
        limit: int,
        *,
        filter_reposts: bool | None = None,
        anchor_ids: list[str] | None = None,
    ) -> HtmlListResult:
        """Paginate Twitter List timeline (same HTML structure as user timeline)."""
        initial_scan = not anchor_ids
        normalized_anchor_ids = anchor_ids or []
        boundary_ids = {
            str(status_id).strip()
            for status_id in normalized_anchor_ids
            if str(status_id or "").strip()
        }
        tweets: list[TweetItem] = []
        seen: set[str] = set()
        cursor = ""
        raw_count = 0
        retweet_filtered = 0
        scan_complete = initial_scan
        anchor_status_ids: list[str] = []
        use_filter_reposts = (
            bool(self.config.filter_reposts)
            if filter_reposts is None
            else bool(filter_reposts)
        )

        page_count = self._page_count(self.config.max_pages)
        for _ in range(page_count):
            # Nitter List path: /i/lists/{list_id}
            path = f"/i/lists/{quote(list_id, safe='')}"
            if cursor:
                path += "?" + urlencode({"cursor": cursor})

            body = self._get_html(base, path)
            page = parse_timeline_html(
                body.decode("utf-8", "replace"),
                base,
                source=f"list:{base}",
                quality=self.config.media_quality,
            )

            raw_count += int(getattr(page, "raw_item_count", len(page.tweets)) or 0)

            page_tweets = page.tweets
            if use_filter_reposts:
                page_tweets = [tweet for tweet in page.tweets if not tweet.is_retweet]
                retweet_filtered += len(page.tweets) - len(page_tweets)
            if not anchor_status_ids:
                anchor_status_ids = [
                    str(tweet.status_id).strip()
                    for tweet in page_tweets
                    if str(tweet.status_id or "").strip()
                ][:20]
            for t in page_tweets:
                k = t.status_id or t.link
                reached_boundary = bool(t.status_id and t.status_id in boundary_ids)
                if k in seen:
                    if reached_boundary:
                        scan_complete = True
                        break
                    continue
                seen.add(k)
                tweets.append(t)
                if reached_boundary:
                    scan_complete = True
                    break

            if scan_complete and not initial_scan:
                break
            if initial_scan and len(tweets) >= limit:
                break

            if not page.next_cursor or page.next_cursor == cursor:
                scan_complete = True
                break
            cursor = page.next_cursor
        else:
            if retweet_filtered and not anchor_status_ids:
                scan_complete = False

        return HtmlListResult(
            tweets[:limit] if initial_scan else tweets,
            raw_item_count=raw_count,
            retweet_filtered=retweet_filtered,
            scan_complete=scan_complete,
            anchor_status_ids=anchor_status_ids,
        )

    @staticmethod
    def _as_list_result(value) -> HtmlListResult:
        """Normalize legacy or mocked list results without changing the API."""
        if isinstance(value, HtmlListResult):
            return value
        return HtmlListResult(value or ())

    def _hosts_for_probe(self, instance: str | None) -> list[str]:
        """Backward-compatible alias for mirror probe / single-host selection."""
        return self._hosts_for_rotation(instance)

    def _paginate_user(
        self,
        base: str,
        user: str,
        limit: int,
        *,
        filter_reposts: bool | None = None,
        anchor_ids: list[str] | None = None,
    ) -> list[TweetItem]:
        tweets: list[TweetItem] = []
        seen: set[str] = set()
        cursor = ""
        use_filter_reposts = (
            bool(self.config.filter_reposts)
            if filter_reposts is None
            else bool(filter_reposts)
        )
        incremental = anchor_ids is not None
        page_count = (
            MAX_INCREMENTAL_PAGES
            if incremental
            else self._page_count(self.config.max_pages)
        )
        raw_count = 0
        cursors: set[str] = set()
        for _ in range(page_count):
            path = f"/{quote(user)}"
            if cursor:
                path += "?" + urlencode({"cursor": cursor})
            body = self._get_html(base, path)
            page = parse_timeline_html(
                body.decode("utf-8", "replace"),
                base,
                quality=self.config.media_quality,
            )
            batch = page.tweets
            raw_count += max(page.raw_item_count, len(batch))
            if incremental and raw_count > SCHEDULER_SCAN_LIMIT:
                return HtmlListResult(tweets, scan_complete=False)
            if use_filter_reposts:
                batch = [
                    t
                    for t in batch
                    if not t.is_retweet and (t.username or "").lower() == user.lower()
                ]
            for t in batch:
                k = t.status_id or t.link
                if k in seen:
                    continue
                seen.add(k)
                tweets.append(t)
                if not incremental and len(tweets) >= limit:
                    return tweets
            if not page.next_cursor:
                return tweets
            if incremental and timeline_boundary(tweets, anchor_ids, has_more=True)[0]:
                return tweets
            if page.next_cursor in cursors or (
                incremental and raw_count >= SCHEDULER_SCAN_LIMIT
            ):
                break
            cursor = page.next_cursor
            cursors.add(cursor)
        return HtmlListResult(tweets, scan_complete=False) if incremental else tweets
