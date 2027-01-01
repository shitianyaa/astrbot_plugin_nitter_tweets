from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

try:
    from ..shared import (
        TweetItem,
        format_subscription_count,
        format_subscription_source,
        redact_instance_urls,
        sanitize_diagnostic,
    )
    from ..shared.delivery_trace import DeliveryTrace
    from ..shared.group_ids import DEFAULT_GROUP_NAME, GLOBAL_GROUP_ID
    from .formatting import _format_limited_values
except ImportError:
    from scheduler.formatting import _format_limited_values
    from shared import (
        TweetItem,
        format_subscription_count,
        format_subscription_source,
        redact_instance_urls,
        sanitize_diagnostic,
    )
    from shared.delivery_trace import DeliveryTrace
    from shared.group_ids import DEFAULT_GROUP_NAME, GLOBAL_GROUP_ID

if TYPE_CHECKING:
    # 只用于注解。运行时不导入，避免 scheduler.models 反向拉起 ai（ai → config，
    # 而 config 对 scheduler 已经只保留 TYPE_CHECKING 依赖）。
    try:
        from ..ai import TranslationReport
    except ImportError:
        from ai import TranslationReport


class SourceStatus:
    """Per-source check outcomes, shared by the fetch and scheduling layers.

    Attribute access rather than bare literals: a mistyped status would
    otherwise be counted under a name no formatter knows about and vanish from
    every summary, so the miscount is the only symptom.
    """

    # Fetch classification (`UserFetchResult.fetch_status`).
    SUCCESS = "success"
    EMPTY = "empty"
    FILTERED_EMPTY = "filtered_empty"
    INCOMPLETE = "incomplete"
    # Refined once the scheduler knows what happened to the fetched tweets.
    UPDATED = "updated"
    NO_NEW = "no_new"
    INITIALIZED = "initialized"
    BASELINE_REBUILT = "baseline_rebuilt"
    BASELINE_REBUILD_FAILED = "baseline_rebuild_failed"
    DELIVERY_FAILED = "delivery_failed"
    FAILED = "failed"


# Per-source check outcomes, ordered from "healthy" to "needs attention".
# Insertion order drives both the log summary and the user-facing message so
# the two never disagree; the values are the labels shown to users.
_SOURCE_STATUS_LABELS: dict[str, str] = {
    SourceStatus.UPDATED: "发现更新",
    # Provisional status written right after a successful fetch; normally
    # refined to updated / no_new / initialized before the check ends.  Kept
    # in the table so a leaked provisional value is still counted, not dropped.
    SourceStatus.SUCCESS: "抓取成功",
    SourceStatus.NO_NEW: "正常无更新",
    SourceStatus.INITIALIZED: "首次初始化",
    SourceStatus.EMPTY: "返回空结果",
    SourceStatus.FILTERED_EMPTY: "过滤后为空",
    SourceStatus.INCOMPLETE: "扫描未完整",
    SourceStatus.BASELINE_REBUILT: "已重建基准",
    SourceStatus.BASELINE_REBUILD_FAILED: "基准未重建",
    SourceStatus.DELIVERY_FAILED: "发送未完成",
    SourceStatus.FAILED: "抓取失败",
}


@dataclass(slots=True)
class ScheduledPushResult:
    username: str
    new_count: int
    success_targets: int
    total_targets: int
    batch_key: str = field(default="", repr=False, compare=False)


@dataclass(slots=True)
class PendingTweetBatch:
    username: str
    instance: str
    tweets: list
    fetched_ids: list[str]
    seen_ids: list[str]
    delivered_targets: set[str] = field(default_factory=set)
    account_index: int = 0
    account_total: int = 0
    tweet_index: int = 0
    tweet_total: int = 0
    media_only: bool = False
    hide_media_text: bool = False
    omit_status_url: bool = True
    hide_original_when_translated: bool = False
    media_status: str = "ready"
    media_cleaned: bool = field(default=False, repr=False, compare=False)


@dataclass(slots=True)
class PendingBaselineRebuild:
    """A List source whose scan never reached the old watermark.

    `max_tweets_per_check > 0` still delivers up to that many tweets, so the
    rebuild has to wait until sending finishes: `selected_ids` collects what
    was queued, and the baseline is only rewritten once every one of those IDs
    made it into seen (i.e. all targets reached a terminal handled state).
    """

    baseline_ids: list[str]
    selected_ids: set[str] = field(default_factory=set)


