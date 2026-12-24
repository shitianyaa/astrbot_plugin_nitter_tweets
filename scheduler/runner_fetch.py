"""调度器旧抓取入口。每次调用都绑定当前宿主，浅副本不共享协作者。"""

from __future__ import annotations

from functools import wraps

try:
    from .fetch import (
        FX_FETCH_CONCURRENCY,
        MERGED_RSS_MAX_PAGES,
        FxTwitterClient,
        NitterClient,
        SchedulerFetcher,
        SchedulerTaskError,
        SourceStatus,
        UserFetchResult,
        _classify_html_fetch,
        _failed_fetch_attempt,
        safe_block_log,
    )
    from .config import ScheduleGroup
except ImportError:
    from scheduler.fetch import (
        FX_FETCH_CONCURRENCY,
        MERGED_RSS_MAX_PAGES,
        FxTwitterClient,
        NitterClient,
        SchedulerFetcher,
        SchedulerTaskError,
        SourceStatus,
        UserFetchResult,
        _classify_html_fetch,
        _failed_fetch_attempt,
        safe_block_log,
    )
    from scheduler.config import ScheduleGroup

__all__ = [
    "FX_FETCH_CONCURRENCY",
    "MERGED_RSS_MAX_PAGES",
    "FxTwitterClient",
    "NitterClient",
    "SchedulerFetcher",
    "SchedulerFetchMixin",
    "SchedulerTaskError",
    "SourceStatus",
    "UserFetchResult",
    "_classify_html_fetch",
    "_failed_fetch_attempt",
]


def _delegate_signature(method):
    """沿用抓取协作者的签名和注解，保留旧方法名。"""
    return wraps(method, assigned=("__doc__", "__annotations__"))


class SchedulerFetchMixin:
    @property
    def _fetcher(self) -> SchedulerFetcher:
        return SchedulerFetcher(self, log=safe_block_log)

    @property
    def fetch_backend(self) -> str:
        return self._fetcher.fetch_backend

    @property
    def html_max_pages(self) -> int:
        return self._fetcher.html_max_pages

    def _get_fxtwitter_client(self) -> FxTwitterClient | None:
        return self._fetcher.get_fxtwitter_client()

    def _effective_filter_reposts(self, group: ScheduleGroup) -> bool:
        return SchedulerFetcher.effective_filter_reposts(group)

    _filter_html_tweets_plain_text = staticmethod(
        SchedulerFetcher.filter_html_tweets_plain_text
    )

    @_delegate_signature(SchedulerFetcher.fetch_group_users)
    async def _fetch_group_users(self, *args, **kwargs) -> list[UserFetchResult]:
        return await self._fetcher.fetch_group_users(*args, **kwargs)

    @_delegate_signature(SchedulerFetcher.fetch_group_users_merged)
    async def _fetch_group_users_merged(self, *args, **kwargs) -> list[UserFetchResult]:
        return await self._fetcher.fetch_group_users_merged(*args, **kwargs)

    @_delegate_signature(SchedulerFetcher.fetch_group_user)
    async def _fetch_group_user(self, *args, **kwargs) -> UserFetchResult:
        return await self._fetcher.fetch_group_user(*args, **kwargs)

    @_delegate_signature(SchedulerFetcher.fetch_user_html_after_rss)
    async def _fetch_user_html_after_rss(
        self, *args, **kwargs
    ) -> UserFetchResult | None:
        return await self._fetcher.fetch_user_html_after_rss(*args, **kwargs)

    @_delegate_signature(SchedulerFetcher.fetch_group_tag)
    async def _fetch_group_tag(self, *args, **kwargs) -> UserFetchResult:
        return await self._fetcher.fetch_group_tag(*args, **kwargs)

    @_delegate_signature(SchedulerFetcher.fetch_group_query)
    async def _fetch_group_query(self, *args, **kwargs) -> UserFetchResult:
        return await self._fetch_group_tag(*args, **kwargs)

    @_delegate_signature(SchedulerFetcher.fetch_group_tag_html)
    async def _fetch_group_tag_html(self, *args, **kwargs) -> UserFetchResult:
        return await self._fetcher.fetch_group_tag_html(*args, **kwargs)

    @_delegate_signature(SchedulerFetcher.fetch_group_list)
    async def _fetch_group_list(self, *args, **kwargs) -> UserFetchResult:
        return await self._fetcher.fetch_group_list(*args, **kwargs)
