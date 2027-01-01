"""媒体缓存、画质选择与下载。"""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.error import URLError

import pytest

import shared
from config.compat import media_only_unavailable_reason
from media_support import MediaCache, candidates, xdown
from media_support import cache as cache_module
from media_support import service as service_module
from media_support.cache import MediaCacheMixin
from media_support.html_backend.parser import prefer_pbs_quality
from media_support.network import BUILTIN_USER_AGENT
from media_support.service import MediaService, _safe_text, _safe_url
from media_support.status_resolve import _apply_image_quality
from rendering import TweetMessageRenderer
from scheduler.models import PendingTweetBatch
from scheduler.runner_prepare import SchedulerPrepareMixin
from shared import TweetItem, TweetMedia, XdownMediaCandidate
from shared.utils import generate_file_name

# 媒体缓存与租约


class _Cache(MediaCacheMixin):
    def __init__(self, root: Path):
        self.cache_dir = root / "cache"
        self.legacy_cache_dir = root / "legacy"
        self.cache_dir.mkdir()
        self.legacy_cache_dir.mkdir()


def _cache_tweet(media: TweetMedia):
    return SimpleNamespace(media=[media])


class TestMediaCacheLeases:
    @pytest.fixture(autouse=True)
    def _clear_process_leases(self):
        with MediaCacheMixin._lease_lock:
            MediaCacheMixin._active_leases.clear()
        yield
        with MediaCacheMixin._lease_lock:
            MediaCacheMixin._active_leases.clear()

    def test_service_composes_cache_and_shares_legacy_lease_state(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(service_module, "_plugin_data_dir", lambda: tmp_path)
        service = MediaService({})
        assert not issubclass(MediaService, MediaCacheMixin)
        assert isinstance(service.cache, MediaCache)
        assert service.cache.cache_dir == service.cache_dir
        assert service.cache.legacy_cache_dir == service.legacy_cache_dir
        assert (
            MediaCache._lease_lock
            is MediaCacheMixin._lease_lock
            is cache_module._LEASE_LOCK
        )
        assert (
            MediaCache._active_leases
            is MediaCacheMixin._active_leases
            is cache_module._ACTIVE_LEASES
        )

    def test_independent_services_and_legacy_mixin_protect_shared_file(self, tmp_path):
        legacy = _Cache(tmp_path)
        first = object.__new__(MediaService)
        second = object.__new__(MediaService)
        first.cache_dir = second.cache_dir = legacy.cache_dir
        path = first.cache_dir / "shared.jpg"
        path.write_bytes(b"image")
        first.register_media_path(path)
        assert second.clear_cache().skipped_active == 1
        assert MediaCache(legacy.cache_dir).clear_cache().skipped_active == 1
        assert legacy.clear_cache().skipped_active == 1
        assert MediaService.lease_existing_media_path(str(path)) == path

        first.cleanup_after_send([_cache_tweet(TweetMedia("image", "a", path=path))])
        assert first.cache is not second.cache
        assert second.clear_cache().skipped_active == 1
        assert path.read_bytes() == b"image"
        second.cleanup_after_send([_cache_tweet(TweetMedia("image", "b", path=path))])
        assert not path.exists()
        assert first.cache_stats().files == 0

    def test_service_cache_follows_replaced_directories(self, tmp_path):
        service = object.__new__(MediaService)
        service.cache_dir = tmp_path / "old"
        service.cache_dir.mkdir()
        original = service.cache_dir / "keep.jpg"
        original.write_bytes(b"keep")
        assert service.cache_stats().files == 1

        service.cache_dir = tmp_path / "new"
        service.cache_dir.mkdir()
        (service.cache_dir / "new.mp4").write_bytes(b"video")
        assert service.cache_stats().videos == 1
        service.legacy_cache_dir = tmp_path / "legacy"
        service.legacy_cache_dir.mkdir()
        (service.legacy_cache_dir / "older.png").write_bytes(b"image")
        assert service.clear_cache().removed == 2
        assert original.read_bytes() == b"keep"

    def test_class_level_commit_and_discard_transfer_temp_leases(self, tmp_path):
        cache = MediaCache(tmp_path)
        temp = tmp_path / "pending.tmp"
        target = tmp_path / "video.mp4"
        temp.write_bytes(b"data")
        MediaService.register_media_path(temp)
        assert cache.clear_cache().skipped_active == 1
        assert MediaService.commit_media_path(temp, target) == target
        assert cache.clear_cache().skipped_active == 1
        temp.write_bytes(b"other")
        MediaService.register_media_path(temp)
        MediaService.discard_media_path(temp)
        assert not temp.exists()
        cache.cleanup_after_send(
            [_cache_tweet(TweetMedia("video", "url", path=target))]
        )
        assert not target.exists()
        with MediaCache._lease_lock:
            assert not MediaCache._active_leases

    def test_cleanup_accepts_string_paths_and_keeps_other_lease(self, tmp_path):
        cache = _Cache(tmp_path)
        path = cache.cache_dir / "shared.jpg"
        path.write_bytes(b"image")
        cache.register_media_path(path)
        cache.register_media_path(str(path))

        first = TweetMedia("image", "https://example.test/shared.jpg", path=str(path))
        second = TweetMedia("image", "https://example.test/shared.jpg", path=path)
        cache.cleanup_after_send([_cache_tweet(first)])

        assert first.path is None
        assert path.exists()
        with MediaCacheMixin._lease_lock:
            assert MediaCacheMixin._active_leases[MediaCacheMixin._lease_key(path)] == 1

        result = cache.clear_cache()
        assert result.skipped_active == 1
        assert path.exists()

        cache.cleanup_after_send([_cache_tweet(second)])
        assert second.path is None
        assert not path.exists()

    def test_failed_unlink_does_not_leave_permanent_active_lease(
        self, tmp_path, monkeypatch
    ):
        cache = _Cache(tmp_path)
        path = cache.cache_dir / "retry.jpg"
        path.write_bytes(b"image")
        media = TweetMedia("image", "https://example.test/retry.jpg", path=path)
        cache.register_media_path(path)

        original_unlink = Path.unlink
        state = {"failed": False}

        def flaky_unlink(self, *args, **kwargs):
            if self == path and not state["failed"]:
                state["failed"] = True
                raise PermissionError("busy")
            return original_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", flaky_unlink)
        cache.cleanup_after_send([_cache_tweet(media)])

        assert media.path == path
        with MediaCacheMixin._lease_lock:
            assert (
                MediaCacheMixin._lease_key(path) not in MediaCacheMixin._active_leases
            )

        result = cache.clear_cache()
        assert result.removed == 1
        assert not path.exists()

    def test_clear_cache_preserves_legacy_staged_queue_media(self, tmp_path):
        cache = _Cache(tmp_path)
        normal = cache.cache_dir / "ordinary.jpg"
        staged_dir = cache.cache_dir / "staged" / "default" / "7"
        staged_dir.mkdir(parents=True)
        staged = staged_dir / "pending.jpg"
        normal.write_bytes(b"ordinary")
        staged.write_bytes(b"pending")

        result = cache.clear_cache()

        assert not normal.exists()
        assert staged.read_bytes() == b"pending"
        assert result.removed == 1
        assert result.skipped_dirs == 1

    def test_download_registers_lease_before_return_and_cleanup_releases_it(
        self, tmp_path, monkeypatch
    ):
        service = object.__new__(MediaService)
        service.media_proxy_url = None
        service.cache_dir = tmp_path / "cache"
        service.cache_dir.mkdir()
        service.max_bytes = 1024
        service.timeout = 5.0

        class _Response:
            headers: ClassVar[dict] = {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size):
                if getattr(self, "done", False):
                    return b""
                self.done = True
                return b"payload"

        monkeypatch.setattr(
            service_module, "compat_urlopen", lambda *_args, **_kwargs: _Response()
        )
        media = TweetMedia("image", "https://example.test/a.jpg")
        path = service._download(media)

        assert path.exists()
        with MediaCacheMixin._lease_lock:
            assert MediaCacheMixin._active_leases[MediaCacheMixin._lease_key(path)] == 1

        media.path = path
        service.legacy_cache_dir = tmp_path / "legacy"
        service.legacy_cache_dir.mkdir()
        service.cleanup_after_send([_cache_tweet(media)])
        assert media.path is None
        assert not path.exists()

    def test_concurrent_same_url_downloads_share_one_final_file(
        self, tmp_path, monkeypatch
    ):
        service = object.__new__(MediaService)
        service.media_proxy_url = None
        service.cache_dir = tmp_path / "cache"
        service.cache_dir.mkdir()
        service.max_bytes = 1024
        service.timeout = 5.0
        barrier = Barrier(2)

        class _Response:
            headers: ClassVar[dict] = {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size):
                if getattr(self, "done", False):
                    return b""
                self.done = True
                barrier.wait(timeout=10)
                return b"payload"

        monkeypatch.setattr(
            service_module, "compat_urlopen", lambda *_args, **_kwargs: _Response()
        )

        def download():
            return service._download(
                TweetMedia("image", "https://example.test/same.jpg")
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            paths = [
                future.result(timeout=20)
                for future in [executor.submit(download), executor.submit(download)]
            ]

        assert paths[0] == paths[1]
        assert paths[0].read_bytes() == b"payload"
        with MediaCacheMixin._lease_lock:
            assert (
                MediaCacheMixin._active_leases[MediaCacheMixin._lease_key(paths[0])]
                == 2
            )

        service.legacy_cache_dir = tmp_path / "legacy"
        service.legacy_cache_dir.mkdir()
        first = TweetMedia("image", "https://example.test/same.jpg", path=paths[0])
        second = TweetMedia("image", "https://example.test/same.jpg", path=paths[1])
        service.cleanup_after_send([_cache_tweet(first)])
        assert paths[0].exists()
        service.cleanup_after_send([_cache_tweet(second)])
        assert not paths[0].exists()

    @pytest.mark.asyncio
    async def test_cancelled_thread_download_keeps_path_reachable_for_cleanup(
        self, tmp_path, monkeypatch
    ):
        service = object.__new__(MediaService)
        service.cache_dir = tmp_path / "cache"
        service.legacy_cache_dir = tmp_path / "legacy"
        service.cache_dir.mkdir()
        service.legacy_cache_dir.mkdir()
        path = service.cache_dir / "cancelled.jpg"
        started = Event()
        release = Event()

        def blocked_download(_media):
            started.set()
            assert release.wait(timeout=10)
            path.write_bytes(b"payload")
            service.register_media_path(path)
            return path

        monkeypatch.setattr(service, "_download_with_retries", blocked_download)
        media = TweetMedia("image", "https://example.test/cancelled.jpg")
        task = asyncio.create_task(service._download_media_path(media))
        assert await asyncio.to_thread(started.wait, 5)

        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert media.path == path
        with MediaCacheMixin._lease_lock:
            assert MediaCacheMixin._active_leases[MediaCacheMixin._lease_key(path)] == 1

        service.cleanup_after_send([_cache_tweet(media)])
        assert media.path is None
        assert not path.exists()

    @pytest.mark.asyncio
    async def test_cancelled_later_media_keeps_all_downloaded_leases_reachable(
        self, tmp_path, monkeypatch
    ):
        service = object.__new__(MediaService)
        service.cache_dir = tmp_path / "cache"
        service.legacy_cache_dir = tmp_path / "legacy"
        service.cache_dir.mkdir()
        service.legacy_cache_dir.mkdir()
        service.send_image_attachments = True
        service.send_video_attachments = False
        service.max_per_tweet = 4
        first_path = service.cache_dir / "first.jpg"
        second_path = service.cache_dir / "second.jpg"
        second_started = asyncio.Event()
        calls = 0

        async def fake_download(media):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_path.write_bytes(b"first")
                service.register_media_path(first_path)
                return first_path
            second_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                second_path.write_bytes(b"second")
                service.register_media_path(second_path)
                media.path = second_path
                raise

        monkeypatch.setattr(service, "_download_media_path", fake_download)
        tweet = SimpleNamespace(
            media=[
                TweetMedia("image", "https://example.test/first.jpg"),
                TweetMedia("image", "https://example.test/second.jpg"),
            ]
        )
        task = asyncio.create_task(service._resolve_and_download_with_status(tweet))
        await second_started.wait()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert [media.path for media in tweet.media] == [first_path, second_path]
        service.cleanup_after_send([tweet])
        assert not first_path.exists()
        assert not second_path.exists()

    @pytest.mark.asyncio
    async def test_web_cache_clear_shares_worker_after_cancelled_waiter(self, tmp_path):
        from plugin_api.api import NitterWebAPI

        cache = _Cache(tmp_path)
        file = cache.cache_dir / "ordinary.jpg"
        file.write_bytes(b"image")
        entered, release = Event(), Event()
        calls = []

        def cleanup():
            calls.append(1)
            entered.set()
            release.wait(5)
            return cache.clear_cache()

        api = NitterWebAPI(SimpleNamespace(media=SimpleNamespace(clear_cache=cleanup)))
        first = asyncio.create_task(api.clear_cache())
        await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(api.clear_cache())
        release.set()
        result = await second
        assert len(calls) == 1
        assert result["result"]["removed"] == 1
        assert not file.exists()

    def test_cache_stats_counts_files_and_skips_staged(self, tmp_path):
        cache = _Cache(tmp_path)
        (cache.cache_dir / "a.jpg").write_bytes(b"x" * 100)
        (cache.cache_dir / "b.mp4").write_bytes(b"x" * 200)
        (cache.cache_dir / "c.txt").write_bytes(b"x" * 50)
        staged = cache.cache_dir / "staged"
        staged.mkdir()
        (staged / "keep.bin").write_bytes(b"x" * 999)
        (cache.legacy_cache_dir / "d.png").write_bytes(b"x" * 30)

        stats = cache.cache_stats()

        assert stats.files == 4, stats
        assert stats.images == 2, stats  # a.jpg + legacy d.png
        assert stats.videos == 1, stats
        assert stats.other == 1, stats
        assert stats.bytes == 100 + 200 + 50 + 30, stats

    def test_cache_stats_empty_dirs_report_zero(self, tmp_path):
        stats = _Cache(tmp_path).cache_stats()
        assert stats.files == 0
        assert stats.bytes == 0

    def test_cache_stats_and_cleanup_continue_past_inaccessible_subtree(
        self, tmp_path, monkeypatch
    ):
        cache = _Cache(tmp_path)
        blocked = cache.cache_dir / "blocked"
        blocked.mkdir()
        (blocked / "keep.jpg").write_bytes(b"image")
        ordinary = cache.cache_dir / "ordinary.jpg"
        ordinary.write_bytes(b"image")
        original_scandir = cache_module.os.scandir

        def scandir(path):
            if Path(path) == blocked:
                raise PermissionError("simulated directory denial")
            return original_scandir(path)

        monkeypatch.setattr(cache_module.os, "scandir", scandir)
        stats = cache.cache_stats()
        assert (stats.files, stats.images, stats.bytes) == (1, 1, len(b"image"))
        result = cache.clear_cache()
        assert result.failed == 1
        assert result.removed == 1
        assert not ordinary.exists()
        assert (blocked / "keep.jpg").exists()
        assert cache.cache_stats().files == 0

    def test_cache_result_serializes_active_lease_skips(self):
        from plugin_api.api import NitterWebAPI

        payload = NitterWebAPI._serialize_cache_result(
            SimpleNamespace(skipped_active=2)
        )

        assert payload["skipped_active"] == 2

    def test_scheduler_batch_cleanup_continues_after_one_failure(self, make_scheduler):
        from scheduler.models import PendingTweetBatch

        cleaned: list[str] = []

        async def cleanup_one(batch: PendingTweetBatch) -> None:
            if batch.username == "bad":
                raise RuntimeError("boom")
            cleaned.append(batch.username)
            batch.media_cleaned = True

        scheduler = make_scheduler(_cleanup_batch_media=cleanup_one)

        batches = [
            PendingTweetBatch(
                username="bad",
                instance="i",
                tweets=[],
                fetched_ids=[],
                seen_ids=[],
            ),
            PendingTweetBatch(
                username="good",
                instance="i",
                tweets=[],
                fetched_ids=[],
                seen_ids=[],
            ),
        ]

        async def run() -> None:
            await scheduler._cleanup_batch_media_many(batches)

        # Must not raise; second batch still cleaned
        asyncio.run(run())
        assert "good" in cleaned


# 画质与视频选择

PBS = "https://pbs.twimg.com/media/Gx1b48AJecgip5fZ.jpg"


@pytest.mark.parametrize(
    "quality,name",
    [("high", "orig"), ("medium", "large"), ("low", "small"), ("garbage", "orig")],
)
def test_pbs_quality_name(quality, name):
    assert f"name={name}" in prefer_pbs_quality(PBS, quality)


def test_default_quality_is_high():
    assert "name=orig" in prefer_pbs_quality(PBS)


def test_rewrites_existing_name_param():
    url = "https://pbs.twimg.com/media/Gx1.jpg?name=small&format=jpg"
    assert prefer_pbs_quality(url, "high") == (
        "https://pbs.twimg.com/media/Gx1.jpg?name=orig&format=jpg"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://video.twimg.com/amplify_video/x/vid/avc1/720x1280/y.mp4?tag=29",
        "https://pbs.twimg.com/profile_images/123/x.jpg",
    ],
)
def test_quality_preserves_non_media_urls(url):
    assert prefer_pbs_quality(url, "high") == url


def _quality_tweet(*media: TweetMedia) -> TweetItem:
    tweet = TweetItem(
        text="hi",
        link="https://x.com/nasa/status/1",
        published="",
    )
    tweet.media = list(media)
    return tweet


ORIG = "https://pbs.twimg.com/media/Fabc123.jpg?name=orig"


@pytest.mark.parametrize(
    ("quality", "expected"),
    [
        ("high", "name=orig"),
        ("medium", "name=large"),
        ("low", "name=small"),
        ("ultra", "name=orig"),
    ],
)
def test_image_quality_tier_applied(quality, expected):
    tweet = _quality_tweet(TweetMedia(kind="image", url=ORIG))
    _apply_image_quality(tweet, quality)
    assert expected in tweet.media[0].url


def test_image_without_name_param_gets_one():
    tweet = _quality_tweet(
        TweetMedia(kind="image", url="https://pbs.twimg.com/media/Fabc.jpg")
    )
    _apply_image_quality(tweet, "low")
    assert tweet.media[0].url.endswith("?name=small")


@pytest.mark.parametrize(
    "kind,url",
    [
        (
            "video",
            "https://video.twimg.com/amplify_video/1/vid/avc1/720x1280/x.mp4?tag=29",
        ),
        ("image", "https://example.com/pic/media/abc.jpg"),
    ],
)
def test_image_quality_preserves_unrelated_urls(kind, url):
    tweet = _quality_tweet(TweetMedia(kind=kind, url=url))
    _apply_image_quality(tweet, "low")
    assert tweet.media[0].url == url


@pytest.mark.asyncio
@pytest.mark.parametrize("media_only", [False, True])
@pytest.mark.parametrize("cap, expected", [(None, 20), (0, 20), (4, 4), (12, 12)])
async def test_subscription_media_limit_applies_in_both_content_modes(
    tmp_path, monkeypatch, media_only, cap, expected
):
    config = {"media": {"send_image_attachments": True}}
    if cap is not None:
        config["media"]["max_media_per_tweet"] = cap
    monkeypatch.setattr("media_support.service._plugin_data_dir", lambda: tmp_path)
    service = MediaService(config)
    download = AsyncMock(return_value=tmp_path / "image.jpg")
    monkeypatch.setattr(service, "_download_media_path", download)
    tweet = _quality_tweet(
        *(
            TweetMedia("image", f"https://pbs.twimg.com/media/{i}.jpg")
            for i in range(20)
        )
    )
    batch = PendingTweetBatch(
        username="nasa",
        instance="https://nitter.test",
        tweets=[tweet],
        fetched_ids=[tweet.status_id],
        seen_ids=[],
        media_only=media_only,
    )
    host = SchedulerPrepareMixin()
    host.media = service
    host.translator = SimpleNamespace(attach_translations=AsyncMock())

    result = await host._prepare_immediate_batch(batch, "telegram:FriendMessage:1")

    assert result.media_status == "ready"
    assert len(tweet.media) == expected
    assert download.await_count == expected
    components = TweetMessageRenderer().build_direct_image_items([tweet])
    assert len(components) == expected
    assert media_only_unavailable_reason(config) == ""


@pytest.mark.asyncio
async def test_media_limit_does_not_apply_to_queries_or_replay(tmp_path, monkeypatch):
    monkeypatch.setattr("media_support.service._plugin_data_dir", lambda: tmp_path)
    service = MediaService({"max_media_per_tweet": 4})
    monkeypatch.setattr(
        service, "_download_media_path", AsyncMock(return_value=tmp_path / "image.jpg")
    )
    for with_results in (False, True):
        tweet = _quality_tweet(
            *(
                TweetMedia("image", f"https://pbs.twimg.com/media/{i}.jpg")
                for i in range(20)
            )
        )
        if with_results:
            await service.attach_media_with_results([tweet])
        else:
            await service.attach_media([tweet])
        assert len(tweet.media) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, 4])
