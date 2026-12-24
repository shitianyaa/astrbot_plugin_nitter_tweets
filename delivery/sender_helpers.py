"""发送层无状态策略。分块大小、拆分下限和媒体开关由调用方传入。"""

from __future__ import annotations

try:
    from ..shared.observability import safe_block_log
    from ..shared.delivery_trace import delivery_reason
except ImportError:
    from shared.observability import safe_block_log
    from shared.delivery_trace import delivery_reason


try:
    from ..rendering import TweetBatch
    from ..shared import TweetItem, safe_call
except ImportError:
    from rendering import TweetBatch
    from shared import TweetItem, safe_call


def event_target(event, resolve_platform) -> str:
    try:
        umo = getattr(event, "unified_msg_origin", "")
    except Exception:
        umo = ""
    if umo:
        return str(umo)

    group_id = safe_call(event, "get_group_id")
    if group_id:
        return f"group:{group_id}"

    sender_id = safe_call(event, "get_sender_id")
    if sender_id:
        return f"private:{sender_id}"

    platform = resolve_platform(event)
    return platform or "unknown"


def count_attached_videos(batches: list[TweetBatch]) -> int:
    return sum(
        1
        for _, _, tweets in batches
        for tweet in tweets
        for media in tweet.media
        if media.path and media.is_video
    )


def count_batch_tweets(batches: list[TweetBatch]) -> int:
    return sum(len(tweets) for _, _, tweets in batches)


def has_attached_videos(tweets: list[TweetItem]) -> bool:
    return any(
        media.is_video for tweet in tweets for media in tweet.media if media.path
    )


def has_attached_images(tweets: list[TweetItem]) -> bool:
    return any(
        media.is_image for tweet in tweets for media in tweet.media if media.path
    )


def merged_forward_has_video(
    batches: list[TweetBatch], send_video_attachments: bool
) -> bool:
    return bool(
        send_video_attachments
        and any(
            media.path and media.is_video
            for _, _, tweets in batches
            for tweet in tweets
            for media in tweet.media
        )
    )


def should_use_merge_for_count(tweet_count: int, threshold: int) -> bool:
    return threshold > 0 and tweet_count >= threshold


def should_chunk_forward_tweets(tweet_count: int, size: int) -> bool:
    return tweet_count > size


def split_tweets_for_forward_retry(
    tweets: list[TweetItem], minimum: int
) -> list[list[TweetItem]] | None:
    if len(tweets) <= minimum:
        return None
    mid = max(1, len(tweets) // 2)
    left = tweets[:mid]
    right = tweets[mid:]
    if not left or not right:
        return None
    return [left, right]


def notify_sent_progress(callback, count: int) -> None:
    if not callable(callback):
        return
    try:
        callback(count)
    except Exception as exc:
        safe_block_log(
            "warning",
            f"[NitterTweets] 手动发送进度回调失败: {delivery_reason(exc)}",
        )


def notify_delivered(callback, count: int) -> None:
    if not callable(callback) or count <= 0:
        return
    try:
        callback(count)
    except Exception as exc:
        safe_block_log(
            "warning",
            f"[NitterTweets] 手动发送分段进度回调失败: {delivery_reason(exc)}",
        )


async def send_chunked_bool(chunks, send_chunk) -> bool:
    for chunk in chunks:
        if not await send_chunk(chunk):
            return False
    return True


def tweet_chunks(tweets: list[TweetItem], size: int) -> list[list[TweetItem]]:
    return [tweets[index : index + size] for index in range(0, len(tweets), size)]


def status_ids_from_tweets(tweets: list[TweetItem]) -> tuple[str, ...]:
    return tuple(
        str(getattr(tweet, "status_id", "") or "")
        for tweet in tweets
        if str(getattr(tweet, "status_id", "") or "")
    )


def dedupe_status_ids(values) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values or ():
        text = str(value or "")
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return tuple(result)


def normalized_delivery_status(outcome) -> str:
    return (
        str(getattr(outcome, "delivery_status", "success") or "success").strip().lower()
    )


def batch_chunks(
    batches: list[TweetBatch], size: int, chunk_tweets
) -> list[list[TweetBatch]]:
    chunks: list[list[TweetBatch]] = []
    current: list[TweetBatch] = []
    current_count = 0

    for username, instance, tweets in batches:
        for tweet_chunk in chunk_tweets(tweets):
            if current and current_count + len(tweet_chunk) > size:
                chunks.append(current)
                current = []
                current_count = 0
            current.append((username, instance, tweet_chunk))
            current_count += len(tweet_chunk)

    if current:
        chunks.append(current)
    return chunks


def split_batches_for_forward_retry(
    batches: list[TweetBatch], minimum: int, total: int
) -> list[list[TweetBatch]] | None:
    if total <= minimum:
        return None
    mid = max(1, total // 2)
    left: list[TweetBatch] = []
    right: list[TweetBatch] = []
    consumed = 0
    for username, instance, tweets in batches:
        split_at = max(0, min(len(tweets), mid - consumed))
        if split_at:
            left.append((username, instance, list(tweets[:split_at])))
        if split_at < len(tweets):
            right.append((username, instance, list(tweets[split_at:])))
        consumed += split_at
    if not left or not right:
        return None
    return [left, right]


def batches_without_status_ids(
    batches: list[TweetBatch], delivered_status_ids
) -> tuple[list[TweetBatch], int]:
    delivered = {str(value or "") for value in delivered_status_ids if value}
    result: list[TweetBatch] = []
    first_remaining_offset: int | None = None
    offset = 0
    for username, instance, tweets in batches:
        remaining = []
        for tweet in tweets:
            status_id = str(getattr(tweet, "status_id", "") or "")
            if status_id and status_id in delivered:
                offset += 1
                continue
            if first_remaining_offset is None:
                first_remaining_offset = offset
            remaining.append(tweet)
            offset += 1
        if remaining:
            result.append((username, instance, remaining))
    return result, first_remaining_offset or 0
