from __future__ import annotations

import asyncio
import json
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import Request
from uuid import uuid4

from astrbot.api import logger

try:
    from ..config import (
        DEFAULT_MAX_VIDEO_DURATION_MINUTES,
        config_get,
        fetch_proxy_url,
        resolve_send_image_attachments,
        resolve_send_video_attachments,
    )
    from ..shared import (
        TweetItem,
        TweetMedia,
        clamp_float,
        clamp_int,
        generate_file_name,
        sanitize_sensitive_text,
        safe_block_log,
    )
    from ..shared.media_status import (
        MEDIA_SIZE_LIMIT_ERROR,
        MEDIA_STATUS_NO_CANDIDATE,
        MEDIA_STATUS_POLICY_SKIPPED,
        MEDIA_STATUS_READY,
        MEDIA_STATUS_TRANSIENT_FAILURE,
    )
except ImportError:
    from config import (
        DEFAULT_MAX_VIDEO_DURATION_MINUTES,
        config_get,
        fetch_proxy_url,
        resolve_send_image_attachments,
        resolve_send_video_attachments,
    )
    from shared import (
        TweetItem,
        TweetMedia,
        clamp_float,
        clamp_int,
        generate_file_name,
        sanitize_sensitive_text,
        safe_block_log,
    )
    from shared.media_status import (
        MEDIA_SIZE_LIMIT_ERROR,
        MEDIA_STATUS_NO_CANDIDATE,
        MEDIA_STATUS_POLICY_SKIPPED,
        MEDIA_STATUS_READY,
        MEDIA_STATUS_TRANSIENT_FAILURE,
    )

try:
    from . import video_probe
    from .cache import MediaCacheMixin
    from .extensions import (
        MEDIA_IMAGE_SUFFIXES,
        MEDIA_TYPE_DYNAMIC,
        MEDIA_TYPE_IMAGE,
        MEDIA_TYPE_VIDEO,
    )
    from .html_backend.parser import prefer_pbs_quality
    from .network import build_request_headers, compat_urlopen
    from .status_link import StatusLink
    from .status_resolve import (
        resolve_status_tweet,
    )
    from .xdown import XdownMediaCandidate, XdownMediaParser
except ImportError:
    import video_probe
    from cache import MediaCacheMixin
    from extensions import (
        MEDIA_IMAGE_SUFFIXES,
        MEDIA_TYPE_DYNAMIC,
        MEDIA_TYPE_IMAGE,
        MEDIA_TYPE_VIDEO,
    )
    from html_backend.parser import prefer_pbs_quality
    from network import build_request_headers, compat_urlopen
    from status_link import StatusLink
    from status_resolve import (
        resolve_status_tweet,
    )
    from xdown import XdownMediaCandidate, XdownMediaParser

PLUGIN_NAME = "astrbot_plugin_nitter_tweets"


@dataclass(slots=True)
class MediaPreparationResult:
    status: str
    prepared_count: int = 0
    error: str = ""


def _safe_url(url: object) -> str:
    """媒体 URL 入日志前必须脱敏。

    twimg 直链带 ``g2a_`` 签名和查询串，xdown/snapcdn 代理把整条原始 URL
    编码在 token 里；``sanitize_sensitive_text`` 会把 ``?query`` 折成
    ``?***`` 并抹掉签名键，只留 host+path 供排查。
    """
    return sanitize_sensitive_text(str(url or "")) or "-"


def _safe_text(value: object) -> str:
    """异常文本同样脱敏：urllib 的报错常把完整 URL 拼在消息里。"""
    return sanitize_sensitive_text(str(value or ""))


class _ResolvedMediaUrls(list):
    """Keep candidate presence alongside the normalized media list."""

    def __init__(self, values=(), *, candidates_found: bool = False):
        super().__init__(values)
        self.candidates_found = candidates_found


def _plugin_data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME))
    except Exception:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        except Exception:
            return Path("data") / "plugin_data" / PLUGIN_NAME