@pytest.mark.parametrize(
    "image_enabled, video_enabled", [(True, False), (False, True), (False, False)]
)
async def test_subscription_media_switches_take_precedence(
    tmp_path, monkeypatch, cap, image_enabled, video_enabled
):
    config = {
        "max_media_per_tweet": cap,
        "send_image_attachments": image_enabled,
        "send_video_attachments": video_enabled,
    }
    monkeypatch.setattr("media_support.service._plugin_data_dir", lambda: tmp_path)
    service = MediaService(config)
    media = [
        TweetMedia("video", f"https://video.twimg.com/{i}.mp4", duration_seconds=10)
        for i in range(5)
    ] + [TweetMedia("image", f"https://pbs.twimg.com/media/{i}.jpg") for i in range(5)]
    monkeypatch.setattr(service, "_normalize_media_candidates", lambda *_: media)
    download = AsyncMock(return_value=tmp_path / "media.bin")
    monkeypatch.setattr(service, "_download_media_path", download)
    tweet = _quality_tweet(*media)

    (report,) = await service.attach_media_with_results([tweet], apply_media_limit=True)

    expected = (min(5, cap) if cap else 5) if image_enabled or video_enabled else 0
    assert report.prepared_count == download.await_count == expected
    assert all(
        (call.args[0].is_image and image_enabled)
        or (call.args[0].is_video and video_enabled)
        for call in download.await_args_list
    )
    assert media_only_unavailable_reason(config) == (
        "" if image_enabled or video_enabled else "global_media_disabled"
    )


