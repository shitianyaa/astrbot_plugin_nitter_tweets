"""Shared scheduler delivery and media/translator/nitter stubs for scheduler tests."""

from __future__ import annotations

import asyncio
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from media_support.client import SchedulerFetchResult
from scheduler import NitterTweetScheduler
from shared import TweetItem, TweetMedia
from storage import SQLiteStorage, StorageAdapter


def make_tweet(username: str, status_id: str) -> TweetItem:
    return TweetItem(
        text=f"tweet {status_id}",
        link=f"https://x.com/{username}/status/{status_id}",
        published="",
    )


class _Owner:
    async def get_kv_data(self, key, default):
        return default


class _Nitter:
    def __init__(self):
        self.filter_reposts_calls = []
        self.tweets = [
            TweetItem(
                text="old",
                link="https://x.com/NASA/status/100",
                published="",
            ),
            TweetItem(
                text="new",
                link="https://x.com/NASA/status/101",
                published="",
            ),
        ]

    async def fetch_tweets(
        self,
        username,
        limit,
        skip_plain_text=False,
        filter_reposts=None,
    ):
        self.filter_reposts_calls.append(filter_reposts)
        return "https://nitter.test", self.tweets[:limit]

    async def fetch_tweets_with_stats(
        self,
        username,
        limit,
        skip_plain_text=False,
        filter_reposts=None,
    ):
        self.filter_reposts_calls.append(filter_reposts)
        return "https://nitter.test", self.tweets[:limit], 0


class _MultiUserNitter:
    def __init__(self, tweets_by_user, events=None):
        self.tweets_by_user = tweets_by_user
        self.events = events if events is not None else []
        self.concurrent_calls = []
        self.filter_reposts_calls = []

    async def fetch_tweets(
        self,
        username,
        limit,
        skip_plain_text=False,
        filter_reposts=None,
    ):
        self.filter_reposts_calls.append(filter_reposts)
        self.events.append(f"fetch:{username}")
        return "https://nitter.test", self.tweets_by_user.get(username, [])[:limit]

    async def fetch_tweets_with_stats(
        self,
        username,
        limit,
        skip_plain_text=False,
        filter_reposts=None,
    ):
        self.filter_reposts_calls.append(filter_reposts)
        self.events.append(f"fetch:{username}")
        return "https://nitter.test", self.tweets_by_user.get(username, [])[:limit], 0

    async def fetch_tweets_with_stats_from_instances(
        self,
        username,
        limit,
        instances,
        start_index=0,
        skip_plain_text=False,
        retry_attempts=3,
        filter_reposts=None,
    ):
        self.filter_reposts_calls.append(filter_reposts)
        self.concurrent_calls.append(
            (username, tuple(instances), start_index, skip_plain_text, retry_attempts)
        )
        self.events.append(f"concurrent_fetch:{username}")
        return (
            "https://concurrent.test",
            self.tweets_by_user.get(username, [])[:limit],
            0,
        )


class _SchedulerNitter:
    """Fake the dedicated scheduler scan API while preserving RSS ordering."""

    def __init__(self, scans_by_user):
        self.scans_by_user = {
            username: list(scans) for username, scans in scans_by_user.items()
        }
        self.calls = []
        self.filter_reposts_calls = []
        self.path_overrides = []

    async def fetch_tweets_for_scheduler(
        self,
        username,
        watermark,
        skip_plain_text=False,
        filter_reposts=None,
        **kwargs,
    ):
        del skip_plain_text
        self.filter_reposts_calls.append(filter_reposts)
        self.path_overrides.append(kwargs.get("path_override", ""))
        self.calls.append((username, watermark))
        scans = self.scans_by_user[username]
        scan = scans.pop(0) if len(scans) > 1 else scans[0]
        return (
            "https://scheduler.test",
            SchedulerFetchResult(
                tweets=list(scan.get("tweets", [])),
                scanned_status_ids=list(scan.get("scanned_status_ids", [])),
                anchor_status_ids=list(
                    scan.get(
                        "anchor_status_ids",
                        scan.get("scanned_status_ids", [])[:20],
                    )
                ),
                latest_status_id=str(scan.get("latest_status_id", "")),
                plain_text_filtered=0,
                reposts_filtered=scan.get("reposts_filtered", 0),
                complete=scan.get("complete", True),
            ),
        )


class _Media:
    def __init__(self):
        self.attached = 0
        self.cleaned = 0

    async def attach_media(self, tweets, *, apply_media_limit=False):
        self.attached += len(tweets)

    def cleanup_after_send(self, tweets):
        self.cleaned += len(tweets)


class _RecordingMedia(_Media):
    def __init__(self, events):
        super().__init__()
        self.events = events

    async def attach_media(self, tweets, *, apply_media_limit=False):
        self.events.append("media:" + ",".join(tweet.status_id for tweet in tweets))
        for tweet in tweets:
            for media in tweet.media:
                if media.path is None:
                    media.path = Path(f"{tweet.status_id}.jpg")
        await super().attach_media(tweets, apply_media_limit=apply_media_limit)

    def cleanup_after_send(self, tweets):
        self.events.append("cleanup:" + ",".join(tweet.status_id for tweet in tweets))
        super().cleanup_after_send(tweets)


