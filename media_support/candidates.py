"""同步媒体候选筛选与 Range 探测。异步调用方须在工作线程中执行。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse
from urllib.request import Request

try:
    from ..shared import TweetItem, TweetMedia, XdownMediaCandidate, safe_block_log
except ImportError:
    from shared import TweetItem, TweetMedia, XdownMediaCandidate, safe_block_log

try:
    from . import video_probe
    from .extensions import (
        MEDIA_IMAGE_SUFFIXES,
        MEDIA_TYPE_DYNAMIC,
        MEDIA_TYPE_IMAGE,
        MEDIA_TYPE_VIDEO,
    )
    from .html_backend.parser import prefer_pbs_quality
except ImportError:
    import video_probe
    from extensions import (
        MEDIA_IMAGE_SUFFIXES,
        MEDIA_TYPE_DYNAMIC,
        MEDIA_TYPE_IMAGE,
        MEDIA_TYPE_VIDEO,
    )
    from html_backend.parser import prefer_pbs_quality


class MediaProbe(Protocol):
    def __call__(self, url: str, *, need_duration: bool = True) -> dict | None: ...


class MediaWarning(Protocol):
    def __call__(
        self, tweet: TweetItem, message: str, log_warning: bool = True
    ) -> None: ...


def iter_unique_media(items: list[TweetMedia]) -> Iterator[tuple[int, TweetMedia]]:
    """仅跳过完全相同的下载 URL，保留原下标供媒体上限提示检查剩余候选。"""
    seen: set[str] = set()
    for index, item in enumerate(items):
        if item.url not in seen:
            seen.add(item.url)
            yield index, item


def normalize_media_candidates(
    tweet: TweetItem,
    candidates: list[XdownMediaCandidate],
    *,
    quality: str,
    select_video: Callable[
        [TweetItem, list[XdownMediaCandidate]], XdownMediaCandidate | None
    ],
) -> list[TweetMedia]:
    video_candidates = [
        item
        for item in candidates
        if item.kind in {MEDIA_TYPE_VIDEO, MEDIA_TYPE_DYNAMIC}
    ]
    if video_candidates:
        selected = select_video(tweet, video_candidates)
        if selected is None:
            return []
        skipped_images = sum(1 for item in candidates if item.kind == MEDIA_TYPE_IMAGE)
        if skipped_images:
            safe_block_log(
                "info",
                "[NitterTweets] 检测到视频/GIF，跳过同条推文中的图片候选: "
                f"skipped={skipped_images}, tweet={(getattr(tweet, 'x_url', '') or '-')}",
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
            prefer_pbs_quality(item.url, quality)
            if item.kind == MEDIA_TYPE_IMAGE
            else item.url,
            duration_seconds=item.duration_seconds,
            fallback_url=item.fallback_url,
        )
        for item in candidates
    ]


def select_video_candidate(
    tweet: TweetItem,
    candidates: list[XdownMediaCandidate],
    *,
    quality: str,
    downgrade: Callable[
        [TweetItem, list[XdownMediaCandidate], XdownMediaCandidate], XdownMediaCandidate
    ],
) -> XdownMediaCandidate | None:
    """从时长合规的候选中选取画质，再按大小上限降档。"""
    if not candidates:
        return None

    preference = quality or "high"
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
    return downgrade(tweet, known, selected)


def get_candidate_size(
    candidate: XdownMediaCandidate, *, probe_media: MediaProbe
) -> int | None:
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
    probe = probe_media(candidate.url, need_duration=candidate.duration_seconds is None)
    if probe:
        if candidate.size_bytes is None and probe.get("size_bytes"):
            candidate.size_bytes = probe.get("size_bytes")
        if candidate.duration_seconds is None and probe.get("duration"):
            candidate.duration_seconds = probe.get("duration")
        return candidate.size_bytes
    return None


def downgrade_oversized_video(
    tweet: TweetItem,
    known: list[XdownMediaCandidate],
    selected: XdownMediaCandidate,
    *,
    max_bytes: int,
    get_size: Callable[[XdownMediaCandidate], int | None],
    warn: MediaWarning,
) -> XdownMediaCandidate:
    """下载前预检：选中档超 size 上限时降到下一低分辨率档。"""
    if max_bytes <= 0:
        return selected
    size = get_size(selected)
    if size is None or size <= max_bytes:
        return selected
    # 按 resolution 降序找第一个不超限（或大小未知）的更低档。
    for item in sorted(known, key=lambda i: i.resolution or 0, reverse=True):
        if (item.resolution or 0) >= (selected.resolution or 0):
            continue
        item_size = get_size(item)
        if item_size is None or item_size <= max_bytes:
            warn(
                tweet,
                f"视频选中档 {selected.resolution}p 超过大小上限 "
                f"{format_size_mb(max_bytes)}，已降级到 "
                f"{item.resolution}p",
                log_warning=False,
            )
            return item
    # 所有档都超限：选最小档，留给 _download 在线检查跳过。
    return min(known, key=lambda i: i.resolution or 0)


def filter_video_duration_candidates(
    tweet: TweetItem,
    candidates: list[XdownMediaCandidate],
    *,
    max_seconds: int,
    probe_media: MediaProbe,
    warn: MediaWarning,
) -> list[XdownMediaCandidate]:
    allowed = []
    skipped_durations: list[float] = []
    for item in candidates:
        duration = item.duration_seconds
        # 缺时长或大小时做一次 Range 探测：缺时长则同时探时长与大小，
        # 仅缺大小时只读 1 字节拿 Content-Range 的 total。
        if duration is None or (
            item.size_bytes is None and not (item.bitrate and item.duration_seconds)
        ):
            probe = probe_media(item.url, need_duration=duration is None)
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
        warn(
            tweet,
            "视频/GIF 时长超过配置上限 "
            f"{format_duration(max_seconds)}，已跳过下载并保留原文链接",
        )
    elif skipped_durations:
        longest = max(skipped_durations)
        safe_block_log(
            "info",
            "[NitterTweets] 跳过超长视频候选: "
            f"longest={format_duration(longest)}, "
            f"limit={format_duration(max_seconds)}, tweet={(getattr(tweet, 'x_url', '') or '-')}",
        )
    return allowed


def probe_remote_media(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    proxy_url: str | None,
    open_url: Callable,
    probe_duration: Callable[[bytes], float | None] = video_probe.probe_mp4_duration,
    need_duration: bool = True,
) -> dict | None:
    """探测总大小，按需读取至多 1 MiB 解析 MP4 时长，否则仅读 1 字节。"""
    read_bytes = 1_048_576 if need_duration else 1
    request = Request(url, headers={**headers, "Range": f"bytes=0-{read_bytes - 1}"})
    try:
        with open_url(request, min(timeout, 10.0), proxy_url=proxy_url) as response:
            data = response.read(read_bytes)
            size_bytes = video_probe.content_range_total(
                response.headers.get("Content-Range")
            )
    except Exception as exc:
        safe_block_log("debug", f"[NitterTweets] 探测媒体时长/大小失败: {exc}")
        return None
    duration = probe_duration(data) if need_duration else None
    return {"duration": duration, "size_bytes": size_bytes}


def format_duration(seconds: float) -> str:
    total = max(0, round(float(seconds)))
    minutes, seconds = divmod(total, 60)
    if minutes:
        return f"{minutes}分{seconds:02d}秒"
    return f"{seconds}秒"


def format_size_mb(byte_count: int) -> str:
    size = byte_count / 1024 / 1024
    return f"{size:g} MB"


def xdown_token_payload(url: str) -> dict:
    return video_probe.xdown_token_payload(url)


def same_media_url(left: str, right: str) -> bool:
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
