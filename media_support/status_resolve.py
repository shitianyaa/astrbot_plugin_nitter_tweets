"""Resolve a single public status into TweetItem via Fx/Vx/Syndication."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.request import Request

try:
    from ..shared.utils import (
        TweetItem,
        TweetMedia,
        TweetQuote,
        format_tweet_published,
        normalize_username,
    )
    from .html_backend.parser import prefer_pbs_quality
    from .network import HttpProxyConfigError, build_request_headers, safe_urlopen
    from .status_link import StatusLink, parse_status_link
    from .video_probe import (
        coerce_duration_seconds,
        duration_from_mapping,
        extract_video_resolution,
    )
    from .xdown import XdownMediaCandidate
except ImportError:
    from media_support.html_backend.parser import prefer_pbs_quality
    from media_support.network import (
        HttpProxyConfigError,
        build_request_headers,
        safe_urlopen,
    )
    from media_support.status_link import StatusLink, parse_status_link
    from media_support.video_probe import (
        coerce_duration_seconds,
        duration_from_mapping,
        extract_video_resolution,
    )
    from media_support.xdown import XdownMediaCandidate
    from shared.utils import (
        TweetItem,
        TweetMedia,
        TweetQuote,
        format_tweet_published,
        normalize_username,
    )

DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_RESPONSE_BYTES = 1_500_000


class StatusResolveError(RuntimeError):
    """Raised when all status backends fail."""


def _kind_from_type(value: str) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"video", "gif", "animated_gif", "dynamic"}:
        return "dynamic" if raw in {"gif", "animated_gif", "dynamic"} else "video"
    return "image"


def _append_media(
    bucket: list[TweetMedia],
    *,
    kind: str,
    url: str,
    duration_seconds: float | None = None,
    fallback_url: str = "",
) -> None:
    link = str(url or "").strip()
    if not link.startswith(("http://", "https://")):
        return
    if any(item.url == link for item in bucket):
        return
    bucket.append(
        TweetMedia(
            kind=kind,
            url=link,
            duration_seconds=duration_seconds,
            fallback_url=fallback_url,
        )
    )


def _text_from_structured_raw(value: Any) -> str:
    """Normalize Fx/Vx raw_text blobs; empty display_text_range => no body."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        rng = value.get("display_text_range")
        if isinstance(rng, (list, tuple)) and len(rng) >= 2:
            try:
                start = int(rng[0])
                end = int(rng[1])
            except (TypeError, ValueError):
                start = end = 0
            else:
                if end <= start:
                    return ""
                inner = value.get("text")
                if isinstance(inner, str) and inner:
                    return inner[start:end].strip() or inner.strip()
        inner = value.get("text")
        if isinstance(inner, str):
            return inner.strip()
        return ""
    return str(value).strip()


def _extract_status_text(payload: dict[str, Any]) -> str:
    """Prefer explicit ``text`` (even when empty); never str() a raw_text dict."""
    if "text" in payload:
        primary = payload.get("text")
        if isinstance(primary, str):
            # Empty string is a real media-only body; do not fall back to raw_text.
            return primary.strip()
        if isinstance(primary, dict):
            return _text_from_structured_raw(primary)
        if primary is not None:
            return str(primary).strip()
    if "raw_text" in payload:
        return _text_from_structured_raw(payload.get("raw_text"))
    return ""


def _fx_username(author: Any) -> str:
    if isinstance(author, dict):
        author = author.get("screen_name") or author.get("username")
    return normalize_username(author) if isinstance(author, str) else ""


def _sensitivity(*posts: dict[str, Any]) -> bool | None:
    flags = [p.get("possibly_sensitive") for p in posts]
    if any(flag is True for flag in flags):
        return True
    return False if any(flag is False for flag in flags) else None


def _status_reference(
    data: dict, author: str, fallback_url: str = ""
) -> StatusLink | None:
    for value in (data.get("tweetURL"), data.get("url"), fallback_url):
        if value and (status := parse_status_link(str(value))):
            return status
    sid = str(data.get("tweetID") or data.get("id_str") or data.get("id") or "")
    if sid.isascii() and sid.isdigit():
        return parse_status_link(f"https://x.com/{author or 'i'}/status/{sid}")
    return None


