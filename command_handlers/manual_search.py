"""手动搜索、会话分页与热搜查询。"""

from __future__ import annotations

import asyncio
import re
import time

from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.filter.command import GreedyStr

try:
    from ..media_support.routing import backend_uses_fx, backend_uses_nitter
    from ..media_support.search_session_buffer import (
        MAX_FETCH_CAP,
        MAX_PAGES_PER_FILL,
        SearchSessionStore,
    )
    from ..rendering.tweets import format_twitter_trends
    from ..shared import safe_call, sanitize_sensitive_text
    from ..shared.delivery_trace import delivery_reason, trace_delivery_task
    from ..shared.observability import safe_block_log
    from ..shared.watch_query import MAX_QUERY_LENGTH, normalize_query
except ImportError:
    from media_support.routing import backend_uses_fx, backend_uses_nitter
    from media_support.search_session_buffer import (
        MAX_FETCH_CAP,
        MAX_PAGES_PER_FILL,
        SearchSessionStore,
    )
    from rendering.tweets import format_twitter_trends
    from shared import safe_call, sanitize_sensitive_text
    from shared.delivery_trace import delivery_reason, trace_delivery_task
    from shared.observability import safe_block_log
    from shared.watch_query import MAX_QUERY_LENGTH, normalize_query


@trace_delivery_task
async def _cmd_tweet_search_impl(
    self,
    event: AstrMessageEvent,
    args=GreedyStr,
    *,
    is_media_search: bool = False,
):
    """HTML 搜索公开推文：标签请带 #，短语直接写。

    ``is_media_search=True`` 时自动追加 ``filter:media`` 并本地兜底过滤。
    """
    event.stop_event()

    extra_prefixes = ("推文搜图", "tweetpic", "搜推图") if is_media_search else ()
    query, limit, sort, error = self._parse_search_args(
        event, args, extra_prefixes=extra_prefixes
    )
    if error:
        await event.send(event.plain_result(error))
        return

    # Append filter:media for media-only search (server-side, best effort).
    effective_query = query
    if is_media_search and "filter:media" not in effective_query:
        effective_query = f"{effective_query} filter:media"
        if len(effective_query) > MAX_QUERY_LENGTH:
            await event.send(
                event.plain_result(
                    f"查询内容过长（加上搜图过滤后最多 {MAX_QUERY_LENGTH} 字符）。"
                )
            )
            return

    cooldown_left = self._cooldown_left(event, scope="search")
    if cooldown_left > 0:
        await event.send(
            event.plain_result(f"请求太快啦，{cooldown_left:.0f} 秒后再试。")
        )
        return

    search_started = time.perf_counter()

    session_id = self._search_session_id(event)
    store = self._get_search_session_store()
    effective_sort = sort or getattr(self, "search_sort", "latest")
    query_sort = effective_sort if (sort or effective_sort != "latest") else ""
    query_key = self._search_query_key(effective_query, query_sort)
    buf = store.get_or_create(session_id, query_key)
    filter_sensitive = self._manual_sensitive_filter_enabled
    sensitive_filtered = buf.discard_sensitive() if filter_sensitive else 0

    sent_progress = [0]

    def record_sent_progress(count: int) -> None:
        # The send coroutine may abort after one or more messages were
        # accepted. Preserve that prefix when finalizing the reservation.
        sent_progress[0] = max(sent_progress[0], int(count))

    def abort_reservation(token: str, failed_count: int = 1) -> None:
        if sent_progress[0] > 0:
            buf.finalize(token, sent_progress[0])
        else:
            buf.rollback(token, failed_count=failed_count)

    # Pure buffer hit: no network — skip cooldown burn for short fun use.
    if len(buf) >= limit:
        reservation_token, tweets = buf.reserve(limit)
        instance = buf.instance or "buffer"
        try:
            await event.send(
                event.plain_result(
                    f"从本会话缓存发送「{query}」{len(tweets)} 条"
                    f"（缓存剩余 {len(buf)}）。"
                )
            )
        except BaseException:
            abort_reservation(reservation_token, failed_count=0)
            raise

        try:
            sent_count = await self._send_tweets_response(
                event,
                query,
                instance,
                tweets,
                on_sent_progress=record_sent_progress,
            )
        except asyncio.CancelledError:
            abort_reservation(reservation_token, failed_count=0)
            raise
        except BaseException:
            abort_reservation(reservation_token, failed_count=1)
            raise
        buf.finalize(
            reservation_token,
            sent_count,
            failed_count=1 if sent_count < len(tweets) else 0,
        )
        self._log_manual_send_task(
            "推文搜索完成",
            operation="tweet_search",
            source=query,
            instance=f"{instance} (会话缓存)",
            tweet_count=len(tweets),
            sent_count=sent_count,
            started=search_started,
            sensitive_filtered=sensitive_filtered,
        )
        return

    self._mark_cooldown(event, scope="search")
    need = limit - len(buf)
    had_known = bool(getattr(buf, "known_ids", None))
    await event.send(
        event.plain_result(
            f"正在搜索「{query}」，需要 {limit} 条"
            + (f"（缓存已有 {len(buf)}，再取 {need}）" if len(buf) else "")
            + "..."
        )
    )
    # When session already consumed first page ids, pull a wider window so
    # later pages can still contribute (pool restarts cursor each call).
    pages = MAX_PAGES_PER_FILL
    if had_known and len(buf) == 0:
        pages = max(pages, 5)
    fetch_limit = min(
        MAX_FETCH_CAP * 2 if had_known else MAX_FETCH_CAP,
        max(limit * pages, limit + need, 15 if had_known else limit),
    )

    backend = self.fetch_backend
    instance = ""
    fetched = []
    fx_error: Exception | None = None

    fx = self._get_fxtwitter_client() if backend_uses_fx(backend) else None
    if fx is not None:
        try:
            fx_tweets, _ = await asyncio.to_thread(
                fx.search_tweets,
                query,
                count=fetch_limit,
                is_media=is_media_search,
                feed=("top" if effective_sort == "top" else "latest"),
            )
            instance = "FxTwitter"
            fetched = fx_tweets
        except Exception as exc:
            fx_error = exc
            if not backend_uses_nitter(backend):
                safe_block_log(
                    "debug",
                    f"[NitterTweets] FxTwitter 搜索失败 (fx模式) query={query!r}: {sanitize_sensitive_text(str(exc))}",
                )
                self._log_manual_no_send_task(
                    "推文搜索失败",
                    operation="tweet_search",
                    source=query,
                    instance="FxTwitter",
                    started=search_started,
                    status="抓取失败",
                    error_detail=sanitize_sensitive_text(str(exc)),
                    warning=True,
                )
                await event.send(event.plain_result("搜索失败，请稍后重试"))
                return
            safe_block_log(
                "warning",
                f"[NitterTweets] FxTwitter 搜索「{sanitize_sensitive_text(query)}」异常，平滑回退自建 Nitter: {sanitize_sensitive_text(str(exc))}",
            )

    if backend_uses_nitter(backend) and (fx is None or fx_error is not None):
        try:
            nitter_inst, fetched = await asyncio.to_thread(
                self.nitter.search,
                effective_query,
                fetch_limit,
                max_pages=pages,
                sort=effective_sort or None,
            )
            instance = "Nitter"
        except TypeError:
            try:
                nitter_inst, fetched = await asyncio.to_thread(
                    self.nitter.search,
                    effective_query,
                    fetch_limit,
                    sort=effective_sort or None,
                )
                instance = "Nitter"
            except Exception as exc:
                safe_block_log(
                    "debug",
                    f"[NitterTweets] 搜索失败 query={sanitize_sensitive_text(query)!r}: {sanitize_sensitive_text(str(exc))}",
                )
                self._log_manual_no_send_task(
                    "推文搜索失败",
                    operation="tweet_search",
                    source=query,
                    instance=instance or "Nitter",
                    started=search_started,
                    status="抓取失败",
                    error_detail=sanitize_sensitive_text(str(exc)),
                    warning=True,
                )
                await event.send(
                    event.plain_result("搜索失败，请稍后重试或检查自建 Nitter 实例")
                )
                return
        except Exception as exc:
            safe_block_log(
                "debug",
                f"[NitterTweets] 搜索失败 query={sanitize_sensitive_text(query)!r}: {sanitize_sensitive_text(str(exc))}",
            )
            self._log_manual_no_send_task(
                "推文搜索失败",
                operation="tweet_search",
                source=query,
                instance=instance or "Nitter",
                started=search_started,
                status="抓取失败",
                error_detail=sanitize_sensitive_text(str(exc)),
                warning=True,
            )
            await event.send(
                event.plain_result("搜索失败，请稍后重试或检查自建 Nitter 实例")
            )
            return

    fetched_list = list(fetched or [])
    # Local fallback: drop pure-text tweets for media-only search.
    if is_media_search:
        fetched_list = [t for t in fetched_list if t.media]
    if filter_sensitive:
        # Another search may have restored reserved items during the fetch.
        sensitive_filtered += buf.discard_sensitive()
        allowed = [
            tweet
            for tweet in fetched_list
            if getattr(tweet, "possibly_sensitive", None) is not True
        ]
        sensitive_filtered += len(fetched_list) - len(allowed)
        fetched_list = allowed
    added = buf.add_tweets(fetched_list, instance=instance or "")
    safe_block_log(
        "debug",
        f"[NitterTweets] 搜索缓冲 query_length={len(effective_query)} "
        f"fetched={len(fetched or [])} added={added} pool={len(buf)}",
    )

    reservation_token, tweets = buf.reserve(limit)
    if not tweets:
        buf.rollback(reservation_token)
        self._log_manual_no_send_task(
            "推文搜索完成",
            operation="tweet_search",
            source=query,
            instance=buf.instance or instance or "",
            started=search_started,
            status="无新增结果",
            sensitive_filtered=sensitive_filtered,
        )
        if sensitive_filtered:
            await event.send(
                event.plain_result(
                    f"「{query}」暂无可发送的新推文，已过滤敏感推文 {sensitive_filtered} 条。"
                )
            )
        elif had_known or (fetched and added == 0):
            await event.send(
                event.plain_result(
                    f"「{query}」在本会话近期已展示过相近结果，"
                    f"暂无更多未见推文。可换关键词，或约 10 分钟后再试。"
                )
            )
        else:
            await event.send(
                event.plain_result(f"没有找到与「{query}」相关的公开推文。")
            )
        return
    try:
        sent_count = await self._send_tweets_response(
            event,
            query,
            buf.instance or instance or "",
            tweets,
            on_sent_progress=record_sent_progress,
        )
    except asyncio.CancelledError:
        abort_reservation(reservation_token, failed_count=0)
        raise
    except BaseException:
        abort_reservation(reservation_token, failed_count=1)
        raise
    buf.finalize(
        reservation_token,
        sent_count,
        failed_count=1 if sent_count < len(tweets) else 0,
    )
    self._log_manual_send_task(
        "推文搜索完成",
        operation="tweet_search",
        source=query,
        instance=buf.instance or instance or "",
        tweet_count=len(tweets),
        sent_count=sent_count,
        started=search_started,
        sensitive_filtered=sensitive_filtered,
    )