TWEET = TweetItem(text="", link="https://x.com/u/status/1", published="")
MB = 1024 * 1024


def _quality_service(media_quality: str, max_bytes: int = 0) -> MediaService:
    service = object.__new__(MediaService)
    service.media_quality = media_quality
    service.max_video_duration_seconds = 480
    service.max_bytes = max_bytes
    # 候选都带时长，不会触发真实探测；兜底返回 None 表示探测不到。
    service._probe_remote_media = lambda _url, *, need_duration=True: None  # type: ignore[method-assign]
    return service


def _candidate(
    resolution: int, duration: float = 60.0, *, size_bytes: int | None = None
) -> XdownMediaCandidate:
    return XdownMediaCandidate(
        kind="video",
        url=f"https://x.com/u/status/1/vid/{resolution}",
        label=f"下载 MP4 ({resolution}p)",
        resolution=resolution,
        duration_seconds=duration,
        size_bytes=size_bytes,
    )


def _select(
    media_quality: str, candidates: list[XdownMediaCandidate], *, max_bytes: int = 0
) -> XdownMediaCandidate | None:
    service = _quality_service(media_quality, max_bytes)
    allowed = service._filter_video_duration_candidates(TWEET, candidates)
    return service._select_video_candidate(TWEET, allowed)


@pytest.mark.parametrize(
    "quality,resolutions,expected",
    [
        ("high", [360, 720, 2160], 2160),
        ("low", [360, 720, 2160], 360),
        ("medium", [360, 720, 2160], 720),
        ("medium", [270, 360, 720, 1080], 360),
        ("medium", [720, 1080], 720),
        ("garbage", [360, 2160], 2160),
    ],
    ids=[
        "highest",
        "lowest",
        "middle",
        "lower-median",
        "two-options",
        "unknown-quality",
    ],
)
def test_select_video_resolution(quality, resolutions, expected):
    selected = _select(quality, [_candidate(r) for r in resolutions])
    assert selected is not None
    assert selected.resolution == expected