def _preview_text(data: dict, has_media: bool) -> str:
    text = _extract_status_text(data)
    if not has_media:
        return text
    # Keep user links even when the only visible text is a short URL.
    match = re.search(r"(?<!\S)https?://t\.co/[A-Za-z0-9]+$", text)
    if not match:
        return text
    entities = data.get("entities")
    if isinstance(entities, dict):

        def listed(key: str) -> bool:
            entries = entities.get(key)
            return isinstance(entries, list) and any(
                isinstance(item, dict) and item.get("url") == match.group()
                for item in entries
            )

        if listed("urls"):
            return text
        if listed("media"):
            return text[: match.start()].rstrip()
    if match.start() == 0:
        return ""
    visible = data.get("display_text_range")
    if isinstance(visible, (list, tuple)) and len(visible) == 2:
        end = visible[1]
        if (
            type(end) is int
            and 0 <= end <= match.start()
            and not text[end : match.start()].strip()
        ):
            return text[:end].rstrip()
    return text


def _quote_from_payload(
    quote: dict, author: str, text: str, fallback_url: str = ""
) -> TweetQuote | None:
    status = _status_reference(quote, author, fallback_url)
    if status is None and not (author or text):
        return None
    if not author and status is not None and status.username != "i":
        author = status.username
    return TweetQuote(
        author, text, status.canonical_url if status else "", _sensitivity(quote)
    )


def _quote_from_fxtwitter(payload: dict[str, Any]) -> TweetQuote | None:
    quote = payload.get("quote")
    if not isinstance(quote, dict):
        return None
    return _quote_from_payload(
        quote, _fx_username(quote.get("author")), _extract_status_text(quote)
    )


def _is_fxtwitter_repost(payload: dict[str, Any]) -> bool:
    return any(
        payload.get(key)
        for key in ("reposted_by", "retweeted_status", "is_retweet", "retweet")
    )


def _media_from_fxtwitter(payload: dict[str, Any]) -> list[TweetMedia]:
    media_block = payload.get("media") or {}
    items = media_block.get("all") if isinstance(media_block, dict) else None
    if not isinstance(items, list):
        items = []
    result: list[TweetMedia] = []
    top_duration = coerce_duration_seconds(
        payload.get("duration") or payload.get("duration_seconds")
    )
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = _kind_from_type(str(item.get("type") or "photo"))
        url = item.get("url") or item.get("thumbnail_url") or ""
        duration = (
            coerce_duration_seconds(
                item.get("duration") or item.get("duration_seconds")
            )
            or top_duration
        )
        if duration is None and item.get("duration_millis"):
            try:
                duration = float(item["duration_millis"]) / 1000.0
            except (TypeError, ValueError):
                pass
        if kind in {"video", "dynamic"}:
            # Prefer highest quality variants when present.
            variants = (
                item.get("variants")
                or item.get("formats")
                or (item.get("video_info") or {}).get("variants")
            )
            best = ""
            best_bitrate = -1
            if isinstance(variants, list):
                for variant in variants:
                    if not isinstance(variant, dict):
                        continue
                    vurl = str(variant.get("url") or variant.get("src") or "").strip()
                    if not vurl:
                        continue
                    content_type = str(variant.get("content_type") or "").lower()
                    if (
                        "mpegurl" in content_type
                        or vurl.endswith(".m3u8")
                        or ".m3u8?" in vurl
                    ):
                        continue
                    try:
                        bitrate = int(variant.get("bitrate") or 0)
                    except (TypeError, ValueError):
                        bitrate = 0
                    if bitrate >= best_bitrate:
                        best_bitrate = bitrate
                        best = vurl
            url = best or url
        _append_media(result, kind=kind, url=str(url), duration_seconds=duration)
    return result


