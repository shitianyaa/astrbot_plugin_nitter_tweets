"""从订阅源扫描到分组候选。保留投递后提交水位所需的完整来源信息。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

try:
    from ..shared import (
        TweetItem,
        format_subscription_source,
        normalize_seen_account_key,
        redact_instance_urls,
        safe_block_log,
    )
    from .config import ScheduleGroup
    from .models import (
        PendingBaselineRebuild,
        PendingTweetBatch,
        ScheduledCheckResult,
        SourceStatus,
        UserFetchResult,
    )
except ImportError:
    from scheduler.config import ScheduleGroup
    from scheduler.models import (
        PendingBaselineRebuild,
        PendingTweetBatch,
        ScheduledCheckResult,
        SourceStatus,
        UserFetchResult,
    )
    from shared import (
        TweetItem,
        format_subscription_source,
        normalize_seen_account_key,
        redact_instance_urls,
        safe_block_log,
    )


@dataclass(slots=True)
class CandidateCollectionResult:
    """本轮可准备的批次，以及投递后核对归属、seen 和扫描基准所需的状态。"""

    seen_map: dict[str, list[str]]
    recovering: set[str]
    batches: list[PendingTweetBatch] = field(default_factory=list)
    watermark_candidates: dict[str, tuple[list[str], set[str]]] = field(
        default_factory=dict
    )
    incomplete_baseline_candidates: dict[str, PendingBaselineRebuild] = field(
        default_factory=dict
    )
    plain_text_filtered_total: int = 0
    candidate_sources: dict[str, set[str]] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _GroupScan:
    """一次分组扫描的输入。空列表水位表示已初始化，缺少键表示尚未初始化。"""

    group: ScheduleGroup
    result: ScheduledCheckResult
    checked_at: int
    source_states: dict[str, tuple[int, int]]
    watermarks: dict[str, list[str]]
    retries: dict[str, list[tuple[str, TweetItem]]]
    media_only: bool
    skip_plain_text: bool


class CandidateStage:
    def __init__(self, host):
        self._host = host

    async def collect(
        self, group: ScheduleGroup, result: ScheduledCheckResult
    ) -> CandidateCollectionResult:
        """先逐来源处理基线与历史，再按分组去重、过滤和分配额度。"""
        scan, collected = await self._begin_scan(group, result)
        fetch_results = await self._host._interruptible_push_step(
            lambda: self._host._fetch_group_users(
                group, result.fetch_limit, scan.skip_plain_text, scan.watermarks
            )
        )
        for fetched in fetch_results:
            self._host._push_checkpoint()
            await self._collect_source(scan, collected, fetched)

        if collected.plain_text_filtered_total > 0:
            result.plain_text_filtered = collected.plain_text_filtered_total
            self._host._log_verbose_info(
                "[NitterTweets] 定时检查已过滤纯文本推文: "
                f"group={group.group_id}, "
                f"filtered={collected.plain_text_filtered_total}"
            )

        # 额度筛选会原地裁剪批次。先保留所有来源的副本，待归属来源处理完再补写 seen。
        collected.candidate_sources = {
            batch.username: {tweet.status_id for tweet in batch.tweets}
            for batch in collected.batches
        }
        collected.owners = await self.limit_group_candidates(
            group, collected.batches, collected.seen_map, result
        )
        return collected

    async def _begin_scan(
        self, group: ScheduleGroup, result: ScheduledCheckResult
    ) -> tuple[_GroupScan, CandidateCollectionResult]:
        group_id = group.group_id
        seen_map = await self._host._get_seen_map(group_id)
        checked_at = int(time.time())
        source_states = await self._host.storage.get_schedule_sources(group_id)
        stale_threshold = self._host._source_interruption_threshold(group)
        for key in result.users:
            username = normalize_seen_account_key(key)
            last_success, _ = source_states.get(username, (0, 0))
            if last_success and checked_at - last_success > stale_threshold:
                await self._host.storage.expire_source_baseline(group_id, username)
        scan_watermarks = await self._host._get_scan_watermarks(group_id, seen_map)
        recovering = await self._host.storage.get_pending_baselines(group_id)
        retries = await self._host.storage.get_prepare_retries(group_id)
        result.fetch_limit = 20
        filter_plain_text_enabled = bool(group.filter_plain_text_enabled)
        media_only_effective = self._host._media_only_effective(group)
        if group.media_only_enabled and not media_only_effective:
            reason_text = self._host._media_only_unavailable_reason(group)
            safe_block_log(
                "info",
                "[NitterTweets] 分组仅媒体未生效，已回退完整内容: "
                f"group={group.group_id}, reason={reason_text or 'unknown'}",
            )
        skip_plain_text = filter_plain_text_enabled or media_only_effective
        self._host._log_verbose_info(
            "[NitterTweets] 定时检查开始: "
            f"group={group.group_id}, reason={result.reason}, "
            f"users={len(result.users)}, targets={len(result.targets)}, "
            f"invalid_targets={len(result.invalid_targets)}, "
            f"首屏扫描={result.fetch_limit}, qq_merge_threshold={result.merge_tweet_threshold}, "
            f"skip_plain_text={skip_plain_text}, "
            f"实例数={len(getattr(self._host.nitter, 'instances', []))}"
        )
        scan = _GroupScan(
            group=group,
            result=result,
            checked_at=checked_at,
            source_states=source_states,
            watermarks=scan_watermarks,
            retries=retries,
            media_only=media_only_effective,
            skip_plain_text=skip_plain_text,
        )
        return scan, CandidateCollectionResult(seen_map=seen_map, recovering=recovering)

    def _record_fetch(
        self, scan: _GroupScan, fetched: UserFetchResult, source_label: str
    ) -> None:
        result = scan.result
        username = fetched.username
        if fetched.host_attempts:
            result.source_attempts[username] = list(fetched.host_attempts)
        elif fetched.instance:
            result.source_attempts[username] = ["Nitter=成功"]
        if fetched.error:
            result.source_statuses[username] = (
                SourceStatus.INCOMPLETE
                if fetched.fetch_status == SourceStatus.INCOMPLETE
                else SourceStatus.FAILED
            )
            result.failed_users[username] = redact_instance_urls(fetched.error.message)
            safe_block_log(
                "debug",
                f"[NitterTweets] 定时抓取 {source_label} 失败: "
                f"group={scan.group.group_id}, {fetched.error.message}",
            )
            return

        instance = fetched.instance
        instances = getattr(self._host.nitter, "instances", ())
        if instance and isinstance(instances, (tuple, list)) and instance in instances:
            result.source_instance_numbers[username] = instances.index(instance) + 1
        result.retweet_filtered += fetched.retweet_filtered
        result.source_statuses[username] = fetched.fetch_status or (
            SourceStatus.SUCCESS if fetched.tweets else SourceStatus.EMPTY
        )

    async def _collect_source(
        self,
        scan: _GroupScan,
        collected: CandidateCollectionResult,
        fetched: UserFetchResult,
    ) -> None:
        group, result = scan.group, scan.result
        username = fetched.username
        source_key = normalize_seen_account_key(username)
        source_label = format_subscription_source(username, group.group_type)
        self._record_fetch(scan, fetched, source_label)
        if fetched.error:
            return

        scanned_ids = list(
            dict.fromkeys(str(item) for item in fetched.scanned_status_ids if str(item))
        )
        # 首屏锚点独立于后面的截断和筛选，恢复时还要记录整页观察到的 ID。
        anchor_ids = fetched.anchor_status_ids or scanned_ids
        if source_key in collected.recovering:
            await self._host._recover_source(
                group, fetched, collected.seen_map, result, anchor_ids, scan.checked_at
            )
            return
        if fetched.scan_complete:
            await self._host.storage.record_source_success(
                group.group_id, source_key, scan.checked_at
            )

        # 真空页无法重建首屏基准。若有准备重试，仍须继续收集。
        if (
            fetched.fetch_status == SourceStatus.EMPTY
            and username in scan.watermarks
            and not scan.retries.get(source_key)
        ):
            self._record_empty(result, username, source_label)
            return
        scanned_ids, tweets = self._clip_at_watermark(
            scanned_ids,
            fetched.tweets,
            [fetched.boundary_id]
            if fetched.boundary_id
            else scan.watermarks.get(username),
        )
        if not fetched.scan_complete and not await self._allow_incomplete_scan(
            scan, collected, fetched, source_label
        ):
            return

        plain_text_filtered = fetched.plain_text_filtered
        if scan.skip_plain_text and plain_text_filtered > 0:
            collected.plain_text_filtered_total += plain_text_filtered
            self._host._log_verbose_info(
                f"[NitterTweets] 定时检查 {source_label}: "
                f"已过滤 {plain_text_filtered} 条纯文本推文（无作者上传媒体）"
            )

        tweets = [tweet for tweet in tweets if tweet.status_id]
        if username not in scan.watermarks:
            seed_ids = scanned_ids or [tweet.status_id for tweet in tweets]
            await self._initialize_source(
                scan, collected, fetched, source_label, seed_ids, anchor_ids
            )
            return

        new_tweets, seen_ids = await self._select_unseen(
            scan, collected.seen_map, username, source_key, source_label, tweets
        )
        if not new_tweets:
            await self._record_no_candidates(
                scan,
                collected.seen_map,
                fetched,
                source_label,
                scanned_ids,
                seen_ids,
                anchor_ids,
            )
            return

        selected_ids = {tweet.status_id for tweet in new_tweets if tweet.status_id}
        if not fetched.scan_complete:
            collected.incomplete_baseline_candidates[username].selected_ids.update(
                selected_ids
            )
        else:
            result.source_statuses[username] = SourceStatus.UPDATED
            collected.watermark_candidates[username] = (anchor_ids, selected_ids)
        collected.batches.append(
            PendingTweetBatch(
                username=username,
                instance=fetched.instance,
                tweets=new_tweets,
                fetched_ids=scanned_ids,
                seen_ids=seen_ids,
                media_only=scan.media_only,
                hide_media_text=group.hide_media_text,
                omit_status_url=bool(getattr(group, "omit_status_url", True)),
                hide_original_when_translated=bool(
                    getattr(group, "hide_original_when_translated", False)
                ),
                tweet_index=len(new_tweets),
                tweet_total=len(new_tweets),
            )
        )

    @staticmethod
    def _clip_at_watermark(
        scanned_ids: list[str], tweets: list[TweetItem], watermark: list[str] | None
    ) -> tuple[list[str], list[TweetItem]]:
        if watermark:
            boundary = set(watermark)
            for index, status_id in enumerate(scanned_ids):
                if status_id in boundary:
                    scanned_ids = scanned_ids[: index + 1]
                    allowed = set(scanned_ids)
                    tweets = [
                        tweet
                        for tweet in tweets
                        if str(tweet.status_id or "") in allowed
                    ]
                    break
        return scanned_ids, tweets

    async def _allow_incomplete_scan(
        self,
        scan: _GroupScan,
        collected: CandidateCollectionResult,
        fetched: UserFetchResult,
        source_label: str,
    ) -> bool:
        """仅有旧水位、有效第一页和单轮额度的 List 可以先推送再重建。"""
        group, result = scan.group, scan.result
        username = fetched.username
        if not group.is_list_group or username not in scan.watermarks:
            result.source_statuses[username] = SourceStatus.INCOMPLETE
            rebuild_error = (
                "扫描未完整且没有可用旧扫描基准，保留旧水位"
                if group.is_list_group
                else "博主扫描未完整，保留旧水位"
            )
            result.baseline_rebuild_failed_users[username] = rebuild_error
            safe_block_log(
                "warning", f"[NitterTweets] 定时抓取 {source_label} {rebuild_error}"
            )
            return False

        baseline_ids = self._host._normalize_scan_baseline_ids(
            fetched.anchor_status_ids
        )
        if not baseline_ids:
            result.source_statuses[username] = SourceStatus.BASELINE_REBUILD_FAILED
            rebuild_error = "扫描未完整且当前第一页没有有效状态 ID，保留旧水位"
            result.baseline_rebuild_failed_users[username] = rebuild_error
            safe_block_log(
                "warning", f"[NitterTweets] 定时抓取 {source_label} {rebuild_error}"
            )
            return False

        if group.max_tweets_per_check == 0:
            await self.commit_baseline_rebuild(
                group=group,
                username=username,
                source_label=source_label,
                seen_map=collected.seen_map,
                baseline_ids=baseline_ids,
                result=result,
                outcome_note=(
                    "未配置单轮推送上限，已自动重建基准并跳过本轮推送，旧积压可能被跳过"
                ),
            )
            return False

        collected.incomplete_baseline_candidates[username] = PendingBaselineRebuild(
            baseline_ids
        )
        return True

    async def _initialize_source(
        self,
        scan: _GroupScan,
        collected: CandidateCollectionResult,
        fetched: UserFetchResult,
        source_label: str,
        seed_ids: list[str],
        anchor_ids: list[str],
    ) -> None:
        group, result = scan.group, scan.result
        username = fetched.username
        # 首轮有记录但被全部过滤时写显式空水位，避免把下一条有效推文当作历史。
        # 真空的 List 仍要等到首次抓到记录再初始化。
        if not seed_ids and group.is_list_group:
            source_kind_label = "List 订阅"
            if (
                fetched.plain_text_filtered > 0
                or fetched.retweet_filtered > 0
                or fetched.html_raw_item_count > 0
            ):
                await self._host._set_scan_watermark(group.group_id, username, [])
                result.initialized_users[username] = 0
                result.source_statuses[username] = SourceStatus.FILTERED_EMPTY
                self._host._log_verbose_info(
                    f"[NitterTweets] {source_kind_label}首轮结果全部被过滤，"
                    "已记录空扫描水位: "
                    f"group={group.group_id}, source={source_label}"
                )
                return
            result.empty_users.append(username)
            result.source_statuses[username] = SourceStatus.EMPTY
            safe_block_log(
                "warning",
                f"[NitterTweets] {source_kind_label}首次抓取为空，未建立订阅源基线: "
                f"group={group.group_id}, source={source_label}",
            )
            return
        await self._host._rebuild_scan_baseline(
            group.group_id,
            username,
            collected.seen_map,
            self._host._normalize_scan_baseline_ids(anchor_ids),
        )
        result.initialized_users[username] = len(seed_ids)
        result.source_statuses[username] = SourceStatus.INITIALIZED
        self._host._log_verbose_info(
            "[NitterTweets] 首次订阅源已初始化: "
            f"group={group.group_id}, source={source_label}, "
            f"seen={len(seed_ids)}"
        )

    async def _select_unseen(
        self,
        scan: _GroupScan,
        seen_map: dict[str, list[str]],
        username: str,
        source_key: str,
        source_label: str,
        tweets: list[TweetItem],
    ) -> tuple[list[TweetItem], list[str]]:
        group, result = scan.group, scan.result
        retries = scan.retries.get(source_key, [])
        seen_ids = seen_map.get(username)
        if not isinstance(seen_ids, list):
            seen_ids = []
        retry_ids = {tweet.status_id for _, tweet in retries}
        retry_markers = {
            tweet.status_id: tweet.possibly_sensitive for _, tweet in retries
        }
        for tweet in tweets:
            if tweet.possibly_sensitive is None:
                tweet.possibly_sensitive = retry_markers.get(tweet.status_id)
        tweet_ids = {tweet.status_id for tweet in tweets}
        tweets = [
            *tweets,
            *(tweet for _, tweet in retries if tweet.status_id not in tweet_ids),
        ]
        history_cutoff = scan.source_states.get(source_key, (0, 0))[1]
        recovery_ids = (
            await self._host.storage.get_source_recovery_ids(
                group.group_id, source_key, [tweet.status_id for tweet in tweets]
            )
            if history_cutoff
            else set()
        )
        new_tweets, historical_unseen_ids = (
            self._host._select_new_tweets_after_scan_watermark(
                tweets,
                [*seen_ids, *recovery_ids],
                scan.watermarks.get(username),
                history_cutoff=history_cutoff,
                retry_ids=retry_ids,
            )
        )
        if historical_unseen_ids:
            result.historical_skipped += len(historical_unseen_ids)
            seen_ids = self._host._merge_seen_ids(historical_unseen_ids, seen_ids)
            seen_map[username] = seen_ids
            await self._host.storage.add_seen_ids(
                group.group_id, username, historical_unseen_ids
            )
            self._host._log_verbose_info(
                "[NitterTweets] 定时检查忽略基准前历史推文: "
                f"group={group.group_id}, source={source_label}, "
                f"ignored={len(historical_unseen_ids)}"
            )
        return new_tweets, seen_ids

    def _record_empty(
        self, result: ScheduledCheckResult, username: str, source_label: str
    ) -> None:
        result.empty_users.append(username)
        result.source_statuses[username] = SourceStatus.EMPTY
        self._host._log_verbose_info(
            f"[NitterTweets] 定时检查 {source_label} 返回空结果，保留当前水位"
        )

    async def _record_no_candidates(
        self,
        scan: _GroupScan,
        seen_map: dict[str, list[str]],
        fetched: UserFetchResult,
        source_label: str,
        scanned_ids: list[str],
        seen_ids: list[str],
        anchor_ids: list[str],
    ) -> None:
        group, result = scan.group, scan.result
        username = fetched.username
        if not fetched.scan_complete:
            result.source_statuses[username] = SourceStatus.INCOMPLETE
            self._host._log_verbose_info(
                f"[NitterTweets] 定时检查 {source_label} 扫描未完整，"
                "本轮没有可推送候选，等待基准重建"
            )
            return
        if fetched.fetch_status == SourceStatus.EMPTY:
            self._record_empty(result, username, source_label)
            return
        if fetched.fetch_status == SourceStatus.FILTERED_EMPTY:
            result.filtered_empty_users.append(username)
            result.source_statuses[username] = SourceStatus.FILTERED_EMPTY
            self._host._log_verbose_info(
                f"[NitterTweets] 定时检查 {source_label} 的结果全部被过滤，保留当前水位"
            )
            return
        result.no_new_users.append(username)
        result.source_statuses[username] = SourceStatus.NO_NEW
        self._host._log_verbose_info(
            f"[NitterTweets] 定时检查无新推文: group={group.group_id}, "
            f"source={source_label}"
        )
        seen_map[username] = self._host._merge_seen_ids(scanned_ids, seen_ids)
        await self._host._put_seen_map(group.group_id, seen_map)
        if scanned_ids:
            await self._host._set_scan_watermark(group.group_id, username, anchor_ids)

    async def commit_baseline_rebuild(
        self,
        *,
        group: ScheduleGroup,
        username: str,
        source_label: str,
        seen_map: dict[str, list[str]],
        baseline_ids: list[str],
        result: ScheduledCheckResult,
        outcome_note: str,
    ) -> bool:
        """无额度时立即重建，有额度时由投递后的检查调用。写入失败保留旧水位。"""
        try:
            rebuilt_count = await self._host._rebuild_scan_baseline(
                group.group_id,
                username,
                seen_map,
                baseline_ids,
            )
        except Exception as exc:
            result.source_statuses[username] = SourceStatus.BASELINE_REBUILD_FAILED
            result.baseline_rebuild_failed_users[username] = (
                f"写入新基准失败，保留旧水位: {exc}"
            )
            safe_block_log(
                "warning",
                f"[NitterTweets] 定时抓取 {source_label} 扫描未完整，"
                f"自动重建基准未完成: {exc}",
            )
            return False
        result.baseline_rebuilt_users[username] = rebuilt_count
        result.source_statuses[username] = SourceStatus.BASELINE_REBUILT
        safe_block_log(
            "warning",
            f"[NitterTweets] 定时抓取 {source_label} 扫描未完整，{outcome_note}",
        )
        return True

    async def limit_group_candidates(
        self,
        group: ScheduleGroup,
        batches: list[PendingTweetBatch],
        seen_map: dict[str, list[str]],
        result: ScheduledCheckResult,
    ) -> dict[str, str]:
        """原地筛选批次，返回每条入选推文的唯一投递来源。"""
        await self._remove_handled_copies(group, batches, seen_map)
        await self._filter_sensitive(group, batches, seen_map, result)
        # The first source owns delivery. Other sources commit their copy only
        # after the owner's selected tweet reaches a terminal send outcome.
        candidates: dict[str, tuple[PendingTweetBatch, int, TweetItem]] = {}
        for batch in batches:
            for index, tweet in enumerate(batch.tweets):
                candidates.setdefault(tweet.status_id, (batch, index, tweet))
        ranked = sorted(
            candidates.values(),
            key=lambda item: (
                self._host._parse_numeric_status_id(item[2].status_id) or 0
            ),
            reverse=True,
        )
        limit = group.max_tweets_per_check
        selected_entries = ranked[:limit] if limit > 0 else ranked
        owners = {
            tweet.status_id: batch.username for batch, _, tweet in selected_entries
        }
        selected = {(id(batch), index) for batch, index, _ in selected_entries}
        for batch in batches:
            dropped = [
                tweet.status_id
                for tweet in batch.tweets
                if tweet.status_id not in owners
            ]
            if dropped:
                await self._host.storage.mark_schedule_tweets(
                    group.group_id, batch.username, dropped, "limit_skipped"
                )
            await self._host._store_incremental_seen_ids(
                group.group_id, batch.username, dropped, seen_map, handled=True
            )
            batch.tweets = [
                tweet
                for index, tweet in enumerate(batch.tweets)
                if (id(batch), index) in selected
            ]
        batches[:] = [batch for batch in batches if batch.tweets]
        result.selected_tweet_count = len(owners)
        result.limit_skipped_count = len(candidates) - len(owners)
        return owners

    async def _remove_handled_copies(
        self,
        group: ScheduleGroup,
        batches: list[PendingTweetBatch],
        seen_map: dict[str, list[str]],
    ) -> None:
        # Baselines stay source-scoped. Terminal handling can repair copies
        # left by an interrupted check without delivering the post again.
        handled_getter = getattr(self._host.storage, "get_group_handled_seen_map", None)
        handled_map = (
            await handled_getter(group.group_id) if callable(handled_getter) else {}
        )
        handled_ids = {
            status_id
            for username in group.account_keys
            for status_id in handled_map.get(username, [])
        }
        for batch in batches:
            durable = await self._host.storage.get_schedule_tweet_states(
                group.group_id, [tweet.status_id for tweet in batch.tweets]
            )
            handled_copies = [
                tweet.status_id
                for tweet in batch.tweets
                if tweet.status_id in handled_ids
                or durable.get(tweet.status_id, "retry") != "retry"
            ]
            await self._host._store_incremental_seen_ids(
                group.group_id, batch.username, handled_copies, seen_map, handled=True
            )
            handled_set = set(handled_copies)
            batch.tweets = [
                tweet for tweet in batch.tweets if tweet.status_id not in handled_set
            ]

    async def _filter_sensitive(
        self,
        group: ScheduleGroup,
        batches: list[PendingTweetBatch],
        seen_map: dict[str, list[str]],
        result: ScheduledCheckResult,
    ) -> None:
        sensitive_ids = (
            {
                tweet.status_id
                for batch in batches
                for tweet in batch.tweets
                if tweet.possibly_sensitive is True
            }
            if group.filter_sensitive_enabled
            else set()
        )
        for batch in batches:
            filtered = [
                tweet.status_id
                for tweet in batch.tweets
                if tweet.status_id in sensitive_ids
            ]
            if not filtered:
                continue
            await self._host.storage.mark_schedule_tweets(
                group.group_id, batch.username, filtered, "sensitive_filtered"
            )
            await self._host._store_incremental_seen_ids(
                group.group_id, batch.username, filtered, seen_map, handled=True
            )
            batch.tweets = [
                tweet for tweet in batch.tweets if tweet.status_id not in sensitive_ids
            ]
            if not batch.tweets:
                result.filtered_empty_users.append(batch.username)
                result.source_statuses[batch.username] = SourceStatus.FILTERED_EMPTY
        result.sensitive_filtered = len(sensitive_ids)