class _StatusMedia(_Media):
    def __init__(self, statuses, events=None):
        super().__init__()
        self.statuses = {str(key): value for key, value in statuses.items()}
        self.events = events if events is not None else []

    async def attach_media_with_results(self, tweets, *, apply_media_limit=False):
        reports = []
        for tweet in tweets:
            status, path = self.statuses.get(str(tweet.status_id), ("ready", None))
            self.events.append(f"media:{tweet.status_id}:{status}")
            if path is not None:
                tweet.media = [
                    TweetMedia(
                        "image",
                        f"https://example.test/{tweet.status_id}.jpg",
                        path=path,
                    )
                ]
            reports.append(types.SimpleNamespace(status=status, error=""))
        self.attached += len(tweets)
        return reports

    def cleanup_after_send(self, tweets):
        self.events.append("cleanup:" + ",".join(tweet.status_id for tweet in tweets))
        super().cleanup_after_send(tweets)


class _BlockingMedia(_Media):
    def __init__(self, block_status_id, expected_attached=2):
        super().__init__()
        self.block_status_id = str(block_status_id)
        self.expected_attached = expected_attached
        self.attached_ids = []
        self.cleaned_ids = []
        self.all_attached = asyncio.Event()
        self.release = asyncio.Event()

    async def attach_media(self, tweets, *, apply_media_limit=False):
        status_ids = [str(tweet.status_id) for tweet in tweets]
        self.attached_ids.extend(status_ids)
        await super().attach_media(tweets, apply_media_limit=apply_media_limit)
        if len(self.attached_ids) >= self.expected_attached:
            self.all_attached.set()
        if self.block_status_id in status_ids:
            await self.release.wait()

    def cleanup_after_send(self, tweets):
        self.cleaned_ids.extend(str(tweet.status_id) for tweet in tweets)
        super().cleanup_after_send(tweets)


class _Translator:
    async def attach_translations(self, tweets, target, *, enabled=True):
        for tweet in tweets:
            tweet.translation = "translated"


class _RecordingTranslator(_Translator):
    def __init__(self, events):
        self.events = events

    async def attach_translations(self, tweets, target, *, enabled=True):
        self.events.append("translate:" + ",".join(tweet.status_id for tweet in tweets))
        await super().attach_translations(tweets, target)


class _Sender:
    def __init__(
        self,
        success=True,
        failed_targets=None,
        merge_targets=None,
        events=None,
    ):
        self.sent = []
        self.merged_sent = []
        self.group_labels = []
        self.merged_group_labels = []
        self.headers = []
        self.summary_sends = []
        self.batch_summaries = []
        self.merged_batch_summaries = []
        self.media_only_flags = []
        self.merged_media_only_flags = []
        self.tweet_start_indexes = []
        self.success = success
        self.failed_targets = set(failed_targets or [])
        self.merge_targets = set(merge_targets or [])
        self.events = events if events is not None else []

    def supports_merged_forward_for_umo(self, context, umo):
        return umo in self.merge_targets

    async def send_summary_to_umo(self, context, umo, summary):
        del context
        self.summary_sends.append((umo, summary))
        success = self.success and umo not in self.failed_targets
        return types.SimpleNamespace(
            success=success,
            warning="",
            error="" if success else "send failed",
        )

    async def send_to_umo_with_outcome(
        self,
        context,
        umo,
        username,
        instance,
        tweets,
        group_label="",
        header_text="",
        batch_summary="",
        tweet_start_index=1,
        media_only=False,
        omit_status_url=True,
        hide_original_when_translated=False,
        link_style="plain",
        **kwargs,
    ):
        del omit_status_url, hide_original_when_translated, link_style, kwargs
        self.events.append(f"send:{umo}:{username}")
        self.sent.append(
            (umo, username, instance, [tweet.status_id for tweet in tweets])
        )
        self.group_labels.append((umo, username, group_label))
        self.headers.append((umo, username, header_text))
        self.batch_summaries.append((umo, username, batch_summary))
        self.media_only_flags.append(media_only)
        self.tweet_start_indexes.append((umo, username, tweet_start_index))
        success = self.success and umo not in self.failed_targets
        return types.SimpleNamespace(
            success=success,
            warning="",
            error="" if success else "direct send failed",
        )

    async def send_merged_to_umo(
        self,
        context,
        umo,
        batches,
        group_label="",
        batch_summary="",
        media_only=False,
        **kwargs,
    ):
        del kwargs
        self.events.append(f"merged:{umo}")
        self.merged_sent.append(
            (
                umo,
                [
                    (username, instance, [tweet.status_id for tweet in tweets])
                    for username, instance, tweets in batches
                ],
            )
        )
        self.merged_group_labels.append((umo, group_label))
        self.merged_batch_summaries.append((umo, batch_summary))
        self.merged_media_only_flags.append(media_only)
        success = self.success and umo not in self.failed_targets
        return types.SimpleNamespace(
            success=success,
            warning="",
            error="" if success else "send failed",
            mode="full_forward",
        )


