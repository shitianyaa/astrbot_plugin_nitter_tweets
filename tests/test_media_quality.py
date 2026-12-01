"""Image quality tiers and video selection by resolution, size and duration."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.compat import media_only_unavailable_reason
from media_support.html_backend.parser import prefer_pbs_quality
from media_support.service import MediaService
from media_support.status_resolve import _apply_image_quality
from media_support.xdown import XdownMediaCandidate
from rendering import TweetMessageRenderer
from scheduler.models import PendingTweetBatch
from scheduler.runner_prepare import SchedulerPrepareMixin
from shared import TweetItem
from shared.utils import TweetMedia

PBS = "https://pbs.twimg.com/media/Gx1b48AJecgip5fZ.jpg"


def test_high_uses_orig():
    assert "name=orig" in prefer_pbs_quality(PBS, "high")


def test_medium_uses_large():
    assert "name=large" in prefer_pbs_quality(PBS, "medium")


def test_low_uses_small():
    assert "name=small" in prefer_pbs_quality(PBS, "low")


def test_default_quality_is_high():
    assert "name=orig" in prefer_pbs_quality(PBS)


def test_rewrites_existing_name_param():
    url = "https://pbs.twimg.com/media/Gx1.jpg?name=small&format=jpg"
    assert prefer_pbs_quality(url, "high") == (
        "https://pbs.twimg.com/media/Gx1.jpg?name=orig&format=jpg"
    )


def test_non_pbs_url_unchanged():
    url = "https://video.twimg.com/amplify_video/x/vid/avc1/720x1280/y.mp4?tag=29"
    assert prefer_pbs_quality(url, "high") == url


def test_profile_images_not_rewritten():
    url = "https://pbs.twimg.com/profile_images/123/x.jpg"
    assert prefer_pbs_quality(url, "high") == url


def test_unknown_quality_falls_back_to_orig():
    assert "name=orig" in prefer_pbs_quality(PBS, "garbage")


def _tweet(*media: TweetMedia) -> TweetItem:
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
    ],
)
def test_image_quality_tier_applied(quality, expected):
    tweet = _tweet(TweetMedia(kind="image", url=ORIG))
    _apply_image_quality(tweet, quality)
    assert expected in tweet.media[0].url


def test_unknown_quality_falls_back_to_high():
    tweet = _tweet(TweetMedia(kind="image", url=ORIG))
    _apply_image_quality(tweet, "ultra")
    assert "name=orig" in tweet.media[0].url


def test_image_without_name_param_gets_one():
    tweet = _tweet(TweetMedia(kind="image", url="https://pbs.twimg.com/media/Fabc.jpg"))
    _apply_image_quality(tweet, "low")
    assert tweet.media[0].url.endswith("?name=small")


def test_video_url_untouched():
    # 视频档位由 xdown 的多分辨率候选决定，pbs 改写只针对图片。
    video = "https://video.twimg.com/amplify_video/1/vid/avc1/720x1280/x.mp4?tag=29"
    tweet = _tweet(TweetMedia(kind="video", url=video))
    _apply_image_quality(tweet, "low")
    assert tweet.media[0].url == video


def test_non_pbs_image_untouched():
    url = "https://example.com/pic/media/abc.jpg"
    tweet = _tweet(TweetMedia(kind="image", url=url))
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
    tweet = _tweet(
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
        tweet = _tweet(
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
    tweet = _tweet(*media)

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


def _service(media_quality: str, max_bytes: int = 0) -> MediaService:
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
    service = _service(media_quality, max_bytes)
    allowed = service._filter_video_duration_candidates(TWEET, candidates)
    return service._select_video_candidate(TWEET, allowed)


def test_high_selects_highest_resolution():
    selected = _select("high", [_candidate(360), _candidate(720), _candidate(2160)])
    assert selected is not None
    assert selected.resolution == 2160


def test_low_selects_lowest_resolution():
    selected = _select("low", [_candidate(360), _candidate(720), _candidate(2160)])
    assert selected is not None
    assert selected.resolution == 360


def test_medium_odd_count_picks_middle():
    selected = _select("medium", [_candidate(360), _candidate(720), _candidate(2160)])
    assert selected is not None
    assert selected.resolution == 720


def test_medium_even_count_picks_lower_median():
    selected = _select(
        "medium", [_candidate(270), _candidate(360), _candidate(720), _candidate(1080)]
    )
    assert selected is not None
    assert selected.resolution == 360  # 4 档偏低中位 idx1


def test_medium_two_candidates_picks_lower():
    selected = _select("medium", [_candidate(720), _candidate(1080)])
    assert selected is not None
    assert selected.resolution == 720  # 2 档偏低 idx0


def test_unknown_resolution_returns_first_candidate():
    service = _service("high")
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


def test_unrecognized_quality_falls_back_to_highest():
    # _select_video_candidate 的 else 分支 = max，等价 high 行为。
    selected = _select("garbage", [_candidate(360), _candidate(2160)])
    assert selected is not None
    assert selected.resolution == 2160


def test_high_downgrades_when_highest_exceeds_size_limit():
    candidates = [
        _candidate(720, size_bytes=int(8.6 * MB)),
        _candidate(1080, size_bytes=int(31.1 * MB)),
        _candidate(2160, size_bytes=int(94.9 * MB)),
    ]
    selected = _select("high", candidates, max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == 720


def test_high_keeps_highest_when_under_limit():
    candidates = [
        _candidate(720, size_bytes=int(8.6 * MB)),
        _candidate(2160, size_bytes=15 * MB),
    ]
    selected = _select("high", candidates, max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == 2160


def test_all_exceed_returns_smallest():
    candidates = [
        _candidate(720, size_bytes=30 * MB),
        _candidate(2160, size_bytes=int(94.9 * MB)),
    ]
    selected = _select("high", candidates, max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == 720  # 下载阶段仍负责拒绝超限文件。


def test_unknown_size_does_not_downgrade():
    selected = _select("high", [_candidate(720), _candidate(2160)], max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == 2160


def test_medium_keeps_median_when_under_limit():
    candidates = [
        _candidate(360, size_bytes=2 * MB),
        _candidate(720, size_bytes=int(8.6 * MB)),
        _candidate(2160, size_bytes=int(94.9 * MB)),
    ]
    selected = _select("medium", candidates, max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == 720


def test_medium_downgrades_when_median_exceeds_size_limit():
    candidates = [
        _candidate(360, size_bytes=2 * MB),
        _candidate(720, size_bytes=30 * MB),
        _candidate(2160, size_bytes=int(94.9 * MB)),
    ]
    selected = _select("medium", candidates, max_bytes=25 * MB)
    assert selected is not None
    assert selected.resolution == 360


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
        _service("high", 25 * MB)._filter_video_duration_candidates(TWEET, candidates)
        == []
    )
