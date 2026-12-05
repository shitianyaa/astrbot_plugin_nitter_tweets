from __future__ import annotations

import asyncio
import time
import threading
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch


from astrbot.api.all import MessageChain, Plain

import delivery.telegram as telegram_delivery_module
import scheduler as scheduler_module
from delivery import DefaultDeliveryAdapter, TweetSender
from delivery.outcomes import SendAttempt, SendOutcome, send_chunk_with_receipts
from media_support.client import SchedulerFetchResult
from media_support.xdown import XdownMediaCandidate
from rendering import TweetMessageRenderer
from scheduler import NitterTweetScheduler
from scheduler.models import SourceStatus, UserFetchResult
from shared.push_control import (
    before_platform_send,
    platform_tweet_ids,
)
from shared import TweetItem, TweetMedia, log_buffer
from storage import SQLiteStorage, StorageAdapter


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


class _PartiallyFailingNitter(_MultiUserNitter):
    def __init__(self, tweets_by_user, failures_by_user, events=None):
        super().__init__(tweets_by_user, events=events)
        self.failures_by_user = failures_by_user

    async def fetch_tweets(
        self,
        username,
        limit,
        skip_plain_text=False,
        filter_reposts=None,
    ):
        self.filter_reposts_calls.append(filter_reposts)
        self.events.append(f"fetch:{username}")
        if username in self.failures_by_user:
            raise RuntimeError(self.failures_by_user[username])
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
        if username in self.failures_by_user:
            raise RuntimeError(self.failures_by_user[username])
        return "https://nitter.test", self.tweets_by_user.get(username, [])[:limit], 0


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
    async def attach_translations(self, tweets, target):
        for tweet in tweets:
            tweet.translation = "translated"


class _RecordingTranslator(_Translator):
    def __init__(self, events):
        self.events = events

    async def attach_translations(self, tweets, target):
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


