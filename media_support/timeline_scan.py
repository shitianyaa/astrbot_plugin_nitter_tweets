"""博主增量扫描的安全上限与时间线边界。"""

from __future__ import annotations

try:
    from ..shared import TweetItem
except ImportError:
    from shared import TweetItem


SCHEDULER_SCAN_LIMIT = 300
# 以普通时间线每页 20 条为基准，避免空页或重复条目导致无限翻页。
MAX_INCREMENTAL_PAGES = 15


def _boundary_start(
    tweets: list[TweetItem], positions: dict[str, int], has_more: bool
) -> int:
    """转推 ID 代表原帖，不能用来判断转推时间或确认首条是否置顶。"""
    first = tweets[0]
    if first.is_retweet or first.status_id not in positions:
        return 0
    for i, tweet in enumerate(tweets[1:], 1):
        if not tweet.is_retweet:
            # 旧置顶与下一条原创之间的转推仍参与投递和去重，但不作截断点。
            return i if int(tweet.status_id) > int(first.status_id) else 0
    # 首条可能是置顶。还有下一页时，先等到能比较的原创出现。
    if has_more or any(t.status_id not in positions for t in tweets[1:]):
        return len(tweets)
    return 0


def timeline_boundary(
    tweets: list[TweetItem], watermark: list[str] | None, *, has_more: bool = False
) -> tuple[str, bool]:
    """返回可裁剪的首个旧 ID，以及是否有连续、同序的第二个旧锚点。"""
    if not watermark or not tweets:
        return "", False
    positions = {sid: i for i, sid in enumerate(watermark)}
    for i in range(_boundary_start(tweets, positions, has_more), len(tweets)):
        sid = tweets[i].status_id
        if sid in positions:
            second = tweets[i + 1].status_id if i + 1 < len(tweets) else ""
            return sid, second in positions and positions[sid] < positions[second]
    return "", False
