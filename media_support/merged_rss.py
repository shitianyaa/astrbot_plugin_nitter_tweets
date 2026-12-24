"""合并 RSS 路径分批及按账号确认水位。请求、重试和实例轮换由客户端提供。"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, TypeGuard
from urllib.parse import quote, urlencode

try:
    from ..shared import TweetItem
except ImportError:
    from shared import TweetItem

if TYPE_CHECKING:
    try:
        from .client import NitterClient
    except ImportError:
        from media_support.client import NitterClient


MERGED_RSS_MAX_PAGES = 3
# Leave a margin below the ~280-character path segment limit on self-hosted Nitter.
MERGED_RSS_MAX_PATH = 250


@dataclass(slots=True)
class SchedulerFetchResult:
    tweets: list[TweetItem]
    scanned_status_ids: list[str]
    anchor_status_ids: list[str] = field(default_factory=list)
    latest_status_id: str = ""
    plain_text_filtered: int = 0
    reposts_filtered: int = 0
    complete: bool = False
    reached_watermark: bool = False


def rss_url(instance: str, username: str, cursor: str = "", *, path: str = "") -> str:
    segment = path or quote(username)
    url = f"{instance.rstrip('/')}/{segment}/rss"
    if cursor:
        url = f"{url}?{urlencode({'cursor': cursor})}"
    return url


def merged_rss_url(instance: str, usernames: list[str], cursor: str = "") -> str:
    """Build merged multi-user RSS URL: ``/{user1,user2,...}/rss``.

    Usernames are validated to contain only ``[A-Za-z0-9_]`` so raw
    commas are safe in the path segment (no percent-encoding needed).
    """
    joined = ",".join(str(u).strip().lstrip("@") for u in usernames if u)
    return rss_url(instance, "", cursor, path=joined)


def batch_usernames_by_path_length(
    usernames: list[str], max_length: int = MERGED_RSS_MAX_PATH
) -> list[list[str]]:
    """Split usernames into batches whose comma-joined path stays safe."""
    batches: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for raw in usernames:
        user = str(raw or "").strip().lstrip("@")
        if not user:
            continue
        addition = len(user) + (1 if current else 0)  # +1 for comma
        if current and current_len + addition > max_length:
            batches.append(current)
            current = [user]
            current_len = len(user)
        else:
            current.append(user)
            current_len += addition
    if current:
        batches.append(current)
    return batches


async def fetch_merged_for_scheduler(
    client: NitterClient,
    usernames: list[str],
    watermarks: dict[str, list[str] | None],
    *,
    skip_plain_text: bool = False,
    filter_reposts: bool | None = None,
    media: bool = False,
) -> tuple[str, dict[str, SchedulerFetchResult]]:
    """Scan a bounded merged timeline and confirm each account's own watermark."""
    if not usernames:
        raise ValueError("no usernames for merged fetch")

    merged_path = ",".join(usernames)
    if media:
        merged_path = f"{merged_path}/media"

    scan = partial(
        client._scan_merged_rss_from_instance,
        path=merged_path,
        watermarks={username: watermarks.get(username) for username in usernames},
        skip_plain_text=skip_plain_text,
    )
    instance, results, attempt_index = await client._run_scheduler_scan(
        merged_path,
        client.instances,
        scan,
        client.retry_attempts,
    )
    if results is None:
        return instance, {
            username: SchedulerFetchResult([], []) for username in usernames
        }
    client._log_instance_fetch_success(
        attempt_index,
        instance,
        merged_path,
        sum(len(result.tweets) for result in results.values()),
    )
    return instance, results


def scan_merged_rss_from_instance(
    client: NitterClient,
    instance: str,
    *,
    path: str,
    watermarks: dict[str, list[str] | None],
    skip_plain_text: bool,
) -> dict[str, SchedulerFetchResult]:
    results = {username: SchedulerFetchResult([], []) for username in watermarks}
    skipped_ids: dict[str, set[str]] = {username: set() for username in watermarks}
    matched_anchors: dict[str, int] = {}
    usernames_by_author = {username.lower(): username for username in watermarks}
    initial_users = {username for username, ids in watermarks.items() if ids is None}
    anchors = {
        username: {
            status_id
            for value in (ids or [])
            if (status_id := str(value).strip()).isdigit()
        }
        for username, ids in watermarks.items()
    }
    pages = client._iter_scheduler_pages(
        instance, path, skip_plain_text, 1, False, path_override=path
    )
    scanned_item_count = 0
    for page_number, page in enumerate(islice(pages, client.MERGED_RSS_MAX_PAGES), 1):
        scanned_item_count += page.raw_item_count
        if scanned_item_count > client.SCHEDULER_SCAN_LIMIT:
            break
        for tweet in page.tweets:
            # Nitter links reposts to the original author and status ID.
            username = usernames_by_author.get(tweet.username.lower())
            status_id = tweet.status_id
            if username is None or not status_id:
                continue
            if tweet.is_retweet:
                skipped_ids[username].add(status_id)
                continue
            result = results[username]
            if username in initial_users and (
                page_number > 1 or len(result.scanned_status_ids) >= 20
            ):
                continue
            if status_id in result.scanned_status_ids:
                continue
            result.scanned_status_ids.append(status_id)
            result.tweets.append(tweet)
            if status_id in anchors[username] and username not in matched_anchors:
                matched_anchors[username] = int(status_id)
        if all(username in matched_anchors for username, ids in anchors.items() if ids):
            break

    for username, result in results.items():
        ids = result.scanned_status_ids
        result.anchor_status_ids = ids[:20]
        result.latest_status_id = ids[0] if ids else ""
        anchor = matched_anchors.get(username)
        result.reached_watermark = anchor is not None
        if anchor is not None:
            # Nitter may emit only the repost row for an otherwise unseen original.
            result.complete = not any(
                int(status_id) > anchor
                for status_id in skipped_ids[username].difference(ids)
            )
        else:
            result.complete = username in initial_users and bool(ids)
    return results


def has_complete_merged_result(
    result: SchedulerFetchResult | None,
) -> TypeGuard[SchedulerFetchResult]:
    """仅当该账号扫描完整且能提供锚点时，才可跳过单账号补查。"""
    return bool(result and result.complete and result.scanned_status_ids)