class SchedulerDeliveryTest(unittest.IsolatedAsyncioTestCase):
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

    async def test_stop_consumes_exception_from_completed_task(self):
        scheduler = self._create_scheduler({})

        async def fail_task():
            raise RuntimeError("completed task failed")

        task = asyncio.create_task(fail_task())
        await asyncio.sleep(0)
        self.assertTrue(task.done())
        scheduler._task = task

        with (
            patch.object(scheduler.storage, "close") as close_mock,
            patch.object(scheduler_module.logger, "warning") as warning_mock,
        ):
            await scheduler.stop()

        self.assertIsNone(scheduler._task)
        close_mock.assert_called_once_with()
        self.assertTrue(
            any(
                "completed task failed" in str(call.args[0])
                for call in warning_mock.call_args_list
            )
        )

    async def asyncTearDown(self):
        for scheduler in self.schedulers:
            scheduler.storage.close()
        self.storage_patch.stop()
        self.temp_dir.cleanup()

    def test_sender_parses_string_media_switches_as_booleans(self):
        sender = TweetSender(
            {
                "send_image_attachments": "false",
                "send_video_attachments": "false",
            }
        )

        self.assertFalse(sender.send_image_attachments)
        self.assertFalse(sender.send_video_attachments)

    async def test_forward_chunks_include_batch_summary_only_once(self):
        sender = TweetSender({})
        tweets = [self._make_tweet("NASA", str(status_id)) for status_id in range(9)]
        calls = []

        async def fake_send_chunk(
            context,
            umo,
            username,
            instance,
            chunk,
            group_label="",
            header_text="",
            batch_summary="",
            tweet_start_index=1,
            media_only=False,
            **kwargs,
        ):
            del context, umo, username, instance, media_only, kwargs
            calls.append(
                (
                    len(chunk),
                    group_label,
                    header_text,
                    batch_summary,
                    tweet_start_index,
                )
            )
            return SendOutcome(success=True)

        sender._send_forward_chunk_to_umo = fake_send_chunk

        outcome = await sender._send_forward_chunks_to_umo(
            object(),
            "telegram:GroupMessage:1",
            "NASA",
            "https://nitter.test",
            tweets,
            group_label="默认分组",
            header_text="检查摘要",
            batch_summary="批次概括",
        )

        self.assertTrue(outcome.success)
        self.assertEqual(
            calls,
            [
                (8, "默认分组", "检查摘要", "批次概括", 1),
                (1, "", "", "", 9),
            ],
        )

    async def test_forward_split_failure_reports_delivered_status_ids(self):
        sender = TweetSender.__new__(TweetSender)
        sender.FORWARD_SPLIT_MIN_TWEETS = 1
        sender.renderer = types.SimpleNamespace(
            build_nodes_for_uin=lambda *args, **kwargs: "nodes",
            format_plain=lambda *args, **kwargs: "plain",
        )
        tweets = [self._make_tweet("NASA", str(status_id)) for status_id in range(4)]
        reject_error = "retcode=1200 res_id failed"
        attempts = iter(
            [
                SendAttempt(
                    success=False,
                    retryable=True,
                    error=reject_error,
                )
            ]
        )

        async def send_context_message(*args, **kwargs):
            del args, kwargs
            return next(attempts)

        nested_calls = []

        async def send_nested_part(
            context,
            umo,
            username,
            instance,
            part,
            **kwargs,
        ):
            del context, umo, username, instance, kwargs
            nested_calls.append([tweet.status_id for tweet in part])
            if len(nested_calls) == 1:
                return SendOutcome(success=True)
            return SendOutcome(
                success=False,
                error="right split failed",
                delivery_status="partial_failed",
                delivery_error="right split failed",
                delivered_status_ids=("2",),
            )

        direct_calls = []

        async def fail_direct(*args, **kwargs):
            del kwargs
            direct_calls.append([tweet.status_id for tweet in args[4]])
            return SendOutcome(
                success=False,
                error="direct fallback failed",
                delivery_status="partial_failed",
                delivery_error="direct fallback failed",
                delivered_status_ids=("3",),
            )

        sender._send_context_message = send_context_message
        sender._send_forward_chunk_to_umo = send_nested_part
        sender._send_direct_to_umo = fail_direct

        outcome = await TweetSender._send_forward_chunk_to_umo(
            sender,
            object(),
            "aiocqhttp:GroupMessage:1",
            "NASA",
            "https://nitter.test",
            tweets,
        )

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.delivery_status, "partial_failed")
        self.assertEqual(outcome.delivered_status_ids, ("0", "1", "2", "3"))
        self.assertEqual(nested_calls, [["0", "1"], ["2", "3"]])
        self.assertEqual(direct_calls, [["3"]])

    async def test_forward_chunks_preserve_partial_delivery_ids_on_failure(self):
        sender = TweetSender.__new__(TweetSender)
        sender.FORWARD_TWEET_CHUNK_SIZE = 2
        tweets = [self._make_tweet("NASA", str(status_id)) for status_id in range(4)]
        calls = []

        async def send_chunk(
            context,
            umo,
            username,
            instance,
            chunk,
            **kwargs,
        ):
            del context, umo, username, instance, kwargs
            calls.append([tweet.status_id for tweet in chunk])
            if len(calls) == 1:
                return SendOutcome(success=True)
            return SendOutcome(
                success=False,
                error="second chunk failed",
                delivery_status="partial_failed",
                delivery_error="second chunk failed",
                delivered_status_ids=("2",),
            )

        sender._send_forward_chunk_to_umo = send_chunk

        outcome = await sender._send_forward_chunks_to_umo(
            object(),
            "aiocqhttp:GroupMessage:1",
            "NASA",
            "https://nitter.test",
            tweets,
        )

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.delivery_status, "partial_failed")
        self.assertEqual(outcome.delivery_error, "second chunk failed")
        self.assertEqual(outcome.delivered_status_ids, ("0", "1", "2"))
        self.assertEqual(calls, [["0", "1"], ["2", "3"]])

    def _create_scheduler(
        self,
        config,
        *,
        nitter=None,
        media=None,
        sender=None,
        translator=None,
    ):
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

    def _make_tweet(self, username, status_id):
        return TweetItem(
            text=f"tweet {status_id}",
            link=f"https://x.com/{username}/status/{status_id}",
            published="",
        )

    async def test_sensitive_filter_is_group_scoped_before_preparation_and_quota(self):
        for group_type, subscriptions, source in (
            ("blogger", {"watch_users": ["NASA"]}, "NASA"),
            ("tag", {"watch_queries": ["#space"]}, "q:#space"),
            ("list", {"watch_lists": ["12345"]}, "list:12345"),
        ):
            with self.subTest(group_type=group_type):
                groups = [
                    {
                        "group_id": f"{group_type}_{mode}",
                        "group_type": group_type,
                        "filter_sensitive_enabled": enabled,
                        "max_tweets_per_check": 2 if enabled else 0,
                        "push_targets": ["telegram:FriendMessage:1"],
                        **subscriptions,
                    }
                    for mode, enabled in (("filtered", True), ("all", False))
                ]
                events = []
                scheduler = self._create_scheduler(
                    {
                        "tweet_groups": groups,
                        "send_user_interval": 0,
                        "send_target_interval": 0,
                    },
                    media=_RecordingMedia(events),
                    translator=_RecordingTranslator(events),
                )
                fetched = UserFetchResult(
                    index=0,
                    username=source,
                    instance="https://test.example",
                    tweets=[self._make_tweet("NASA", "100")],
                    scanned_status_ids=["100"],
                    anchor_status_ids=["100"],
                )
                with patch.object(
                    scheduler,
                    "_fetch_group_users",
                    new=AsyncMock(return_value=[fetched]),
                ):
                    for group in groups:
                        await scheduler.run_check(group_name=group["group_id"])
                    sensitive = self._make_tweet("NASA", "103")
                    sensitive.possibly_sensitive = True
                    ordinary = self._make_tweet("NASA", "102")
                    ordinary.possibly_sensitive = False
                    unknown = self._make_tweet("NASA", "101")
                    fetched.tweets = [sensitive, ordinary, unknown]
                    fetched.scanned_status_ids = ["103", "102", "101", "100"]
                    fetched.anchor_status_ids = fetched.scanned_status_ids
                    result = await scheduler.run_check(group_name=groups[0]["group_id"])
                    self.assertEqual(
                        [sid for call in scheduler.sender.sent for sid in call[3]],
                        ["102", "101"],
                    )
                    self.assertEqual(result.sensitive_filtered, 1)
                    self.assertEqual(result.selected_tweet_count, 2)
                    self.assertEqual(result.limit_skipped_count, 0)
                    for sid in ("102", "101"):
                        self.assertIn(f"translate:{sid}", events)
                        self.assertIn(f"media:{sid}", events)
                    self.assertFalse(any("103" in event for event in events))
                    self.assertIn("filtered_sensitive=1", result.format_log_summary())
                    self.assertIn(
                        "过滤敏感推文 1 条", result.format_structured_task_log()
                    )
                    self.assertIn("敏感推文过滤: 1 条", result.format_message())
                    filtered_sends = len(scheduler.sender.sent)
                    unfiltered = await scheduler.run_check(
                        group_name=groups[1]["group_id"]
                    )
                    self.assertEqual(
                        [
                            sid
                            for call in scheduler.sender.sent[filtered_sends:]
                            for sid in call[3]
                        ],
                        ["103", "102", "101"],
                    )
                    self.assertEqual(unfiltered.sensitive_filtered, 0)
                    history = await scheduler.storage.get_push_history(
                        groups[1]["group_id"]
                    )
                    self.assertIs(
                        next(
                            row.tweet for row in history if row.status_id == "103"
                        ).possibly_sensitive,
                        True,
                    )
                    previous_sends = len(scheduler.sender.sent)
                    again = await scheduler.run_check(group_name=groups[0]["group_id"])
                    self.assertEqual(len(scheduler.sender.sent), previous_sends)
                    self.assertEqual(again.sensitive_filtered, 0)

    async def test_sensitive_filter_uses_marker_from_any_source_in_the_group(self):
        nitter = _MultiUserNitter(
            {
                username: [self._make_tweet(username, "100")]
                for username in ("NASA", "SpaceX")
            }
        )
        scheduler = self._create_scheduler(
            {
                "send_user_interval": 0,
                "tweet_groups": [
                    {
                        "group_id": "shared",
                        "watch_users": ["NASA", "SpaceX"],
                        "filter_reposts_enabled": False,
                        "filter_sensitive_enabled": True,
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
            },
            nitter=nitter,
        )
        await scheduler.run_check(group_name="shared")
        known = self._make_tweet("NASA", "103")
        known.possibly_sensitive = True
        nitter.tweets_by_user["NASA"] = [
            self._make_tweet("NASA", "103"),
            self._make_tweet("NASA", "102"),
        ]
        nitter.tweets_by_user["SpaceX"] = [known]
        result = await scheduler.run_check(group_name="shared")
        self.assertEqual(result.sensitive_filtered, 1)
        self.assertEqual(scheduler.sender.sent[-1][3], ["102"])
        self.assertEqual(result.filtered_empty_users, ["SpaceX"])
        seen = await scheduler._get_seen_map("shared")
        self.assertIn("103", seen["NASA"])
        self.assertIn("103", seen["SpaceX"])

    async def test_sensitive_filter_finishes_persisted_retry_and_advances_watermark(
        self,
    ):
        sensitive = self._make_tweet("NASA", "110")
        sensitive.possibly_sensitive = True
        old_retry = self._make_tweet("NASA", "109")
        old_retry.possibly_sensitive = True
        config = {
            "basic": {"fetch_backend": "nitter"},
            "tweet_groups": [
                {
                    "group_id": "sensitive",
                    "watch_users": ["NASA"],
                    "filter_sensitive_enabled": True,
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [self._make_tweet("NASA", "100")],
                        "scanned_status_ids": ["100"],
                    },
                    {
                        "tweets": [sensitive, self._make_tweet("NASA", "109")],
                        "scanned_status_ids": ["110", "109", "100"],
                    },
                    {
                        "tweets": [self._make_tweet("NASA", "111")],
                        "scanned_status_ids": ["111", "110"],
                    },
                ]
            }
        )
        scheduler = self._create_scheduler(config, nitter=nitter)
        await scheduler.run_check(group_name="sensitive")
        await scheduler.storage.record_prepare_retry(
            "sensitive",
            "NASA",
            old_retry,
            "https://test.example",
            ["telegram:FriendMessage:1"],
            "temporary preparation failure",
            3,
        )
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter)
        result = await restored.run_check(group_name="sensitive")
        self.assertEqual(result.sensitive_filtered, 2)
        self.assertEqual(result.filtered_empty_users, ["NASA"])
        self.assertEqual(result.source_statuses["NASA"], SourceStatus.FILTERED_EMPTY)
        self.assertEqual(await restored.storage.get_prepare_retries("sensitive"), {})
        self.assertEqual(
            await restored.storage.get_group_scan_watermarks("sensitive"),
            {"NASA": ["110", "109", "100"]},
        )
        self.assertEqual(restored.media.attached, 0)
        self.assertEqual(restored.sender.sent, [])
        self.assertEqual(await restored.storage.get_push_history("sensitive"), [])
        snapshot = await restored.push_control_snapshot()
        self.assertEqual(snapshot["groups"]["sensitive"]["sensitive_filtered"], 2)
        await restored.run_check(group_name="sensitive")
        self.assertEqual(restored.sender.sent[-1][3], ["111"])

    async def test_sensitive_filter_keeps_allowed_preparation_failure_retryable(self):
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "100")]})
        scheduler = self._create_scheduler(
            {
                "tweet_groups": [
                    {
                        "group_id": "sensitive",
                        "watch_users": ["NASA"],
                        "filter_sensitive_enabled": True,
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ]
            },
            nitter=nitter,
        )
        await scheduler.run_check(group_name="sensitive")
        sensitive = self._make_tweet("NASA", "103")
        sensitive.possibly_sensitive = True
        nitter.tweets_by_user["NASA"][:0] = [sensitive, self._make_tweet("NASA", "102")]
        with patch.object(
            scheduler.media,
            "attach_media",
            side_effect=RuntimeError("temporary preparation failure"),
        ):
            result = await scheduler.run_check(group_name="sensitive")
        self.assertEqual(result.sensitive_filtered, 1)
        seen = (await scheduler._get_seen_map("sensitive"))["NASA"]
        self.assertIn("103", seen)
        self.assertNotIn("102", seen)
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("sensitive"),
            {"NASA": ["100"]},
        )
        self.assertEqual(scheduler.sender.sent, [])
        await scheduler.run_check(group_name="sensitive")
        self.assertEqual(scheduler.sender.sent[-1][3], ["102"])

    async def test_restart_preserves_receipts_and_only_recovers_submitted_chunks(self):
        class ProcessExit(BaseException):
            pass

        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
            "send_batch_summary_enabled": False,
        }
        sender = TweetSender(config)
        sender.FORWARD_TWEET_CHUNK_SIZE = 1
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        submitted = []

        async def submit(*args):
            submitted.append(platform_tweet_ids.get()[0])
            if len(submitted) == 2:
                raise ProcessExit()
            return True

        scheduler.context = types.SimpleNamespace(
            send_message=AsyncMock(side_effect=submit)
        )
        await scheduler.run_check()
        new_ids = ("104", "103", "102")
        nitter.tweets_by_user["NASA"][:0] = [
            self._make_tweet("NASA", sid) for sid in new_ids
        ]
        with self.assertRaises(ProcessExit):
            await scheduler.run_check()
        first, pending = submitted
        untouched = next(sid for sid in new_ids if sid not in submitted)
        sqlite = scheduler.storage.sqlite
        self.assertIsNotNone(sqlite)
        self.assertCountEqual(
            [
                tuple(row)
                for row in sqlite.conn.execute(
                    "SELECT status_id, state FROM schedule_delivery"
                )
            ],
            [(first, "success"), (pending, "sending"), (untouched, "prepared")],
        )
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter, sender=sender)
        restored.context = types.SimpleNamespace(
            send_message=AsyncMock(return_value=True)
        )
        self.assertTrue(await restored._ensure_storage_ready())
        rows = await restored.storage.get_push_history("default")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [(first, "success"), (pending, "uncertain")],
        )
        await restored.run_check()
        self.assertEqual(restored.context.send_message.await_count, 1)
        rows = await restored.storage.get_push_history("default")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [(first, "success"), (pending, "uncertain"), (untouched, "success")],
        )

    async def test_plain_fallback_keeps_partial_failure_in_scheduled_and_replay_history(
        self,
    ):
        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
            "forward_reject_plain_fallback_enabled": True,
            "send_batch_summary_enabled": False,
        }
        sender = TweetSender(config)
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        scheduler.context = types.SimpleNamespace(send_message=AsyncMock())
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        rejection = RuntimeError("ActionFailed: retcode=1200 res_id failed")
        scheduler.context.send_message.side_effect = [rejection, True, rejection, True]
        await scheduler.run_check()
        rows = await scheduler.storage.get_push_history("default")
        self.assertEqual(len(rows), 1)
        result = await scheduler.replay_push_history_batch([rows[0].id])
        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        rows = await scheduler.storage.get_push_history("default")
        self.assertCountEqual(
            [(row.source, row.delivery_status, row.delivery_error) for row in rows],
            [
                (source, "partial_failed", str(rejection))
                for source in ("scheduled", "replay")
            ],
        )

    async def test_cancel_during_submission_record_does_not_call_platform(self):
        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
            "send_batch_summary_enabled": False,
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(
            config, nitter=nitter, sender=TweetSender(config)
        )
        scheduler.context = types.SimpleNamespace(
            send_message=AsyncMock(return_value=True)
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        begin = SQLiteStorage.begin_schedule_delivery

        def delayed_begin(sqlite, group_id, target, items, submitted=True):
            if submitted:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(3):
                    raise TimeoutError("submission record remained blocked")
            begin(sqlite, group_id, target, items, submitted)

        with patch.object(SQLiteStorage, "begin_schedule_delivery", delayed_begin):
            task = asyncio.create_task(scheduler.run_check())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                task.cancel()
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        scheduler.context.send_message.assert_not_awaited()
        self.assertEqual(await scheduler.storage.get_push_history("default"), [])
        self.assertEqual(
            await scheduler.storage.get_schedule_deliveries("default", target, ["102"]),
            set(),
        )
        await scheduler.run_check()
        scheduler.context.send_message.assert_awaited_once()

    async def test_replay_exception_records_only_submitted_or_completed_chunks(self):
        from scheduler.models import PendingTweetBatch

        target = "aiocqhttp:GroupMessage:1"
        config = {"merge_tweet_threshold": 1}
        for stage in ("render", "submission"):
            with self.subTest(stage=stage):
                sender = TweetSender(config)
                sender.FORWARD_TWEET_CHUNK_SIZE = 1
                sender._delivery_adapter_for_umo = Mock(
                    return_value=types.SimpleNamespace(supports_merged_forward=True)
                )
                sender.renderer = Mock(wraps=sender.renderer)
                sender.renderer.build_merged_nodes_for_uin.side_effect = [
                    Mock(),
                    RuntimeError("render failed") if stage == "render" else Mock(),
                ]
                calls = []

                async def send_context_message(*args):
                    await before_platform_send()
                    calls.append(platform_tweet_ids.get())
                    if len(calls) == 2:
                        raise RuntimeError("submission failed")
                    return SendAttempt(success=True)

                sender._send_context_message = AsyncMock(
                    side_effect=send_context_message
                )
                scheduler = self._create_scheduler(config, sender=sender)
                tweets = [
                    self._make_tweet("NASA", sid) for sid in ("101", "102", "103")
                ]
                outcome = await scheduler._send_replay_to_umo(
                    target,
                    [
                        PendingTweetBatch(
                            username="NASA",
                            instance="",
                            tweets=tweets,
                            fetched_ids=[],
                            seen_ids=[],
                        )
                    ],
                    group_id=stage,
                    group_label="",
                    omit_status_url=True,
                    hide_original_when_translated=False,
                )
                expected = [("101", "success")]
                if stage == "submission":
                    expected.append(("102", "failed"))
                self.assertFalse(outcome.success)
                self.assertCountEqual(
                    outcome.attempted_status_ids, [sid for sid, _ in expected]
                )
                self.assertEqual(
                    sender._send_context_message.await_count, len(expected)
                )
                rows = await scheduler.storage.get_push_history(stage)
                self.assertCountEqual(
                    [(row.status_id, row.delivery_status) for row in rows], expected
                )

    async def test_pause_cancels_media_and_survives_scheduler_restart(self):
        target = "telegram:FriendMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "send_target_interval": 0,
            "send_user_interval": 0,
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        media = _BlockingMedia("101", expected_attached=1)
        sender = _Sender()
        scheduler = self._create_scheduler(
            config, nitter=nitter, media=media, sender=sender
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        media.block_status_id = "102"
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(media.all_attached.wait(), 3)
        await asyncio.wait_for(scheduler.set_push_paused("", True), 3)
        result = await asyncio.wait_for(checking, 3)
        self.assertEqual(result.skipped_reason, "push_paused")
        self.assertEqual(media.cleaned_ids, ["102"])
        self.assertEqual(sender.sent, [])
        scheduler.storage.close()

        restored = self._create_scheduler(config, nitter=nitter, sender=sender)
        self.assertEqual((await restored.run_check()).skipped_reason, "push_paused")
        await restored.set_push_paused("", False)
        resumed = await restored.run_check()
        self.assertIn("NASA", resumed.baseline_rebuilt_users)
        self.assertEqual(sender.sent, [])
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "103"))
        await restored.run_check()
        self.assertEqual([item[3] for item in sender.sent], [["103"]])

    async def test_pause_coincident_with_media_completion_cleans_without_sending(self):
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        media = _BlockingMedia("", expected_attached=1)
        sender = _Sender()
        scheduler = self._create_scheduler(
            config, nitter=nitter, media=media, sender=sender
        )
        await scheduler.run_check()
        seen_before = await scheduler.storage.get_seen_ids("default", "NASA")
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))

        original_prepare = scheduler._prepare_immediate_batch
        prepared_ids = []

        async def prepare_and_pause(batch, target):
            prepared = await original_prepare(batch, target)
            prepared_ids.extend(tweet.status_id for tweet in prepared.batch.tweets)
            await scheduler.set_push_paused("", True)
            return prepared

        with patch.object(scheduler, "_prepare_immediate_batch", prepare_and_pause):
            result = await asyncio.wait_for(scheduler.run_check(), 3)

        self.assertEqual(prepared_ids, ["102"])
        self.assertEqual(result.skipped_reason, "push_paused")
        self.assertEqual(result.platform_submissions, 0)
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("default", "NASA"), seen_before
        )
        self.assertEqual(media.cleaned_ids, ["102"])

    async def test_pause_write_failure_leaves_active_check_running(self):
        target = "telegram:FriendMessage:1"
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        media = _BlockingMedia("102", expected_attached=1)
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        checking = asyncio.create_task(scheduler.run_check())
        try:
            await asyncio.wait_for(media.all_attached.wait(), 3)
            with patch.object(
                scheduler.storage, "set_push_pause", side_effect=OSError("disk full")
            ):
                for scope in ("", "default"):
                    with (
                        self.subTest(scope=scope),
                        self.assertRaisesRegex(OSError, "disk full"),
                    ):
                        await scheduler.set_push_paused(scope, True)
            snapshot = await scheduler.push_control_snapshot()
            self.assertFalse(snapshot["paused"])
            self.assertFalse(snapshot["groups"]["default"]["paused"])
            self.assertEqual(snapshot["active"]["stage"], "prepare")
            self.assertEqual(await scheduler.storage.get_push_pauses(), (False, set()))
        finally:
            media.release.set()
            result = await asyncio.wait_for(checking, 3)

        self.assertFalse(result.skipped_reason)
        self.assertEqual([item[3] for item in sender.sent], [["102"]])

    async def test_global_switch_stops_next_target_and_reenable_skips_backlog(self):
        first = "telegram:FriendMessage:1"
        second = "telegram:FriendMessage:2"
        entered = asyncio.Event()
        release = asyncio.Event()

        class BlockingSender(_Sender):
            async def send_to_umo_with_outcome(self, context, umo, *args, **kwargs):
                if umo == first and not entered.is_set():
                    entered.set()
                    await release.wait()
                return await super().send_to_umo_with_outcome(
                    context, umo, *args, **kwargs
                )

        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [first, second],
                }
            ],
            "send_target_interval": 0,
            "send_user_interval": 0,
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        sender = BlockingSender()
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(entered.wait(), 3)
        config["schedule_enabled"] = False
        await scheduler._sync_push_switch()
        release.set()
        await asyncio.wait_for(checking, 3)
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent], [(first, ["102"])]
        )
        rows = await scheduler.storage.get_push_history(group_id="global")
        self.assertEqual(
            [(row.target_umo, row.delivery_status) for row in rows],
            [(first, "success")],
        )
        config["schedule_enabled"] = True
        rebuilt = await scheduler.run_check()
        self.assertIn("NASA", rebuilt.baseline_rebuilt_users)
        self.assertEqual(len(sender.sent), 1)
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "103"))
        await scheduler.run_check()
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent[1:]],
            [(first, ["103"]), (second, ["103"])],
        )

    async def test_global_switch_recovers_after_failed_off_sync(self):
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter)
        await scheduler.run_check()
        config["schedule_enabled"] = False
        with patch.object(
            scheduler.storage, "sync_push_switch", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                await scheduler._sync_push_switch()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        config["schedule_enabled"] = True
        recovered = await scheduler.run_check()
        self.assertIn("NASA", recovered.baseline_rebuilt_users)
        self.assertEqual(scheduler.sender.sent, [])
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "103"))
        await scheduler.run_check()
        self.assertEqual([item[3] for item in scheduler.sender.sent], [["103"]])

    async def test_cancel_during_merge_keeps_only_delivered_ids_from_partial_chunk(
        self,
    ):
        target = "aiocqhttp:GroupMessage:1"
        next_chunk = asyncio.Event()

        class ChunkedSender(_Sender):
            def __init__(self):
                super().__init__(merge_targets={target})
                self.submitted = []

            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                ids = [tweet.status_id for _, _, tweets in batches for tweet in tweets]
                if not self.submitted:

                    async def partial():
                        await before_platform_send()
                        self.submitted.extend(ids[:2])
                        return SendOutcome(
                            success=False,
                            delivery_status="partial_failed",
                            delivered_status_ids=(ids[0],),
                        )

                    await send_chunk_with_receipts(tuple(ids[:2]), partial)
                    ids = ids[2:]
                for sid in ids:
                    if len(self.submitted) == 2 and not next_chunk.is_set():
                        next_chunk.set()
                        await asyncio.Event().wait()

                    async def submit():
                        await before_platform_send()
                        self.submitted.append(sid)
                        return SendOutcome(success=True)

                    await send_chunk_with_receipts((sid,), submit)
                return SendOutcome(success=True, mode="full_forward")

        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        sender = ChunkedSender()
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            self._make_tweet("NASA", sid) for sid in ("104", "103", "102")
        ]
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(next_chunk.wait(), 3)
        checking.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await checking
        history = await scheduler.storage.get_push_history("global")
        self.assertEqual(
            [(row.status_id, row.delivery_status) for row in history],
            [
                (sender.submitted[0], "partial_failed"),
            ],
        )
        self.assertEqual(len(sender.submitted), 2)
        await scheduler.run_check()
        self.assertCountEqual(sender.submitted, ["102", "103", "104"])

    async def test_pause_during_merge_stops_next_chunk_and_next_target(self):
        targets = ["aiocqhttp:GroupMessage:1", "aiocqhttp:GroupMessage:2"]
        submitted = []
        first_request = asyncio.Event()
        release = asyncio.Event()

        class ChunkedSender(_Sender):
            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                for _, _, tweets in batches:
                    for tweet in tweets:

                        async def submit():
                            await before_platform_send()
                            submitted.append((umo, tweet.status_id))
                            first_request.set()
                            await release.wait()
                            return SendOutcome(success=True)

                        await send_chunk_with_receipts((tweet.status_id,), submit)
                return SendOutcome(success=True, mode="full_forward")

        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": targets,
                    }
                ],
                "merge_tweet_threshold": 1,
            },
            nitter=nitter,
            sender=ChunkedSender(merge_targets=set(targets)),
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            self._make_tweet("NASA", sid) for sid in ("103", "102")
        ]
        checking = asyncio.create_task(scheduler.run_check())
        await asyncio.wait_for(first_request.wait(), 3)
        cursor = log_buffer.next_seq() - 1
        await asyncio.wait_for(scheduler.set_push_paused("", True), 3)
        self.assertFalse(checking.done())
        release.set()
        result = await asyncio.wait_for(checking, 3)
        self.assertEqual(result.skipped_reason, "push_paused")
        logs = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn("推文检查中止", logs)
        self.assertIn("停止阶段: 发送，已提交平台请求 1 次", logs)
        self.assertIn("已记录投递: 成功 1 条", logs)
        self.assertIn("入选 2", logs)
        self.assertNotIn("无新推文", logs)
        self.assertIn("本批未提交 1 条", logs)
        self.assertNotIn("推文检查任务完成", logs)
        self.assertEqual(len(submitted), 1)
        history = await scheduler.storage.get_push_history("global")
        self.assertEqual(
            [(row.target_umo, row.status_id, row.delivery_status) for row in history],
            [
                (*submitted[0], "success"),
            ],
        )
        await scheduler.set_push_paused("", False)
        await scheduler.run_check()
        self.assertEqual(len(submitted), 1)

    async def test_merge_keeps_confirmed_chunk_and_records_uncertain_plain_fallback(
        self,
    ):
        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
            "forward_reject_plain_fallback_enabled": True,
        }
        sender = TweetSender(config)
        sender.FORWARD_SPLIT_MIN_TWEETS = 1
        send_message = AsyncMock(
            side_effect=[
                RuntimeError("ActionFailed: retcode=1200 res_id failed"),
                True,
                RuntimeError("ActionFailed: retcode=1200 res_id failed"),
                RuntimeError("plain send rejected"),
                TimeoutError("plain fallback timed out"),
            ]
        )
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        scheduler.context = types.SimpleNamespace(send_message=send_message)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            self._make_tweet("NASA", sid) for sid in ("103", "102")
        ]
        await scheduler.run_check()
        self.assertEqual(send_message.await_count, 5)
        fallback_chain = send_message.await_args.args[1]
        self.assertIsInstance(fallback_chain.chain[0], Plain)
        self.assertIn("tweet 102", fallback_chain.chain[0].text)
        self.assertNotIn("tweet 103", fallback_chain.chain[0].text)
        rows = await scheduler.storage.get_push_history("global")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [("103", "success"), ("102", "uncertain")],
        )
        await scheduler.run_check()
        self.assertEqual(send_message.await_count, 5)

    async def test_cancel_during_resubmission_keeps_other_split_receipts(self):
        target = "aiocqhttp:GroupMessage:1"
        fallback_submitted = asyncio.Event()

        class InterruptedFallbackSender(_Sender):
            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                async def success():
                    await before_platform_send()
                    return SendOutcome(success=True)

                async def failure():
                    await before_platform_send()
                    return SendOutcome(success=False, delivery_status="failed")

                async def fallback():
                    await before_platform_send()
                    fallback_submitted.set()
                    await asyncio.Event().wait()

                await send_chunk_with_receipts(("104",), success)
                await send_chunk_with_receipts(("103", "102"), failure)
                await send_chunk_with_receipts(("102",), fallback)

        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "merge_tweet_threshold": 1,
            },
            nitter=nitter,
            sender=InterruptedFallbackSender(merge_targets={target}),
        )
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"][:0] = [
            self._make_tweet("NASA", sid) for sid in ("104", "103", "102")
        ]
        checking = asyncio.create_task(scheduler.run_check())
        try:
            await asyncio.wait_for(fallback_submitted.wait(), 3)
        finally:
            checking.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await checking

        rows = await scheduler.storage.get_push_history("global")
        self.assertCountEqual(
            [(row.status_id, row.delivery_status) for row in rows],
            [("104", "success"), ("103", "failed"), ("102", "uncertain")],
        )

    async def test_receipt_write_failure_is_reconciled_before_dispatch_to_next_target(
        self,
    ):
        class BoundarySender(_Sender):
            async def send_to_umo_with_outcome(self, *args, **kwargs):
                await before_platform_send()
                return await super().send_to_umo_with_outcome(*args, **kwargs)

        first = "telegram:FriendMessage:1"
        second = "telegram:FriendMessage:2"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [first, second],
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        sender = BoundarySender()
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        cursor = log_buffer.next_seq() - 1
        with patch.object(
            scheduler.storage,
            "settle_schedule_delivery",
            side_effect=OSError(
                "disk full token=synthetic-secret https://private.example.test/storage"
            ),
        ):
            stopped = await scheduler.run_check()
        self.assertEqual(stopped.skipped_reason, "push_storage_failed")
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent], [(first, ["102"])]
        )
        self.assertEqual(await scheduler.storage.get_push_history("global"), [])
        await scheduler.run_check()
        logs = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn(
            f"保存投递结果失败: group={stopped.group_id}, source=@NASA, error=disk full",
            logs,
        )
        self.assertIn(f"group={stopped.group_id}，投递待核实 1 条", logs)
        self.assertNotIn("synthetic-secret", logs)
        self.assertNotIn("private.example.test", logs)
        self.assertEqual(
            [(item[0], item[3]) for item in sender.sent],
            [(first, ["102"]), (second, ["102"])],
        )
        history = await scheduler.storage.get_push_history("global")
        self.assertCountEqual(
            [(row.target_umo, row.delivery_status) for row in history],
            [
                (first, "uncertain"),
                (second, "success"),
            ],
        )

    async def test_long_source_interruption_rebuilds_before_media(self):
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        scheduler = self._create_scheduler(config, nitter=nitter)
        await scheduler.run_check()
        await scheduler.storage.record_source_success(
            "global", "NASA", int(time.time()) - 72 * 3600
        )
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter)
        result = await restored.run_check()
        self.assertIn("NASA", result.baseline_rebuilt_users)
        self.assertEqual(result.recovery_observed, 2)
        self.assertEqual(result.historical_skipped, 0)
        self.assertIn(
            "恢复扫描: 共观察到 2 条推文", result.format_structured_task_log()
        )
        self.assertIn("恢复检查，已重建基线: @NASA", result.format_message())
        self.assertNotIn("扫描未完整", result.format_message())
        stats = (await restored.push_control_snapshot())["groups"][result.group_id]
        self.assertEqual(stats["recovery_observed"], 2)
        self.assertEqual(stats["historical_skipped"], 0)
        self.assertEqual(stats["limit_skipped"], 0)
        self.assertEqual(restored.media.attached, 0)
        self.assertEqual(restored.sender.sent, [])

    async def test_short_reload_keeps_incremental_progress_and_reenable_resets_it(self):
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        first = self._create_scheduler(config, nitter=nitter)
        await first.run_check()
        first.storage.close()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        reloaded = self._create_scheduler(config, nitter=nitter)
        await reloaded.run_check()
        self.assertEqual([item[3] for item in reloaded.sender.sent], [["102"]])
        reloaded.storage.close()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "103"))
        enabled = self._create_scheduler(config, nitter=nitter)
        enabled._plugin_reenabled = True
        rebuilt = await enabled.run_check()
        self.assertIn("NASA", rebuilt.baseline_rebuilt_users)
        self.assertEqual(enabled.sender.sent, [])

    async def test_recovery_keeps_non_anchor_reposts_from_the_full_observed_page(self):
        backlog = [self._make_tweet("NASA", str(sid)) for sid in range(131, 100, -1)]
        for tweet in backlog:
            tweet.is_retweet = True
        old_outside_watermark = backlog[-1]

        def scan(tweets):
            return {
                "tweets": tweets,
                "scanned_status_ids": [tweet.status_id for tweet in tweets],
            }

        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                        "filter_reposts_enabled": False,
                    }
                ],
            },
            nitter=_SchedulerNitter(
                {
                    "NASA": [
                        scan([self._make_tweet("NASA", "100")]),
                        scan(backlog),
                        scan(
                            [
                                self._make_tweet("NASA", "132"),
                                old_outside_watermark,
                                *backlog[:-1],
                            ]
                        ),
                    ]
                }
            ),
        )
        await scheduler.run_check()
        await scheduler.set_push_paused("", True)
        await scheduler.set_push_paused("", False)
        result = await scheduler.run_check()
        self.assertEqual(result.recovery_observed, len(backlog))
        group_id = result.group_id
        self.assertIn(
            old_outside_watermark.status_id,
            await scheduler.storage.get_seen_ids(group_id, "NASA"),
        )
        await scheduler.storage.add_seen_ids(
            group_id, "NASA", [str(sid) for sid in range(200, 550)]
        )
        self.assertNotIn(
            old_outside_watermark.status_id,
            await scheduler.storage.get_seen_ids(group_id, "NASA"),
        )
        self.assertFalse(
            await scheduler.storage.get_source_recovery_ids(
                group_id, "ESA", [old_outside_watermark.status_id]
            )
        )
        await scheduler.run_check()
        self.assertEqual([item[3] for item in scheduler.sender.sent], [["132"]])

    async def test_durable_seen_prevents_evicted_status_from_resending(self):
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "100")]})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
            },
            nitter=nitter,
        )
        await scheduler.run_check()
        await scheduler.storage.add_seen_ids("global", "NASA", ["1"], handled=True)
        await scheduler.storage.add_seen_ids(
            "global", "NASA", [str(i) for i in range(200, 600)], handled=True
        )
        self.assertNotIn("1", await scheduler.storage.get_seen_ids("global", "NASA"))
        nitter.tweets_by_user["NASA"] = [
            self._make_tweet("NASA", "1"),
            self._make_tweet("NASA", "600"),
            self._make_tweet("NASA", "100"),
        ]
        await scheduler.run_check()
        self.assertEqual([item[3] for item in scheduler.sender.sent], [["600"]])

    async def test_preparation_retries_survive_restart_and_missing_feed_item(self):
        config = {
            "schedule_enabled": True,
            "send_image_attachments": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "name": "默认分组",
                    "watch_users": ["NASA"],
                    "push_targets": ["telegram:FriendMessage:1"],
                    "media_only_enabled": True,
                }
            ],
        }
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "101")]})
        media = _StatusMedia({"102": ("transient_failure", None)})
        scheduler = self._create_scheduler(config, nitter=nitter, media=media)
        await scheduler.run_check()
        nitter.tweets_by_user["NASA"].insert(0, self._make_tweet("NASA", "102"))
        tweet = nitter.tweets_by_user["NASA"][0]
        media_url = "https://example.test/media.jpg"
        candidate = XdownMediaCandidate("image", media_url, label="original")
        tweet.media = [TweetMedia("image", media_url, path=Path("temporary.jpg"))]
        tweet.media_candidates = [candidate]
        original_prepare = media.attach_media_with_results

        async def fail_preparation(tweets, *, apply_media_limit=False):
            await original_prepare(tweets, apply_media_limit=apply_media_limit)
            tweets[0].media.clear()
            tweets[0].media_candidates.clear()
            raise OSError("temporary media timeout")

        cursor = log_buffer.next_seq() - 1
        with patch.object(
            media, "attach_media_with_results", side_effect=fail_preparation
        ):
            result = await scheduler.run_check()
        self.assertEqual(result.media_only_retrying, 1)
        self.assertFalse(result.failed_users)
        debug = "\n".join(
            line
            for entry in log_buffer.snapshot(cursor, ring="debug")
            for line in entry["lines"]
        )
        main = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn(
            "source=@NASA, status=102, attempts=1/3, error=temporary media timeout",
            debug,
        )
        self.assertIn("媒体待重试 1 条", main)
        self.assertNotIn("temporary media timeout", main)
        nitter.tweets_by_user["NASA"].pop(0)
        scheduler.storage.close()
        restored = self._create_scheduler(config, nitter=nitter, media=media)

        async def check_retry_inputs(tweets, *, apply_media_limit=False):
            self.assertEqual(
                [(m.url, m.path) for m in tweets[0].media], [(media_url, None)]
            )
            self.assertEqual(tweets[0].media_candidates, [candidate])
            return await original_prepare(tweets, apply_media_limit=apply_media_limit)

        with patch.object(
            media, "attach_media_with_results", side_effect=check_retry_inputs
        ) as prepare:
            self.assertEqual((await restored.run_check()).media_only_retrying, 1)
            prepare.assert_awaited_once()
        cursor = log_buffer.next_seq() - 1
        self.assertEqual((await restored.run_check()).prepare_exhausted, 1)
        main = "\n".join(
            line for entry in log_buffer.snapshot(cursor) for line in entry["lines"]
        )
        self.assertIn("媒体准备重试耗尽 1 条", main)
        self.assertIn("@NASA（推文 102）没有可用媒体", main)
        await restored.run_check()
        self.assertEqual(media.attached, 3)
        history = await restored.storage.get_push_history(group_id="global")
        self.assertEqual(
            [(row.status_id, row.delivery_status) for row in history],
            [("102", "failed")],
        )

    async def test_reset_progress_reinitializes_without_replaying_history(self):
        sender = _Sender()
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [self._make_tweet("NASA", status_id)],
                        "scanned_status_ids": [status_id],
                        "anchor_status_ids": [status_id],
                    }
                    for status_id in ("100", "101", "102", "103")
                ]
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "basic": {"fetch_backend": "nitter"},
                "tweet_groups": [
                    {
                        "group_id": "science",
                        "name": "科技",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                        "enabled": True,
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
        )
        first = await scheduler.run_check(reason="test_init", group_name="science")
        self.assertEqual(first.initialized_users, {"NASA": 1})
        self.assertFalse(sender.sent)
        await scheduler.run_check(reason="test_new", group_name="science")
        self.assertEqual(len(sender.sent), 1)
        history_count = await scheduler.storage.count_push_history()

        await scheduler.storage.clear_seen_records("science")
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("science"), {}
        )
        reset = await scheduler.run_check(reason="test_reset", group_name="science")
        self.assertEqual(reset.initialized_users, {"NASA": 1})
        self.assertEqual(reset.new_tweet_count, 0)
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(await scheduler.storage.count_push_history(), history_count)
        self.assertEqual(
            await scheduler.storage.get_seen_ids("science", "NASA"), ["102"]
        )

        resumed = await scheduler.run_check(reason="test_resume", group_name="science")
        self.assertEqual(resumed.new_tweet_count, 1)
        self.assertEqual(len(sender.sent), 2)
        self.assertEqual(sender.sent[-1][3], ["103"])

    async def test_blogger_repost_only_rss_keeps_baseline_without_html(self):
        for watermark in (None, ["100"]):
            with self.subTest(watermark=watermark):
                group_id = (
                    "bloggers_first" if watermark is None else "bloggers_existing"
                )
                sender = _Sender()
                nitter = _SchedulerNitter(
                    {
                        "NASA": [
                            {"reposts_filtered": 2},
                            {
                                "tweets": [self._make_tweet("NASA", "110")],
                                "scanned_status_ids": ["110", *(watermark or [])],
                            },
                        ]
                    }
                )
                nitter.fetch_user_html = Mock(
                    return_value=("https://html.test", [self._make_tweet("NASA", "90")])
                )
                scheduler = self._create_scheduler(
                    {
                        "basic": {"fetch_backend": "nitter"},
                        "tweet_groups": [
                            {
                                "name": "博主",
                                "group_id": group_id,
                                "watch_users": ["NASA"],
                                "push_targets": ["telegram:FriendMessage:1"],
                            }
                        ],
                    },
                    nitter=nitter,
                    sender=sender,
                )
                if watermark is not None:
                    await scheduler.storage.add_seen_ids(group_id, "NASA", watermark)
                    await scheduler.storage.set_scan_watermark(
                        group_id, "NASA", watermark
                    )

                result = await scheduler.run_check(group_name=group_id)

                self.assertEqual(result.retweet_filtered, 2)
                self.assertEqual(sender.sent, [])
                self.assertEqual(
                    await scheduler.storage.get_group_scan_watermarks(group_id),
                    {"NASA": watermark or []},
                )
                nitter.fetch_user_html.assert_not_called()

                await scheduler.run_check(group_name=group_id)
                self.assertEqual([item[3] for item in sender.sent], [["110"]])

    async def test_blogger_repost_filter_override_reaches_rss_and_html_fetch(
        self,
    ):
        class HtmlBackend:
            def __init__(self):
                self.filter_reposts_calls = []

            def fetch_user(
                self,
                username,
                limit,
                *,
                filter_reposts=None,
            ):
                self.filter_reposts_calls.append(filter_reposts)
                return (
                    "https://html.test",
                    [
                        TweetItem(
                            text="tweet 100",
                            link=f"https://x.com/{username}/status/100",
                            published="",
                        )
                    ][:limit],
                )

        config = {
            "filter_reposts_enabled": True,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "bloggers1",
                    "group_type": "blogger",
                    "watch_users": ["NASA"],
                    "push_targets": [],
                    "filter_reposts_enabled": False,
                }
            ],
        }
        serial_nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [],
                        "scanned_status_ids": [],
                    }
                ]
            }
        )
        html_backend = HtmlBackend()
        serial_nitter.fetch_user_html = html_backend.fetch_user
        serial_scheduler = self._create_scheduler(
            config,
            nitter=serial_nitter,
        )
        group = serial_scheduler._schedule_groups(log_invalid_targets=False)[0]

        await serial_scheduler._fetch_group_user(
            group,
            0,
            "NASA",
            20,
            False,
            None,
        )

        self.assertEqual(serial_nitter.filter_reposts_calls, [False])
        self.assertEqual(html_backend.filter_reposts_calls, [False])

    async def test_blogger_media_path_only_when_both_plain_text_and_repost_filter_on(
        self,
    ):
        """/<user>/media/rss excludes ALL retweets.  Only switch to it when
        both skip_plain_text and filter_reposts are active; when the user
        wants to keep retweets (filter_reposts=False), stay on the regular
        RSS feed so retweets are not silently dropped.
        """
        tweet = self._make_tweet("NASA", "100")
        scan = [{"tweets": [tweet], "scanned_status_ids": ["100"]}]

        # Case 1: both plain_text and repost filtering on → media path
        config_both = {
            "filter_reposts_enabled": True,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "b1",
                    "group_type": "blogger",
                    "watch_users": ["NASA"],
                    "push_targets": [],
                    "filter_reposts_enabled": True,
                    "filter_plain_text_enabled": True,
                }
            ],
        }
        nitter_both = _SchedulerNitter({"NASA": scan})
        sched_both = self._create_scheduler(config_both, nitter=nitter_both)
        group_both = sched_both._schedule_groups(log_invalid_targets=False)[0]
        await sched_both._fetch_group_user(group_both, 0, "NASA", 20, True, None)
        self.assertEqual(nitter_both.path_overrides, ["NASA/media"])

        # Case 2: plain_text on, repost filter off → regular RSS
        config_no_repost = {
            "filter_reposts_enabled": False,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "b2",
                    "group_type": "blogger",
                    "watch_users": ["NASA"],
                    "push_targets": [],
                    "filter_reposts_enabled": False,
                    "filter_plain_text_enabled": True,
                }
            ],
        }
        nitter_no_repost = _SchedulerNitter({"NASA": list(scan)})
        sched_nr = self._create_scheduler(config_no_repost, nitter=nitter_no_repost)
        group_nr = sched_nr._schedule_groups(log_invalid_targets=False)[0]
        await sched_nr._fetch_group_user(group_nr, 0, "NASA", 20, True, None)
        self.assertEqual(nitter_no_repost.path_overrides, [""])

    async def test_blogger_merged_skipped_when_repost_filter_off(self):
        """When filter_reposts is off, the merged RSS path must be skipped
        because author-based splitting drops retweets of outside accounts.
        Per-user requests are used instead so retweets are preserved.
        """
        tweet_a = self._make_tweet("alice", "100")
        tweet_b = self._make_tweet("bob", "200")

        class _MergedAwareNitter(_SchedulerNitter):
            def __init__(self, scans):
                super().__init__(scans)
                self.merged_called = False

            async def fetch_merged_for_scheduler(self, *a, **kw):
                self.merged_called = True
                raise AssertionError("merged path should be skipped")

        config = {
            "filter_reposts_enabled": False,
            "tweet_groups": [
                {
                    "name": "博主",
                    "group_id": "b1",
                    "group_type": "blogger",
                    "watch_users": ["alice", "bob"],
                    "push_targets": [],
                    "filter_reposts_enabled": False,
                }
            ],
        }
        nitter = _MergedAwareNitter(
            {
                "alice": [{"tweets": [tweet_a], "scanned_status_ids": ["100"]}],
                "bob": [{"tweets": [tweet_b], "scanned_status_ids": ["200"]}],
            }
        )
        scheduler = self._create_scheduler(config, nitter=nitter)
        group = scheduler._schedule_groups(log_invalid_targets=False)[0]
        results = await scheduler._fetch_group_users(group, 20, False, {})

        self.assertFalse(nitter.merged_called)
        self.assertEqual(len(results), 2)
        self.assertEqual(nitter.calls, [("alice", None), ("bob", None)])

    def test_all_targets_delivered_rejects_empty_target_list(self):
        batch = scheduler_module.PendingTweetBatch(
            username="NASA",
            instance="https://nitter.test",
            tweets=[self._make_tweet("NASA", "101")],
            fetched_ids=["101"],
            seen_ids=[],
            delivered_targets={"telegram:FriendMessage:1"},
        )

        self.assertFalse(
            scheduler_module.NitterTweetScheduler._all_targets_delivered([], batch)
        )
        self.assertTrue(
            scheduler_module.NitterTweetScheduler._all_targets_delivered(
                ["telegram:FriendMessage:1"], batch
            )
        )

    async def test_scheduler_fetch_preserves_explicit_empty_anchor_ids(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "scanned_status_ids": ["102", "101"],
                        "anchor_status_ids": [],
                        "latest_status_id": "102",
                    }
                ]
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                    }
                ],
            },
            nitter=nitter,
        )
        group = scheduler._schedule_groups(log_invalid_targets=False)[0]

        result = await scheduler._fetch_group_user(
            group,
            0,
            "NASA",
            20,
            False,
            None,
        )

        self.assertEqual(result.scanned_status_ids, ["102", "101"])
        self.assertEqual(result.anchor_status_ids, [])

    async def test_subscription_and_replay_use_group_original_display(self):
        target = "telegram:FriendMessage:1"
        sender = _Sender()
        sender.send_to_umo_with_outcome = AsyncMock(
            wraps=sender.send_to_umo_with_outcome
        )
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "901")]})
        config = {
            "_group_content_policy_migrated": True,
            "schedule_enabled": True,
            "ai_translation": {"show_original_when_translated": False},
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                    "hide_original_when_translated": False,
                }
            ],
            "send_target_interval": 0,
        }
        scheduler = self._create_scheduler(config, nitter=nitter, sender=sender)
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["900"])
        await scheduler.run_check(reason="test_group_original_display")
        assert (
            sender.send_to_umo_with_outcome.await_args.kwargs[
                "hide_original_when_translated"
            ]
            is False
        )
        rows = await scheduler.storage.get_push_history("global", "NASA")
        record_id = rows[0].id
        result = await scheduler.replay_push_history(record_id, [target])
        self.assertTrue(result["success"])
        assert (
            sender.send_to_umo_with_outcome.await_args.kwargs[
                "hide_original_when_translated"
            ]
            is False
        )

        config["ai_translation"]["show_original_when_translated"] = True
        from config import config_get

        config_get(config, "tweet_groups")[0]["hide_original_when_translated"] = True
        result = await scheduler.replay_push_history_batch([record_id])
        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        assert (
            sender.send_to_umo_with_outcome.await_args.kwargs[
                "hide_original_when_translated"
            ]
            is True
        )

    async def test_replay_push_history_uses_real_scheduler_and_records_delivery(self):
        events = []
        sender = _Sender(events=events)
        media = _RecordingMedia(events)
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "global",
                        "name": "默认分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target, "weixin:FriendMessage:2"],
                        "media_only_enabled": True,
                    }
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        record_id = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "901"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history(record_id, [target])

        self.assertTrue(result["success"])
        self.assertEqual(result["success_targets"], 1)
        self.assertEqual(
            sender.sent[-1],
            (target, "NASA", "https://nitter.test", ["901"]),
        )
        self.assertEqual(sender.media_only_flags, [False])
        self.assertEqual(events, ["media:901", f"send:{target}:NASA", "cleanup:901"])
        replay_rows = await scheduler.storage.get_push_history("global", "NASA")
        self.assertTrue(
            any(
                row.source == "replay" and row.target_umo == target
                for row in replay_rows
            )
        )

    async def test_replay_push_history_rejects_stale_target_before_media_prepare(self):
        events = []
        sender = _Sender(events=events)
        media = _RecordingMedia(events)
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        record_id = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "902"),
            "telegram:FriendMessage:1",
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history(
            record_id,
            ["telegram:FriendMessage:missing"],
        )

        self.assertFalse(result["success"])
        self.assertEqual(result["invalid_targets"], ["telegram:FriendMessage:missing"])
        self.assertEqual(events, [])

    async def test_replay_partial_delivery_is_recorded_but_not_counted_success(self):
        target = "lark:GroupMessage:chat-1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=_PartialDeliverySender(),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        record_id = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "903"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history(record_id, [target])

        self.assertFalse(result["success"])
        self.assertEqual(result["success_targets"], 0)
        self.assertIn(target, result["failed_targets"])
        replay_rows = await scheduler.storage.get_push_history("global", "NASA")
        self.assertTrue(
            any(
                row.source == "replay"
                and row.target_umo == target
                and row.delivery_status == "partial_failed"
                for row in replay_rows
            )
        )

    async def test_replay_batch_aggregates_groups_and_records_history(self):
        events = []
        sender = _Sender(
            events=events,
            merge_targets={"telegram:FriendMessage:1", "telegram:FriendMessage:2"},
        )
        media = _RecordingMedia(events)
        tg1 = "telegram:FriendMessage:1"
        tg2 = "telegram:FriendMessage:2"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "merge_tweet_threshold": 1,
                "tweet_groups": [
                    {
                        "group_id": "g1",
                        "name": "博主组",
                        "group_type": "blogger",
                        "watch_users": ["NASA", "spacex"],
                        "push_targets": [tg1],
                    },
                    {
                        "group_id": "g2",
                        "name": "标签组",
                        "group_type": "tag",
                        "watch_queries": ["#photo"],
                        "push_targets": [tg2],
                    },
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        # StorageAdapter does not forward pushed_at; write via the underlying
        # sqlite handle so the merged-forward order (oldest first) is testable.
        sqlite_storage = await scheduler.storage._ensure_sqlite_connected()
        rid_902 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g1",
            "NASA",
            self._make_tweet("NASA", "902"),
            tg1,
            "scheduled",
            "https://nitter.test",
            200,
        )
        rid_901 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g1",
            "NASA",
            self._make_tweet("NASA", "901"),
            tg1,
            "scheduled",
            "https://nitter.test",
            100,
        )
        rid_903 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g1",
            "spacex",
            self._make_tweet("spacex", "903"),
            tg1,
            "scheduled",
            "https://nitter.test",
            300,
        )
        rid_904 = await asyncio.to_thread(
            sqlite_storage.record_push_history,
            "g2",
            "q:photo",
            self._make_tweet("q:photo", "904"),
            tg2,
            "scheduled",
            "https://nitter.test",
            400,
        )

        result = await scheduler.replay_push_history_batch(
            [rid_901, rid_902, rid_903, rid_904],
            {"g1": [tg1]},
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 4)
        self.assertEqual(
            [(g["group_id"], g["record_count"]) for g in result["groups"]],
            [("g1", 3), ("g2", 1)],
        )
        await scheduler._replay_batch_task

        # Group g1 aggregates per source, oldest first; g2 falls back to its
        # full current target list when omitted from targets_by_group.
        self.assertEqual(
            sender.merged_sent,
            [
                (
                    tg1,
                    [
                        ("NASA", "https://nitter.test", ["901", "902"]),
                        ("spacex", "https://nitter.test", ["903"]),
                    ],
                ),
                (tg2, [("q:photo", "https://nitter.test", ["904"])]),
            ],
        )
        self.assertEqual(
            events,
            [
                "media:901,902,903",
                f"merged:{tg1}",
                "cleanup:901,902",
                "cleanup:903",
                "media:904",
                f"merged:{tg2}",
                "cleanup:904",
            ],
        )
        replay_rows = []
        for group_id, user in (("g1", "NASA"), ("g1", "spacex"), ("g2", "q:photo")):
            replay_rows.extend(await scheduler.storage.get_push_history(group_id, user))
        replay_rows = [row for row in replay_rows if row.source == "replay"]
        self.assertEqual(
            sorted((row.username, row.status_id) for row in replay_rows),
            [("NASA", "901"), ("NASA", "902"), ("q:photo", "904"), ("spacex", "903")],
        )
        self.assertTrue(all(row.delivery_status == "success" for row in replay_rows))

    async def test_replay_batch_skips_group_with_stale_target_and_replays_rest(self):
        sender = _Sender(merge_targets={"telegram:FriendMessage:2"})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "merge_tweet_threshold": 1,
                "tweet_groups": [
                    {
                        "group_id": "g1",
                        "name": "组1",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    },
                    {
                        "group_id": "g2",
                        "name": "组2",
                        "watch_users": ["ESA"],
                        "push_targets": ["telegram:FriendMessage:2"],
                    },
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid_911 = await scheduler.storage.record_push_history(
            "g1",
            "NASA",
            self._make_tweet("NASA", "911"),
            "telegram:FriendMessage:1",
            "scheduled",
            "https://nitter.test",
        )
        rid_912 = await scheduler.storage.record_push_history(
            "g2",
            "ESA",
            self._make_tweet("ESA", "912"),
            "telegram:FriendMessage:2",
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history_batch(
            [rid_911, rid_912],
            {"g1": ["telegram:FriendMessage:gone"]},
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 1)
        self.assertEqual([item["group_id"] for item in result["skipped"]], ["g1"])
        await scheduler._replay_batch_task

        self.assertEqual(
            [umo for umo, _batches in sender.merged_sent], ["telegram:FriendMessage:2"]
        )

    async def test_replay_batch_rejects_second_trigger_while_running(self):
        media = _BlockingMedia("921", expected_attached=1)
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=_Sender(),
            media=media,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid_921 = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "921"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        first = await scheduler.replay_push_history_batch([rid_921])
        self.assertTrue(first["success"])
        second = await scheduler.replay_push_history_batch([rid_921])
        self.assertFalse(second["success"])
        self.assertIn("已有批量重推正在进行", str(second["error"]))

        media.release.set()
        await scheduler._replay_batch_task

    async def test_replay_batch_reports_invalid_records_and_over_limit(self):
        scheduler = self._create_scheduler({"schedule_enabled": True})
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )

        missing = await scheduler.replay_push_history_batch([999_999])
        self.assertFalse(missing["success"])
        self.assertEqual(
            missing["skipped"], [{"record_id": "999999", "reason": "未找到推送记录"}]
        )

        over_limit = await scheduler.replay_push_history_batch(list(range(1, 52)))
        self.assertFalse(over_limit["success"])
        self.assertIn("最多", str(over_limit["error"]))

    async def test_replay_batch_partial_delivery_records_only_delivered(self):
        class _PartialMergedSender(_Sender):
            async def send_merged_to_umo(self, context, umo, batches, **kwargs):
                await super().send_merged_to_umo(context, umo, batches, **kwargs)
                return types.SimpleNamespace(
                    success=False,
                    warning="",
                    error="partial failure",
                    mode="forward",
                    delivery_status="partial_failed",
                    delivery_error="partial failure",
                    delivered_status_ids=("931",),
                )

        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=_PartialMergedSender(merge_targets={target}),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "931"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "932"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]

        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        replay_rows = [
            row
            for row in await scheduler.storage.get_push_history("global", "NASA")
            if row.source == "replay"
        ]
        self.assertEqual([row.status_id for row in replay_rows], ["931"])
        self.assertEqual(replay_rows[0].delivery_status, "partial_failed")

    async def test_replay_batch_records_merged_chunk_outcomes(self):
        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
        }
        sender = TweetSender(config)
        sender.FORWARD_TWEET_CHUNK_SIZE = 1
        sender.forward_reject_plain_fallback_enabled = False
        sender._delivery_adapter_for_umo = Mock(
            return_value=types.SimpleNamespace(supports_merged_forward=True)
        )
        scheduler = self._create_scheduler(config, sender=sender)
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        sqlite = scheduler.storage.sqlite
        assert sqlite is not None

        scenarios = (
            (
                SendAttempt(
                    success=False,
                    retryable=True,
                    rejected=True,
                    error="ActionFailed: retcode=1200 res_id failed",
                ),
                "failed",
                True,
            ),
            (
                SendAttempt(success=False, error="platform disconnected"),
                "failed",
                False,
            ),
            (SendAttempt(success=False, error="target unavailable"), "failed", False),
            (
                SendAttempt(success=False, uncertain=True, error="send timed out"),
                "uncertain",
                False,
            ),
        )
        for index, (failure, status, continue_sending) in enumerate(scenarios):
            with self.subTest(error=failure.error):
                sender._send_context_message = AsyncMock(
                    side_effect=[
                        SendAttempt(success=True),
                        failure,
                        SendAttempt(success=True),
                    ]
                )
                status_ids = [str(933 + index * 3 + offset) for offset in range(3)]
                record_ids = [
                    sqlite.record_push_history(
                        "default",
                        "NASA",
                        self._make_tweet("NASA", sid),
                        target,
                        "scheduled",
                        "https://nitter.test",
                        pushed_at=1_700_000_000 + int(sid),
                    )
                    for sid in status_ids
                ]
                result = await scheduler.replay_push_history_batch(record_ids)
                self.assertTrue(result["success"])
                await scheduler._replay_batch_task

                self.assertEqual(
                    sender._send_context_message.await_count,
                    3 if continue_sending else 2,
                )
                rows = await scheduler.storage.get_push_history("default", "NASA")
                expected = [
                    (status_ids[0], "success", ""),
                    (status_ids[1], status, failure.error),
                ]
                if continue_sending:
                    expected.append((status_ids[2], "success", ""))
                self.assertCountEqual(
                    [
                        (row.status_id, row.delivery_status, row.delivery_error)
                        for row in rows
                        if row.source == "replay" and row.status_id in status_ids
                    ],
                    expected,
                )

    async def test_replay_batch_records_each_split_receipt_after_rejection(self):
        target = "aiocqhttp:GroupMessage:1"
        config = {
            "schedule_enabled": True,
            "tweet_groups": [
                {
                    "group_id": "default",
                    "watch_users": ["NASA"],
                    "push_targets": [target],
                }
            ],
            "merge_tweet_threshold": 1,
        }
        sender = TweetSender(config)
        sender.FORWARD_TWEET_CHUNK_SIZE = 2
        sender._delivery_adapter_for_umo = Mock(
            return_value=types.SimpleNamespace(supports_merged_forward=True)
        )
        scheduler = self._create_scheduler(config, sender=sender)
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        sqlite = scheduler.storage.sqlite
        assert sqlite is not None

        rejected = SendAttempt(
            success=False,
            retryable=True,
            rejected=True,
            error="ActionFailed: retcode=1200 res_id failed",
        )
        accepted = SendAttempt(success=True)
        uncertain = SendAttempt(success=False, uncertain=True, error="send timed out")
        forward = "merged scheduled tweets"
        fallback = "merged scheduled tweet fallback"
        scenarios = (
            (False, accepted, [forward] * 4, ["failed", "success", "success"]),
            (
                True,
                accepted,
                [forward, forward, fallback, forward, forward],
                ["failed", "success", "success"],
            ),
            (False, uncertain, [forward] * 3, ["failed", "uncertain"]),
        )
        for index, (fallback_enabled, right_receipt, labels, statuses) in enumerate(
            scenarios
        ):
            with self.subTest(
                fallback=fallback_enabled, uncertain=right_receipt.uncertain
            ):
                sender.forward_reject_plain_fallback_enabled = fallback_enabled
                receipts = [rejected, rejected]
                if fallback_enabled:
                    receipts.append(rejected)
                sender._send_context_message = AsyncMock(
                    side_effect=[*receipts, right_receipt, accepted]
                )
                status_ids = [str(960 + index * 3 + offset) for offset in range(3)]
                record_ids = [
                    sqlite.record_push_history(
                        "default",
                        "NASA",
                        self._make_tweet("NASA", sid),
                        target,
                        "scheduled",
                        "https://nitter.test",
                        pushed_at=1_700_000_000 + int(sid),
                    )
                    for sid in status_ids
                ]
                result = await scheduler.replay_push_history_batch(record_ids)
                self.assertTrue(result["success"])
                await scheduler._replay_batch_task

                self.assertEqual(
                    [
                        call.args[3]
                        for call in sender._send_context_message.await_args_list
                    ],
                    labels,
                )
                rows = await scheduler.storage.get_push_history("default", "NASA")
                self.assertCountEqual(
                    [
                        (row.status_id, row.delivery_status)
                        for row in rows
                        if row.source == "replay" and row.status_id in status_ids
                    ],
                    list(zip(status_ids, statuses)),
                )

    async def test_replay_batch_preparation_crash_leaves_history_and_seen_unchanged(
        self,
    ):
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=_RaisingMergedSender(merge_targets={target}),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "941"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "942"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]
        seen_before = await scheduler.storage.get_seen_ids("global", "NASA")

        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        failed_rows = [
            row
            for row in await scheduler.storage.get_push_history("global", "NASA")
            if row.source == "replay"
        ]
        self.assertEqual(failed_rows, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"), seen_before
        )

    async def test_replay_batch_skips_group_with_explicit_empty_targets(self):
        sender = _Sender()
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "951"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        # 显式空选择（{"g": []}）意为不推送该组，而不是回退全部分组目标。
        result = await scheduler.replay_push_history_batch([rid], {"default": []})

        self.assertFalse(result["success"])
        self.assertEqual(
            result["skipped"],
            [{"group_id": "default", "reason": "未选择推送目标"}],
        )
        self.assertEqual(sender.merged_sent, [])
        self.assertEqual(sender.sent, [])

    async def test_replay_batch_keeps_valid_targets_when_some_are_stale(self):
        sender = _Sender(merge_targets={"telegram:FriendMessage:1"})
        tg1 = "telegram:FriendMessage:1"
        stale = "telegram:FriendMessage:gone"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [tg1],
                    }
                ],
                "merge_tweet_threshold": 1,
                "send_target_interval": 0,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "952"),
            tg1,
            "scheduled",
            "https://nitter.test",
        )

        result = await scheduler.replay_push_history_batch(
            [rid], {"default": [tg1, stale]}
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 1)
        self.assertEqual(
            result["skipped"],
            [
                {
                    "group_id": "default",
                    "target": stale,
                    "reason": "推送目标已不在当前分组配置中",
                }
            ],
        )
        await scheduler._replay_batch_task
        self.assertEqual([umo for umo, _batches in sender.merged_sent], [tg1])

    async def test_replay_batch_drops_fractional_and_boolean_record_ids(self):
        sender = _Sender()
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "953"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        # 12.7 截断会指向错误记录、True 会被 int() 转成 1：两者都必须丢弃。
        result = await scheduler.replay_push_history_batch([12.7, True, rid])

        self.assertTrue(result["success"])
        self.assertEqual(result["triggered"], 1)
        await scheduler._replay_batch_task
        self.assertEqual(len(sender.sent), 1)

    async def test_replay_batch_splits_same_user_records_by_instance(self):
        sender = _Sender(merge_targets={"telegram:FriendMessage:1"})
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "merge_tweet_threshold": 1,
                "send_target_interval": 0,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "954"),
            target,
            "scheduled",
            "https://nitter-a.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "955"),
            target,
            "scheduled",
            "https://nitter-b.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]

        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        # 不同来源实例的记录不能混进一个批次，否则实例链接剥离会用错 host。
        self.assertEqual(len(sender.merged_sent), 1)
        self.assertEqual(sender.merged_sent[0][0], target)
        self.assertEqual(
            sorted(sender.merged_sent[0][1]),
            [
                ("NASA", "https://nitter-a.test", ["954"]),
                ("NASA", "https://nitter-b.test", ["955"]),
            ],
        )

    async def test_replay_batch_direct_path_sends_each_tweet_individually(self):
        sender = _Sender()
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "956"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "957"),
            target,
            "scheduled",
            "https://nitter.test",
        )
        record_ids = [
            row.id for row in await scheduler.storage.get_push_history("global", "NASA")
        ]

        # fake sender 未声明合并转发支持：即使达到阈值也必须逐条直发，
        # 而不是把两条拼进一条消息。
        result = await scheduler.replay_push_history_batch(record_ids)

        self.assertTrue(result["success"])
        await scheduler._replay_batch_task
        self.assertEqual(sender.merged_sent, [])
        # 两条记录 pushed_at 相同，逐条直发的先后顺序不保证，按无序比较。
        self.assertEqual(
            sorted(sender.sent),
            [
                (target, "NASA", "https://nitter.test", ["956"]),
                (target, "NASA", "https://nitter.test", ["957"]),
            ],
        )
        self.assertEqual(
            sorted(sender.group_labels),
            [(target, "NASA", ""), (target, "NASA", "默认分组")],
        )
        replay_rows = [
            row
            for row in await scheduler.storage.get_push_history("global", "NASA")
            if row.source == "replay"
        ]
        self.assertEqual(sorted(row.status_id for row in replay_rows), ["956", "957"])
        self.assertTrue(all(row.delivery_status == "success" for row in replay_rows))

    async def test_replay_batch_direct_path_records_each_tweet_outcome(self):
        target = "telegram:FriendMessage:1"
        sender = _Sender()
        outcomes = {
            "956": SendOutcome(success=True),
            "957": SendOutcome(
                success=False,
                delivery_status="uncertain",
                warning=TweetSender.UNCERTAIN_DELIVERY_WARNING,
            ),
            "958": SendOutcome(success=False, error="rejected"),
            "960": SendOutcome(success=True),
        }
        history_before_exception = []

        async def send_tweet(context, umo, username, instance, tweets, **kwargs):
            status_id = tweets[0].status_id
            if status_id == "959":
                rows = await scheduler.storage.get_push_history("global", "NASA")
                history_before_exception.extend(
                    (row.status_id, row.delivery_status)
                    for row in rows
                    if row.source == "replay"
                )
                raise RuntimeError("rendering failed")
            return outcomes[status_id]

        sender.send_to_umo_with_outcome = send_tweet
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
            },
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        sqlite = scheduler.storage.sqlite
        assert sqlite is not None
        for pushed_at, sid in enumerate(
            ("960", "959", "958", "957", "956"), start=1_700_000_000
        ):
            sqlite.record_push_history(
                "default",
                "NASA",
                self._make_tweet("NASA", sid),
                target,
                "scheduled",
                "https://nitter.test",
                pushed_at=pushed_at,
            )
        original_rows = await scheduler.storage.get_push_history("global", "NASA")
        result = await scheduler.replay_push_history_batch(
            [row.id for row in original_rows]
        )
        self.assertTrue(result["success"])
        await scheduler._replay_batch_task

        self.assertEqual(history_before_exception, [("960", "success")])
        rows = await scheduler.storage.get_push_history("global", "NASA")
        self.assertCountEqual(
            [
                (row.status_id, row.delivery_status, row.delivery_error)
                for row in rows
                if row.source == "replay"
            ],
            [
                ("956", "success", ""),
                ("957", "uncertain", TweetSender.UNCERTAIN_DELIVERY_WARNING),
                ("958", "failed", "rejected"),
                ("959", "failed", "rendering failed"),
                ("960", "success", ""),
            ],
        )

    async def test_replay_batch_skips_records_inflight_from_single_replay(self):
        class _BlockingDirectSender(_Sender):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.release = asyncio.Event()

            async def send_to_umo_with_outcome(self, *args, **kwargs):
                await self.release.wait()
                return await super().send_to_umo_with_outcome(*args, **kwargs)

        sender = _BlockingDirectSender()
        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "send_target_interval": 0,
            },
            sender=sender,
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "958"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        single_task = asyncio.create_task(scheduler.replay_push_history(rid, [target]))
        await asyncio.sleep(0)  # 单条重推已在入口登记在途
        self.assertIn(rid, scheduler._replay_inflight_ids)

        batch = await scheduler.replay_push_history_batch([rid])

        self.assertFalse(batch["success"])
        self.assertEqual(
            batch["skipped"],
            [{"record_id": str(rid), "reason": "记录正在重推中"}],
        )

        sender.release.set()
        single = await single_task
        self.assertTrue(single["success"])
        self.assertEqual(scheduler._replay_inflight_ids, set())

    async def test_single_replay_rejected_while_batch_holds_record(self):
        class _BlockingMergedSender(_Sender):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.release = asyncio.Event()

            async def send_merged_to_umo(self, *args, **kwargs):
                await self.release.wait()
                return await super().send_merged_to_umo(*args, **kwargs)

        target = "telegram:FriendMessage:1"
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "merge_tweet_threshold": 1,
                "send_target_interval": 0,
            },
            sender=_BlockingMergedSender(merge_targets={target}),
            media=_RecordingMedia([]),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        rid = await scheduler.storage.record_push_history(
            "global",
            "NASA",
            self._make_tweet("NASA", "959"),
            target,
            "scheduled",
            "https://nitter.test",
        )

        batch = await scheduler.replay_push_history_batch([rid], {"default": [target]})
        self.assertTrue(batch["success"])

        single = await scheduler.replay_push_history(rid, [target])
        self.assertFalse(single["success"])
        self.assertIn("正在重推中", str(single["error"]))

        scheduler.sender.release.set()
        await scheduler._replay_batch_task
        self.assertEqual(scheduler._replay_inflight_ids, set())

    async def test_scheduler_ignores_unseen_tweets_older_than_seen_watermark(self):
        sender = _Sender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "200"),
                    self._make_tweet("NASA", "150"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 2,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["200"])

        result = await scheduler.run_check(reason="test_seen_watermark_older")
        seen_ids = await scheduler.storage.get_seen_ids("global", "NASA")

        self.assertEqual(result.new_tweet_count, 0)
        self.assertEqual(sender.sent, [])
        self.assertIn("NASA", result.no_new_users)
        self.assertNotIn("150", seen_ids)
        self.assertIn("200", seen_ids)

    async def test_scheduler_sends_all_unseen_tweets_before_scan_baseline(self):
        sender = _Sender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "201"),
                    self._make_tweet("NASA", "150"),
                    self._make_tweet("NASA", "200"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 3,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["200"])

        result = await scheduler.run_check(reason="test_seen_watermark_mixed")
        seen_ids = await scheduler.storage.get_seen_ids("global", "NASA")

        self.assertEqual(result.new_tweet_count, 2)
        self.assertEqual(
            [item[3] for item in sender.sent],
            [["201"], ["150"]],
        )
        self.assertIn("150", seen_ids)
        self.assertIn("201", seen_ids)

    async def test_scheduler_uses_surviving_anchor_when_newest_anchor_is_deleted(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "scanned_status_ids": [
                            str(status_id) for status_id in range(120, 100, -1)
                        ],
                        "latest_status_id": "120",
                    },
                    {
                        "tweets": [
                            self._make_tweet("NASA", str(status_id))
                            for status_id in range(125, 120, -1)
                        ],
                        "scanned_status_ids": [
                            "125",
                            "124",
                            "123",
                            "122",
                            "121",
                            "119",
                        ],
                        "anchor_status_ids": [
                            str(status_id) for status_id in range(125, 105, -1)
                        ],
                        "latest_status_id": "125",
                    },
                ]
            }
        )
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )

        first = await scheduler.run_check(reason="test_deleted_newest_anchor_seed")
        second = await scheduler.run_check(reason="test_deleted_newest_anchor_update")

        self.assertEqual(first.new_tweet_count, 0)
        self.assertEqual(second.new_tweet_count, 5)
        self.assertEqual(
            [status_id for item in sender.sent for status_id in item[3]],
            ["125", "124", "123", "122", "121"],
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": [str(status_id) for status_id in range(125, 105, -1)]},
        )

    async def test_failed_scheduled_push_marks_seen_and_does_not_retry(self):
        sender = _Sender(success=False)
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "201"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_failed_seen")
        seen_ids = await scheduler.storage.get_seen_ids("global", "NASA")

        self.assertIn("201", seen_ids)
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "direct send failed")
        second = await scheduler.run_check(reason="test_failed_seen_again")
        self.assertEqual(second.new_tweet_count, 0)
        self.assertEqual(len(sender.sent), 1)

    async def test_send_exception_marks_seen_and_does_not_retry(self):
        sender = _RaisingSender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "202"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_send_exception_seen")
        self.assertIn("202", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "send crashed")
        second = await scheduler.run_check(reason="test_send_exception_seen_again")
        self.assertEqual(second.new_tweet_count, 0)

    async def test_summary_send_exception_keeps_batch_unhandled(self):
        target = "telegram:FriendMessage:1"
        sender = _RaisingSummarySender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
            },
            nitter=_MultiUserNitter({"NASA": []}),
            sender=sender,
        )
        batch = scheduler_module.PendingTweetBatch(
            username="NASA",
            instance="https://nitter.test",
            tweets=[self._make_tweet("NASA", "203")],
            fetched_ids=["203"],
            seen_ids=["100"],
        )
        result = scheduler_module.ScheduledCheckResult(
            reason="summary_exception",
            group_id="global",
            group_type="blogger",
            targets=[target],
        )

        await scheduler._send_per_user_updates(
            [batch],
            result,
            [target],
            target_interval=0,
            user_interval=0,
            batch_summary="summary",
            history_group_id="global",
            history_source="scheduled",
        )

        self.assertNotIn(target, batch.delivered_targets)
        self.assertEqual(sender.sent, [])

    async def test_per_user_updates_respects_summary_switch(self):
        target = "telegram:FriendMessage:1"
        summary = "📬 默认分组 · 1 位博主 · 1 条新推文"
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                sender = _Sender()
                scheduler = self._create_scheduler(
                    {
                        "schedule_enabled": True,
                        "push": {"send_batch_summary_enabled": enabled},
                    },
                    sender=sender,
                )
                self.assertIs(scheduler.send_batch_summary_enabled, enabled)
                batch = scheduler_module.PendingTweetBatch(
                    username="NASA",
                    instance="https://nitter.test",
                    tweets=[self._make_tweet("NASA", "203")],
                    fetched_ids=["203"],
                    seen_ids=["100"],
                )
                result = scheduler_module.ScheduledCheckResult(
                    reason="summary_switch",
                    group_id="global",
                    group_type="blogger",
                    targets=[target],
                )
                await scheduler._send_per_user_updates(
                    [batch],
                    result,
                    [target],
                    target_interval=0,
                    user_interval=0,
                    batch_summary=summary,
                    history_group_id="global",
                    history_source="scheduled",
                )
                self.assertEqual(
                    sender.summary_sends, [(target, summary)] if enabled else []
                )
                self.assertEqual(len(sender.sent), 1)

    def test_ordinary_batches_alias_uses_per_user_updates(self):
        self.assertIs(
            NitterTweetScheduler._send_ordinary_batches,
            NitterTweetScheduler._send_per_user_updates,
        )

    def test_send_batch_summary_enabled_property_parsing(self):
        cases = [
            ({}, True),
            ({"send_batch_summary_enabled": True}, True),
            ({"send_batch_summary_enabled": False}, False),
            ({"push": {"send_batch_summary_enabled": True}}, True),
            ({"push": {"send_batch_summary_enabled": False}}, False),
            ({"push": {"send_batch_summary_enabled": "false"}}, False),
            ({"push": {"send_batch_summary_enabled": "0"}}, False),
            ({"push": {"send_batch_summary_enabled": "off"}}, False),
            ({"push": {"send_batch_summary_enabled": "true"}}, True),
        ]
        for cfg, expected in cases:
            with self.subTest(cfg=cfg, expected=expected):
                scheduler = self._create_scheduler(cfg)
                self.assertIs(scheduler.send_batch_summary_enabled, expected)

    async def test_run_check_respects_summary_switch(self):
        target = "telegram:FriendMessage:1"
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                nitter = _SchedulerNitter(
                    {
                        "NASA": [
                            {
                                "tweets": [self._make_tweet("NASA", "101")],
                                "scanned_status_ids": ["101", "100"],
                                "anchor_status_ids": ["101", "100"],
                            }
                        ]
                    }
                )
                sender = _Sender()
                scheduler = self._create_scheduler(
                    {
                        "schedule_enabled": True,
                        "push": {"send_batch_summary_enabled": enabled},
                        "tweet_groups": [
                            {
                                "group_id": "default",
                                "name": "默认分组",
                                "enabled": True,
                                "watch_users": ["NASA"],
                                "push_targets": [target],
                            }
                        ],
                    },
                    nitter=nitter,
                    sender=sender,
                )
                await scheduler.storage.migrate_and_sync(
                    scheduler._schedule_groups(log_invalid_targets=False)
                )
                await scheduler.storage.clear_seen_records("default")
                await scheduler.storage.add_seen_ids("default", "NASA", ["100"])
                await scheduler.storage.set_scan_watermark("default", "NASA", ["100"])
                result = await scheduler.run_check(
                    reason="test_summary_switch_run_check", group_name="default"
                )
                self.assertEqual(result.new_tweet_count, 1)
                self.assertEqual(len(sender.sent), 1)
                self.assertEqual(len(sender.summary_sends), int(enabled))
                if enabled:
                    self.assertEqual(sender.summary_sends[0][0], target)
                    self.assertIn("1 位博主", sender.summary_sends[0][1])

    async def test_post_send_bookkeeping_exception_does_not_add_failed_history(self):
        target = "telegram:FriendMessage:1"
        sender = _RaisingPostSendSender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=_MultiUserNitter({"NASA": [self._make_tweet("NASA", "204")]}),
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_post_send_bookkeeping")

        self.assertIn("204", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "success")
        self.assertEqual(history[0].delivery_error, "")

    async def test_merged_post_send_bookkeeping_exception_does_not_add_failed_history(
        self,
    ):
        target = "aiocqhttp:GroupMessage:1"
        sender = _RaisingPostSendSender(merge_targets={target})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 1,
            },
            nitter=_MultiUserNitter({"NASA": [self._make_tweet("NASA", "205")]}),
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_merged_post_send_bookkeeping")

        self.assertIn("205", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "success")
        self.assertEqual(history[0].delivery_error, "")

    async def test_partial_failed_push_records_history_and_marks_seen(self):
        target = "lark:GroupMessage:chat-1"
        sender = _PartialDeliverySender()
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "201"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        result = await scheduler.run_check(reason="test_partial_failed_history")

        self.assertEqual(result.pushed_target_successes, 0)
        self.assertEqual(result.pushes[0].success_targets, 0)
        self.assertIn("201", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].status_id, "201")
        self.assertEqual(history[0].target_umo, target)
        self.assertEqual(history[0].delivery_status, "partial_failed")
        self.assertEqual(history[0].delivery_error, "media failed")

    async def test_successful_partial_media_delivery_marks_seen_and_history(self):
        target = "lark:GroupMessage:chat-1"
        sender = _SuccessfulPartialDeliverySender(report_delivered_ids=False)
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "201"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        result = await scheduler.run_check(reason="test_partial_media_complete")

        self.assertEqual(result.pushed_target_successes, 1)
        self.assertEqual(result.pushes[0].success_targets, 1)
        self.assertIn("201", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "partial_failed")
        self.assertEqual(history[0].delivery_error, "media failed")

    async def test_partial_failed_without_delivered_ids_records_failed_history_and_marks_seen(
        self,
    ):
        target = "lark:GroupMessage:chat-1"
        sender = _PartialDeliverySender(report_delivered_ids=False)
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "201"),
                ],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        result = await scheduler.run_check(
            reason="test_partial_failed_without_delivered_ids"
        )

        self.assertEqual(result.pushed_target_successes, 0)
        self.assertIn("201", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "media failed")

    def test_partial_failed_without_delivery_details_normalizes_to_failed(self):
        outcome = types.SimpleNamespace(
            success=False,
            error="",
            delivery_status="partial_failed",
            delivery_error="",
            delivered_status_ids=(),
        )

        self.assertEqual(
            NitterTweetScheduler._delivery_history_status(outcome), "failed"
        )
        self.assertEqual(NitterTweetScheduler._delivery_history_error(outcome), "")

    async def test_merged_partial_history_only_records_delivered_status_ids(self):
        target = "aiocqhttp:GroupMessage:1"
        sender = _PartialMergedDeliverySender(
            ["101"],
            merge_targets={target},
        )
        nitter = _MultiUserNitter(
            {
                "NASA": [self._make_tweet("NASA", "101")],
                "NASAHubble": [self._make_tweet("NASAHubble", "201")],
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA", "NASAHubble"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 2,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.add_seen_ids("global", "NASAHubble", ["200"])

        result = await scheduler.run_check(reason="test_merged_partial_history")

        self.assertEqual(result.merged_push_success_targets, 0)
        nasa_history = await scheduler.storage.get_push_history("global", "NASA")
        hubble_history = await scheduler.storage.get_push_history(
            "global", "NASAHubble"
        )
        self.assertEqual([row.status_id for row in nasa_history], ["101"])
        self.assertEqual(nasa_history[0].delivery_status, "partial_failed")
        self.assertEqual(hubble_history, [])
        self.assertIn("101", await scheduler.storage.get_seen_ids("global", "NASA"))
        self.assertIn(
            "201", await scheduler.storage.get_seen_ids("global", "NASAHubble")
        )

    async def test_merged_failed_push_records_history_and_marks_seen(self):
        target = "aiocqhttp:GroupMessage:1"
        sender = _Sender(success=False, merge_targets={target})
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "301")]})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 1,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        first = await scheduler.run_check(reason="test_merged_failed_history")

        self.assertEqual(first.merged_push_success_targets, 0)
        self.assertIn("301", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "send failed")
        second = await scheduler.run_check(reason="test_merged_failed_history_again")
        self.assertEqual(second.new_tweet_count, 0)

    async def test_merged_send_exception_records_history_and_marks_seen(self):
        target = "aiocqhttp:GroupMessage:1"
        sender = _RaisingMergedSender(merge_targets={target})
        nitter = _MultiUserNitter({"NASA": [self._make_tweet("NASA", "302")]})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "scheduled_fetch_limit": 1,
                "merge_tweet_threshold": 1,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        await scheduler.run_check(reason="test_merged_exception_history")

        self.assertIn("302", await scheduler.storage.get_seen_ids("global", "NASA"))
        history = await scheduler.storage.get_push_history("global", "NASA")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].delivery_status, "failed")
        self.assertEqual(history[0].delivery_error, "merge crashed")
        second = await scheduler.run_check(reason="test_merged_exception_history_again")
        self.assertEqual(second.new_tweet_count, 0)

    async def test_pure_media_keeps_merge_routing_and_suppresses_summary(self):
        from rendering import TweetMessageRenderer

        class PureSender(_Sender):
            without_media_text = TweetSender.without_media_text

            async def send_to_umo_with_outcome(self, *args, **kwargs):
                assert self.renderer.hide_media_text
                return await super().send_to_umo_with_outcome(*args, **kwargs)

            async def send_merged_to_umo(self, *args, **kwargs):
                assert self.renderer.hide_media_text
                return await super().send_merged_to_umo(*args, **kwargs)

        events = []
        qq, tg = "aiocqhttp:GroupMessage:1", "telegram:FriendMessage:2"
        sender = PureSender(merge_targets={qq}, events=events)
        sender.renderer = TweetMessageRenderer()
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [
                            self._make_tweet("NASA", "102"),
                            self._make_tweet("NASA", "101"),
                        ],
                        "scanned_status_ids": ["102", "101", "100"],
                        "anchor_status_ids": ["102", "101", "100"],
                    }
                ]
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "notify_no_updates": True,
                "send_batch_summary_enabled": True,
                "merge_tweet_threshold": 2,
                "send_target_interval": 0,
                "send_user_interval": 0,
                "tweet_groups": [
                    {
                        "group_id": "pure",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [qq, tg],
                        "media_only_enabled": "仅媒体（不含文字）",
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
            media=_StatusMedia(
                {"101": ("ready", Path("101.jpg")), "102": ("ready", Path("102.jpg"))},
                events,
            ),
            translator=_RecordingTranslator(events),
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("pure", "NASA", ["100"])
        result = await scheduler.run_check(reason="test_pure", group_name="pure")
        self.assertEqual(result.push_mode, "mixed")
        self.assertEqual([call[0] for call in sender.sent], [tg, tg])
        self.assertEqual([call[0] for call in sender.merged_sent], [qq])
        self.assertEqual(sender.merged_batch_summaries, [(qq, "")])
        self.assertEqual(sender.summary_sends, [])
        self.assertFalse(any(event.startswith("translate:") for event in events))
        self.assertFalse(sender.renderer.hide_media_text)
        self.assertEqual(
            set(await scheduler.storage.get_seen_ids("pure", "NASA")),
            {"100", "101", "102"},
        )
        notice_calls = []

        async def record_notice(*args, **kwargs):
            notice_calls.append((args, kwargs))

        scheduler._send_no_update_notice = record_notice
        await scheduler.run_check(
            reason="test_pure_again", group_name="pure", notify_no_updates=True
        )
        self.assertEqual(notice_calls, [])

    async def test_media_only_ready_sends_without_translation_or_body(self):
        events = []
        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [self._make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "anchor_status_ids": ["101", "100"],
                    }
                ]
            }
        )
        media = _StatusMedia({"101": ("ready", Path("101.jpg"))}, events)
        translator = _RecordingTranslator(events)
        sender = _Sender(events=events)
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "max_media_per_tweet": 4,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                        "media_only_enabled": True,
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
            translator=translator,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        result = await scheduler.run_check(
            reason="test_media_only_ready", group_name="media"
        )

        self.assertEqual(result.new_tweet_count, 1)
        self.assertEqual(sender.media_only_flags, [True])
        self.assertEqual(
            [event.split(":", 1)[0] for event in events],
            [
                "media",
                "send",
                "cleanup",
            ],
        )
        self.assertFalse(any(event.startswith("translate:") for event in events))
        self.assertEqual(
            await scheduler.storage.get_seen_ids("media", "NASA"), ["101", "100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["101", "100"]},
        )
        self.assertEqual(len(sender.summary_sends), 1)
        self.assertIn("1 位博主", sender.summary_sends[0][1])
        self.assertIn("1 条新推文", sender.summary_sends[0][1])

    async def test_media_only_policy_skip_advances_seen_without_sending(self):
        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [self._make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "anchor_status_ids": ["101", "100"],
                    }
                ]
            }
        )
        sender = _Sender()
        media = _StatusMedia({"101": ("policy_skipped", None)})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "max_media_per_tweet": 4,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                        "media_only_enabled": True,
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        result = await scheduler.run_check(
            reason="test_media_only_policy", group_name="media"
        )

        self.assertEqual(result.media_only_skipped, 1)
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("media", "NASA"), ["101", "100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["101", "100"]},
        )

    async def test_media_only_transient_failure_retries_without_advancing_seen(self):
        await self._assert_media_only_failure_retries("transient_failure", True)

    async def test_pure_media_transient_failure_retries_without_advancing_seen(self):
        await self._assert_media_only_failure_retries(
            "transient_failure", "仅媒体（不含文字）"
        )

    async def test_media_only_no_candidate_retries_without_advancing_seen(self):
        await self._assert_media_only_failure_retries("no_candidate", True)

    async def test_pure_media_no_candidate_retries_without_advancing_seen(self):
        await self._assert_media_only_failure_retries(
            "no_candidate", "仅媒体（不含文字）"
        )

    async def _assert_media_only_failure_retries(self, status, mode):
        class RetrySender(_Sender):
            without_media_text = TweetSender.without_media_text

        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [self._make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "anchor_status_ids": ["101", "100"],
                    }
                ]
            }
        )
        sender = RetrySender()
        sender.renderer = TweetMessageRenderer()
        media = _StatusMedia({"101": (status, None)})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "max_media_per_tweet": 4,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                        "media_only_enabled": mode,
                    }
                ],
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        first = await scheduler.run_check(
            reason="test_media_only_retry_first", group_name="media"
        )

        self.assertEqual(first.media_only_skipped, 0)
        self.assertEqual(first.media_only_retrying, 1)
        self.assertEqual(sender.sent, [])
        self.assertIn("cleanup:101", media.events)
        self.assertEqual(await scheduler.storage.get_seen_ids("media", "NASA"), ["100"])
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["100"]},
        )

        media.statuses["101"] = ("ready", Path("101.jpg"))
        second = await scheduler.run_check(
            reason="test_media_only_retry_second", group_name="media"
        )

        self.assertEqual(second.new_tweet_count, 1)
        self.assertEqual([item[3] for item in sender.sent], [["101"]])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("media", "NASA"), ["101", "100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("media"),
            {"NASA": ["101", "100"]},
        )

    async def test_retired_concurrent_prepare_config_uses_serial_order(self):
        target = "telegram:FriendMessage:1"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [
                            self._make_tweet("NASA", "101"),
                            self._make_tweet("NASA", "102"),
                        ],
                        "scanned_status_ids": ["101", "102", "100"],
                        "anchor_status_ids": ["101", "102", "100"],
                    }
                ]
            }
        )
        events = []
        sender = _Sender(events=events)
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingTranslator(_RecordingTranslator):
            active = 0
            max_active = 0

            async def attach_translations(self, tweets, target):
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                try:
                    await super().attach_translations(tweets, target)
                    if tweets[0].status_id == "101":
                        started.set()
                        await release.wait()
                finally:
                    self.active -= 1

        translator = BlockingTranslator(events)
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "send_image_attachments": True,
                "concurrent_prepare_enabled": True,
                "prepare_concurrency": 2,
                "send_target_interval": 0,
                "send_user_interval": 0,
                "tweet_groups": [
                    {
                        "group_id": "media",
                        "name": "媒体分组",
                        "enabled": True,
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
            },
            nitter=nitter,
            sender=sender,
            translator=translator,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("media", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("media", "NASA", ["100"])

        task = asyncio.create_task(
            scheduler.run_check(reason="test_completion_order", group_name="media")
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            await asyncio.sleep(0)
            self.assertNotIn("translate:102", events)
            self.assertEqual(sender.sent, [])
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=2)

        self.assertEqual(translator.max_active, 1)

        self.assertEqual([item[3] for item in sender.sent], [["101"], ["102"]])
        self.assertEqual(
            [event for event in events if event.startswith("translate:")],
            ["translate:101", "translate:102"],
        )

    def test_media_only_renderer_does_not_leak_body_or_link(self):
        renderer = TweetMessageRenderer(
            send_image_attachments=True,
            send_video_attachments=True,
        )
        tweet = self._make_tweet("NASA", "101")
        tweet.text = "secret body"
        tweet.translation = "secret translation"
        tweet.media = [
            TweetMedia("image", "https://example.test/101.jpg", path=Path("101.jpg"))
        ]

        text = renderer.format_plain(
            "NASA",
            "https://nitter.test",
            [tweet],
            media_only=True,
        )

        self.assertIn("@NASA", text)
        self.assertNotIn("secret body", text)
        self.assertNotIn("secret translation", text)
        self.assertNotIn("https://x.com", text)

    def test_media_only_onebot_video_retry_does_not_leak_link(self):
        renderer = TweetMessageRenderer(
            send_image_attachments=True,
            send_video_attachments=True,
        )
        tweet = self._make_tweet("NASA", "101")
        tweet.text = "secret body"
        tweet.media = [
            TweetMedia("video", "https://example.test/101.mp4", path=Path("101.mp4"))
        ]

        nodes = renderer.build_merged_onebot_nodes_for_uin(
            10000,
            [("NASA", "https://nitter.test", [tweet])],
            exclude_videos=True,
            media_only=True,
        )
        rendered = repr(nodes)

        self.assertIn("@NASA", rendered)
        self.assertNotIn("secret body", rendered)
        self.assertNotIn("https://x.com", rendered)

    async def test_media_only_default_event_fallback_keeps_author_only(self):
        sender = TweetSender({})
        adapter = DefaultDeliveryAdapter(
            sender,
            types.SimpleNamespace(
                should_split_qq_direct_videos=False,
                should_split_qq_direct_images=False,
            ),
        )
        sent_chains = []

        async def fake_send_event_chain(event, chain, label):
            del event, label
            sent_chains.append(chain)
            return SendAttempt(success=True)

        sender._send_event_chain = fake_send_event_chain
        tweet = self._make_tweet("NASA", "101")
        tweet.text = "secret body"
        tweet.translation = "secret translation"

        result = await adapter._send_event_fallback(
            object(),
            "NASA",
            "https://nitter.test",
            [tweet],
            media_only=True,
        )

        self.assertTrue(result)
        self.assertEqual(len(sent_chains), 1)
        chain = sent_chains[0]
        components = getattr(chain, "components", getattr(chain, "chain", []))
        rendered = repr([getattr(component, "text", "") for component in components])
        self.assertIn("@NASA", rendered)
        self.assertNotIn("secret body", rendered)
        self.assertNotIn("secret translation", rendered)
        self.assertNotIn("https://x.com", rendered)

    async def test_scheduler_backlog_is_sent_across_rounds_without_loss(self):
        tweets = [
            self._make_tweet("NASA", str(status_id))
            for status_id in range(110, 100, -1)
        ]
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": tweets,
                        "scanned_status_ids": [
                            str(status_id) for status_id in range(110, 100, -1)
                        ],
                        "latest_status_id": "110",
                    }
                ]
            }
        )
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 5,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("global", "NASA", "100")

        first = await scheduler.run_check(reason="test_backlog_first")
        second = await scheduler.run_check(reason="test_backlog_second")

        sent_ids = [status_id for item in sender.sent for status_id in item[3]]
        self.assertEqual((first.new_tweet_count, second.new_tweet_count), (10, 0))
        self.assertEqual(
            sent_ids, [str(status_id) for status_id in range(110, 100, -1)]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": [str(status_id) for status_id in range(110, 100, -1)]},
        )

    async def test_failed_old_tweet_advances_watermark_without_retry(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [
                            self._make_tweet("NASA", "102"),
                            self._make_tweet("NASA", "101"),
                        ],
                        "scanned_status_ids": ["102", "101"],
                        "latest_status_id": "102",
                    }
                ]
            }
        )
        sender = _FailOnceStatusSender("101")
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 5,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("global", "NASA", "100")

        first = await scheduler.run_check(reason="test_gap_first")
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["102", "101"]},
        )
        second = await scheduler.run_check(reason="test_gap_retry")

        self.assertEqual((first.new_tweet_count, second.new_tweet_count), (2, 0))
        self.assertEqual(
            [status_id for item in sender.sent for status_id in item[3]],
            ["102", "101"],
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["102", "101"]},
        )

    async def test_empty_or_filtered_initial_scan_allows_next_tweet(self):
        for username, initial_scan in (
            (
                "NASA",
                {"scanned_status_ids": ["100"], "latest_status_id": "100"},
            ),
            ("OpenAI", {"scanned_status_ids": [], "latest_status_id": ""}),
        ):
            with self.subTest(username=username, initial_scan=initial_scan):
                status_id = "101" if username == "NASA" else "201"
                nitter = _SchedulerNitter(
                    {
                        username: [
                            initial_scan,
                            {
                                "tweets": [self._make_tweet(username, status_id)],
                                "scanned_status_ids": [status_id],
                                "latest_status_id": status_id,
                            },
                        ]
                    }
                )
                sender = _Sender()
                scheduler = self._create_scheduler(
                    {
                        "schedule_enabled": True,
                        "tweet_groups": [
                            {
                                "group_id": "default",
                                "watch_users": [username],
                                "push_targets": ["telegram:FriendMessage:1"],
                            }
                        ],
                        "scheduled_fetch_limit": 5,
                        "send_target_interval": 0,
                        "send_user_interval": 0,
                    },
                    nitter=nitter,
                    sender=sender,
                )
                await scheduler.storage.migrate_and_sync(
                    scheduler._schedule_groups(log_invalid_targets=False)
                )

                first = await scheduler.run_check(reason="test_empty_initial")
                second = await scheduler.run_check(reason="test_empty_next")

                self.assertEqual(first.new_tweet_count, 0)
                self.assertEqual(second.new_tweet_count, 1)
                self.assertEqual(sender.sent[-1][3], [status_id])

    async def test_empty_scan_after_initialization_preserves_watermark(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "scanned_status_ids": ["100"],
                        "latest_status_id": "100",
                    },
                    {
                        "scanned_status_ids": [],
                        "latest_status_id": "",
                    },
                    {
                        "tweets": [
                            self._make_tweet("NASA", "101"),
                            self._make_tweet("NASA", "99"),
                        ],
                        "scanned_status_ids": ["101", "100", "99"],
                        "latest_status_id": "101",
                    },
                ]
            }
        )
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 5,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )

        await scheduler.run_check(reason="test_empty_after_initial")
        await scheduler.run_check(reason="test_empty_after_initial_empty")
        result = await scheduler.run_check(reason="test_empty_after_initial_next")

        self.assertEqual(result.new_tweet_count, 1)
        self.assertEqual(sender.sent[-1][3], ["101"])
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["101", "100", "99"]},
        )

    async def test_incomplete_scan_does_not_advance_seen_or_watermark(self):
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [self._make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101"],
                        "latest_status_id": "101",
                        "complete": False,
                    }
                ]
            }
        )
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "scheduled_fetch_limit": 5,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.set_scan_watermark("global", "NASA", "100")

        result = await scheduler.run_check(reason="test_incomplete_scan")

        self.assertEqual(result.new_tweet_count, 0)
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"), ["100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["100"]},
        )

    async def _run_merged_html_check(self, *, merged_down=False, media_filter=False):
        new_tweet = self._make_tweet("NASA", "102")
        old_checkpoint = self._make_tweet("NASA", "100")
        other_checkpoint = self._make_tweet("NASAHubble", "200")
        html_tweets = [new_tweet]
        if media_filter:
            historical = self._make_tweet("NASA", "99")
            for tweet in (new_tweet, historical):
                tweet.media = [
                    TweetMedia(
                        "image",
                        "https://example.test/media.jpg",
                        path=Path("media.jpg"),
                    )
                ]
            html_tweets.extend([old_checkpoint, historical])
        nitter = types.SimpleNamespace(
            fetch_merged_for_scheduler=AsyncMock(
                return_value=(
                    "https://nitter.test",
                    {
                        "NASA": SchedulerFetchResult([new_tweet], ["102"]),
                        "NASAHubble": SchedulerFetchResult(
                            [other_checkpoint], ["200"], complete=True
                        ),
                    },
                )
            ),
            fetch_tweets_for_scheduler=AsyncMock(side_effect=RuntimeError("RSS down")),
            fetch_user_html=Mock(
                side_effect=lambda username, *args, **kwargs: (
                    "https://nitter.test",
                    html_tweets if username == "NASA" else [other_checkpoint],
                )
            ),
        )
        if merged_down:
            nitter.fetch_merged_for_scheduler.side_effect = RuntimeError(
                "Merged RSS down"
            )
        sender = _Sender()
        scheduler = self._create_scheduler(
            {
                "basic": {"fetch_backend": "nitter"},
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "filter_plain_text_enabled": media_filter,
                        "watch_users": ["NASA", "NASAHubble"],
                        "push_targets": ["telegram:FriendMessage:1"],
                    }
                ],
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        for username, status_id in [("NASA", "100"), ("NASAHubble", "200")]:
            await scheduler.storage.add_seen_ids("global", username, [status_id])
            await scheduler.storage.set_scan_watermark("global", username, [status_id])

        result = await scheduler.run_check(reason="test_merged_html")
        return scheduler, nitter, sender, result

    async def test_merged_partial_html_fallback_preserves_old_watermark(self):
        scheduler, nitter, sender, result = await self._run_merged_html_check()
        nitter.fetch_tweets_for_scheduler.assert_awaited_once()
        self.assertEqual(
            nitter.fetch_tweets_for_scheduler.await_args.args, ("NASA", ["100"])
        )
        nitter.fetch_user_html.assert_called_once()
        self.assertEqual(result.source_statuses["NASA"], "incomplete")
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"), ["100"]
        )
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["100"], "NASAHubble": ["200"]},
        )

    async def test_merged_failure_preserves_watermark_until_rss_recovers(self):
        scheduler, nitter, sender, result = await self._run_merged_html_check(
            merged_down=True
        )
        self.assertEqual(result.source_statuses["NASA"], "incomplete")
        self.assertEqual(sender.sent, [])
        self.assertEqual(
            await scheduler.storage.get_group_scan_watermarks("global"),
            {"NASA": ["100"], "NASAHubble": ["200"]},
        )

        async def recover_rss(username, watermark, **kwargs):
            ids = ["102", "101", "100"] if username == "NASA" else ["200"]
            self.assertEqual(watermark, ids[-1:])
            return "https://nitter.test", SchedulerFetchResult(
                [self._make_tweet(username, status_id) for status_id in ids],
                ids,
                complete=True,
            )

        nitter.fetch_tweets_for_scheduler.side_effect = recover_rss
        result = await scheduler.run_check(reason="test_rss_recovered")
        self.assertEqual(result.new_tweet_count, 2)
        self.assertCountEqual(
            [status_id for delivery in sender.sent for status_id in delivery[3]],
            ["101", "102"],
        )

    async def test_merged_html_matches_checkpoint_before_media_filtering(self):
        scheduler, nitter, sender, result = await self._run_merged_html_check(
            media_filter=True
        )
        self.assertTrue(
            nitter.fetch_tweets_for_scheduler.await_args.kwargs["skip_plain_text"]
        )
        self.assertEqual(result.new_tweet_count, 1)
        self.assertEqual(sender.sent[-1][3], ["102"])
        self.assertEqual(
            (await scheduler.storage.get_group_scan_watermarks("global"))["NASA"],
            ["102", "100", "99"],
        )

    async def test_ordinary_targets_send_per_account_but_qq_merges_at_end(self):
        events = []
        media = _Media()
        sender = _Sender(
            merge_targets={"aiocqhttp:GroupMessage:1"},
            events=events,
        )
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "101"),
                    self._make_tweet("NASA", "100"),
                ],
                "NASAHubble": [
                    self._make_tweet("NASAHubble", "201"),
                    self._make_tweet("NASAHubble", "200"),
                ],
            },
            events=events,
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA", "NASAHubble"],
                        "push_targets": [
                            "telegram:FriendMessage:1",
                            "aiocqhttp:GroupMessage:1",
                        ],
                    }
                ],
                "scheduled_fetch_limit": 2,
                "merge_tweet_threshold": 2,
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])
        await scheduler.storage.add_seen_ids("global", "NASAHubble", ["200"])

        result = await scheduler.run_check(reason="test_immediate_mixed_merge")

        self.assertEqual(
            events,
            [
                "fetch:NASA",
                "fetch:NASAHubble",
                "send:telegram:FriendMessage:1:NASA",
                "send:telegram:FriendMessage:1:NASAHubble",
                "merged:aiocqhttp:GroupMessage:1",
            ],
        )
        self.assertEqual(result.push_mode, "mixed")
        self.assertEqual(result.new_tweet_count, 2)
        self.assertEqual(result.pushed_target_successes, 3)
        self.assertEqual(result.pushed_target_attempts, 3)
        self.assertEqual(
            sender.merged_sent,
            [
                (
                    "aiocqhttp:GroupMessage:1",
                    [
                        ("NASA", "https://nitter.test", ["101"]),
                        ("NASAHubble", "https://nitter.test", ["201"]),
                    ],
                )
            ],
        )
        self.assertEqual(media.cleaned, 2)
        self.assertEqual(len(sender.merged_batch_summaries), 1)
        merged_summary = sender.merged_batch_summaries[0][1]
        self.assertIn("📬", merged_summary)
        self.assertIn("2 位博主", merged_summary)
        self.assertIn("2 条新推文", merged_summary)
        self.assertIn("默认分组", merged_summary)

    async def test_serial_prepare_cancellation_cleans_buffered_and_inflight_media(self):
        target = "aiocqhttp:GroupMessage:1"
        media = _BlockingMedia("101")
        sender = _Sender(merge_targets={target})
        nitter = _MultiUserNitter(
            {
                "NASA": [
                    self._make_tweet("NASA", "102"),
                    self._make_tweet("NASA", "101"),
                ]
            }
        )
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [target],
                    }
                ],
                "merge_tweet_threshold": 2,
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            media=media,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        task = asyncio.create_task(
            scheduler.run_check(reason="test_serial_prepare_cancel")
        )
        await asyncio.wait_for(media.all_attached.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(media.attached_ids, ["102", "101"])
        self.assertEqual(media.cleaned_ids, ["102", "101"])
        self.assertEqual(
            await scheduler.storage.get_group_handled_seen_map("global"), {}
        )
        self.assertEqual(
            await scheduler.storage.get_seen_ids("global", "NASA"),
            ["100"],
        )

    async def test_telegram_flood_control_waits_and_retries_same_message(self):
        sender = TweetSender({})
        calls = []
        sleep_calls = []

        class _Context:
            async def send_message(self, umo, chain):
                del chain
                calls.append(umo)
                if len(calls) == 1:
                    raise RuntimeError("Flood control exceeded. Retry in 18 seconds")
                return True

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)

        with patch.object(telegram_delivery_module.asyncio, "sleep", fake_sleep):
            attempt = await sender._send_context_message(
                _Context(),
                "telegram:GroupMessage:-1001",
                MessageChain([Plain("hello")]),
                "direct scheduled tweets",
            )

        self.assertTrue(attempt.success)
        self.assertEqual(calls, ["telegram:GroupMessage:-1001"] * 2)
        self.assertEqual(sleep_calls, [19.0])

    async def test_telegram_flood_control_retry_failure_skips_fallback(self):
        sender = TweetSender({})
        calls = []
        sleep_calls = []

        class _Context:
            async def send_message(self, umo, chain):
                del chain
                calls.append(umo)
                raise RuntimeError("Flood control exceeded. Retry in 18 seconds")

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)

        with patch.object(telegram_delivery_module.asyncio, "sleep", fake_sleep):
            outcome = await sender._send_direct_to_umo(
                _Context(),
                "telegram:GroupMessage:-1001",
                "NASA",
                "https://nitter.test",
                [self._make_tweet("NASA", "110")],
            )

        self.assertFalse(outcome.success)
        self.assertIn("Telegram 限流仍未解除", outcome.warning)
        self.assertEqual(calls, ["telegram:GroupMessage:-1001"] * 2)
        self.assertEqual(sleep_calls, [19.0])

    async def test_partial_target_failure_marks_seen_without_retrying_success(self):
        good_target = "telegram:FriendMessage:1"
        failed_target = "weixin_oc:FriendMessage:2"
        nitter = _SchedulerNitter(
            {
                "NASA": [
                    {
                        "tweets": [self._make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "latest_status_id": "101",
                    },
                    {
                        "tweets": [self._make_tweet("NASA", "101")],
                        "scanned_status_ids": ["101", "100"],
                        "latest_status_id": "101",
                    },
                ]
            }
        )
        sender = _Sender(failed_targets={failed_target})
        scheduler = self._create_scheduler(
            {
                "schedule_enabled": True,
                "tweet_groups": [
                    {
                        "group_id": "default",
                        "watch_users": ["NASA"],
                        "push_targets": [good_target, failed_target],
                    }
                ],
                "send_target_interval": 0,
                "send_user_interval": 0,
            },
            nitter=nitter,
            sender=sender,
        )
        await scheduler.storage.migrate_and_sync(
            scheduler._schedule_groups(log_invalid_targets=False)
        )
        await scheduler.storage.add_seen_ids("global", "NASA", ["100"])

        first = await scheduler.run_check(reason="partial_target_first")
        self.assertEqual(first.pushed_target_successes, 1)
        self.assertIn("101", await scheduler.storage.get_seen_ids("global", "NASA"))
        self.assertEqual(
            await scheduler.storage.get_group_handled_seen_map("global"),
            {"NASA": ["101"]},
        )

        sender.failed_targets.clear()
        second = await scheduler.run_check(reason="partial_target_retry")
        self.assertEqual(second.new_tweet_count, 0)
        self.assertEqual(second.pushed_target_attempts, 0)
        self.assertEqual(len(sender.sent), 2)

    async def test_scheduler_fetch_passes_path_override_without_type_error(self):
        from unittest.mock import AsyncMock

        from media_support.client import NitterClient
        from scheduler.runner_fetch import SchedulerFetchMixin

        client = NitterClient({"instances": ["http://127.0.0.1:8080"]})
        tweet = self._make_tweet("NASA", "101")
        expected = (
            "http://127.0.0.1:8080",
            SchedulerFetchResult(
                tweets=[tweet], scanned_status_ids=["101"], complete=True
            ),
        )

        with patch.object(
            client,
            "_fetch_tweets_for_scheduler_from_instances",
            new_callable=AsyncMock,
            return_value=expected,
        ) as mock_inner:
            # 1. Direct call to client.fetch_tweets_for_scheduler_from_instances with path_override
            result = await client.fetch_tweets_for_scheduler_from_instances(
                "NASA",
                ["100"],
                ["http://127.0.0.1:8080"],
                start_index=0,
                skip_plain_text=True,
                retry_attempts=2,
                filter_reposts=True,
                path_override="NASA/media",
            )
            self.assertEqual(result, expected)
            mock_inner.assert_awaited_once_with(
                "NASA",
                ["100"],
                ["http://127.0.0.1:8080"],
                skip_plain_text=True,
                retry_attempts=2,
                total_retry_attempts_per_instance=False,
                filter_reposts=True,
                path_override="NASA/media",
            )

        # 2. The serial scheduler path forwards the same media override.
        runner = SchedulerFetchMixin()
        runner.nitter = client
        runner.config = {}
        runner._log_verbose_info = lambda *args, **kwargs: None
        runner._effective_filter_reposts = lambda group: True

        group = types.SimpleNamespace(
            group_id="test",
            group_type="blogger",
            is_tag_group=False,
            is_list_group=False,
        )
        with patch.object(
            client,
            "_fetch_tweets_for_scheduler_from_instances",
            new_callable=AsyncMock,
            return_value=expected,
        ) as mock_inner:
            user_result = await runner._fetch_group_user(
                group,
                0,
                "NASA",
                20,
                skip_plain_text=True,
                scan_watermark=["100"],
                force_nitter=True,
            )
            self.assertEqual(user_result.username, "NASA")
            self.assertIsNone(user_result.error)
            mock_inner.assert_awaited_once_with(
                "NASA",
                ["100"],
                ["http://127.0.0.1:8080"],
                skip_plain_text=True,
                retry_attempts=2,
                filter_reposts=True,
                path_override="NASA/media",
            )