class MediaService(MediaCacheMixin):
    def __init__(self, config):
        self.api_proxy_url = fetch_proxy_url(config, "api")
        self.media_proxy_url = fetch_proxy_url(config, "media")
        self.send_image_attachments = resolve_send_image_attachments(config)
        self.send_video_attachments = resolve_send_video_attachments(config)
        self.max_per_tweet = clamp_int(
            config_get(config, "max_media_per_tweet", 0), 0, 12
        )
        self.media_quality = (
            str(config_get(config, "media_quality", "high") or "high").strip().lower()
        )
        if self.media_quality not in {"high", "medium", "low"}:
            self.media_quality = "high"
        self.max_video_duration_seconds = int(
            clamp_float(
                config_get(
                    config,
                    "max_video_duration_minutes",
                    DEFAULT_MAX_VIDEO_DURATION_MINUTES,
                ),
                1.0,
                8.0,
            )
            * 60
        )
        self.timeout = clamp_float(
            config_get(config, "media_timeout", 25.0), 5.0, 120.0
        )
        self.max_bytes = clamp_float(
            config_get(config, "media_max_size_mb", 25.0), 1.0, 200.0
        )
        self.max_bytes = int(self.max_bytes * 1024 * 1024)
        # 普通媒体不长期缓存；发送流程结束后由 cleanup_after_send 删除。
        self.xdown_url = "https://xdown.app/api/ajaxSearch"
        self.cache_dir = _plugin_data_dir() / "cache"
        self.legacy_cache_dir = Path(__file__).resolve().parent / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.download_retry_attempts = 3
        self.download_retry_delay_seconds = 5.0

    @property
    def enabled(self) -> bool:
        return self.send_image_attachments or self.send_video_attachments

    async def attach_media(
        self, tweets: list[TweetItem], *, apply_media_limit: bool = False
    ) -> None:
        await self.attach_media_with_results(
            tweets, apply_media_limit=apply_media_limit
        )

    async def attach_media_with_results(
        self,
        tweets: list[TweetItem],
        *,
        force_all_media: bool = False,
        apply_media_limit: bool = False,
    ) -> list[MediaPreparationResult]:
        results: list[MediaPreparationResult] = []
        if not force_all_media and not self.enabled:
            return [MediaPreparationResult(MEDIA_STATUS_POLICY_SKIPPED) for _ in tweets]
        for tweet in tweets:
            try:
                media, status = await self._resolve_and_download_with_status(
                    tweet,
                    force_all_media=force_all_media,
                    apply_media_limit=apply_media_limit,
                )
                tweet.media = media
                results.append(
                    MediaPreparationResult(status, prepared_count=len(media))
                )
            except Exception as exc:
                self._add_media_warning(tweet, f"媒体解析失败，已保留原文链接：{exc}")
                results.append(
                    MediaPreparationResult(
                        MEDIA_STATUS_TRANSIENT_FAILURE,
                        error=str(exc),
                    )
                )
        return results

    async def resolve_and_download(
        self, tweet: TweetItem, *, force_all_media: bool = False
    ) -> list[TweetMedia]:
        media, _ = await self._resolve_and_download_with_status(
            tweet, force_all_media=force_all_media
        )
        return media

    async def _resolve_and_download_with_status(
        self,
        tweet: TweetItem,
        *,
        force_all_media: bool = False,
        apply_media_limit: bool = False,
    ) -> tuple[list[TweetMedia], str]:
        candidates_found = False
        media_urls: list[TweetMedia] = []

        tweet_cands = getattr(tweet, "media_candidates", None)
        tweet_media = getattr(tweet, "media", None) or []

        if tweet_cands:
            candidates_found = True
            media_urls = await asyncio.to_thread(
                self._normalize_media_candidates, tweet, tweet_cands
            )
        elif tweet_media:
            video_items = [m for m in tweet_media if getattr(m, "is_video", False)]
            if video_items:
                candidates = [
                    XdownMediaCandidate(
                        kind=m.kind,
                        url=m.url,
                        resolution=self._extract_video_resolution("", m.url),
                        duration_seconds=m.duration_seconds,
                        fallback_url=m.fallback_url,
                    )
                    for m in tweet_media
                    if getattr(m, "url", None)
                ]
                candidates_found = bool(candidates)
                media_urls = await asyncio.to_thread(
                    self._normalize_media_candidates, tweet, candidates
                )
            else:
                candidates_found = True
                media_urls = [
                    TweetMedia(
                        media.kind,
                        media.url,
                        duration_seconds=media.duration_seconds,
                        fallback_url=media.fallback_url,
                    )
                    for media in tweet_media
                    if getattr(media, "url", None)
                ]
        else:
            resolved = await asyncio.to_thread(self._resolve_media_urls, tweet)
            candidates_found = bool(
                getattr(resolved, "candidates_found", bool(resolved))
            )
            media_urls = list(resolved)

        for item in media_urls:
            if getattr(item, "is_image", False):
                quality = getattr(self, "media_quality", "high") or "high"
                item.url = prefer_pbs_quality(item.url, quality)

        if not media_urls:
            return [], (
                MEDIA_STATUS_POLICY_SKIPPED
                if candidates_found
                else MEDIA_STATUS_NO_CANDIDATE
            )

        # Subscription checks opt in to the configured cap; zero means unlimited.
        max_allowed = self.max_per_tweet if apply_media_limit else 0
        if force_all_media:
            max_allowed = 20
        allow_image = force_all_media or self.send_image_attachments
        allow_video = force_all_media or self.send_video_attachments

        downloaded: list[TweetMedia] = []
        seen: set[str] = set()
        video_disabled_warned = False
        transient_failure = False
        policy_skipped = False
        for index, media in enumerate(media_urls):
            if media.url in seen:
                continue
            seen.add(media.url)
            if max_allowed and len(downloaded) >= max_allowed:
                if any(item.is_video for item in media_urls[index:]):
                    self._add_media_warning(
                        tweet,
                        f"视频/GIF 超过单条媒体上限 {max_allowed}，已保留原文链接",
                    )
                    policy_skipped = True
                break
            if media.is_image and not allow_image:
                policy_skipped = True
                continue
            if media.is_video and not allow_video:
                if not video_disabled_warned:
                    self._add_media_warning(
                        tweet,
                        "视频/GIF 发送已关闭，已跳过下载",
                        log_warning=False,
                    )
                    video_disabled_warned = True
                policy_skipped = True
                continue
            try:
                media.path = await self._download_media_path(media)
            except asyncio.CancelledError:
                # Keep both earlier downloads and the just-finished shielded
                # worker reachable by the caller's cancellation cleanup.
                if media.path is not None:
                    downloaded.append(media)
                tweet.media = list(downloaded)
                raise
            except Exception as exc:
                if str(exc) == MEDIA_SIZE_LIMIT_ERROR:
                    media_label = "视频/GIF" if media.is_video else "图片"
                    self._add_media_warning(
                        tweet,
                        f"{media_label} 超过单个媒体大小上限 "
                        f"{self._format_size_mb(self.max_bytes)}，"
                        "已跳过下载并保留原文链接",
                    )
                    policy_skipped = True
                    continue
                if media.is_video:
                    self._add_media_warning(
                        tweet, f"视频/GIF 下载失败，已保留原文链接：{exc}"
                    )
                else:
                    # 下载失败在发送前就已知，写进正文；发送失败只能事后补提示。
                    # 两者措辞刻意不同，便于从消息本身分辨卡在哪一侧。
                    self._add_media_warning(
                        tweet, f"图片下载失败，已保留原文链接：{exc}"
                    )
                transient_failure = True
                timeout_hint = ""
                if media.is_video and (
                    isinstance(exc, TimeoutError)
                    or "timeout" in str(exc).lower()
                    or "timed out" in str(exc).lower()
                ):
                    timeout_hint = (
                        "；若因视频过大或下载超时，建议在配置中将「媒体画质偏好」(media_quality) "
                        "设为 medium/low，或调小「单个媒体大小上限 MB」(media_max_size_mb)"
                    )
                logger.warning(
                    "[NitterTweets] 媒体下载失败: "
                    f"url={_safe_url(media.url)}, error={_safe_text(exc)}{timeout_hint}"
                )
                continue
            downloaded.append(media)
            # Cancellation during a later media download must not strand the
            # leases already acquired for this tweet in a local-only list.
            tweet.media = list(downloaded)
        if downloaded:
            return downloaded, MEDIA_STATUS_READY
        if transient_failure:
            return [], MEDIA_STATUS_TRANSIENT_FAILURE
        if policy_skipped or candidates_found:
            return [], MEDIA_STATUS_POLICY_SKIPPED
        return [], MEDIA_STATUS_NO_CANDIDATE

    async def _download_media_path(self, media: TweetMedia) -> Path:
        """Keep a completed thread download reachable during cancellation.

        Cancelling ``asyncio.to_thread`` does not stop its worker. Shield the
        worker and, if the caller is cancelled, wait for the bounded download
        to finish so its leased path can be attached to ``media``. The normal
        scheduler/manual ``finally`` cleanup can then release the lease.
        """
        download_task = asyncio.create_task(
            asyncio.to_thread(self._download_with_retries, media)
        )
        try:
            return await asyncio.shield(download_task)
        except asyncio.CancelledError:
            try:
                media.path = await asyncio.shield(download_task)
            except Exception:
                # _download() already discards its temp lease on failure.
                logger.debug(
                    "[NitterTweets] shielded download ended without path after cancel"
                )
            raise

    def _download_with_retries(self, media: TweetMedia) -> Path:
        attempts = max(1, int(self.download_retry_attempts))
        delay = max(0.0, float(self.download_retry_delay_seconds))
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                return self._download(media)
            except Exception as exc:
                if str(exc) == MEDIA_SIZE_LIMIT_ERROR:
                    raise
                # twimg 直链下载失败时切到 snapcdn 代理兜底重试一次，
                # 再按可重试性决定是否继续重试当前 URL。
                if media.fallback_url and media.fallback_url != media.url:
                    logger.info(
                        "[NitterTweets] 媒体下载切到兜底 URL 重试: "
                        f"primary={_safe_url(media.url)}, "
                        f"fallback={_safe_url(media.fallback_url)}, "
                        f"attempt={attempt}/{attempts}, error={_safe_text(exc)}"
                    )
                    media.url = media.fallback_url
                    media.fallback_url = ""
                    continue
                if not self._is_retryable_download_error(exc):
                    raise
                last_error = exc
                if attempt >= attempts:
                    break
                timeout_hint = ""
                if media.is_video and (
                    isinstance(exc, TimeoutError)
                    or "timeout" in str(exc).lower()
                    or "timed out" in str(exc).lower()
                ):
                    timeout_hint = (
                        "；若因视频过大或下载超时，建议在配置中将「媒体画质偏好」(media_quality) "
                        "设为 medium/low，或调小「单个媒体大小上限 MB」(media_max_size_mb)"
                    )
                logger.warning(
                    "[NitterTweets] 媒体下载失败，准备重试: "
                    f"url={_safe_url(media.url)}, attempt={attempt}/{attempts}, "
                    f"delay={delay:g}s, error={_safe_text(exc)}{timeout_hint}"
                )
                if delay > 0:
                    time.sleep(delay)

        if last_error is not None:
            raise last_error
        raise RuntimeError("媒体下载失败")

    @staticmethod
    def _add_media_warning(
        tweet: TweetItem, message: str, log_warning: bool = True
    ) -> None:
        if message not in tweet.media_warnings:
            tweet.media_warnings.append(message)
        log = logger.warning if log_warning else logger.info
        log(f"[NitterTweets] {message}: {tweet.x_url}")

    def _resolve_candidates_from_status(
        self, tweet: TweetItem
    ) -> list[XdownMediaCandidate]:
        status_id = getattr(tweet, "status_id", "")
        if not status_id:
            return []
        try:
            link = StatusLink(
                username=getattr(tweet, "username", "") or "i",
                status_id=status_id,
                canonical_url=getattr(tweet, "x_url", ""),
            )
            status_item = resolve_status_tweet(
                link,
                timeout=min(self.timeout, 8.0),
                media_quality=self.media_quality,
                proxy_url=self.api_proxy_url,
            )
            if getattr(status_item, "media_candidates", None):
                return list(status_item.media_candidates)
            if getattr(status_item, "media", None):
                return [
                    XdownMediaCandidate(
                        kind=m.kind,
                        url=prefer_pbs_quality(m.url, self.media_quality)
                        if getattr(m, "is_image", False)
                        else m.url,
                        resolution=self._extract_video_resolution("", m.url)
                        if getattr(m, "is_video", False)
                        else None,
                        duration_seconds=m.duration_seconds,
                        fallback_url=m.fallback_url,
                    )
                    for m in status_item.media
                ]
        except Exception as exc:
            safe_block_log(
                "debug",
                f"[NitterTweets] 内部 status_resolve 获取媒体候选失败，回退 xdown: "
                f"tweet={_safe_url(getattr(tweet, 'x_url', ''))}, error={type(exc).__name__}: {_safe_text(exc)}",
            )
        return []

    def _resolve_candidates_from_xdown(
        self, tweet: TweetItem
    ) -> list[XdownMediaCandidate]:
        data = urlencode({"q": tweet.x_url, "lang": "zh-cn"}).encode("utf-8")
        request = Request(
            self.xdown_url,
            data=data,
            headers=build_request_headers(
                accept="application/json, text/plain, */*",
                referer="https://xdown.app/",
                extra={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "https://xdown.app",
                },
            ),
        )
        try:
            with compat_urlopen(
                request, self.timeout, proxy_url=self.media_proxy_url
            ) as response:
                raw = response.read(2_000_000)
        except HTTPError as exc:
            raise RuntimeError(f"xdown HTTP {exc.code}") from exc
        except URLError as exc:
            reason = getattr(exc, "reason", exc)
            raise RuntimeError(str(reason)) from exc

        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if payload.get("status") != "ok":
            return []
        html = payload.get("data") or ""
        parser = XdownMediaParser()
        parser.feed(str(html))

        base_url = "https://xdown.app"
        result: list[XdownMediaCandidate] = []
        for kind, url, label in parser.items:
            full_url = urljoin(base_url, url)
            # 最终兜底：如果解析不出类型，按 URL 扩展名再试一次
            if not kind:
                kind = XdownMediaParser._detect_kind("", full_url)
            if not kind:
                logger.info(
                    f"[NitterTweets] 跳过无法识别类型的媒体: url={_safe_url(full_url)}"
                )
                continue
            # xdown 的 snapcdn 代理 URL 的 token 内含原始 twimg 直链；
            # 优先用直链作主 URL（永久有效、可升画质），snapcdn 代理作兜底。
            payload = self._xdown_token_payload(full_url)
            direct_url = str(payload.get("url") or "").strip()
            # token payload 来自第三方，明文 http 会把媒体拉取降级成不加密；
            # twimg 直链本来就恒为 https，snapcdn 代理仍留在 fallback_url。
            if direct_url.startswith("https://"):
                candidate_url = direct_url
                fallback = full_url
                if kind == "image":
                    candidate_url = prefer_pbs_quality(
                        candidate_url, self.media_quality
                    )
            else:
                candidate_url = full_url
                fallback = ""
            result.append(
                XdownMediaCandidate(
                    kind=kind,
                    url=candidate_url,
                    label=label,
                    resolution=self._extract_video_resolution(label, full_url),
                    duration_seconds=self._extract_video_duration(label, full_url),
                    fallback_url=fallback,
                )
            )
        return result

    def _resolve_media_candidates(self, tweet: TweetItem) -> list[XdownMediaCandidate]:
        candidates = self._resolve_candidates_from_status(tweet)
        if candidates:
            return candidates
        return self._resolve_candidates_from_xdown(tweet)

    def _resolve_media_urls(self, tweet: TweetItem) -> list[TweetMedia]:
        candidates = self._resolve_media_candidates(tweet)
        return _ResolvedMediaUrls(
            self._normalize_media_candidates(tweet, candidates),
            candidates_found=bool(candidates),
        )

    def _normalize_media_candidates(
        self,
        tweet: TweetItem,
        candidates: list[XdownMediaCandidate],
    ) -> list[TweetMedia]:
        video_candidates = [
            item
            for item in candidates
            if item.kind in {MEDIA_TYPE_VIDEO, MEDIA_TYPE_DYNAMIC}
        ]
        if video_candidates:
            selected = self._select_video_candidate(tweet, video_candidates)
            if selected is None:
                return []
            skipped_images = sum(
                1 for item in candidates if item.kind == MEDIA_TYPE_IMAGE
            )
            if skipped_images:
                logger.info(
                    "[NitterTweets] 检测到视频/GIF，跳过同条推文中的图片候选: "
                    f"skipped={skipped_images}, tweet={_safe_url(getattr(tweet, 'x_url', ''))}"
                )
            return [
                TweetMedia(
                    selected.kind,
                    selected.url,
                    duration_seconds=selected.duration_seconds,
                    fallback_url=selected.fallback_url,
                )
            ]

        return [
            TweetMedia(
                item.kind,
                prefer_pbs_quality(item.url, self.media_quality)
                if item.kind == MEDIA_TYPE_IMAGE
                else item.url,
                duration_seconds=item.duration_seconds,
                fallback_url=item.fallback_url,
            )
            for item in candidates
        ]

    def _select_video_candidate(
        self,
        tweet: TweetItem,
        candidates: list[XdownMediaCandidate],
    ) -> XdownMediaCandidate | None:
        if not candidates:
            return None

        allowed_candidates = self._filter_video_duration_candidates(tweet, candidates)
        if not allowed_candidates:
            return None
        candidates = allowed_candidates

        preference = self.media_quality or "high"
        known = [item for item in candidates if item.resolution is not None]
        if not known:
            return candidates[0]

        if preference == "low":
            selected = min(known, key=lambda item: item.resolution or 0)
        elif preference == "medium":
            ordered = sorted(known, key=lambda item: item.resolution or 0)
            selected = ordered[(len(ordered) - 1) // 2]
        else:
            selected = max(known, key=lambda item: item.resolution or 0)
        return self._downgrade_oversized_video(tweet, known, selected)

    def _get_candidate_size(self, candidate: XdownMediaCandidate) -> int | None:
        if candidate.size_bytes is not None:
            return candidate.size_bytes
        if candidate.bitrate and candidate.duration_seconds:
            try:
                estimated = int(candidate.bitrate * candidate.duration_seconds / 8)
                if estimated > 0:
                    candidate.size_bytes = estimated
                    return estimated
            except (TypeError, ValueError, OverflowError):
                pass
        probe = self._probe_remote_media(
            candidate.url, need_duration=candidate.duration_seconds is None
        )
        if probe:
            if candidate.size_bytes is None and probe.get("size_bytes"):
                candidate.size_bytes = probe.get("size_bytes")
            if candidate.duration_seconds is None and probe.get("duration"):
                candidate.duration_seconds = probe.get("duration")
            return candidate.size_bytes
        return None

    def _downgrade_oversized_video(
        self,
        tweet: TweetItem,
        known: list[XdownMediaCandidate],
        selected: XdownMediaCandidate,
    ) -> XdownMediaCandidate:
        """下载前预检：选中档超 size 上限时降到下一低分辨率档。"""
        size = self._get_candidate_size(selected)
        if size is None or size <= self.max_bytes:
            return selected
        # 按 resolution 降序找第一个不超限（或大小未知）的更低档。
        for item in sorted(known, key=lambda i: i.resolution or 0, reverse=True):
            if (item.resolution or 0) >= (selected.resolution or 0):
                continue
            item_size = self._get_candidate_size(item)
            if item_size is None or item_size <= self.max_bytes:
                self._add_media_warning(
                    tweet,
                    f"视频选中档 {selected.resolution}p 超过大小上限 "
                    f"{self._format_size_mb(self.max_bytes)}，已降级到 "
                    f"{item.resolution}p",
                    log_warning=False,
                )
                return item
        # 所有档都超限：选最小档，留给 _download 在线检查跳过。
        return min(known, key=lambda i: i.resolution or 0)

    def _filter_video_duration_candidates(
        self,
        tweet: TweetItem,
        candidates: list[XdownMediaCandidate],
    ) -> list[XdownMediaCandidate]:
        max_seconds = self.max_video_duration_seconds
        allowed = []
        skipped_durations: list[float] = []
        for item in candidates:
            duration = item.duration_seconds
            # 缺时长或大小时做一次 Range 探测：缺时长则同时探时长与大小，
            # 仅缺大小时只读 1 字节拿 Content-Range 的 total。
            if duration is None or (
                item.size_bytes is None and not (item.bitrate and item.duration_seconds)
            ):
                probe = self._probe_remote_media(
                    item.url, need_duration=duration is None
                )
                if probe:
                    if duration is None:
                        duration = probe.get("duration")
                        item.duration_seconds = duration
                    if item.size_bytes is None:
                        item.size_bytes = probe.get("size_bytes")
            if duration is not None and duration > max_seconds:
                skipped_durations.append(duration)
                continue
            allowed.append(item)

        if skipped_durations and not allowed:
            self._add_media_warning(
                tweet,
                "视频/GIF 时长超过配置上限 "
                f"{self._format_duration(max_seconds)}，已跳过下载并保留原文链接",
            )
        elif skipped_durations:
            longest = max(skipped_durations)
            logger.info(
                "[NitterTweets] 跳过超长视频候选: "
                f"longest={self._format_duration(longest)}, "
                f"limit={self._format_duration(max_seconds)}, tweet={_safe_url(getattr(tweet, 'x_url', ''))}"
            )
        return allowed

    @classmethod
    def _extract_video_resolution(cls, label: str, url: str) -> int | None:
        return video_probe.extract_video_resolution(label, url)

    @classmethod
    def _extract_video_duration(cls, label: str, url: str) -> float | None:
        return video_probe.extract_video_duration(label, url)

    @classmethod
    def _duration_from_mapping(cls, data: dict) -> float | None:
        return video_probe.duration_from_mapping(data)

    @classmethod
    def _duration_from_text(cls, text: str) -> float | None:
        return video_probe.duration_from_text(text)

    @staticmethod
    def _coerce_duration_seconds(value) -> float | None:
        return video_probe.coerce_duration_seconds(value)

    @classmethod
    def _probe_mp4_duration(cls, data: bytes) -> float | None:
        return video_probe.probe_mp4_duration(data)

    @classmethod
    def _find_mp4_duration(cls, data: bytes, start: int, end: int) -> float | None:
        return video_probe.find_mp4_duration(data, start, end)

    @staticmethod
    def _parse_mvhd_duration(payload: bytes) -> float | None:
        return video_probe.parse_mvhd_duration(payload)

    def _probe_remote_media(
        self, url: str, *, need_duration: bool = True
    ) -> dict | None:
        """Probe remote media for duration (moov) and total size (Content-Range).

        Returns ``{"duration": float|None, "size_bytes": int|None}`` or None on
        failure. When ``need_duration`` is true a single 1 MiB Range request yields
        both duration (from the moov atom) and total size (from Content-Range). When
        only the size is missing, ``need_duration=False`` reads a single byte
        (``Range: bytes=0-0``) and parses the total from Content-Range without
        scanning for moov; ``duration`` is left ``None`` in that case.
        """
        headers = self._media_request_headers(url)
        if need_duration:
            headers["Range"] = "bytes=0-1048575"
            read_bytes = 1_048_576
        else:
            headers["Range"] = "bytes=0-0"
            read_bytes = 1
        request = Request(url, headers=headers)
        try:
            with compat_urlopen(
                request, min(self.timeout, 10.0), proxy_url=self.media_proxy_url
            ) as response:
                data = response.read(read_bytes)
                size_bytes = video_probe.content_range_total(
                    response.headers.get("Content-Range")
                )
        except Exception as exc:
            logger.debug(f"[NitterTweets] 探测媒体时长/大小失败: {_safe_text(exc)}")
            return None
        duration = self._probe_mp4_duration(data) if need_duration else None
        return {"duration": duration, "size_bytes": size_bytes}

    @staticmethod
    def _format_duration(seconds: float) -> str:
        total = max(0, round(float(seconds)))
        minutes, seconds = divmod(total, 60)
        if minutes:
            return f"{minutes}分{seconds:02d}秒"
        return f"{seconds}秒"

    @staticmethod
    def _format_size_mb(byte_count: int) -> str:
        size = byte_count / 1024 / 1024
        return f"{size:g} MB"

    @staticmethod
    def _xdown_token_payload(url: str) -> dict:
        return video_probe.xdown_token_payload(url)

    @staticmethod
    def _same_media_url(left: str, right: str) -> bool:
        left = (left or "").strip()
        right = (right or "").strip()
        if not left or not right:
            return False
        if left.rstrip("/") == right.rstrip("/"):
            return True

        left_parsed = urlparse(left)
        right_parsed = urlparse(right)
        if (
            left_parsed.netloc
            and right_parsed.netloc
            and left_parsed.netloc.lower() != right_parsed.netloc.lower()
        ):
            return False

        left_path = left_parsed.path.rstrip("/")
        right_path = right_parsed.path.rstrip("/")
        if left_path != right_path:
            return False

        suffix = Path(left_path).suffix.lower()
        return suffix in MEDIA_IMAGE_SUFFIXES

    def _download(self, media: TweetMedia) -> Path:
        default_suffix = ".mp4" if media.is_video else ".jpg"
        file_path = self.cache_dir / generate_file_name(media.url, default_suffix)
        existing = self.lease_existing_media_path(file_path)
        if existing is not None:
            return existing

        # Distinct temp names prevent concurrent batches resolving the same
        # URL from truncating one another's in-progress download.
        temp_path = file_path.parent / f".{file_path.name}.{uuid4().hex}.tmp"
        self.register_media_path(temp_path)
        request = Request(
            media.url,
            headers=self._media_request_headers(media.url),
        )
        try:
            with compat_urlopen(
                request, self.timeout, proxy_url=self.media_proxy_url
            ) as response:
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) > self.max_bytes:
                    raise RuntimeError(MEDIA_SIZE_LIMIT_ERROR)

                downloaded = 0
                with temp_path.open("wb") as file:
                    while True:
                        chunk = response.read(1024 * 256)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > self.max_bytes:
                            raise RuntimeError(MEDIA_SIZE_LIMIT_ERROR)
                        file.write(chunk)

            if temp_path.stat().st_size <= 0:
                raise RuntimeError("empty media")
            return self.commit_media_path(temp_path, file_path)
        except Exception:
            self.discard_media_path(temp_path)
            raise

    def _media_request_headers(self, url: str) -> dict[str, str]:
        """Headers for media bytes. Twitter CDN 403s Referer xdown.app on twimg hosts."""
        host = (urlparse(str(url or "")).hostname or "").lower()
        if host.endswith("xdown.app"):
            referer = "https://xdown.app/"
        else:
            # video.twimg.com / pbs.twimg.com accept x.com (or empty), not xdown.app
            referer = "https://x.com/"
        return build_request_headers(accept="*/*", referer=referer)

    @classmethod
    def _is_retryable_download_error(cls, exc: Exception) -> bool:
        if isinstance(exc, HTTPError):
            return cls._is_retryable_http_status(exc.code)
        return bool(
            isinstance(exc, (URLError, TimeoutError, ssl.SSLError, ConnectionError))
        )

    @staticmethod
    def _is_retryable_http_status(status_code: int) -> bool:
        return status_code in {408, 429, 500, 502, 503, 504, 520, 522, 523, 524}
