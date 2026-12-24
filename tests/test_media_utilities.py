"""Focused contracts for media request headers, cache names, and log safety."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import shared
from media_support import candidates, html_backend, xdown
from media_support.html_backend import query
from media_support.network import BUILTIN_USER_AGENT
from media_support.service import MediaService, _safe_text, _safe_url
from shared import TweetItem, TweetMedia, XdownMediaCandidate, watch_query
from shared.utils import generate_file_name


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


def test_watch_query_exports_preserve_object_identity():
    backend_exports = {
        "MAX_QUERY_LENGTH",
        "decode_watch_query",
        "encode_watch_query",
        "normalize_query",
        "normalize_watch_query",
        "query_kind",
        "seen_account_key_for_query",
    }
    for name in backend_exports | {"QueryKind", "WATCH_QUERY_STORAGE_PREFIX"}:
        original = getattr(watch_query, name)
        assert name in shared.__all__
        assert getattr(shared, name) is original
        assert getattr(query, name) is original
        if name in backend_exports:
            assert name in html_backend.__all__
            assert getattr(html_backend, name) is original


def test_xdown_reexports_shared_media_candidate():
    assert xdown.XdownMediaCandidate is shared.XdownMediaCandidate


def _service() -> MediaService:
    return object.__new__(MediaService)


def test_twimg_video_uses_x_com_referer_not_xdown():
    headers = _service()._media_request_headers(
        "https://video.twimg.com/amplify_video/1/vid/avc1/720x1280/a.mp4?tag=29"
    )
    assert headers["User-Agent"] == BUILTIN_USER_AGENT
    assert headers["Referer"] == "https://x.com/"


def test_pbs_image_uses_x_com_referer():
    headers = _service()._media_request_headers(
        "https://pbs.twimg.com/media/ABC.jpg?name=orig"
    )
    assert headers["User-Agent"] == BUILTIN_USER_AGENT
    assert headers["Referer"] == "https://x.com/"


def test_xdown_host_keeps_xdown_referer():
    headers = _service()._media_request_headers("https://xdown.app/some/file.mp4")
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
    service = _service()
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