def _candidates_from_fxtwitter(payload: dict[str, Any]) -> list[XdownMediaCandidate]:
    media_block = payload.get("media") or {}
    items = media_block.get("all") if isinstance(media_block, dict) else None
    if not isinstance(items, list):
        items = []
    result: list[XdownMediaCandidate] = []
    top_duration = coerce_duration_seconds(
        payload.get("duration") or payload.get("duration_seconds")
    )
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = _kind_from_type(str(item.get("type") or "photo"))
        if kind == "image":
            url = str(item.get("url") or item.get("thumbnail_url") or "").strip()
            if url:
                result.append(XdownMediaCandidate(kind="image", url=url))
            continue

        item_duration = (
            coerce_duration_seconds(
                item.get("duration") or item.get("duration_seconds")
            )
            or top_duration
        )
        if item_duration is None and item.get("duration_millis"):
            try:
                item_duration = float(item["duration_millis"]) / 1000.0
            except (TypeError, ValueError):
                pass

        variants = (
            item.get("variants")
            or item.get("formats")
            or (item.get("video_info") or {}).get("variants")
            or []
        )
        variant_candidates: list[XdownMediaCandidate] = []
        if isinstance(variants, list):
            seen_vurls: set[str] = set()
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                vurl = str(variant.get("url") or variant.get("src") or "").strip()
                if not vurl or vurl in seen_vurls:
                    continue
                content_type = str(variant.get("content_type") or "").lower()
                if (
                    "mpegurl" in content_type
                    or vurl.endswith(".m3u8")
                    or ".m3u8?" in vurl
                ):
                    continue
                seen_vurls.add(vurl)
                try:
                    bitrate = int(variant.get("bitrate") or 0)
                except (TypeError, ValueError):
                    bitrate = 0

                res = None
                if variant.get("resolution"):
                    try:
                        res = int(variant["resolution"])
                    except (TypeError, ValueError):
                        res = extract_video_resolution(str(variant["resolution"]), "")
                if res is None and variant.get("width") and variant.get("height"):
                    try:
                        w, h = int(variant["width"]), int(variant["height"])
                        if w > 0 and h > 0:
                            res = min(w, h)
                    except (TypeError, ValueError):
                        pass
                if res is None:
                    res = extract_video_resolution("", vurl)

                v_dur = coerce_duration_seconds(
                    variant.get("duration") or variant.get("duration_seconds")
                )
                dur = v_dur if v_dur is not None else item_duration

                size_bytes = None
                for skey in ("size_bytes", "filesize", "file_size", "size"):
                    if variant.get(skey):
                        try:
                            size_bytes = int(variant[skey])
                            break
                        except (TypeError, ValueError):
                            pass

                label = f"下载 MP4 ({res}p)" if res else "下载 MP4"
                variant_candidates.append(
                    XdownMediaCandidate(
                        kind=kind,
                        url=vurl,
                        label=label,
                        resolution=res,
                        duration_seconds=dur,
                        fallback_url="",
                        size_bytes=size_bytes,
                        bitrate=bitrate,
                    )
                )

        if variant_candidates:
            result.extend(variant_candidates)
        else:
            url = str(item.get("url") or item.get("thumbnail_url") or "").strip()
            if url:
                res = extract_video_resolution("", url)
                label = f"下载 MP4 ({res}p)" if res else "下载 MP4"
                result.append(
                    XdownMediaCandidate(
                        kind=kind,
                        url=url,
                        label=label,
                        resolution=res,
                        duration_seconds=item_duration,
                        fallback_url="",
                    )
                )
    return result


def _vx_duration(item: dict) -> float | None:
    millis = coerce_duration_seconds(item.get("duration_millis"))
    return millis / 1000 if millis else duration_from_mapping(item)


def _media_from_vxtwitter(payload: dict[str, Any]) -> list[TweetMedia]:
    result: list[TweetMedia] = []
    extended = payload.get("media_extended")
    if isinstance(extended, list):
        for item in extended:
            if not isinstance(item, dict):
                continue
            kind = _kind_from_type(str(item.get("type") or "image"))
            url = item.get("url") or item.get("thumbnail_url") or ""
            duration = _vx_duration(item)
            _append_media(result, kind=kind, url=str(url), duration_seconds=duration)
    if result:
        return result
    urls = payload.get("mediaURLs") or payload.get("media_urls") or []
    if isinstance(urls, list):
        for url in urls:
            _append_media(result, kind="image", url=str(url))
    return result


