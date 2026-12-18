"""push history 记录 DTO。

单独成文件，供 `sqlite.py` 与序列化 mixin 共享而不形成循环导入。
`storage.sqlite.PushHistoryRecord` 与 `storage.PushHistoryRecord` 仍可解析。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

try:
    from ..shared import TweetItem
except ImportError:
    from shared import TweetItem


_AUTHOR_PATH = re.compile(
    r"^(?:https?://[^/?#]+)?/@?([A-Za-z0-9_]{1,15})/status(?:es)?/[0-9]+(?:[/?#]|$)",
    re.IGNORECASE | re.ASCII,
)


def history_author(link: str | None) -> str | None:
    """Extract only the status author, excluding anonymous /i/status links."""
    match = _AUTHOR_PATH.match(link.strip()) if isinstance(link, str) else None
    if match and match[1].lower() != "i":
        return match[1]
    return None


@dataclass(slots=True)
class PushHistoryRecord:
    id: int
    group_id: str
    username: str
    status_id: str
    original_link: str
    target_umo: str
    source: str
    instance: str
    pushed_at: int
    tweet: TweetItem
    delivery_status: str = "success"
    delivery_error: str = ""

    @property
    def author_username(self) -> str:
        return (
            history_author(self.original_link) or history_author(self.tweet.link) or ""
        )


@dataclass(slots=True)
class PushHistoryGroupSummary:
    group_id: str
    record_count: int
    user_count: int
    latest_pushed_at: int