class _FailOnceStatusSender(_Sender):
    def __init__(self, failed_status_id, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.failed_status_id = str(failed_status_id)
        self.failed = False

    async def send_to_umo_with_outcome(self, *args, **kwargs):
        tweets = args[4]
        status_id = str(tweets[0].status_id) if tweets else ""
        outcome = await super().send_to_umo_with_outcome(*args, **kwargs)
        if status_id == self.failed_status_id and not self.failed:
            self.failed = True
            outcome.success = False
            outcome.warning = ""
            outcome.error = "send failed once"
        return outcome


class _RaisingSender(_Sender):
    async def send_to_umo_with_outcome(self, *args, **kwargs):
        del args, kwargs
        raise RuntimeError("send crashed")


class _RaisingMergedSender(_Sender):
    async def send_merged_to_umo(self, *args, **kwargs):
        del args, kwargs
        raise RuntimeError("merge crashed")


class _RaisingSummarySender(_Sender):
    async def send_summary_to_umo(self, *args, **kwargs):
        del args, kwargs
        raise RuntimeError("summary crashed")


class _RaisingPostSendOutcome:
    success = True
    error = ""
    delivery_status = "success"
    delivery_error = ""
    mode = "full_forward"

    @property
    def warning(self):
        raise RuntimeError("post-send bookkeeping crashed")


class _RaisingPostSendSender(_Sender):
    async def send_to_umo_with_outcome(self, *args, **kwargs):
        await super().send_to_umo_with_outcome(*args, **kwargs)
        return _RaisingPostSendOutcome()

    async def send_merged_to_umo(self, *args, **kwargs):
        await super().send_merged_to_umo(*args, **kwargs)
        return _RaisingPostSendOutcome()


class _PartialDeliverySender(_Sender):
    def __init__(self, *args, report_delivered_ids=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.report_delivered_ids = report_delivered_ids

    async def send_to_umo_with_outcome(self, *args, **kwargs):
        outcome = await super().send_to_umo_with_outcome(*args, **kwargs)
        outcome.success = False
        outcome.error = "media failed"
        outcome.warning = "media failed"
        outcome.delivery_status = "partial_failed"
        outcome.delivery_error = "media failed"
        tweets = args[4]
        outcome.delivered_status_ids = (
            tuple(tweet.status_id for tweet in tweets if tweet.status_id)
            if self.report_delivered_ids
            else ()
        )
        return outcome


class _SuccessfulPartialDeliverySender(_PartialDeliverySender):
    async def send_to_umo_with_outcome(self, *args, **kwargs):
        outcome = await super().send_to_umo_with_outcome(*args, **kwargs)
        outcome.success = True
        return outcome


class _PartialMergedDeliverySender(_Sender):
    def __init__(self, delivered_status_ids, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.delivered_status_ids = tuple(delivered_status_ids)

    async def send_merged_to_umo(self, *args, **kwargs):
        outcome = await super().send_merged_to_umo(*args, **kwargs)
        outcome.success = False
        outcome.error = "right split failed"
        outcome.warning = ""
        outcome.delivery_status = "partial_failed"
        outcome.delivery_error = "right split failed"
        outcome.delivered_status_ids = self.delivered_status_ids
        return outcome


class SQLiteSchedulerCase(unittest.IsolatedAsyncioTestCase):
    """同一用例中的多个调度器共用临时数据库，便于模拟重启。"""

    async def asyncSetUp(self):
        self.temp_dir = TemporaryDirectory()
        self.schedulers = []
        db_path = Path(self.temp_dir.name) / "nitter_tweets.db"

        self.storage_patch = patch.object(
            StorageAdapter,
            "_init_sqlite",
            return_value=SQLiteStorage(db_path),
        )
        self.storage_patch.start()

    async def asyncTearDown(self):
        for scheduler in self.schedulers:
            scheduler.storage.close()
        self.storage_patch.stop()
        self.temp_dir.cleanup()

    def _create_scheduler(
        self,
        config,
        *,
        nitter=None,
        media=None,
        sender=None,
        translator=None,
    ):
        # Tests that exercise delivery waits can opt in with explicit intervals.
        config.setdefault("send_target_interval", 0)
        config.setdefault("send_user_interval", 0)
        scheduler = NitterTweetScheduler(
            _Owner(),
            context=None,
            config=config,
            nitter=nitter or _Nitter(),
            media=media or _Media(),
            sender=sender or _Sender(),
            translator=translator or _Translator(),
        )
        self.schedulers.append(scheduler)
        return scheduler