def _candidates_from_vxtwitter(payload: dict[str, Any]) -> list[XdownMediaCandidate]:
    result: list[XdownMediaCandidate] = []
    extended = payload.get("media_extended")
    if isinstance(extended, list):
        for item in extended:
            if not isinstance(item, dict):
                continue
            kind = _kind_from_type(str(item.get("type") or "image"))
            url = str(item.get("url") or item.get("thumbnail_url") or "").strip()
            if not url:
                continue
            duration = _vx_duration(item)
            res = (
                extract_video_resolution("", url)
                if kind in {"video", "dynamic"}
                else None
            )
            result.append(
                XdownMediaCandidate(
                    kind=kind,
                    url=url,
                    label=f"下载 MP4 ({res}p)" if res else "",
                    resolution=res,
                    duration_seconds=duration,
                )
            )
    if result:
        return result
    urls = payload.get("mediaURLs") or payload.get("media_urls") or []
    if isinstance(urls, list):
        for url in urls:
            u = str(url).strip()
            if u:
                result.append(XdownMediaCandidate(kind="image", url=u))
    return result


def _media_from_syndication(payload: dict[str, Any]) -> list[TweetMedia]:
    result: list[TweetMedia] = []
    photos = payload.get("photos") or []
    if isinstance(photos, list):
        for item in photos:
            if isinstance(item, dict):
                _append_media(
                    result,
                    kind="image",
                    url=str(item.get("url") or item.get("src") or ""),
                )
            else:
                _append_media(result, kind="image", url=str(item))
    video = payload.get("video")
    if isinstance(video, dict):
        duration = duration_from_mapping(video)
        variants = video.get("variants") or []
        best = ""
        best_bitrate = -1
        if isinstance(variants, list):
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                vurl = str(variant.get("src") or variant.get("url") or "").strip()
                if not vurl:
                    continue
                try:
                    bitrate = int(variant.get("bitrate") or 0)
                except (TypeError, ValueError):
                    bitrate = 0
                if bitrate >= best_bitrate:
                    best_bitrate = bitrate
                    best = vurl
        if best:
            kind = "dynamic" if "tweet_video_thumb" in str(video) else "video"
            vtype = str(video.get("video_type") or video.get("type") or "").lower()
            if "gif" in vtype:
                kind = "dynamic"
            _append_media(result, kind=kind, url=best, duration_seconds=duration)
    return result


def _candidates_from_syndication(
    payload: dict[str, Any],
) -> list[XdownMediaCandidate]:
    result: list[XdownMediaCandidate] = []
    photos = payload.get("photos") or []
    if isinstance(photos, list):
        for item in photos:
            if isinstance(item, dict):
                url = str(item.get("url") or item.get("src") or "").strip()
            else:
                url = str(item).strip()
            if url:
                result.append(XdownMediaCandidate(kind="image", url=url))
    video = payload.get("video")
    if isinstance(video, dict):
        duration = duration_from_mapping(video)
        kind = "dynamic" if "tweet_video_thumb" in str(video) else "video"
        vtype = str(video.get("video_type") or video.get("type") or "").lower()
        if "gif" in vtype:
            kind = "dynamic"
        variants = video.get("variants") or []
        variant_candidates: list[XdownMediaCandidate] = []
        if isinstance(variants, list):
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                vurl = str(variant.get("src") or variant.get("url") or "").strip()
                if not vurl:
                    continue
                content_type = str(variant.get("content_type") or "").lower()
                if (
                    "mpegurl" in content_type
                    or vurl.endswith(".m3u8")
                    or ".m3u8?" in vurl
                ):
                    continue
                try:
                    bitrate = int(variant.get("bitrate") or 0)
                except (TypeError, ValueError):
                    bitrate = 0
                res = extract_video_resolution("", vurl)
                label = f"下载 MP4 ({res}p)" if res else "下载 MP4"
                variant_candidates.append(
                    XdownMediaCandidate(
                        kind=kind,
                        url=vurl,
                        label=label,
                        resolution=res,
                        duration_seconds=duration,
                        bitrate=bitrate,
                    )
                )
        if variant_candidates:
            result.extend(variant_candidates)
        else:
            url = str(video.get("url") or video.get("src") or "").strip()
            if url:
                res = extract_video_resolution("", url)
                result.append(
                    XdownMediaCandidate(
                        kind=kind,
                        url=url,
                        label=f"下载 MP4 ({res}p)" if res else "下载 MP4",
                        resolution=res,
                        duration_seconds=duration,
                    )
                )
    return result


