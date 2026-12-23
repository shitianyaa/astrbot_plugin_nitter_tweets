"""推文与投递字段的序列化 / 反序列化。

`SQLiteStorage` 的 mixin：只通过 `self` 协作，不 import 宿主类。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict

try:
    from ..shared import (
        TweetItem,
        TweetMedia,
        TweetQuote,
        XdownMediaCandidate,
        strip_external_links,
    )
    from .records import PushHistoryRecord
    from .sqlite_schema import PUSH_HISTORY_V6_COLUMN_ADD_STATEMENTS
except ImportError:
    from shared import (
        TweetItem,
        TweetMedia,
        TweetQuote,
        XdownMediaCandidate,
        strip_external_links,
    )
    from storage.records import PushHistoryRecord
    from storage.sqlite_schema import PUSH_HISTORY_V6_COLUMN_ADD_STATEMENTS


class SQLiteSerdeMixin:
    """行 <-> 对象转换。"""

    @staticmethod
    def _serialize_tweet(tweet: TweetItem) -> str:
        return json.dumps(
            {
                "text": tweet.text,
                "link": tweet.link,
                "published": tweet.published,
                "is_retweet": tweet.is_retweet,
                "reposted_by": tweet.reposted_by,
                "quote": asdict(tweet.quote) if tweet.quote is not None else None,
                "possibly_sensitive": tweet.possibly_sensitive,
                "media_candidates": [
                    asdict(candidate) for candidate in tweet.media_candidates
                ],
                "media": [
                    {
                        "kind": media.kind,
                        "url": media.url,
                        "duration_seconds": media.duration_seconds,
                        "fallback_url": media.fallback_url,
                    }
                    for media in tweet.media
                    if media.url
                ],
                "media_warnings": tweet.media_warnings,
                "ai_warnings": tweet.ai_warnings,
                "translation": tweet.translation,
                "translation_partial": tweet.translation_partial,
            },
            ensure_ascii=False,
        )

    @staticmethod
    def _deserialize_tweet(raw_data: str) -> TweetItem:
        try:
            data = json.loads(raw_data)
        except (TypeError, ValueError):
            data = {}
        quote = data.get("quote")
        # Early batch snapshots only flagged the whole tweet.
        legacy_partial = "翻译：部分内容未译出，已保留原文。" in data.get(
            "ai_warnings", []
        )

        def is_partial(part):
            if not part.get("translation"):
                return False
            marker = part.get("translation_partial")
            if isinstance(marker, bool):
                return marker
            if "translation_partial" not in part and legacy_partial:
                return True
            # Before 2.6 only the body was capped. The minimum configurable
            # limit was 100 and the old limit was not stored with the snapshot.
            if (
                part is data
                and len(strip_external_links(str(part.get("text") or ""))) > 100
            ):
                return None
            return False

        tweet = TweetItem(
            text=str(data.get("text") or ""),
            link=str(data.get("link") or ""),
            published=str(data.get("published") or ""),
            is_retweet=bool(data.get("is_retweet")),
            reposted_by=str(data.get("reposted_by") or ""),
            quote=TweetQuote(
                username=str(quote.get("username") or ""),
                text=str(quote.get("text") or ""),
                translation=str(quote.get("translation") or ""),
                translation_partial=is_partial(quote),
                url=str(quote.get("url") or ""),
                possibly_sensitive=(
                    quote["possibly_sensitive"]
                    if isinstance(quote.get("possibly_sensitive"), bool)
                    else None
                ),
            )
            if isinstance(quote, dict)
            else None,
            possibly_sensitive=(
                data["possibly_sensitive"]
                if isinstance(data.get("possibly_sensitive"), bool)
                else None
            ),
            media_candidates=[
                XdownMediaCandidate(**item)
                for item in data.get("media_candidates", [])
                if isinstance(item, dict) and item.get("kind") and item.get("url")
            ],
            media=[
                TweetMedia(
                    kind=str(item.get("kind") or ""),
                    url=str(item.get("url") or ""),
                    path=None,
                    duration_seconds=item.get("duration_seconds"),
                    fallback_url=str(item.get("fallback_url") or ""),
                )
                for item in data.get("media", [])
                if isinstance(item, dict) and str(item.get("url") or "")
            ],
            media_warnings=[
                str(item) for item in data.get("media_warnings", []) if str(item)
            ],
            ai_warnings=[
                str(item) for item in data.get("ai_warnings", []) if str(item)
            ],
            translation=str(data.get("translation") or ""),
            translation_partial=is_partial(data),
        )
        return tweet

    def _push_history_record_from_row(self, row: sqlite3.Row) -> PushHistoryRecord:
        return PushHistoryRecord(
            id=int(row["id"]),
            group_id=str(row["group_id"]),
            username=str(row["username"]),
            status_id=str(row["status_id"]),
            original_link=str(row["original_link"] or ""),
            target_umo=str(row["target_umo"] or ""),
            source=str(row["source"] or ""),
            instance=str(row["instance"] or ""),
            pushed_at=int(row["pushed_at"]),
            tweet=self._deserialize_tweet(row["tweet_data"]),
            delivery_status=self._normalize_delivery_status(row["delivery_status"]),
            delivery_error=str(row["delivery_error"] or ""),
        )

    def _ensure_push_history_delivery_columns(self, cursor: sqlite3.Cursor) -> None:
        if not self._table_exists(cursor, "push_history"):
            return
        columns = self._table_columns(cursor, "push_history")
        for name, statement in PUSH_HISTORY_V6_COLUMN_ADD_STATEMENTS.items():
            if name not in columns:
                cursor.execute(statement)

    @staticmethod
    def _normalize_delivery_status(value: object) -> str:
        status = str(value or "").strip()
        if status in {"success", "partial_failed", "failed", "uncertain"}:
            return status
        return "success"