def test_unknown_resolution_returns_first_candidate():
    service = _quality_service("high")
    candidates = [
        XdownMediaCandidate(
            kind="video", url="u1", label="x", resolution=None, duration_seconds=60
        ),
        XdownMediaCandidate(
            kind="video", url="u2", label="y", resolution=None, duration_seconds=60
        ),
    ]
    allowed = service._filter_video_duration_candidates(TWEET, candidates)
    selected = service._select_video_candidate(TWEET, allowed)
    assert selected is not None
    assert selected.url == "u1"


@pytest.mark.parametrize(
    "quality,resolution_sizes_mb,expected",
    [
        ("high", [(720, 8.6), (1080, 31.1), (2160, 94.9)], 720),
        ("high", [(720, 8.6), (2160, 15)], 2160),
        # 全部超限时选最小候选，由下载阶段拒绝超限文件。
        ("high", [(720, 30), (2160, 94.9)], 720),
        ("high", [(720, None), (2160, None)], 2160),
        ("medium", [(360, 2), (720, 8.6), (2160, 94.9)], 720),
        ("medium", [(360, 2), (720, 30), (2160, 94.9)], 360),
    ],
    ids=[
        "high-downgrade",
        "high-fits",
        "all-too-large",
        "unknown-size",
        "median-fits",
        "median-downgrade",
    ],
)
def test_video_selection_with_size_limit(quality, resolution_sizes_mb, expected):
    candidates = [
        _candidate(resolution, size_bytes=None if size is None else int(size * MB))
        for resolution, size in resolution_sizes_mb
    ]
    selected = _select(quality, candidates, max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == expected


def test_media_max_size_mb_unlimited_and_bounds(tmp_path, monkeypatch):
    for raw, expected in (
        (0, 0),
        (0.0, 0),
        (-5, 0),
        (25, 25 * MB),
        (250, 200 * MB),
        ("invalid", 25 * MB),
        (True, 25 * MB),
        (float("nan"), 25 * MB),
        (0.0000001, 1),
    ):
        assert MediaService._resolve_max_bytes({"media_max_size_mb": raw}) == expected

    high = _candidate(2160, size_bytes=95 * MB)
    low = _candidate(720, size_bytes=8 * MB)
    get_size = Mock(side_effect=AssertionError("unlimited mode must skip size probe"))
    warn = Mock()
    assert (
        candidates.downgrade_oversized_video(
            TWEET, [low, high], high, max_bytes=0, get_size=get_size, warn=warn
        )
        is high
    )
    warn.assert_not_called()

    service = object.__new__(MediaService)
    service.media_proxy_url = None
    service.cache_dir = tmp_path / "cache"
    service.cache_dir.mkdir()
    service.legacy_cache_dir = tmp_path / "legacy"
    service.legacy_cache_dir.mkdir()
    service.max_bytes = 0
    service.timeout = 5.0
    resp = _Response(b"x" * 2048)
    resp.headers = {"Content-Length": str(500 * MB)}
    monkeypatch.setattr(
        service_module, "compat_urlopen", lambda *_args, **_kwargs: resp
    )
    media = TweetMedia("image", "https://example.test/huge.jpg")
    media.path = service._download(media)
    try:
        assert media.path.read_bytes() == b"x" * 2048
    finally:
        service.cleanup_after_send([_cache_tweet(media)])


def test_fxtwitter_candidates_downgrades_from_4k_to_1080p():
    """Estimated bitrate size can force a lower resolution before downloading."""
    candidates = [
        XdownMediaCandidate(
            kind="video",
            url=f"https://video.twimg.com/vid/{resolution}.mp4",
            resolution=resolution,
            duration_seconds=18.0,
            bitrate=bitrate,
        )
        for resolution, bitrate in [
            (720, 2_176_000),
            (1080, 10_368_000),
            (2160, 25_128_000),
        ]
    ]
    selected = _select("high", candidates, max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == 1080
    assert "1080.mp4" in selected.url


def test_fxtwitter_candidates_filters_oversized_duration():
    candidates = [
        XdownMediaCandidate(
            kind="video",
            url="https://video.twimg.com/vid/720.mp4",
            resolution=720,
            duration_seconds=600.0,
            bitrate=1_000_000,
        )
    ]
    assert (
        _quality_service("high", 25 * MB)._filter_video_duration_candidates(
            TWEET, candidates
        )
        == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["media_candidates", "tweet_media_video"])
async def test_normalize_media_candidates_runs_off_event_loop_thread(
    tmp_path, monkeypatch, source
):
    monkeypatch.setattr("media_support.service._plugin_data_dir", lambda: tmp_path)
    service = MediaService({"send_video_attachments": True})
    monkeypatch.setattr(
        service, "_download_media_path", AsyncMock(return_value=tmp_path / "video.mp4")
    )

    loop_thread = threading.get_ident()
    probe_threads: list[int] = []
    probe_started = threading.Event()
    allow_probe_finish = threading.Event()
    sibling_ran = False

    def fake_probe(_url: str, *, need_duration: bool = True) -> dict:
        probe_threads.append(threading.get_ident())
        probe_started.set()
        assert allow_probe_finish.wait(timeout=2.0), (
            "event loop was blocked during probe"
        )
        return {"duration": 12.0 if need_duration else None, "size_bytes": 1024}

    monkeypatch.setattr(service, "_probe_remote_media", fake_probe)

    video_url = "https://video.twimg.com/ext_tw_video/1/pu/vid/720x1280/demo.mp4"
    tweet = TweetItem(
        text="video",
        link="https://x.com/nasa/status/1",
        published="",
    )
    if source == "media_candidates":
        tweet.media_candidates = [
            XdownMediaCandidate(
                kind="video",
                url=video_url,
                resolution=720,
                duration_seconds=None,
            )
        ]
    else:
        tweet.media = [TweetMedia(kind="video", url=video_url, duration_seconds=None)]

    async def sibling_task() -> None:
        nonlocal sibling_ran
        while not probe_started.is_set():
            await asyncio.sleep(0.01)
        sibling_ran = True
        allow_probe_finish.set()

    unblock_task = asyncio.create_task(sibling_task())
    try:
        media, status = await service._resolve_and_download_with_status(tweet)
    finally:
        allow_probe_finish.set()
        await unblock_task

    assert status == "ready"
    assert len(media) == 1
    assert sibling_ran is True
    assert probe_threads
    assert all(tid != loop_thread for tid in probe_threads)


# 请求头、文件名与日志脱敏


def test_shared_config_and_storage_do_not_import_media_support():
    root = Path(__file__).resolve().parents[1]
    for package in ("shared", "config", "storage"):
        for path in (root / package).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                names = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                assert not any("media_support" in name.split(".") for name in names), (
                    f"{path.relative_to(root)}:{node.lineno} imports media_support"
                )


def test_xdown_reexports_shared_media_candidate():
    assert xdown.XdownMediaCandidate is shared.XdownMediaCandidate


def _bare_service() -> MediaService:
    return object.__new__(MediaService)


def test_twimg_video_uses_x_com_referer_not_xdown():
    headers = _bare_service()._media_request_headers(
        "https://video.twimg.com/amplify_video/1/vid/avc1/720x1280/a.mp4?tag=29"
    )
    assert headers["User-Agent"] == BUILTIN_USER_AGENT
    assert headers["Referer"] == "https://x.com/"


def test_pbs_image_uses_x_com_referer():
    headers = _bare_service()._media_request_headers(
        "https://pbs.twimg.com/media/ABC.jpg?name=orig"
    )
    assert headers["User-Agent"] == BUILTIN_USER_AGENT
    assert headers["Referer"] == "https://x.com/"


def test_xdown_host_keeps_xdown_referer():
    headers = _bare_service()._media_request_headers("https://xdown.app/some/file.mp4")
    assert headers["Referer"] == "https://xdown.app/"


# 真实事故样本：nitter /video/ 代理 URL 把 twimg 直链（含 ?tag=29）百分号编码
# 塞在 path 里；naive 的 Path().suffix 曾把 ".mp4%3Ftag%3D29" 整个当成扩展名，
# NapCat 收到 file:// 路径做 URI 解码后文件名对不上磁盘文件 → ENOENT 1200。
NITTER_PROXY_VIDEO = (
    "http://nitter:8080/video/C26BBB8DC1653/"
    "https%3A%2F%2Fvideo.twimg.com%2Famplify_video%2F2094778591859146752"
    "%2Fvid%2Favc1%2F704x1280%2F573FQmGXgTmD3FuT.mp4%3Ftag%3D29"
)


def test_proxy_video_url_keeps_clean_mp4_name():
    name = generate_file_name(NITTER_PROXY_VIDEO, ".mp4")
    # md5 前缀由完整 URL 决定；后缀必须是干净的 .mp4
    assert name == "d574b203470fc4db.mp4"
    assert "?" not in name and "%" not in name and "=" not in name


def test_plain_url_extension_kept():
    name = generate_file_name("https://video.twimg.com/a/b.mp4?tag=29", ".mp4")
    assert name.endswith(".mp4") and "?" not in name


def test_query_format_without_path_extension():
    name = generate_file_name("https://example.com/dl?id=1&format=gif", ".jpg")
    assert name.endswith(".gif")


def test_dirty_query_format_falls_back_to_default():
    name = generate_file_name(
        "https://example.com/dl?id=1&format=mp4%3Ftag%3D29", ".mp4"
    )
    assert name.endswith(".mp4") and "?" not in name and "%" not in name


def test_no_extension_falls_back_to_default():
    name = generate_file_name("https://example.com/m", ".jpg")
    assert name.endswith(".jpg")


SIGNED_TWIMG = (
    "https://video.twimg.com/amplify_video/2094/vid/avc1/720x1280/x.mp4"
    "?tag=29&g2a_sig=AbCdEf123456"
)
SNAPCDN = "https://snapcdn.app/download?token=eyJhbGciOiJIUzI1NiJ9.abcdef.ghijkl&f=mp4"


def test_query_and_signature_are_masked():
    out = _safe_url(SIGNED_TWIMG)
    assert "g2a_sig=AbCdEf123456" not in out
    assert "tag=29" not in out
    # host+path 保留，才有排查价值
    assert out.startswith("https://video.twimg.com/amplify_video/2094/")


def test_token_bearing_proxy_url_is_masked():
    out = _safe_url(SNAPCDN)
    assert "eyJhbGciOiJIUzI1NiJ9" not in out
    assert out.startswith("https://snapcdn.app/download?")


def test_empty_url_renders_placeholder():
    assert _safe_url("") == "-"
    assert _safe_url(None) == "-"


def test_exception_text_with_url_is_masked():
    exc = Exception(f"HTTP Error 403: Forbidden for url {SIGNED_TWIMG}")
    out = _safe_text(exc)
    assert "g2a_sig=AbCdEf123456" not in out
    assert "403" in out


def test_plain_error_text_survives():
    assert "connection reset" in _safe_text(Exception("connection reset"))


@pytest.mark.parametrize(
    "need_duration,read_limit,content_range,total",
    [
        (True, 1_048_576, "bytes 0-1048575/2147483648", 2147483648),
        (False, 1, "bytes 0-0/1234", 1234),
        (False, 1, "bytes 0-0/*", None),
        (True, 1_048_576, None, None),
    ],
)
def test_remote_probe_bounds_reads_and_uses_range_total(
    need_duration, read_limit, content_range, total
):
    opener = MagicMock()
    response = opener.return_value.__enter__.return_value
    response.headers = {"Content-Range": content_range, "Content-Length": "1"}
    response.read.return_value = b"sample"
    parse = Mock(return_value=12.5)
    result = candidates.probe_remote_media(
        SIGNED_TWIMG,
        headers={"Referer": "https://x.com/"},
        timeout=25.0,
        proxy_url="http://proxy.test",
        open_url=opener,
        probe_duration=parse,
        need_duration=need_duration,
    )
    request, timeout = opener.call_args.args
    assert request.get_header("Range") == f"bytes=0-{read_limit - 1}"
    assert request.get_header("Referer") == "https://x.com/"
    assert timeout == 10.0
    assert opener.call_args.kwargs == {"proxy_url": "http://proxy.test"}
    response.read.assert_called_once_with(read_limit)
    assert result == {"duration": 12.5 if need_duration else None, "size_bytes": total}
    if need_duration:
        parse.assert_called_once_with(b"sample")
    else:
        parse.assert_not_called()


def test_failed_remote_probe_keeps_unknown_duration_eligible(monkeypatch):
    service = _bare_service()
    service.timeout = 3.0
    service.media_proxy_url = None
    service.max_video_duration_seconds = 60
    opener = Mock(side_effect=TimeoutError("probe timed out"))
    monkeypatch.setattr("media_support.service.compat_urlopen", opener)
    video = XdownMediaCandidate("video", SIGNED_TWIMG)
    tweet = TweetItem("", "", "")
    assert service._filter_video_duration_candidates(tweet, [video]) == [video]
    assert opener.call_args.args[1] == 3.0
    assert video.duration_seconds is video.size_bytes is None
    assert not tweet.media_warnings


def test_duration_probe_keeps_exact_limit_and_warns_only_if_all_exceed_it():
    at_limit = XdownMediaCandidate("video", "a", duration_seconds=60)
    too_long = XdownMediaCandidate("video", "b", size_bytes=10)
    probe = Mock(
        side_effect=[
            {"size_bytes": 20, "duration": None},
            {"size_bytes": 99, "duration": 60.1},
        ]
    )
    tweet = TweetItem("", "", "")
    warn = Mock()
    assert candidates.filter_video_duration_candidates(
        tweet, [at_limit, too_long], max_seconds=60, probe_media=probe, warn=warn
    ) == [at_limit]
    assert [call.kwargs["need_duration"] for call in probe.call_args_list] == [
        False,
        True,
    ]
    assert at_limit.size_bytes == 20
    assert (too_long.duration_seconds, too_long.size_bytes) == (60.1, 10)
    warn.assert_not_called()
    assert (
        candidates.filter_video_duration_candidates(
            tweet, [too_long], max_seconds=60, probe_media=probe, warn=warn
        )
        == []
    )
    assert probe.call_count == 2
    warn.assert_called_once()
    assert "1分00秒" in warn.call_args.args[1]


@pytest.mark.parametrize("lower_size", [1024, None])
def test_downgrade_chooses_nearest_lower_tier_that_can_fit(lower_size):
    high = XdownMediaCandidate("video", "high", resolution=1080, size_bytes=1025)
    same = XdownMediaCandidate("video", "same", resolution=1080, size_bytes=10)
    mid = XdownMediaCandidate("video", "mid", resolution=720, size_bytes=lower_size)
    low = XdownMediaCandidate("video", "low", resolution=360, size_bytes=1)
    warn = Mock()
    selected = candidates.downgrade_oversized_video(
        TweetItem("", "", ""),
        [low, same, high, mid],
        high,
        max_bytes=1024,
        get_size=lambda item: item.size_bytes,
        warn=warn,
    )
    assert selected is mid
    warn.assert_called_once()
    assert warn.call_args.kwargs == {"log_warning": False}


def test_media_url_comparison_and_exact_download_deduplication():
    original = "https://cdn.test/a.jpg?name=orig"
    small = "https://CDN.test/a.jpg?name=small"
    assert candidates.same_media_url(original, small)
    assert not candidates.same_media_url(original, "https://other.test/a.jpg")
    assert not candidates.same_media_url("a.mp4?tag=1", "a.mp4?tag=2")
    assert not candidates.same_media_url("", "")
    assert MediaService._same_media_url(" a.mp4/ ", "a.mp4")
    items = [TweetMedia("image", url) for url in (original, original, small)]
    assert list(candidates.iter_unique_media(items)) == [(0, items[0]), (2, items[2])]


# Xdown 直链与换源重试


class _Response:
    status = 200
    headers: dict[str, str] = {}

    def __init__(self, body: bytes = b"", url: str = "https://xdown.app/"):
        self.body = body
        self.url = url
        self.read_done = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, _size: int = -1) -> bytes:
        if self.read_done:
            return b""
        self.read_done = True
        return self.body

    def geturl(self) -> str:
        return self.url

    def getcode(self) -> int:
        return self.status


def _make_token(direct_url: str, filename: str = "XDown.app_x_720p.mp4") -> str:
    payload = {"url": direct_url, "filename": filename}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"hdr.{body}.sig"


def _xdown_service() -> MediaService:
    service = object.__new__(MediaService)
    service.xdown_url = "https://xdown.app/api/ajaxSearch"
    service.timeout = 25.0
    service.media_proxy_url = None
    service.media_quality = "high"
    service._resolve_candidates_from_status = lambda _tweet: []  # type: ignore[method-assign]
    return service


def test_resolve_uses_twimg_direct_url_with_snapcdn_fallback(monkeypatch):
    twimg = "https://video.twimg.com/amplify_video/1/vid/avc1/720x1280/x.mp4?tag=29"
    token = _make_token(twimg)
    snapcdn = f"https://dl.snapcdn.app/get?token={token}"
    html = f"<a class='tw-button-dl' href='{snapcdn}'>下载 MP4 (720p)</a>"
    body = json.dumps({"status": "ok", "data": html}).encode()

    monkeypatch.setattr(
        service_module,
        "compat_urlopen",
        lambda _r, _t, *, proxy_url=None: _Response(body),
    )

    tweet = TweetItem(text="", link="https://x.com/u/status/1", published="")
    candidates = _xdown_service()._resolve_media_candidates(tweet)

    assert len(candidates) == 1
    cand = candidates[0]
    assert cand.url == twimg
    assert cand.fallback_url == snapcdn
    assert cand.resolution == 720


def test_resolve_keeps_snapcdn_when_token_has_no_url(monkeypatch):
    # token payload 无 url 字段：主 URL 保持 snapcdn 代理，fallback 留空。
    payload = {"filename": "XDown.app_x_720p.mp4"}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    token = f"hdr.{body}.sig"
    snapcdn = f"https://dl.snapcdn.app/get?token={token}"
    html = f"<a class='tw-button-dl' href='{snapcdn}'>下载 MP4 (720p)</a>"
    body_bytes = json.dumps({"status": "ok", "data": html}).encode()

    monkeypatch.setattr(
        service_module,
        "compat_urlopen",
        lambda _r, _t, *, proxy_url=None: _Response(body_bytes),
    )

    tweet = TweetItem(text="", link="https://x.com/u/status/1", published="")
    candidates = _xdown_service()._resolve_media_candidates(tweet)

    assert len(candidates) == 1
    assert candidates[0].url == snapcdn
    assert candidates[0].fallback_url == ""


def test_download_with_retries_switches_to_fallback_on_failure(monkeypatch):
    service = object.__new__(MediaService)
    service.download_retry_attempts = 2
    service.download_retry_delay_seconds = 0.0
    service._is_retryable_download_error = lambda _exc: True  # type: ignore[method-assign]

    calls: list[str] = []

    def fake_download(media):
        calls.append(media.url)
        if media.url == "https://twimg/x.mp4":
            raise URLError("twimg unreachable")
        media.path = Path("fake.mp4")
        return media.path

    monkeypatch.setattr(service, "_download", fake_download)

    from shared import TweetMedia  # noqa: PLC0415

    media = TweetMedia(
        "video",
        "https://twimg/x.mp4",
        fallback_url="https://snapcdn/get?token=x",
    )
    result = service._download_with_retries(media)

    assert result == Path("fake.mp4")
    assert calls == ["https://twimg/x.mp4", "https://snapcdn/get?token=x"]
    assert media.url == "https://snapcdn/get?token=x"
    assert media.fallback_url == ""