def _fetch_json(
    url: str, *, timeout: float, proxy_url: str | None = None
) -> dict[str, Any]:
    request = Request(
        url,
        headers=build_request_headers(accept="application/json,text/plain,*/*"),
        method="GET",
    )
    with safe_urlopen(request, timeout=timeout, proxy_url=proxy_url) as response:
        status = int(getattr(response, "status", 0) or 0)
        if status and status >= 400:
            raise StatusResolveError(f"http {status}")
        chunks: list[bytes] = []
        total = 0
        while True:
            piece = response.read(64 * 1024)
            if not piece:
                break
            total += len(piece)
            if total > MAX_RESPONSE_BYTES:
                raise StatusResolveError("response too large")
            chunks.append(piece)
    raw = b"".join(chunks)
    if not raw:
        raise StatusResolveError("empty response")
    data = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
        raise StatusResolveError("invalid json object")
    return data


def _tweet_from_fx(link: StatusLink, data: dict[str, Any]) -> TweetItem | None:
    tw = data.get("tweet") if isinstance(data.get("tweet"), dict) else None
    if tw is None and data.get("text"):
        tw = data
    if not isinstance(tw, dict):
        return None
    author = tw.get("author") if isinstance(tw.get("author"), dict) else {}
    username = str(
        author.get("screen_name") or author.get("username") or link.username or ""
    ).lstrip("@")
    text = _extract_status_text(tw)
    status_url = str(tw.get("url") or link.canonical_url).strip()
    published = format_tweet_published(str(tw.get("created_at") or "").strip())
    media = _media_from_fxtwitter(tw)
    candidates = _candidates_from_fxtwitter(tw)
    quote = _quote_from_fxtwitter(tw)
    if not text and not media and not candidates and quote is None:
        return None
    if not status_url:
        status_url = link.canonical_url
    is_retweet = _is_fxtwitter_repost(tw)
    if is_retweet and (original := parse_status_link(status_url)):
        status_url = original.canonical_url
    elif username and "/status/" in status_url:
        # Prefer canonical with real author when present.
        status_url = f"https://x.com/{username}/status/{link.status_id}"
    return TweetItem(
        text=text,
        link=status_url,
        published=published,
        media=media,
        media_candidates=candidates,
        is_retweet=is_retweet,
        reposted_by=_fx_username(tw.get("reposted_by")),
        quote=quote,
        possibly_sensitive=_sensitivity(tw),
    )


def _vx_author(data: dict) -> str:
    return _fx_username(data.get("user_screen_name")) or _fx_username(
        data.get("user_name")
    )


def _tweet_from_vx(link: StatusLink, data: dict[str, Any]) -> TweetItem | None:
    nested = data.get("retweet")
    original = nested if isinstance(nested, dict) and nested else None
    repost_url = str(data.get("retweetURL") or "")
    is_repost = bool(original or parse_status_link(repost_url))
    post = original or data
    author = _vx_author(post)
    status = (
        _status_reference(original or {}, author if original else "", repost_url)
        if is_repost
        else None
    )
    if status and status.username.lower() == "i":
        # An anonymous permalink identifies a post, not its author.
        status = (
            parse_status_link(f"https://x.com/{author}/status/{status.status_id}")
            if original and author and author.lower() != "i"
            else None
        )
    if status:
        status_url = status.canonical_url
    else:
        outer = _vx_author(data)
        if not outer or outer.lower() == "i":
            outer = link.username
        if is_repost and (not outer or outer.lower() == "i"):
            return None
        status_url = (
            f"https://x.com/{outer}/status/{link.status_id}"
            if outer
            else link.canonical_url
        )

    media = _media_from_vxtwitter(post)
    candidates = _candidates_from_vxtwitter(post)
    text = _preview_text(post, bool(media))
    quoted = post.get("qrt")
    quoted = quoted if isinstance(quoted, dict) else {}
    quote = _quote_from_payload(
        quoted,
        _vx_author(quoted),
        _preview_text(
            quoted, bool(quoted.get("media_extended") or quoted.get("mediaURLs"))
        ),
        str(post.get("qrtURL") or ""),
    )
    if not text and not media and not candidates and not quote:
        return None
    return TweetItem(
        text=text,
        link=status_url,
        published=format_tweet_published(
            str(post.get("date") or post.get("created_at") or "").strip()
        ),
        media=media,
        media_candidates=candidates,
        is_retweet=is_repost,
        reposted_by=_vx_author(data) if status else "",
        quote=quote,
        possibly_sensitive=_sensitivity(data, post),
    )


