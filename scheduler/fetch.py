"""定时抓取各类订阅源，返回原始扫描结果，水位和候选由 candidates 处理。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

try:
    from ..config import config_get
    from ..media_support.client import NitterClient
    from ..media_support.fxtwitter_client import FxTwitterClient
    from ..media_support.merged_rss import (
        MERGED_RSS_MAX_PAGES as MERGED_RSS_MAX_PAGES,
        has_complete_merged_result,
    )
    from ..media_support.routing import (
        backend_uses_fx,
        backend_uses_nitter,
        resolve_fetch_backend,
        resolve_fxtwitter_client,
    )
    from ..shared import (
        TweetItem,
        format_subscription_source,
        redact_instance_urls,
        sanitize_sensitive_text,
    )
    from ..shared.observability import safe_block_log, sanitize_diagnostic
    from .config import ScheduleGroup
    from .models import SchedulerTaskError, SourceStatus, UserFetchResult
except ImportError:
    from config import config_get
    from media_support.client import NitterClient
    from media_support.fxtwitter_client import FxTwitterClient
    from media_support.merged_rss import (
        MERGED_RSS_MAX_PAGES as MERGED_RSS_MAX_PAGES,
        has_complete_merged_result,
    )
    from media_support.routing import (
        backend_uses_fx,
        backend_uses_nitter,
        resolve_fetch_backend,
        resolve_fxtwitter_client,
    )
    from scheduler.config import ScheduleGroup
    from scheduler.models import SchedulerTaskError, SourceStatus, UserFetchResult
    from shared import (
        TweetItem,
        format_subscription_source,
        redact_instance_urls,
        sanitize_sensitive_text,
    )
    from shared.observability import safe_block_log, sanitize_diagnostic


def _classify_html_fetch(
    tweets: list[TweetItem],
    *,
    scan_complete: bool,
    raw_item_count: int,
    retweet_filtered: int,
    plain_text_filtered: int,
) -> str:
    """Classify the HTML result before the scheduler applies seen/watermarks."""
    if (
        not tweets
        and not raw_item_count
        and not retweet_filtered
        and not plain_text_filtered
    ):
        # Nothing parsed at all: the mirror had no usable page, so an
        # incomplete scan cannot rebuild a baseline from it either.  Report
        # "empty" so the scheduler keeps the old watermark instead of logging
        # a baseline-rebuild failure it could never satisfy.
        return SourceStatus.EMPTY
    if not scan_complete:
        return SourceStatus.INCOMPLETE
    if tweets:
        return SourceStatus.SUCCESS
    # Rows existed but every one was filtered (pure RT / plain text / media
    # policy); the first branch already ruled out an all-zero result.
    return SourceStatus.FILTERED_EMPTY


FX_FETCH_CONCURRENCY = 3


def _failed_fetch_attempt(stage: str, error: Exception) -> str:
    reason = sanitize_diagnostic(redact_instance_urls(str(error)))
    status = (
        "跳过"
        if reason.startswith("本轮所有 Nitter 实例均不可用") and "已跳过" in reason
        else "失败"
    )
    return f"{stage}={status}: {reason}"


class SchedulerFetcher:
    """按本次调用的宿主解析配置和客户端，保留宿主的单来源抓取入口。"""

    def __init__(self, host, *, log: Callable[[str, str], None] = safe_block_log):
        self._host = host
        self._log = log

    @property
    def fetch_backend(self) -> str:
        return resolve_fetch_backend(getattr(self._host, "config", None))

    @property
    def html_max_pages(self) -> int:
        owner = getattr(self._host, "owner", None)
        if owner is not None and hasattr(owner, "html_max_pages"):
            return max(1, int(getattr(owner, "html_max_pages", 3) or 3))
        return max(
            1,
            int(
                config_get(getattr(self._host, "config", {}), "html_max_pages", 3) or 3
            ),
        )

    def get_fxtwitter_client(self) -> FxTwitterClient | None:
        return resolve_fxtwitter_client(self._host)

    @staticmethod
    def effective_filter_reposts(group: ScheduleGroup) -> bool:
        return bool(getattr(group, "filter_reposts_enabled", True))

    def _repost_policy(self, group: ScheduleGroup) -> bool:
        # 旧宿主可覆盖分组过滤入口，独立抓取时使用相同的默认策略。
        policy = getattr(
            self._host, "_effective_filter_reposts", self.effective_filter_reposts
        )
        return policy(group)

    def _fx_route(
        self, *, force_nitter: bool = False
    ) -> tuple[str, FxTwitterClient | None]:
        backend = getattr(self._host, "fetch_backend", None) or self.fetch_backend
        if force_nitter or not backend_uses_fx(backend):
            return backend, None
        get_client = getattr(
            self._host, "_get_fxtwitter_client", self.get_fxtwitter_client
        )
        return backend, get_client()

    async def fetch_group_users(
        self,
        group: ScheduleGroup,
        fetch_limit: int,
        skip_plain_text: bool,
        scan_watermarks: dict[str, list[str]],
    ) -> list[UserFetchResult]:
        accounts = list(group.account_keys)
        if not accounts:
            return []
        if group.is_tag_group or group.is_list_group:
            # Tag 和 List 共用 HTML 实例，按来源串行抓取。
            return await self._fetch_serial(
                group,
                list(enumerate(accounts)),
                fetch_limit,
                skip_plain_text,
                scan_watermarks,
            )

        backend, fx_client = self._fx_route()
        fx_successes: list[UserFetchResult] = []
        fx_failures: dict[str, str] = {}
        original_indices = {username: i for i, username in enumerate(accounts)}
        if fx_client is not None:
            results = await self._fetch_fx_bloggers(
                fx_client,
                accounts,
                fetch_limit,
                skip_plain_text,
                self._repost_policy(group),
            )
            if not backend_uses_nitter(backend) or all(not r.error for r in results):
                return results
            fx_successes = [r for r in results if not r.error]
            fx_failures = {r.username: r.host_attempts[0] for r in results if r.error}
            accounts = [r.username for r in results if r.error]

        # 混合模式仅把失败的博主交给 Nitter，补查后恢复原分组顺序。
        use_merged = len(accounts) > 1 and self._repost_policy(group)
        if fx_failures:
            self._log_fx_fallback(group, accounts, use_merged)
        if use_merged:
            fetch_merged = getattr(
                self._host, "_fetch_group_users_merged", self.fetch_group_users_merged
            )
            nitter_results = await fetch_merged(
                group,
                accounts,
                fetch_limit,
                skip_plain_text,
                scan_watermarks,
            )
        else:
            nitter_results = await self._fetch_serial(
                group,
                [(original_indices[name], name) for name in accounts],
                fetch_limit,
                skip_plain_text,
                scan_watermarks,
                force_nitter=True,
            )
        if not fx_failures:
            return nitter_results
        for res in nitter_results:
            res.index = original_indices.get(res.username, res.index)
            nitter_attempt = "Nitter=成功" if not res.error else "Nitter=失败"
            res.host_attempts = [
                fx_failures[res.username],
                *(res.host_attempts or [nitter_attempt]),
            ]
        return sorted(fx_successes + nitter_results, key=lambda res: res.index)

    async def _fetch_serial(
        self,
        group: ScheduleGroup,
        accounts: list[tuple[int, str]],
        fetch_limit: int,
        skip_plain_text: bool,
        scan_watermarks: dict[str, list[str]],
        *,
        force_nitter: bool = False,
    ) -> list[UserFetchResult]:
        # 兼容宿主替换单账号抓取方法，同时允许独立使用抓取协作者。
        fetch_one = getattr(self._host, "_fetch_group_user", self.fetch_group_user)
        options = {"force_nitter": True} if force_nitter else {}
        results = []
        for position, (index, username) in enumerate(accounts):
            if position > 0 and group.send_user_interval > 0:
                await asyncio.sleep(group.send_user_interval)
            results.append(
                await fetch_one(
                    group,
                    index,
                    username,
                    fetch_limit,
                    skip_plain_text,
                    scan_watermarks.get(username),
                    **options,
                )
            )
        return results

    async def _fetch_fx_bloggers(
        self,
        client: FxTwitterClient,
        accounts: list[str],
        fetch_limit: int,
        skip_plain_text: bool,
        filter_reposts: bool,
    ) -> list[UserFetchResult]:
        semaphore = asyncio.Semaphore(FX_FETCH_CONCURRENCY)

        async def fetch_one(index: int, username: str) -> UserFetchResult:
            async with semaphore:
                try:
                    return await self._fetch_fx_user(
                        client,
                        index,
                        username,
                        fetch_limit,
                        skip_plain_text,
                        filter_reposts,
                    )
                except Exception as exc:
                    return self._fx_error(index, username, exc)

        return await asyncio.gather(
            *(fetch_one(i, username) for i, username in enumerate(accounts))
        )

    async def _fetch_fx_user(
        self,
        client: FxTwitterClient,
        index: int,
        username: str,
        fetch_limit: int,
        skip_plain_text: bool,
        filter_reposts: bool,
    ) -> UserFetchResult:
        tweets, _ = await asyncio.to_thread(
            client.fetch_user_timeline,
            username,
            count=fetch_limit,
            skip_plain_text=skip_plain_text,
            filter_reposts=filter_reposts,
            max_pages=getattr(self._host, "html_max_pages", None)
            or self.html_max_pages,
        )
        return self._fx_result(index, username, tweets)

    @staticmethod
    def _fx_result(
        index: int,
        username: str,
        tweets: list[TweetItem],
        *,
        plain_text_filtered: int = 0,
        retweet_filtered: int = 0,
    ) -> UserFetchResult:
        scanned_ids = [t.status_id for t in tweets if t.status_id]
        anchor_ids = [t.status_id for t in tweets[:20] if t.status_id]
        return UserFetchResult(
            index=index,
            username=username,
            instance="FxTwitter",
            tweets=tweets,
            scanned_status_ids=scanned_ids,
            anchor_status_ids=anchor_ids,
            latest_status_id=(tweets[0].status_id if tweets else ""),
            scan_complete=True,
            plain_text_filtered=plain_text_filtered,
            retweet_filtered=retweet_filtered,
            fetch_status=(SourceStatus.SUCCESS if tweets else SourceStatus.EMPTY),
            host_attempts=["FxTwitter=成功"],
        )

    @staticmethod
    def _fx_error(index: int, username: str, exc: Exception) -> UserFetchResult:
        return UserFetchResult(
            index=index,
            username=username,
            instance="FxTwitter",
            host_attempts=[_failed_fetch_attempt("FxTwitter", exc)],
            error=SchedulerTaskError.from_exception(exc),
        )

    def _log_fx_fallback(
        self, group: ScheduleGroup, failed_accounts: list[str], use_merged: bool
    ) -> None:
        failed_preview = ", ".join(f"@{u}" for u in failed_accounts[:5])
        if len(failed_accounts) > 5:
            failed_preview += f" 等 {len(failed_accounts)} 位博主"
        fallback_path = "合并 RSS" if use_merged else "单账号 RSS"
        self._log(
            "debug",
            f"[NitterTweets] FxTwitter 抓取异常平滑回退自建 Nitter: "
            f"group={group.group_id}, 失败博主数={len(failed_accounts)} "
            f"({sanitize_sensitive_text(failed_preview)}), 回退路径={fallback_path}",
        )

    async def fetch_group_users_merged(
        self,
        group: ScheduleGroup,
        accounts: list[str],
        fetch_limit: int,
        skip_plain_text: bool,
        scan_watermarks: dict[str, list[str]],
    ) -> list[UserFetchResult]:
        """Fetch blogger group via merged RSS, falling back to per-user."""
        filter_reposts = self._repost_policy(group)
        fetch_one = getattr(self._host, "_fetch_group_user", self.fetch_group_user)
        batches = NitterClient.batch_usernames_by_path_length(accounts)
        results: list[UserFetchResult] = []
        self._log(
            "debug",
            f"[NitterTweets] 合并 RSS 批量抓取: group={group.group_id}, "
            f"博主数={len(accounts)}, 批次数={len(batches)}",
        )

        for batch_i, batch in enumerate(batches):
            if batch_i > 0 and group.send_user_interval > 0:
                await asyncio.sleep(group.send_user_interval)

            batch_watermarks = {
                username: scan_watermarks.get(username) for username in batch
            }
            source_label = f"@{batch[0]}" if len(batch) == 1 else f"{len(batch)} 位博主"
            self._host._log_verbose_info(
                f"[NitterTweets] 合并 RSS 抓取开始: group={group.group_id}, "
                f"users={source_label}, batch={batch_i + 1}/{len(batches)}"
            )

            merged_failure = ""
            try:
                (
                    instance,
                    merged_results,
                ) = await self._host.nitter.fetch_merged_for_scheduler(
                    batch,
                    batch_watermarks,
                    skip_plain_text=skip_plain_text,
                    filter_reposts=filter_reposts,
                    media=skip_plain_text and filter_reposts,
                )
            except Exception as exc:
                error_label = sanitize_sensitive_text(redact_instance_urls(str(exc)))
                self._log(
                    "debug",
                    f"[NitterTweets] 合并 RSS 抓取失败，回退逐个请求: "
                    f"group={group.group_id}, batch={batch_i + 1}/{len(batches)}, "
                    f"error={type(exc).__name__}: {error_label}",
                )
                instance, merged_results = "", {}
                merged_failure = _failed_fetch_attempt("合并RSS", exc)

            # A nonempty result can still end before this user's watermark.
            for username in batch:
                index = len(results)
                scan_result = merged_results.get(username)
                if has_complete_merged_result(scan_result):
                    self._host._log_verbose_info(
                        f"[NitterTweets] 合并 RSS 命中 @{username}: "
                        f"tweets={len(scan_result.tweets)}"
                    )
                    results.append(
                        UserFetchResult(
                            index=index,
                            username=username,
                            instance=instance,
                            tweets=list(scan_result.tweets),
                            scanned_status_ids=list(scan_result.scanned_status_ids),
                            anchor_status_ids=list(scan_result.anchor_status_ids),
                            latest_status_id=str(scan_result.latest_status_id or ""),
                            scan_complete=True,
                            plain_text_filtered=int(
                                scan_result.plain_text_filtered or 0
                            ),
                            host_attempts=["合并RSS=成功"],
                        )
                    )
                    continue

                watermark = batch_watermarks[username]
                if merged_failure:
                    if index > 0 and group.send_user_interval > 0:
                        await asyncio.sleep(group.send_user_interval)
                    merged_attempt = merged_failure
                else:
                    if scan_result and scan_result.reached_watermark:
                        fallback_reason = "该账号推文需补查"
                    else:
                        fallback_reason = (
                            "未命中该账号水位"
                            if watermark is not None
                            else "无该账号推文"
                        )
                    self._log(
                        "debug",
                        f"[NitterTweets] 合并 RSS {fallback_reason}，补查单账号 RSS/HTML: "
                        f"group={group.group_id}, user=@{username}, "
                        f"batch={batch_i + 1}/{len(batches)}",
                    )
                    merged_attempt = (
                        "合并RSS=无该账号结果"
                        if watermark is None
                        else f"合并RSS={fallback_reason}"
                    )
                user_result = await fetch_one(
                    group,
                    index,
                    username,
                    fetch_limit,
                    skip_plain_text,
                    watermark,
                    force_nitter=True,
                    require_html_watermark=True,
                )
                user_result.host_attempts.insert(0, merged_attempt)
                results.append(user_result)

        return results

    async def fetch_group_user(
        self,
        group: ScheduleGroup,
        index: int,
        username: str,
        fetch_limit: int,
        skip_plain_text: bool,
        scan_watermark: list[str] | None,
        *,
        force_nitter: bool = False,
        require_html_watermark: bool = False,
    ) -> UserFetchResult:
        filter_reposts = self._repost_policy(group)
        if group.is_tag_group:
            fetch_tag = getattr(self._host, "_fetch_group_tag", self.fetch_group_tag)
            return await fetch_tag(
                group,
                index,
                username,
                fetch_limit,
                skip_plain_text=skip_plain_text,
                filter_reposts=filter_reposts,
                scan_watermark=scan_watermark,
            )
        if group.is_list_group:
            fetch_list = getattr(self._host, "_fetch_group_list", self.fetch_group_list)
            return await fetch_list(
                group,
                index,
                username,
                fetch_limit,
                scan_watermark,
                skip_plain_text=skip_plain_text,
                filter_reposts=filter_reposts,
            )

        backend, fx_client = self._fx_route(force_nitter=force_nitter)
        fx_failed_attempt: str | None = None
        if fx_client is not None:
            try:
                return await self._fetch_fx_user(
                    fx_client,
                    index,
                    username,
                    fetch_limit,
                    skip_plain_text,
                    filter_reposts,
                )
            except Exception as exc:
                if not backend_uses_nitter(backend):
                    self._log(
                        "debug",
                        f"[NitterTweets] FxTwitter 抓取 @{username} 失败 (fx模式): "
                        f"{type(exc).__name__}: {sanitize_sensitive_text(str(exc))}",
                    )
                    return self._fx_error(index, username, exc)
                self._log(
                    "debug",
                    f"[NitterTweets] FxTwitter 抓取 @{username} 异常，平滑回退自建 Nitter: "
                    f"{type(exc).__name__}: {sanitize_sensitive_text(str(exc))}",
                )
                fx_failed_attempt = _failed_fetch_attempt("FxTwitter", exc)

        result = await self._fetch_nitter_user(
            index,
            username,
            fetch_limit,
            scan_watermark,
            skip_plain_text=skip_plain_text,
            filter_reposts=filter_reposts,
            require_html_watermark=require_html_watermark,
        )
        if fx_failed_attempt:
            result.host_attempts.insert(0, fx_failed_attempt)
        return result

    async def _fetch_nitter_user(
        self,
        index: int,
        username: str,
        fetch_limit: int,
        scan_watermark: list[str] | None,
        *,
        skip_plain_text: bool,
        filter_reposts: bool,
        require_html_watermark: bool,
    ) -> UserFetchResult:
        nitter_attempts: list[str] = []
        html_watermark = scan_watermark if require_html_watermark else None

        async def html_fallback() -> UserFetchResult | None:
            fetch_html = getattr(
                self._host, "_fetch_user_html_after_rss", self.fetch_user_html_after_rss
            )
            page = await fetch_html(
                index,
                username,
                fetch_limit,
                skip_plain_text=skip_plain_text,
                filter_reposts=filter_reposts,
                attempts=nitter_attempts,
                required_watermark=html_watermark,
            )
            if page is not None:
                page.host_attempts = list(nitter_attempts)
            return page

        try:
            # /<user>/media/rss shows only the author's own media uploads
            # and excludes ALL retweets.  Only switch to it when both
            # plain-text and repost filtering are active; otherwise keep
            # the regular RSS feed and filter plain text locally so that
            # retweets the user wants to keep are not silently dropped.
            use_media_path = skip_plain_text and filter_reposts
            media_path = f"{username}/media" if use_media_path else ""
            fetch_for_scheduler = getattr(
                self._host.nitter, "fetch_tweets_for_scheduler", None
            )
            if callable(fetch_for_scheduler):
                instance, scan_result = await fetch_for_scheduler(
                    username,
                    scan_watermark,
                    skip_plain_text=skip_plain_text,
                    filter_reposts=filter_reposts,
                    path_override=media_path,
                )
                raw_anchor_status_ids = getattr(scan_result, "anchor_status_ids", None)
                anchor_status_ids = (
                    list(scan_result.scanned_status_ids)[:20]
                    if raw_anchor_status_ids is None
                    else list(raw_anchor_status_ids)
                )
                tweets = list(scan_result.tweets)
                repost_only_scan = (
                    scan_result.complete
                    and not tweets
                    and bool(scan_result.reposts_filtered)
                    and not scan_result.scanned_status_ids
                )
                if repost_only_scan:
                    nitter_attempts.append("单账号RSS=转推已过滤")
                elif not tweets:
                    nitter_attempts.append("单账号RSS=无推文")
                    html_result = await html_fallback()
                    if html_result is not None and (
                        html_result.scan_complete
                        or not (scan_result.complete and scan_result.scanned_status_ids)
                    ):
                        return html_result
                return UserFetchResult(
                    host_attempts=nitter_attempts or ["单账号RSS=成功"],
                    index=index,
                    username=username,
                    instance=instance,
                    tweets=tweets,
                    scanned_status_ids=list(scan_result.scanned_status_ids),
                    anchor_status_ids=anchor_status_ids,
                    latest_status_id=str(scan_result.latest_status_id or ""),
                    scan_complete=bool(scan_result.complete),
                    plain_text_filtered=int(scan_result.plain_text_filtered or 0),
                    retweet_filtered=scan_result.reposts_filtered,
                    fetch_status=(
                        SourceStatus.FILTERED_EMPTY
                        if scan_result.complete
                        and not tweets
                        and scan_result.reposts_filtered
                        else None
                    ),
                )

            (
                instance,
                tweets,
                plain_text_filtered,
            ) = await self._host.nitter.fetch_tweets_with_stats(
                username,
                fetch_limit,
                skip_plain_text=skip_plain_text,
                filter_reposts=filter_reposts,
            )
            if not tweets:
                nitter_attempts.append("单账号RSS=无推文")
                html_result = await html_fallback()
                if html_result is not None:
                    return html_result
        except Exception as exc:
            nitter_attempts.append(_failed_fetch_attempt("单账号RSS", exc))
            html_result = await html_fallback()
            if html_result is not None:
                return html_result
            return UserFetchResult(
                host_attempts=nitter_attempts,
                index=index,
                username=username,
                error=SchedulerTaskError(
                    # 最终摘要有长度上限，优先保留最后一次后备失败。
                    message="; ".join(reversed(nitter_attempts)),
                    kind=type(exc).__name__,
                ),
            )
        return UserFetchResult(
            host_attempts=nitter_attempts or ["单账号RSS=成功"],
            index=index,
            username=username,
            instance=instance,
            tweets=tweets,
            scanned_status_ids=[tweet.status_id for tweet in tweets if tweet.status_id],
            anchor_status_ids=[
                tweet.status_id for tweet in tweets[:20] if tweet.status_id
            ],
            latest_status_id=(tweets[0].status_id if tweets else ""),
            plain_text_filtered=plain_text_filtered,
        )

    async def fetch_user_html_after_rss(
        self,
        index: int,
        username: str,
        fetch_limit: int,
        *,
        skip_plain_text: bool = False,
        filter_reposts: bool = True,
        attempts: list[str],
        required_watermark: list[str] | None = None,
    ) -> UserFetchResult | None:
        try:
            instance, tweets = await asyncio.to_thread(
                lambda: self._host.nitter.fetch_user_html(
                    username,
                    fetch_limit,
                    filter_reposts=filter_reposts,
                )
            )
        except Exception as exc:
            attempts.append(_failed_fetch_attempt("HTML", exc))
            self._log(
                "debug",
                f"[NitterTweets] HTML 用户页回退失败: @{username}, "
                f"error={sanitize_sensitive_text(redact_instance_urls(str(exc)))}",
            )
            return None
        if not tweets:
            attempts.append("HTML=无推文")
            return None
        scanned_tweets = list(tweets)
        tweets, plain_text_filtered = self.filter_html_tweets_plain_text(
            scanned_tweets, skip_plain_text=skip_plain_text
        )
        boundary_tweets = scanned_tweets if required_watermark is not None else tweets
        scanned_status_ids = [
            tweet.status_id for tweet in boundary_tweets if tweet.status_id
        ]
        scan_complete = required_watermark is None or not set(
            required_watermark
        ).isdisjoint(scanned_status_ids)
        attempts.append("HTML=成功" if scan_complete else "HTML=未命中该账号水位")
        return UserFetchResult(
            index=index,
            username=username,
            instance=instance,
            tweets=tweets,
            scanned_status_ids=scanned_status_ids,
            anchor_status_ids=scanned_status_ids[:20],
            latest_status_id=(tweets[0].status_id if tweets else ""),
            scan_complete=scan_complete,
            plain_text_filtered=plain_text_filtered,
        )

    @staticmethod
    def filter_html_tweets_plain_text(
        tweets: list[TweetItem],
        *,
        skip_plain_text: bool,
    ) -> tuple[list[TweetItem], int]:
        """HTML items already carry author media; drop pure-text when filtering."""
        if not skip_plain_text or not tweets:
            return tweets, 0
        kept = [tweet for tweet in tweets if tweet.media]
        return kept, len(tweets) - len(kept)

    async def fetch_group_tag(
        self,
        group: ScheduleGroup,
        index: int,
        account_key: str,
        fetch_limit: int,
        *,
        skip_plain_text: bool = False,
        filter_reposts: bool = True,
        scan_watermark: list[str] | None = None,
    ) -> UserFetchResult:
        query_item = next(
            (item for item in group.queries if item.account_key == account_key),
            None,
        )
        if query_item is None:
            return UserFetchResult(
                index=index,
                username=account_key,
                error=SchedulerTaskError.from_exception(
                    RuntimeError(f"missing watch query for {account_key}")
                ),
            )
        source_label = format_subscription_source(account_key, group.group_type)

        backend, fx_client = self._fx_route()
        fx_failed_attempt: str | None = None

        if fx_client is not None:
            try:
                self._host._log_verbose_info(
                    f"[NitterTweets] FxTwitter 搜索订阅抓取开始: group={group.group_id}, "
                    f"source={source_label}, type={query_item.type}, limit={fetch_limit}"
                )
                effective_query = query_item.query
                tweets, _ = await asyncio.to_thread(
                    fx_client.search_tweets,
                    effective_query,
                    count=fetch_limit,
                    is_media=skip_plain_text,
                )
                retweet_filtered = 0
                if filter_reposts:
                    orig_len = len(tweets)
                    tweets = [t for t in tweets if not t.is_retweet]
                    retweet_filtered = orig_len - len(tweets)
                tweets, plain_text_filtered = self.filter_html_tweets_plain_text(
                    tweets, skip_plain_text=skip_plain_text
                )
                self._host._log_verbose_info(
                    f"[NitterTweets] FxTwitter 搜索订阅抓取成功: group={group.group_id}, "
                    f"source={source_label}, instance=FxTwitter, "
                    f"tweets={len(tweets)}"
                )
                return self._fx_result(
                    index,
                    account_key,
                    tweets,
                    plain_text_filtered=plain_text_filtered,
                    retweet_filtered=retweet_filtered,
                )
            except Exception as exc:
                if not backend_uses_nitter(backend):
                    self._log(
                        "debug",
                        f"[NitterTweets] FxTwitter 搜索订阅抓取失败 (fx模式): group={group.group_id}, "
                        f"source={source_label}, error={type(exc).__name__}: {sanitize_sensitive_text(str(exc))}",
                    )
                    return self._fx_error(index, account_key, exc)
                self._log(
                    "debug",
                    f"[NitterTweets] FxTwitter 标签搜索抓取异常，平滑回退自建 Nitter HTML: "
                    f"group={group.group_id}, source={source_label}, "
                    f"error={type(exc).__name__}: {sanitize_sensitive_text(str(exc))}",
                )
                fx_failed_attempt = _failed_fetch_attempt("FxTwitter", exc)

        fetch_html = getattr(
            self._host, "_fetch_group_tag_html", self.fetch_group_tag_html
        )
        res = await fetch_html(
            group,
            index,
            account_key,
            query_item,
            source_label,
            fetch_limit,
            skip_plain_text=skip_plain_text,
            filter_reposts=filter_reposts,
            scan_watermark=scan_watermark,
        )
        if fx_failed_attempt:
            nitter_attempt = "Nitter=成功" if not res.error else "Nitter=失败"
            res.host_attempts = [
                fx_failed_attempt,
                *(res.host_attempts or [nitter_attempt]),
            ]
        return res

    fetch_group_query = fetch_group_tag

    async def fetch_group_tag_html(
        self,
        group: ScheduleGroup,
        index: int,
        account_key: str,
        query_item,
        source_label: str,
        fetch_limit: int,
        *,
        skip_plain_text: bool = False,
        filter_reposts: bool = True,
        scan_watermark: list[str] | None = None,
    ) -> UserFetchResult:
        self._host._log_verbose_info(
            f"[NitterTweets] 搜索订阅抓取开始: group={group.group_id}, "
            f"source={source_label}, type={query_item.type}, limit={fetch_limit}"
        )

        try:
            # When filter_plain_text is on, append filter:media for server-side
            # filtering so Nitter returns only media-carrying tweets.
            effective_query = query_item.query
            if skip_plain_text and "filter:media" not in effective_query:
                effective_query = f"{effective_query} filter:media"
            search_kwargs = {
                "kind": query_item.type,
                "filter_reposts": filter_reposts,
                # Background tag scanning must always use f=tweets (time order)
                # for correct incremental seen/watermark logic; never f=top.
                "sort": "latest",
            }
            if scan_watermark is not None:
                search_kwargs["anchor_ids"] = scan_watermark
            instance, tweets = await asyncio.to_thread(
                lambda: self._host.nitter.search(
                    effective_query,
                    fetch_limit,
                    **search_kwargs,
                )
            )
            page = self._html_page(index, account_key, instance, tweets)
            self._host._log_verbose_info(
                f"[NitterTweets] 搜索订阅抓取成功: group={group.group_id}, "
                f"source={source_label}, "
                f"tweets={len(page.tweets)}"
            )
        except Exception as exc:
            self._log(
                "debug",
                f"[NitterTweets] 搜索订阅抓取失败: group={group.group_id}, "
                f"source={source_label}, "
                f"error={sanitize_sensitive_text(redact_instance_urls(str(exc)))}",
            )
            return UserFetchResult(
                index=index,
                username=account_key,
                host_attempts=[_failed_fetch_attempt("HTML", exc)],
                error=SchedulerTaskError.from_exception(exc),
            )
        return self._filter_html_page(page, skip_plain_text)

    async def fetch_group_list(
        self,
        group: ScheduleGroup,
        index: int,
        account_key: str,
        fetch_limit: int,
        scan_watermark: list[str] | None,
        *,
        skip_plain_text: bool = False,
        filter_reposts: bool = True,
    ) -> UserFetchResult:
        """Fetch Twitter List timeline: RSS first, HTML fallback."""
        # account_key format: "list:1234567890"
        if not account_key.startswith("list:"):
            return UserFetchResult(
                index=index,
                username=account_key,
                error=SchedulerTaskError.from_exception(
                    RuntimeError(f"invalid list account_key: {account_key}")
                ),
            )

        list_id = account_key[5:]  # strip "list:" prefix
        source_label = format_subscription_source(account_key, group.group_type)

        self._host._log_verbose_info(
            f"[NitterTweets] List 抓取开始: group={group.group_id}, "
            f"source={source_label}, limit={fetch_limit}"
        )

        # --- RSS path (primary) ---
        rss_attempt = "ListRSS=扫描未完整"
        try:
            instance, scan_result = await self._host.nitter.fetch_list_for_scheduler(
                list_id,
                scan_watermark,
                skip_plain_text=skip_plain_text,
                filter_reposts=filter_reposts,
            )
            tweets = list(scan_result.tweets)
            if tweets or scan_result.complete:
                self._host._log_verbose_info(
                    f"[NitterTweets] List RSS 抓取成功: group={group.group_id}, "
                    f"source={source_label}, "
                    f"tweets={len(tweets)}"
                )
                return UserFetchResult(
                    index=index,
                    username=account_key,
                    instance=instance,
                    host_attempts=["ListRSS=成功"],
                    tweets=tweets,
                    scanned_status_ids=list(scan_result.scanned_status_ids),
                    anchor_status_ids=list(scan_result.anchor_status_ids),
                    latest_status_id=str(scan_result.latest_status_id or ""),
                    scan_complete=bool(scan_result.complete),
                    plain_text_filtered=int(scan_result.plain_text_filtered or 0),
                    retweet_filtered=scan_result.reposts_filtered,
                    fetch_status=(
                        SourceStatus.FILTERED_EMPTY
                        if scan_result.complete
                        and not tweets
                        # Pure-text originals still advance the scan watermark.
                        and not scan_result.scanned_status_ids
                        and (
                            scan_result.reposts_filtered
                            or scan_result.plain_text_filtered
                        )
                        else None
                    ),
                )
        except Exception as exc:
            rss_attempt = _failed_fetch_attempt("ListRSS", exc)
            error_label = sanitize_sensitive_text(redact_instance_urls(str(exc)))
            self._log(
                "debug",
                f"[NitterTweets] List RSS 抓取失败，尝试 HTML 后备: "
                f"group={group.group_id}, source={source_label}, "
                f"error={type(exc).__name__}: {error_label}",
            )

        # --- HTML path (fallback) ---
        try:
            instance, tweets = await asyncio.to_thread(
                lambda: self._host.nitter.fetch_list(
                    list_id,
                    fetch_limit,
                    filter_reposts=filter_reposts,
                    anchor_ids=scan_watermark,
                )
            )
            page = self._html_page(index, account_key, instance, tweets)
            page.host_attempts.insert(0, rss_attempt)
            self._host._log_verbose_info(
                f"[NitterTweets] List HTML 后备抓取成功: group={group.group_id}, "
                f"source={source_label}, "
                f"tweets={len(page.tweets)}"
            )
        except Exception as exc:
            self._log(
                "debug",
                f"[NitterTweets] List 抓取失败: group={group.group_id}, "
                f"source={source_label}, "
                f"error={sanitize_sensitive_text(redact_instance_urls(str(exc)))}",
            )
            host_attempts = [rss_attempt, _failed_fetch_attempt("HTML", exc)]
            return UserFetchResult(
                index=index,
                username=account_key,
                host_attempts=host_attempts,
                error=SchedulerTaskError(
                    message="; ".join(reversed(host_attempts)),
                    kind=type(exc).__name__,
                ),
            )

        return self._filter_html_page(page, skip_plain_text)

    @staticmethod
    def _html_page(
        index: int, account_key: str, instance: str, tweets: list[TweetItem]
    ) -> UserFetchResult:
        """保留 Tag/List 过滤前的首屏锚点和抓取统计。"""
        anchors = getattr(tweets, "anchor_status_ids", None)
        return UserFetchResult(
            index=index,
            username=account_key,
            instance=instance,
            tweets=list(tweets),
            anchor_status_ids=(
                [tweet.status_id for tweet in tweets[:20] if tweet.status_id]
                if anchors is None
                else list(anchors)
            ),
            scan_complete=bool(getattr(tweets, "scan_complete", True)),
            retweet_filtered=max(0, int(getattr(tweets, "retweet_filtered", 0) or 0)),
            html_raw_item_count=max(0, int(getattr(tweets, "raw_item_count", 0) or 0)),
            host_attempts=[*(getattr(tweets, "host_attempts", []) or []), "HTML=成功"],
        )

    def _filter_html_page(
        self, page: UserFetchResult, skip_plain_text: bool
    ) -> UserFetchResult:
        page.tweets, page.plain_text_filtered = self.filter_html_tweets_plain_text(
            page.tweets, skip_plain_text=skip_plain_text
        )
        page.scanned_status_ids = [t.status_id for t in page.tweets if t.status_id]
        page.latest_status_id = page.tweets[0].status_id if page.tweets else ""
        page.fetch_status = _classify_html_fetch(
            page.tweets,
            scan_complete=page.scan_complete,
            raw_item_count=page.html_raw_item_count,
            retweet_filtered=page.retweet_filtered,
            plain_text_filtered=page.plain_text_filtered,
        )
        return page