def _parse_search_args(
    self,
    event: AstrMessageEvent,
    args=GreedyStr,
    *,
    extra_prefixes: tuple[str, ...] = (),
):
    text = ""
    if args is not None and str(args).strip():
        text = str(args).strip()
    else:
        text = (event.get_message_str() or "").strip()
        # strip command token
        prefixes = (
            "/推文搜索",
            "推文搜索",
            "/tweetsearch",
            "tweetsearch",
            *(f"/{p}" for p in extra_prefixes),
            *extra_prefixes,
        )
        for prefix in prefixes:
            if text.startswith(prefix):
                text = text[len(prefix) :].strip()
                break

    # --- CLI flag extraction (whitelist, token-boundary safe) ---
    # If any known flag is present, extract all known flags and use the
    # remaining text verbatim as the query — no heuristic sort/limit
    # guessing.  Unknown dash-prefixed tokens (e.g. -valorant,
    # -filter:retweets, -min_faves:100) stay in the query untouched.
    _USAGE_HINT = (
        "用法：/推文搜索 <query> [-数量] [-top] [-last]\n"
        "标签请带 #，例如：#圣娅\n"
        "普通词/短语直接写：python programming\n"
        "排序：-top（热门）-last（最新）；数量：-5 或 -n 5 或末尾数字\n"
        "示例：/推文搜索 deepseek娘 -3 -top"
    )

    limit_re = re.compile(r"(?<!\S)(?:-n|--limit)\s+(\d+)(?!\S)", re.IGNORECASE)
    bare_limit_re = re.compile(r"(?<!\S)-(\d+)(?!\S)")
    sort_re = re.compile(
        r"(?<!\S)(?:-top|--top|-热门|--热门|-last|--last|-最新|--最新)(?!\S)",
        re.IGNORECASE,
    )

    has_flag = bool(
        limit_re.search(text) or bare_limit_re.search(text) or sort_re.search(text)
    )

    if has_flag:
        # Branch A: explicit CLI flags detected.
        # Extract limit (last match wins), then sort, then the rest = query.
        limit = int(getattr(self, "search_default_limit", self.default_limit))
        # Collect limit matches from both -n/--limit and bare -<num>;
        # last position wins so "-3 -n 5" → 5 and "-n 5 -3" → 3.
        limit_tokens: list[tuple[int, int]] = []
        for m in limit_re.finditer(text):
            limit_tokens.append((m.start(), int(m.group(1))))
        for m in bare_limit_re.finditer(text):
            limit_tokens.append((m.start(), int(m.group(1))))
        if limit_tokens:
            limit_tokens.sort(key=lambda t: t[0])
            limit = limit_tokens[-1][1]
            text = limit_re.sub("", text)
            text = bare_limit_re.sub("", text)

        # Sort: last flag wins — -last/--last/-最新 → "latest", else "top".
        sort = ""
        sort_matches = list(sort_re.finditer(text))
        if sort_matches:
            token = sort_matches[-1].group(0).lstrip("-").lower()
            sort = "latest" if token in ("last", "最新") else "top"
        text = sort_re.sub("", text)
        query = re.sub(r"\s+", " ", text).strip()

        if not query:
            return "", 0, "", _USAGE_HINT
        max_limit = int(getattr(self, "search_max_limit", 10))
        if limit < 1:
            return "", 0, "", "数量至少为 1。"
        limit = min(limit, max_limit)
        if len(query) > MAX_QUERY_LENGTH:
            return "", 0, "", f"查询内容过长（最多 {MAX_QUERY_LENGTH} 字符）。"
        return query, limit, sort, ""

    # Branch B: no known flags — backward-compatible heuristic parsing.
    # Extract optional sort keyword. Only match "top" / "热门" as a
    # trailing standalone word (after optional limit extraction) to avoid
    # breaking queries like "top gear" or "toproad".
    sort = ""

    def _strip_trailing_sort(s: str) -> str:
        m = re.search(r"\s+(?:top|热门)\s*$", s, re.IGNORECASE)
        if m:
            return s[: m.start()].strip()
        return s

    # Pass 1: check original text for trailing sort keyword (e.g. "纳西妲 热门").
    stripped = _strip_trailing_sort(text)
    if stripped != text:
        text = stripped
        sort = "top"

    if not text:
        return "", 0, "", _USAGE_HINT
    parts = text.rsplit(None, 1)
    limit = int(getattr(self, "search_default_limit", self.default_limit))
    query = text
    if len(parts) == 2 and parts[1].isdigit():
        query = parts[0].strip()
        limit = int(parts[1])

    # Pass 2: after limit extraction, check again (e.g. "纳西妲 top 5" →
    # limit=5, query="纳西妲 top" → strip trailing "top").
    if not sort:
        stripped = _strip_trailing_sort(query)
        if stripped != query:
            query = stripped
            sort = "top"

    max_limit = int(getattr(self, "search_max_limit", 10))
    if limit < 1:
        return "", 0, "", "数量至少为 1。"
    limit = min(limit, max_limit)
    if not query:
        return "", 0, "", "查询内容不能为空。"
    if len(query) > MAX_QUERY_LENGTH:
        return "", 0, "", f"查询内容过长（最多 {MAX_QUERY_LENGTH} 字符）。"
    return query, limit, sort, ""


