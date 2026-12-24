from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import ClassVar

import pytest

from media_support import MediaCache, service as service_module
from media_support import cache as cache_module
from media_support.cache import MediaCacheMixin
from media_support.service import MediaService
from shared import TweetMedia


class _Cache(MediaCacheMixin):
    def __init__(self, root: Path):
        self.cache_dir = root / "cache"
        self.legacy_cache_dir = root / "legacy"
        self.cache_dir.mkdir()
        self.legacy_cache_dir.mkdir()


@pytest.fixture(autouse=True)
def _clear_process_leases():
    with MediaCacheMixin._lease_lock:
        MediaCacheMixin._active_leases.clear()
    yield
    with MediaCacheMixin._lease_lock:
        MediaCacheMixin._active_leases.clear()


def _tweet(media: TweetMedia):
    return SimpleNamespace(media=[media])


def test_service_composes_cache_and_shares_legacy_lease_state(tmp_path, monkeypatch):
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


def test_independent_services_and_legacy_mixin_protect_shared_file(tmp_path):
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

    first.cleanup_after_send([_tweet(TweetMedia("image", "a", path=path))])
    assert first.cache is not second.cache
    assert second.clear_cache().skipped_active == 1
    assert path.read_bytes() == b"image"
    second.cleanup_after_send([_tweet(TweetMedia("image", "b", path=path))])
    assert not path.exists()
    assert first.cache_stats().files == 0


def test_service_cache_follows_replaced_directories(tmp_path):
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


def test_class_level_commit_and_discard_transfer_temp_leases(tmp_path):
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
    cache.cleanup_after_send([_tweet(TweetMedia("video", "url", path=target))])
    assert not target.exists()
    with MediaCache._lease_lock:
        assert not MediaCache._active_leases


def test_cleanup_accepts_string_paths_and_keeps_other_lease(tmp_path):
    cache = _Cache(tmp_path)
    path = cache.cache_dir / "shared.jpg"
    path.write_bytes(b"image")
    cache.register_media_path(path)
    cache.register_media_path(str(path))

    first = TweetMedia("image", "https://example.test/shared.jpg", path=str(path))
    second = TweetMedia("image", "https://example.test/shared.jpg", path=path)
    cache.cleanup_after_send([_tweet(first)])

    assert first.path is None
    assert path.exists()
    with MediaCacheMixin._lease_lock:
        assert MediaCacheMixin._active_leases[MediaCacheMixin._lease_key(path)] == 1

    result = cache.clear_cache()
    assert result.skipped_active == 1
    assert path.exists()

    cache.cleanup_after_send([_tweet(second)])
    assert second.path is None
    assert not path.exists()


def test_failed_unlink_does_not_leave_permanent_active_lease(tmp_path, monkeypatch):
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
    cache.cleanup_after_send([_tweet(media)])

    assert media.path == path
    with MediaCacheMixin._lease_lock:
        assert MediaCacheMixin._lease_key(path) not in MediaCacheMixin._active_leases

    result = cache.clear_cache()
    assert result.removed == 1
    assert not path.exists()


def test_clear_cache_preserves_legacy_staged_queue_media(tmp_path):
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
    tmp_path, monkeypatch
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
    service.cleanup_after_send([_tweet(media)])
    assert media.path is None
    assert not path.exists()


def test_concurrent_same_url_downloads_share_one_final_file(tmp_path, monkeypatch):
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
        return service._download(TweetMedia("image", "https://example.test/same.jpg"))

    with ThreadPoolExecutor(max_workers=2) as executor:
        paths = [
            future.result(timeout=20)
            for future in [executor.submit(download), executor.submit(download)]
        ]

    assert paths[0] == paths[1]
    assert paths[0].read_bytes() == b"payload"
    with MediaCacheMixin._lease_lock:
        assert MediaCacheMixin._active_leases[MediaCacheMixin._lease_key(paths[0])] == 2

    service.legacy_cache_dir = tmp_path / "legacy"
    service.legacy_cache_dir.mkdir()
    first = TweetMedia("image", "https://example.test/same.jpg", path=paths[0])
    second = TweetMedia("image", "https://example.test/same.jpg", path=paths[1])
    service.cleanup_after_send([_tweet(first)])
    assert paths[0].exists()
    service.cleanup_after_send([_tweet(second)])
    assert not paths[0].exists()


@pytest.mark.asyncio
async def test_cancelled_thread_download_keeps_path_reachable_for_cleanup(
    tmp_path, monkeypatch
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

    service.cleanup_after_send([_tweet(media)])
    assert media.path is None
    assert not path.exists()


@pytest.mark.asyncio
async def test_cancelled_later_media_keeps_all_downloaded_leases_reachable(
    tmp_path, monkeypatch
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
async def test_web_cache_clear_shares_worker_after_cancelled_waiter(tmp_path):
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


def test_cache_stats_counts_files_and_skips_staged(tmp_path):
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


def test_cache_stats_empty_dirs_report_zero(tmp_path):
    stats = _Cache(tmp_path).cache_stats()
    assert stats.files == 0
    assert stats.bytes == 0


def test_cache_stats_and_cleanup_continue_past_inaccessible_subtree(
    tmp_path, monkeypatch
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


def test_cache_result_serializes_active_lease_skips():
    from plugin_api.api import NitterWebAPI

    payload = NitterWebAPI._serialize_cache_result(SimpleNamespace(skipped_active=2))

    assert payload["skipped_active"] == 2


def test_scheduler_batch_cleanup_continues_after_one_failure():
    from scheduler.runner import NitterTweetScheduler
    from scheduler.models import PendingTweetBatch

    scheduler = NitterTweetScheduler.__new__(NitterTweetScheduler)
    cleaned: list[str] = []

    async def cleanup_one(batch: PendingTweetBatch) -> None:
        if batch.username == "bad":
            raise RuntimeError("boom")
        cleaned.append(batch.username)
        batch.media_cleaned = True

    scheduler._cleanup_batch_media = cleanup_one  # type: ignore[method-assign]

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