@dataclass(slots=True)
class BatchSummaryTracker:
    text: str = ""
    delivered_targets: set[str] = field(default_factory=set)

    def for_target(self, target: str) -> str:
        if not self.text or target in self.delivered_targets:
            return ""
        return self.text

    def mark_delivered(self, target: str) -> None:
        if self.text:
            self.delivered_targets.add(target)


@dataclass(slots=True)
class ScheduledCheckResult:
    reason: str
    group_id: str = GLOBAL_GROUP_ID
    group_name: str = DEFAULT_GROUP_NAME
    group_type: str = "blogger"
    users: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    invalid_targets: list[str] = field(default_factory=list)
    available_groups: list[str] = field(default_factory=list)
    # Fixed RSS first-page size used by the background scanner.
    fetch_limit: int = 0
    max_tweets_per_check: int = 0
    selected_tweet_count: int = 0
    limit_skipped_count: int = 0
    historical_skipped: int = 0
    recovery_observed: int = 0
    recovered_baselines: set[str] = field(default_factory=set)
    prepare_exhausted: int = 0
    prepare_exhausted_details: list[str] = field(default_factory=list)
    stopped_stage: str = ""
    platform_submissions: int = 0
    target_outcomes: dict[str, set[str]] = field(default_factory=dict)
    delivery_outcomes: Counter[str] = field(default_factory=Counter)
    cleared_delivery_intents: int = 0
    skipped_reason: str = ""
    initialized_users: dict[str, int] = field(default_factory=dict)
    no_new_users: list[str] = field(default_factory=list)
    empty_users: list[str] = field(default_factory=list)
    filtered_empty_users: list[str] = field(default_factory=list)
    failed_users: dict[str, str] = field(default_factory=dict)
    source_statuses: dict[str, str] = field(default_factory=dict)
    source_instance_numbers: dict[str, int] = field(default_factory=dict)
    source_attempts: dict[str, list[str]] = field(default_factory=dict)
    baseline_rebuilt_users: dict[str, int] = field(default_factory=dict)
    baseline_rebuild_failed_users: dict[str, str] = field(default_factory=dict)
    pushes: list[ScheduledPushResult] = field(default_factory=list)
    push_mode: str = "per_user"
    merge_tweet_threshold: int = 0
    merged_push_success_targets: int = 0
    merged_push_total_targets: int = 0
    delivery_warnings: list[str] = field(default_factory=list)
    plain_text_filtered: int = 0
    retweet_filtered: int = 0
    sensitive_filtered: int = 0
    target_blocked_filtered: int = 0
    media_only_skipped: int = 0
    media_only_retrying: int = 0

    @property
    def new_tweet_count(self) -> int:
        return sum(push.new_count for push in self.pushes)

    @property
    def pushed_target_successes(self) -> int:
        per_user_successes = sum(push.success_targets for push in self.pushes)
        if self.push_mode == "merged":
            return self.merged_push_success_targets
        if self.push_mode == "mixed":
            return per_user_successes + self.merged_push_success_targets
        return per_user_successes

    @property
    def pushed_target_attempts(self) -> int:
        per_user_attempts = sum(push.total_targets for push in self.pushes)
        if self.push_mode == "merged":
            return self.merged_push_total_targets
        if self.push_mode == "mixed":
            return per_user_attempts + self.merged_push_total_targets
        return per_user_attempts

    def _target_counts(self) -> Counter[str]:
        counts = Counter()
        for statuses in self.target_outcomes.values():
            if "uncertain" in statuses:
                counts["待核实"] += 1
            elif statuses == {"success"}:
                counts["完整送达"] += 1
            elif statuses & {"success", "partial_failed"}:
                counts["部分送达"] += 1
            else:
                counts["失败"] += 1
        return counts

    def _target_summary(self) -> str:
        counts = self._target_counts()
        return "，".join(
            f"{label} {counts[label]} 个目标"
            for label in ("完整送达", "部分送达", "失败", "待核实")
            if counts[label]
        )

    @property
    def needs_attention(self) -> bool:
        """Return whether the result contains an operational warning or failure."""
        return bool(
            self.failed_users
            or self.baseline_rebuilt_users
            or self.baseline_rebuild_failed_users
            or self.invalid_targets
            or self.delivery_warnings
            or self.media_only_retrying
            or self.prepare_exhausted
            or any(
                self.delivery_outcomes[key]
                for key in ("uncertain", "failed", "partial_failed", "skipped")
            )
            or self.pushed_target_successes < self.pushed_target_attempts
            or self.skipped_reason
            in {
                "storage_not_ready",
                "unknown_group",
                "no_push_targets",
                "push_storage_failed",
            }
        )

    @property
    def checked_user_count(self) -> int:
        return (
            len(self.initialized_users)
            + len(self.no_new_users)
            + len(self.empty_users)
            + len(self.filtered_empty_users)
            + len(self.failed_users)
            + len(self.baseline_rebuilt_users)
            + len(self.baseline_rebuild_failed_users)
            + len(self.pushes)
        )

    def has_visible_no_update(self) -> bool:
        return (
            not self.skipped_reason
            and self.targets
            and self.new_tweet_count == 0
            and not self.baseline_rebuilt_users
            and not self.baseline_rebuild_failed_users
            and not self.failed_users
            and (
                bool(self.initialized_users)
                or bool(self.no_new_users)
                or bool(self.empty_users)
                or bool(self.filtered_empty_users)
            )
        )

    def _source_status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for username in self.users:
            status = self.source_statuses.get(username)
            if status:
                counts[status] = counts.get(status, 0) + 1
        return counts

    def _source_status_summary(self) -> str:
        counts = self._source_status_counts()
        return (
            ",".join(
                f"{status}:{counts[status]}"
                for status in _SOURCE_STATUS_LABELS
                if counts.get(status)
            )
            or "unknown"
        )

    def _source_status_message(self) -> str:
        counts = self._source_status_counts()
        return (
            "、".join(
                f"{label} {counts[status]} 个"
                for status, label in _SOURCE_STATUS_LABELS.items()
                if counts.get(status)
            )
            or "暂无结果"
        )

    def _watermark_counts(self) -> dict[str, int]:
        counts = {"advanced": 0, "rebuilt": 0, "initialized": 0, "unchanged": 0}
        for username in self.users:
            if username in self.baseline_rebuilt_users:
                counts["rebuilt"] += 1
            elif username in self.initialized_users:
                counts["initialized"] += 1
            elif self.source_statuses.get(username) in {
                SourceStatus.UPDATED,
                SourceStatus.NO_NEW,
            }:
                counts["advanced"] += 1
            else:
                counts["unchanged"] += 1
        return counts

    def _watermark_summary(self) -> str:
        counts = self._watermark_counts()
        return ",".join(f"{name}:{count}" for name, count in counts.items() if count)

    def _watermark_message(self) -> str:
        labels = {
            "advanced": "已确认",
            "rebuilt": "已重建",
            "initialized": "已初始化",
            "unchanged": "未更新",
        }
        counts = self._watermark_counts()
        return (
            "、".join(
                f"{labels[name]} {count} 个" for name, count in counts.items() if count
            )
            or "暂无结果"
        )

    def format_log_summary(self) -> str:
        if self.skipped_reason:
            return (
                "[NitterTweets] 定时检查已跳过: "
                f"group={self.group_id}, type={self.group_type}, "
                f"reason={self.skipped_reason}, sources={len(self.users)}, "
                f"targets={len(self.targets)}, invalid_targets={len(self.invalid_targets)}"
            )

        warning_part = (
            f", warnings={len(self.delivery_warnings)}"
            if self.delivery_warnings
            else ""
        )
        filtered_part = (
            f", filtered_plain_text={self.plain_text_filtered}"
            if self.plain_text_filtered
            else ""
        )
        retweet_part = (
            f", filtered_reposts={self.retweet_filtered}"
            if self.retweet_filtered
            else ""
        )
        target_blocked_part = (
            f", target_blocked={self.target_blocked_filtered}"
            if self.target_blocked_filtered
            else ""
        )
        sensitive_part = (
            f", filtered_sensitive={self.sensitive_filtered}"
            if self.sensitive_filtered
            else ""
        )
        media_part = (
            f", media_skipped={self.media_only_skipped}, "
            f"media_retrying={self.media_only_retrying}, "
            f"prepare_exhausted={self.prepare_exhausted}"
            if self.media_only_skipped
            or self.media_only_retrying
            or self.prepare_exhausted
            else ""
        )
        reason_display = "手动检查" if self.reason.startswith("manual") else self.reason
        return (
            "[NitterTweets] 定时检查完成: "
            f"group={self.group_id}, type={self.group_type}, reason={reason_display}, "
            f"sources={len(self.users)}, targets={len(self.targets)}, "
            f"checked={self.checked_user_count}, initialized={len(self.initialized_users)}, "
            f"new_tweets={self.new_tweet_count}, no_new={len(self.no_new_users)}, "
            f"group_limit={self.max_tweets_per_check}, selected={self.selected_tweet_count}, "
            f"limit_skipped={self.limit_skipped_count}, "
            f"historical_skipped={self.historical_skipped}, "
            f"recovery_observed={self.recovery_observed}, "
            f"empty={len(self.empty_users)}, "
            f"filtered_empty={len(self.filtered_empty_users)}, "
            f"failed={len(self.failed_users)}, "
            f"status={self._source_status_summary()}, "
            f"watermark={self._watermark_summary()}, "
            f"baseline_rebuilt={len(self.baseline_rebuilt_users)}, "
            f"baseline_rebuild_failed={len(self.baseline_rebuild_failed_users)}, "
            f"push_mode={self.push_mode}, "
            f"qq_merge_threshold={self.merge_tweet_threshold}, "
            f"push_success={self.pushed_target_successes}/{self.pushed_target_attempts}, "
            f"invalid_targets={len(self.invalid_targets)}{warning_part}"
            f"{filtered_part}{retweet_part}{sensitive_part}{target_blocked_part}{media_part}"
        )

    def format_structured_task_log(
        self,
        duration_ms: float | None = None,
        *,
        delivery_trace: DeliveryTrace | None = None,
    ) -> str:
        """Format a complete, sanitized multi-line check summary."""
        type_map = {
            "blogger": "博主推文",
            "list": "Twitter List",
        }
        type_cn = type_map.get(self.group_type, self.group_type)
        sources_count = len(self.users)

        title = (
            "推文检查中止"
            if self.stopped_stage
            else "检查跳过"
            if self.skipped_reason
            else "推文检查任务完成"
        )
        lines = [f"[NitterTweets] {title}"]
        group_display = sanitize_diagnostic(f"{self.group_name} ({self.group_id})")
        lines.append(f"  分组名称: {group_display}")
        lines.append(f"  订阅类型: {type_cn} (共 {sources_count} 个源)")

        reason_display = (
            "手动检查"
            if self.reason.startswith("manual")
            else f"定时检查 ({self.reason})"
            if self.reason.startswith("interval") or self.reason.startswith("cron")
            else self.reason
        )
        lines.append(f"  触发原因: {sanitize_diagnostic(reason_display)}")
        lines.append(
            f"  分组额度: {self.max_tweets_per_check or '不限'}，入选 {self.selected_tweet_count}，超额跳过 {self.limit_skipped_count}"
        )
        if self.skipped_reason:
            state = "已中止" if self.stopped_stage else "已跳过"
            reason = {
                "push_paused": "订阅推送已暂停",
                "group_disabled": "分组已停用",
                "push_stopped": "订阅推送已停止",
                "push_storage_failed": "投递记录写入失败",
            }.get(self.skipped_reason, self.skipped_reason)
            lines.append(f"  执行状态: {state}（{sanitize_diagnostic(reason)}）")
            lines.append(
                f"  目标统计: 有效 {len(self.targets)} 个, "
                f"无效 {len(self.invalid_targets)} 个"
            )

        all_failed = (
            bool(self.failed_users) and set(self.users) <= self.failed_users.keys()
        )
        counts = self._target_counts()
        if not self.skipped_reason:
            attention = self.needs_attention or (
                delivery_trace and delivery_trace.warnings
            )
            state = "需关注" if attention else "正常完成"
            if not self.stopped_stage:
                if all_failed:
                    state = "抓取失败"
                elif counts["待核实"]:
                    state = "投递待核实"
                elif counts["部分送达"] or (counts["完整送达"] and counts["失败"]):
                    state = "部分送达"
                elif counts["失败"]:
                    state = "发送失败"
                elif not attention and (
                    any(
                        any(item.endswith("=成功") for item in attempts)
                        and any(
                            item.partition("=")[2].startswith(("失败", "跳过"))
                            for item in attempts
                        )
                        for attempts in self.source_attempts.values()
                    )
                    or (
                        delivery_trace
                        and (delivery_trace.splits or delivery_trace.recoveries)
                    )
                ):
                    state = "正常完成（已恢复）"
            lines.append(f"  执行状态: {state}")
            if self.users:
                lines.append(f"  抓取状态: {self._source_status_message()}")

        # 相同路径和原因只在摘要出现一次；完整逐源记录由 runner 写 DEBUG。
        successful_instances: list[str] = []
        routes: dict[str, list[str]] = {}
        failures: dict[str, str] = {}
        fx_failed = fx_skipped = fx_recovered = 0
        if self.source_attempts:
            for source_name, attempts in self.source_attempts.items():
                if not attempts:
                    continue
                if attempts[0].startswith(("FxTwitter=失败", "FxTwitter=跳过")):
                    if attempts[0].startswith("FxTwitter=跳过"):
                        fx_skipped += 1
                    else:
                        fx_failed += 1
                    if any(item.endswith("=成功") for item in attempts[1:]):
                        fx_recovered += 1
                for item in attempts:
                    inst, separator, status = str(item).partition("=")
                    if separator and status == "成功":
                        if inst in (
                            "合并RSS",
                            "单账号RSS",
                            "ListRSS",
                            "HTML",
                        ) or inst.startswith("#"):
                            number = self.source_instance_numbers.get(source_name)
                            inst = f"Nitter #{number}" if number else "Nitter"
                        if inst not in successful_instances:
                            successful_instances.append(inst)
                if len(attempts) > 1:
                    label = sanitize_diagnostic(self._subscription_label(source_name))
                    trace_parts: list[str] = []
                    for item in attempts:
                        host, separator, status = str(item).partition("=")
                        outcome, _, reason = status.partition(":")
                        if separator and outcome in {"失败", "跳过"} and reason:
                            failure = sanitize_diagnostic(
                                redact_instance_urls(f"{host}: {reason.strip()}")
                            )
                            ref = failures.setdefault(
                                failure,
                                f"原因{len(failures) + 1}"
                                if len(failures) < 5
                                else "详情见 DEBUG",
                            )
                            status = f"{outcome}/{ref}"
                        trace_parts.append(
                            f"{sanitize_diagnostic(host)}[{sanitize_diagnostic(status)}]"
                            if separator
                            else sanitize_diagnostic(item)
                        )
                    trace_str = " ➔ ".join(trace_parts)
                    routes.setdefault(trace_str, []).append(label)

        if fx_skipped:
            lines.append(
                f"  FxTwitter 熔断: 请求失败 {fx_failed} 个源，跳过 {fx_skipped} 个源，"
                f"补查成功 {fx_recovered} 个源"
            )
        if successful_instances:
            lines.append(
                "  生效实例: "
                + ", ".join(
                    sanitize_diagnostic(x) for x in sorted(successful_instances)
                )
            )
        if routes:
            route_lines = [
                f"{_format_limited_values(labels, limit=3)}"
                f"（共 {len(labels)} 个源）: {trace}"
                for trace, labels in routes.items()
            ]
            lines.append(
                "  轮换轨迹: "
                + _format_limited_values(route_lines, limit=5, separator="; ")
            )
        if failures:
            lines.append(
                "  回退原因: "
                + _format_limited_values(
                    [f"{ref}: {error}" for error, ref in failures.items()],
                    limit=5,
                    separator="; ",
                )
            )

        if self.users:
            lines.append(f"  水位状态: {self._watermark_message()}")

        stats = []
        if not self.stopped_stage:
            stats.append(
                f"发现新推文 {self.new_tweet_count} 条"
                if self.new_tweet_count
                else "未能确认更新"
                if all_failed
                else "已检查成功的来源未发现新推文"
                if self.failed_users
                else "无新推文"
            )
        if self.initialized_users:
            stats.append(f"首次初始化 {len(self.initialized_users)} 个源")
        if self.no_new_users:
            stats.append(f"正常无更新 {len(self.no_new_users)} 个源")
        if self.empty_users:
            stats.append(f"返回空结果 {len(self.empty_users)} 个源")
        if self.filtered_empty_users:
            stats.append(f"过滤后为空 {len(self.filtered_empty_users)} 个源")
        if self.failed_users:
            stats.append(f"抓取失败 {len(self.failed_users)} 个源")
        if self.retweet_filtered:
            stats.append(f"过滤转推 {self.retweet_filtered} 条")
        if self.sensitive_filtered:
            stats.append(f"过滤敏感推文 {self.sensitive_filtered} 条")
        if self.plain_text_filtered:
            stats.append(f"过滤纯文本 {self.plain_text_filtered} 条")
        if stats:
            lines.append(f"  推文统计: {'; '.join(stats)}")

        # Delivery outcomes count each tweet at each target.
        if self.stopped_stage:
            stage = {"fetch": "抓取", "prepare": "准备", "send": "发送"}.get(
                self.stopped_stage, self.stopped_stage
            )
            lines.append(
                f"  停止阶段: {stage}，已提交平台请求 {self.platform_submissions} 次"
            )
            counts = self.delivery_outcomes
            lines.append(
                f"  已记录投递: 成功 {counts['success']} 条，部分送达 {counts['partial_failed']} 条，"
                f"失败 {counts['failed']} 条，待核实 {counts['uncertain']} 条，"
                f"跳过 {counts['skipped']} 条，"
                f"本批未提交 {self.cleared_delivery_intents} 条"
            )
        elif counts and (
            counts["部分送达"]
            or counts["待核实"]
            or counts["失败"]
            or len(self.target_outcomes) != self.pushed_target_attempts
        ):
            lines.append("  推送结果: " + self._target_summary())
            lines.append(
                "  投递统计: "
                + "，".join(
                    f"{label} {self.delivery_outcomes[key]} 次"
                    for key, label in (
                        ("success", "成功"),
                        ("partial_failed", "部分送达"),
                        ("failed", "失败"),
                        ("uncertain", "待核实"),
                        ("skipped", "跳过"),
                    )
                    if self.delivery_outcomes[key]
                )
            )
        elif self.pushed_target_attempts > 0:
            lines.append(
                f"  推送结果: 成功推送 {self.pushed_target_successes}/{self.pushed_target_attempts} 个目标"
            )
        elif self.new_tweet_count > 0:
            lines.append("  推送结果: 未调用发送（无有效目标或全部被过滤）")
        elif self.failed_users:
            lines.append(
                "  推送结果: 未触发推送（抓取失败）"
                if all_failed
                else "  推送结果: 未触发推送（部分来源抓取失败）"
            )
        else:
            lines.append("  推送结果: 未触发推送（无新推文）")

        filter_stats: list[str] = []
        if self.target_blocked_filtered:
            filter_stats.append(f"目标黑名单过滤 {self.target_blocked_filtered} 条")
        if self.media_only_skipped:
            filter_stats.append(f"仅媒体策略跳过 {self.media_only_skipped} 条")
        if self.media_only_retrying:
            filter_stats.append(f"媒体待重试 {self.media_only_retrying} 条")
        if self.prepare_exhausted:
            filter_stats.append(f"媒体准备重试耗尽 {self.prepare_exhausted} 条")
        if self.historical_skipped:
            filter_stats.append(f"历史推文过滤 {self.historical_skipped} 条")
        if self.recovered_baselines:
            lines.append(f"  恢复扫描: 共观察到 {self.recovery_observed} 条推文")
        if self.delivery_outcomes["uncertain"] and not self.stopped_stage:
            lines.append(f"  投递待核实: {self.delivery_outcomes['uncertain']} 条")
        if filter_stats:
            lines.append(f"  过滤统计: {'; '.join(filter_stats)}")

        lines.extend(
            "  " + sanitize_diagnostic(line) for line in self._baseline_rebuild_lines()
        )

        if self.baseline_rebuild_failed_users:
            failed_rebuilds = [
                sanitize_diagnostic(f"{self._subscription_label(user)}: {error}")
                for user, error in self.baseline_rebuild_failed_users.items()
            ]
            lines.append(
                "  基准重建失败: "
                + _format_limited_values(failed_rebuilds, limit=5, separator="; ")
            )

        if self.invalid_targets:
            invalid_targets = [
                sanitize_diagnostic(value)
                for value in dict.fromkeys(self.invalid_targets)
            ]
            lines.append(
                "  无效推送目标: "
                + _format_limited_values(invalid_targets, limit=5, separator="; ")
            )

        if self.delivery_warnings:
            warning_items = [
                sanitize_diagnostic(value)
                for value in dict.fromkeys(self.delivery_warnings)
            ]
            lines.append(
                "  发送状态提示: "
                + _format_limited_values(warning_items, limit=5, separator="; ")
            )

        if delivery_trace:
            lines.extend(delivery_trace.lines())

        if self.prepare_exhausted_details:
            lines.append(
                "  准备失败详情: "
                + _format_limited_values(
                    self.prepare_exhausted_details, limit=3, separator="; "
                )
            )

        # Failures detail
        if self.failed_users:
            failed_items = [
                sanitize_diagnostic(
                    redact_instance_urls(f"{self._failure_label(user)}: {error}")
                )
                for user, error in self.failed_users.items()
                if not self._failure_in_trace(user, error)
            ]
            if failed_items:
                lines.append(
                    "  失败详情: "
                    + _format_limited_values(failed_items, limit=3, separator="; ")
                )

        # Elapsed
        if duration_ms is not None:
            try:
                ms = max(0.0, float(duration_ms))
            except (TypeError, ValueError):
                ms = 0.0
            elapsed_str = (
                f"{ms / 1000:.1f} 秒" if ms >= 1000 else f"{int(round(ms))} 毫秒"
            )
            lines.append(f"  任务耗时: {elapsed_str}")

        return "\n".join(lines)

    def _failure_in_trace(self, user: str, error: str) -> bool:
        attempts = self.source_attempts.get(user, ())
        # RSS/HTML failures contain the reversed Nitter attempts, optionally
        # preceded in the trace by another backend. Reasons may contain "; ".
        if len(attempts) < 2 or not error or "=失败:" not in error:
            return False
        return any(
            error == redact_instance_urls("; ".join(reversed(attempts[start:])))
            for start in range(len(attempts))
        )

    def _failure_label(self, user: str) -> str:
        source = str(user or "").strip()
        status_suffix = ""
        known_sources = {str(item or "").strip() for item in self.users}
        if source not in known_sources and ":" in source:
            candidate_source, candidate_suffix = source.rsplit(":", 1)
            if candidate_source in known_sources and (
                candidate_suffix.isdigit() or candidate_suffix.startswith("index-")
            ):
                source = candidate_source
                status_suffix = f"（推文 {candidate_suffix}）"
        return format_subscription_source(source, self.group_type) + status_suffix

    def _subscription_label(self, user: str) -> str:
        user = str(user or "").strip()
        if user.startswith("list:"):
            return f"List {user[5:]}"
        return self._failure_label(user)

    def _baseline_rebuild_lines(self) -> list[str]:
        recovered = []
        incomplete = []
        for user, count in self.baseline_rebuilt_users.items():
            items = recovered if user in self.recovered_baselines else incomplete
            items.append(f"{self._subscription_label(user)} {count} 个第一页基线 ID")
        lines = []
        if recovered:
            lines.append(
                "恢复检查，已重建基线: "
                + _format_limited_values(recovered)
                + "；已跳过积压，下轮继续增量推送"
            )
        if incomplete:
            limit = self.max_tweets_per_check
            handling = (
                f"按单轮上限 {limit} 条处理" if limit else "未配置单轮上限，本轮未推送"
            )
            lines.append(
                "扫描未完整，自动重建基准: "
                + _format_limited_values(incomplete)
                + f"；{handling}，旧积压可能被跳过"
            )
        return lines

    def format_message(self, title: str = "Nitter 定时检查结果") -> str:
        lines = [
            title,
            f"分组: {self.group_name} ({self.group_id})",
            f"触发原因: {self.reason}",
            f"订阅数量: {format_subscription_count(len(self.users), self.group_type)}",
            f"推送目标: {len(self.targets)} 个",
        ]
        lines.append(
            f"分组推送上限: {self.max_tweets_per_check or '不限'}，入选 {self.selected_tweet_count} 条，超额跳过 {self.limit_skipped_count} 条"
        )
        if self.fetch_limit:
            lines.append(f"后台首屏扫描: {self.fetch_limit} 条")
        if self.target_blocked_filtered:
            lines.append(f"目标黑名单过滤: {self.target_blocked_filtered} 条")
        if self.sensitive_filtered:
            lines.append(f"敏感推文过滤: {self.sensitive_filtered} 条")
        if self.merge_tweet_threshold > 0:
            lines.append(f"QQ 合并阈值: {self.merge_tweet_threshold} 条及以上")
        else:
            lines.append("QQ 合并阈值: 已关闭")

        if self.source_statuses:
            lines.append(f"抓取状态: {self._source_status_message()}")
            lines.append(f"水位状态: {self._watermark_message()}")

        if self.skipped_reason:
            reason_text = {
                "no_watch_users": "未配置 watch_users",
                "no_watch_lists": "未配置 watch_lists",
                "no_push_targets": "未配置有效 push_targets",
                "check_already_running": "已有一次检查正在运行",
                "storage_not_ready": "调度存储尚未就绪",
                "unknown_group": "未找到指定分组",
                "push_paused": "订阅推送已暂停",
                "push_stopped": "订阅推送已停止",
                "push_storage_failed": "投递记录写入失败，已停止本轮发送",
                "group_disabled": "分组已停用",
            }.get(self.skipped_reason, self.skipped_reason)
            state = "检查中止" if self.stopped_stage else "检查跳过"
            lines.append(f"{state}: {reason_text}")
            if self.available_groups:
                lines.append(
                    "可用分组: " + _format_limited_values(self.available_groups)
                )

        if self.initialized_users:
            items = [
                f"{format_subscription_source(username, self.group_type)}({count} 条)"
                for username, count in self.initialized_users.items()
            ]
            lines.append("首次记录: " + _format_limited_values(items))

        lines.extend(self._baseline_rebuild_lines())

        if self.baseline_rebuild_failed_users:
            items = [
                sanitize_diagnostic(
                    f"{self._subscription_label(user)}: {redact_instance_urls(error)}"
                )
                for user, error in self.baseline_rebuild_failed_users.items()
            ]
            lines.append(
                "扫描未完整，自动重建基准未完成: "
                + _format_limited_values(items, separator="; ")
            )

        if self.pushes and self.push_mode == "merged":
            items = [
                f"{format_subscription_source(item.username, self.group_type)} "
                f"{item.new_count} 条"
                for item in self.pushes
            ]
            lines.append("新推文: " + _format_limited_values(items, separator="; "))
        elif self.pushes:
            items = [
                f"{format_subscription_source(item.username, self.group_type)} "
                f"{item.new_count} 条，推送 {item.success_targets}/{item.total_targets}"
                for item in self.pushes
            ]
            lines.append("新推文: " + _format_limited_values(items, separator="; "))

        if self.merged_push_total_targets:
            lines.append(
                "QQ 合并推送: "
                f"{self.merged_push_success_targets}/{self.merged_push_total_targets}"
            )

        if self.target_outcomes:
            lines.append("投递结果: " + self._target_summary())

        if self.no_new_users:
            lines.append(
                "无新推文: "
                + _format_limited_values(
                    [
                        format_subscription_source(user, self.group_type)
                        for user in self.no_new_users
                    ]
                )
            )

        if self.empty_users:
            lines.append(
                "订阅源返回空结果: "
                + _format_limited_values(
                    [
                        format_subscription_source(user, self.group_type)
                        for user in self.empty_users
                    ]
                )
            )

        if self.filtered_empty_users:
            lines.append(
                "订阅源结果全部被过滤: "
                + _format_limited_values(
                    [
                        format_subscription_source(user, self.group_type)
                        for user in self.filtered_empty_users
                    ]
                )
            )

        if self.source_attempts:
            attempts = [
                f"{self._subscription_label(user)}: {'；'.join(details)}"
                for user, details in self.source_attempts.items()
                if details
            ]
            if attempts:
                lines.append(
                    "实例结果: "
                    + _format_limited_values(attempts, limit=5, separator="; ")
                )

        if self.failed_users:
            items = [
                sanitize_diagnostic(
                    f"{self._failure_label(user)}: {redact_instance_urls(error)}"
                )
                for user, error in self.failed_users.items()
            ]
            lines.append("失败: " + _format_limited_values(items, separator="; "))

        if self.invalid_targets:
            lines.append(
                "无效推送目标: " + _format_limited_values(self.invalid_targets)
            )

        if (
            not self.skipped_reason
            and self.new_tweet_count == 0
            and self.no_new_users
            and len(self.no_new_users) == len(self.users)
            and not self.initialized_users
            and not self.empty_users
            and not self.filtered_empty_users
            and not self.failed_users
            and not self.baseline_rebuilt_users
            and not self.baseline_rebuild_failed_users
        ):
            lines.append("本次没有发现需要推送的新推文。")

        return "\n".join(lines)