def _search_session_id(self, event: AstrMessageEvent) -> str:
    """Session id for search buffer: prefer UMO, else group/private + sender."""
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if umo:
        return umo
    sender = safe_call(event, "get_sender_id") or "unknown"
    group = safe_call(event, "get_group_id") or "private"
    return f"{group}:{sender}"


def _search_query_key(self, query: str, sort: str = "") -> str:
    base = normalize_query(query).casefold()
    # Include sort in the key so explicit latest/top searches don't share
    # a cache with the no-flag path (which falls back to config search_sort).
    suffix = f"\0{sort}" if sort else ""
    return f"{base}{suffix}"


def _get_search_session_store(self):
    store = getattr(self, "_search_session_store", None)
    if store is None:
        store = SearchSessionStore()
        self._search_session_store = store
    return store


async def _cmd_tweet_trends_impl(self, event: AstrMessageEvent):
    """查看 Twitter/X 实时趋势热搜榜。"""
    event.stop_event()

    cooldown_left = self._cooldown_left(event, scope="trends")
    if cooldown_left > 0:
        await event.send(
            event.plain_result(f"请求太快啦，{cooldown_left:.0f} 秒后再试。")
        )
        return

    self._mark_cooldown(event, scope="trends")
    started = time.perf_counter()

    client = self.fxtwitter_client

    try:
        trends = await asyncio.to_thread(client.fetch_trends)
    except Exception as exc:
        safe_block_log(
            "warning",
            f"[NitterTweets] 手动获取推特热搜失败: {sanitize_sensitive_text(str(exc))}",
        )
        self._log_manual_no_send_task(
            "推特热搜查询",
            operation="trends",
            source="trends",
            instance="FxTwitter",
            started=started,
            status="抓取失败",
            error_detail=sanitize_sensitive_text(str(exc)),
            warning=True,
        )
        await event.send(
            event.plain_result("获取 Twitter/X 实时趋势热搜失败，请稍后重试。")
        )
        return

    if not trends:
        self._log_manual_no_send_task(
            "推特热搜查询",
            operation="trends",
            source="trends",
            instance="FxTwitter",
            started=started,
            status="无数据",
            warning=True,
        )
        await event.send(
            event.plain_result("获取 Twitter/X 实时趋势热搜暂无数据，请稍后再试。")
        )
        return

    formatted_text = format_twitter_trends(trends)
    sent = 0
    try:
        await event.send(event.plain_result(formatted_text))
        sent = len(trends)
    except Exception as exc:
        safe_block_log(
            "warning", f"[NitterTweets] 发送推特热搜失败: {delivery_reason(exc)}"
        )
    finally:
        self._log_manual_send_task(
            "推特热搜查询",
            operation="trends",
            source="trends",
            instance="FxTwitter",
            tweet_count=len(trends),
            sent_count=sent,
            started=started,
        )