def _tweet_from_syndication(link: StatusLink, data: dict[str, Any]) -> TweetItem | None:
    media = _media_from_syndication(data)
    candidates = _candidates_from_syndication(data)
    text = _preview_text(data, bool(media))
    username = _fx_username(data.get("user")) or link.username
    published = format_tweet_published(str(data.get("created_at") or "").strip())
    quoted = data.get("quoted_tweet") or data.get("quoted_status")
    quote = None
    if isinstance(quoted, dict):
        quote = _quote_from_payload(
            quoted,
            _fx_username(quoted.get("user")),
            _preview_text(quoted, bool(quoted.get("photos") or quoted.get("video"))),
        )
    if not text and not media and not candidates and not quote:
        return None
    return TweetItem(
        text=text,
        link=f"https://x.com/{username}/status/{link.status_id}"
        if username
        else link.canonical_url,
        published=published,
        media=media,
        media_candidates=candidates,
        quote=quote,
        possibly_sensitive=_sensitivity(data),
    )


def _apply_image_quality(tweet: TweetItem, quality: str) -> None:
    """Align Fx/Vx/Syndication image URLs with the configured quality tier.

    These backends hand back pbs.twimg.com links at whatever tier they chose
    (usually ``name=orig``), so without this the media_quality setting had no
    effect on the status route while HTML and xdown both honoured it.
    """
    tier = str(quality or "").strip().lower()
    if tier not in {"high", "medium", "low"}:
        tier = "high"
    for media in tweet.media:
        if getattr(media, "kind", "") != "image":
            continue
        media.url = prefer_pbs_quality(media.url, tier)
    for cand in getattr(tweet, "media_candidates", []):
        if getattr(cand, "kind", "") == "image":
            cand.url = prefer_pbs_quality(cand.url, tier)


def resolve_status_tweet(
    link: StatusLink,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    media_quality: str = "high",
    proxy_url: str | None = None,
    preferred_source: str = "FxTwitter",
    source_trace: list[str] | None = None,
) -> TweetItem:
    """Resolve one status link; raise StatusResolveError on total failure."""
    user = link.username or "i"
    sid = link.status_id
    sources = [
        (
            "FxTwitter",
            f"https://api.fxtwitter.com/{user}/status/{sid}",
            _tweet_from_fx,
        ),
        (
            "VxTwitter",
            f"https://api.vxtwitter.com/{user}/status/{sid}",
            _tweet_from_vx,
        ),
        (
            "Syndication",
            f"https://cdn.syndication.twimg.com/tweet-result?id={sid}&token=x",
            _tweet_from_syndication,
        ),
    ]
    if str(preferred_source).strip().casefold() == "vxtwitter":
        sources[0], sources[1] = sources[1], sources[0]
    errors: list[str] = []
    for name, url, builder in sources:
        if source_trace is not None:
            source_trace.append(name)
        try:
            payload = _fetch_json(url, timeout=timeout, proxy_url=proxy_url)
            tweet = builder(link, payload)
            if tweet is None:
                errors.append(f"{name.lower()}: empty")
                continue
            _apply_image_quality(tweet, media_quality)
            return tweet
        except HttpProxyConfigError as exc:
            raise StatusResolveError(str(exc.reason)) from exc
        except Exception as exc:
            errors.append(f"{name.lower()}: {type(exc).__name__}")
    raise StatusResolveError("; ".join(errors) or "resolve failed")


async def resolve_status_tweet_async(
    link: StatusLink,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    media_quality: str = "high",
    proxy_url: str | None = None,
    preferred_source: str = "FxTwitter",
    source_trace: list[str] | None = None,
) -> TweetItem:
    import asyncio

    return await asyncio.to_thread(
        resolve_status_tweet,
        link,
        timeout=timeout,
        media_quality=media_quality,
        proxy_url=proxy_url,
        preferred_source=preferred_source,
        source_trace=source_trace,
    )