@dataclass(slots=True)
class SchedulerTaskError:
    message: str
    kind: str = ""

    @classmethod
    def from_exception(cls, exc: Exception) -> SchedulerTaskError:
        return cls(message=str(exc), kind=type(exc).__name__)


@dataclass(slots=True)
class UserFetchResult:
    index: int
    username: str
    instance: str = ""
    tweets: list[TweetItem] = field(default_factory=list)
    scanned_status_ids: list[str] = field(default_factory=list)
    anchor_status_ids: list[str] = field(default_factory=list)
    latest_status_id: str = ""
    scan_complete: bool = True
    plain_text_filtered: int = 0
    error: SchedulerTaskError | None = None
    # HTML keeps these internal counters so a List's first RT-only
    # response can be distinguished from a genuinely empty page.
    retweet_filtered: int = 0
    html_raw_item_count: int = 0
    fetch_status: str = ""
    host_attempts: list[str] = field(default_factory=list)
    # Fx / 博主 HTML 已排除可疑置顶项时，候选裁剪须沿用相同的边界。
    boundary_id: str = ""


@dataclass(slots=True)
class PreparedBatchResult:
    batch: PendingTweetBatch
    translation_report: TranslationReport | None = None
    error: SchedulerTaskError | None = None
    media_status: str = "ready"
    media_error: str = ""
