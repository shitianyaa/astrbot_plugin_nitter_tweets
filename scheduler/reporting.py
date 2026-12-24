"""检查结果、任务日志与订阅状态汇报。"""

from __future__ import annotations

try:
    from ..config import config_get, config_set
    from ..config.subscriptions import PushConfigEdit
    from ..media_support.routing import (
        backend_supports_sensitive_filter,
        normalize_fetch_backend,
        resolve_fetch_backend,
    )
    from ..shared import (
        format_subscription_count,
        format_subscription_source,
        safe_block_log,
    )
    from ..shared.delivery_trace import take_delivery_trace
    from ..shared.group_ids import (
        GLOBAL_GROUP_ID,
        is_default_group,
        normalize_group_id,
    )
    from .config import ScheduleGroup, WatchUsersInfo
    from .formatting import (
        _format_limited_values,
        format_group_schedule,
        format_merge_threshold,
    )
    from .models import ScheduledCheckResult
except ImportError:
    from config import config_get, config_set
    from config.subscriptions import PushConfigEdit
    from media_support.routing import (
        backend_supports_sensitive_filter,
        normalize_fetch_backend,
        resolve_fetch_backend,
    )
    from scheduler.config import ScheduleGroup, WatchUsersInfo
    from scheduler.formatting import (
        _format_limited_values,
        format_group_schedule,
        format_merge_threshold,
    )
    from scheduler.models import ScheduledCheckResult
    from shared import (
        format_subscription_count,
        format_subscription_source,
        safe_block_log,
    )
    from shared.delivery_trace import take_delivery_trace
    from shared.group_ids import GLOBAL_GROUP_ID, is_default_group, normalize_group_id


class SchedulerReporter:
    """按需读取调度器的当前分组、配置和推送状态，不缓存配置快照。"""

    def __init__(self, scheduler):
        self._scheduler = scheduler
        self.last_enabled_state: bool | None = None

    @staticmethod
    def log_verbose_info(message: str) -> None:
        safe_block_log("debug", message)

    @staticmethod
    def is_observable_check_reason(reason: str) -> bool:
        normalized = str(reason or "").strip().lower()
        return normalized.startswith("manual")

    def new_check_result(
        self,
        reason: str,
        group: ScheduleGroup,
        target_override: list[str] | None = None,
    ) -> ScheduledCheckResult:
        targets = (
            list(target_override) if target_override is not None else group.targets
        )
        targets = self._scheduler._order_targets_for_push(targets)
        invalid_targets = [] if target_override is not None else group.invalid_targets
        return ScheduledCheckResult(
            reason=reason,
            group_id=group.group_id,
            group_name=group.name,
            group_type=group.group_type,
            users=list(group.account_keys),
            targets=targets,
            invalid_targets=invalid_targets,
            max_tweets_per_check=group.max_tweets_per_check,
        )

    def unknown_group_result(
        self, reason: str, group_name: str
    ) -> ScheduledCheckResult:
        requested = str(group_name or "").strip() or GLOBAL_GROUP_ID
        return ScheduledCheckResult(
            reason=reason,
            group_id=requested,
            group_name=requested,
            group_type="blogger",
            skipped_reason="unknown_group",
            available_groups=[
                f"{group.name} ({group.group_id})"
                for group in self._scheduler._schedule_groups(log_invalid_targets=False)
            ],
            merge_tweet_threshold=self._scheduler._merge_tweet_threshold(),
        )

    def log_check_result(
        self, result: ScheduledCheckResult, duration_ms: float | None = None
    ) -> None:
        for source, attempts in result.source_attempts.items():
            if len(attempts) > 1:
                safe_block_log(
                    "debug",
                    f"[NitterTweets] 抓取完整轨迹: group={result.group_id}, "
                    f"source={source}, attempts={' ➔ '.join(attempts)}",
                )
        trace = take_delivery_trace()
        summary = result.format_structured_task_log(
            duration_ms=duration_ms, delivery_trace=trace
        )
        safe_block_log(
            "warning" if result.needs_attention or trace.warnings else "info",
            summary,
        )

    def log_enabled_state(self, enabled: bool) -> None:
        if self.last_enabled_state is enabled:
            return
        self.last_enabled_state = enabled
        if enabled:
            self.log_verbose_info("[NitterTweets] 调度器已启用分组计划")
        else:
            self.log_verbose_info("[NitterTweets] 调度器闲置，暂无启用的定时计划")

    @staticmethod
    def log_check_started(group: ScheduleGroup) -> None:
        type_map = {
            "blogger": "博主",
            "tag": "标签",
            "list": "List",
        }
        type_cn = type_map.get(group.group_type, group.group_type)
        safe_block_log(
            "info",
            f"[NitterTweets] 开始检查: {group.name}({group.group_id}) · "
            f"{len(group.account_keys)} 个{type_cn}",
        )

    @staticmethod
    def log_check_skipped(
        result: ScheduledCheckResult, storage_error: str = ""
    ) -> None:
        if result.skipped_reason == "storage_not_ready":
            safe_block_log(
                "warning",
                "[NitterTweets] 检查因存储未就绪跳过: "
                f"group_id={result.group_id}, group_type={result.group_type}, "
                f"reason={result.reason}, error={storage_error or 'unknown'}",
            )
        else:
            safe_block_log("warning", result.format_log_summary())

    @staticmethod
    def log_check_exception(
        group: ScheduleGroup, reason: str, duration_ms: float, exc: Exception
    ) -> None:
        safe_block_log(
            "error",
            "[NitterTweets] 检查异常: "
            f"group_id={group.group_id}, group_type={group.group_type}, "
            f"sources={len(group.account_keys)}, targets={len(group.targets)}, "
            f"reason={reason}, duration_ms={duration_ms:.1f}, error={exc}",
        )

    async def status_summary(self) -> str:
        scheduler = self._scheduler
        groups = scheduler._schedule_groups(log_invalid_targets=False)
        if not groups:
            return "Nitter 定时检查状态\n没有可用分组。"

        default_group = next(
            (item for item in groups if is_default_group(item.group_id)), None
        )
        enabled_groups = [item for item in groups if item.enabled]
        total_users = sum(len(item.account_keys) for item in groups)
        subscriptions = [self._group_subscription_info(item) for item in groups]
        total_raw_users = sum(info.raw_count for info in subscriptions)
        total_duplicates = sum(len(info.duplicates) for info in subscriptions)
        total_invalid_users = sum(len(info.invalid_entries) for info in subscriptions)
        total_targets = sum(len(item.targets) for item in groups)
        total_invalid_targets = sum(len(item.invalid_targets) for item in groups)
        backend = getattr(scheduler, "fetch_backend", None)
        backend_str = (
            normalize_fetch_backend(backend)
            if backend
            else resolve_fetch_backend(getattr(scheduler, "config", None))
        )
        if backend_str == "fx":
            backend_desc = "fx (纯 FxTwitter API 抓取)"
        elif backend_str == "nitter":
            backend_desc = "nitter (纯自建 Nitter 实例抓取)"
        else:
            backend_desc = "mix (FxTwitter 优先 + 自建 Nitter 容灾)"
        lines = [
            "Nitter 定时检查状态",
            f"调度器: {'运行中' if scheduler.is_running else '未运行'}",
            f"抓取策略: {backend_desc}",
            f"分组数量: {len(groups)} 个（启用 {len(enabled_groups)} 个）",
            f"QQ 合并阈值: {self._format_merge_threshold(scheduler._merge_tweet_threshold())}",
            (
                "全部分组订阅项: "
                f"{total_users} 个（配置 {total_raw_users} 项，"
                f"重复 {total_duplicates} 项，无效 {total_invalid_users} 项）"
            ),
            f"全部分组推送目标项: {total_targets} 个（无效 {total_invalid_targets} 个）",
            self._target_blacklist_summary(),
        ]
        snapshot = getattr(scheduler, "push_control_snapshot", None)
        if callable(snapshot):
            self._append_push_control_status(lines, groups, await snapshot())
        if default_group is not None:
            lines.append("默认分组详情:")
            self.append_group_status(lines, default_group, backend=backend_str)
        if len(groups) > (1 if default_group is not None else 0):
            lines.append("其他分组详情:")
            for item in groups:
                if (
                    default_group is not None
                    and item.group_id == default_group.group_id
                ):
                    continue
                self.append_group_status(lines, item, backend=backend_str)
        return "\n".join(lines)

    def _target_blacklist_summary(self) -> str:
        reader = getattr(self._scheduler, "config_reader", None)
        try:
            info = reader.parse_target_blocked_users() if reader is not None else None
        except Exception as exc:
            safe_block_log(
                "warning",
                "[NitterTweets] 读取目标作者黑名单失败，"
                f"状态汇总未统计: error={type(exc).__name__}: {exc}",
            )
            return "目标作者黑名单: 读取失败（请查看 AstrBot 日志）"

        blocked_users = info.blocked_users if info else {}
        count = sum(len(users) for users in blocked_users.values())
        return f"目标作者黑名单: {len(blocked_users)} 个目标，{count} 个作者"

    @staticmethod
    def _append_push_control_status(
        lines: list[str], groups: list[ScheduleGroup], control: dict
    ) -> None:
        if control["paused"]:
            lines.append("全局暂停：已生效")
        group_names = {group.group_id: group.name for group in groups}
        if active := control["active"]:
            phase = {
                "fetch": "抓取",
                "prepare": "准备媒体或翻译",
                "send": "发送",
                "stopping": "停止收尾",
            }.get(active["stage"], active["stage"])
            lines.append(
                f"当前任务：{group_names.get(active['group_id'], active['group_id'])} · "
                f"{phase} {active['current']}/{active['total']}"
            )
        for group_id, state in control["groups"].items():
            if state["group_paused"] or state["pending"]:
                details = []
                if state["group_paused"]:
                    details.append("已暂停")
                if state["pending"]:
                    details.append(f"{len(state['pending'])} 个源待重建基线")
                lines.append(
                    f"{group_names.get(group_id, group_id)}：{'，'.join(details)}"
                )

    def deduplicate_watch_users(self) -> WatchUsersInfo:
        info = self.watch_users_info()
        if not info.changed:
            return info

        edit = PushConfigEdit(self._scheduler.config)
        groups = config_get(edit.draft, "tweet_groups", []) or []
        if isinstance(groups, dict):
            groups = [groups]
        elif not isinstance(groups, list):
            groups = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            if (
                normalize_group_id(group.get("group_id") or group.get("name") or "")
                == GLOBAL_GROUP_ID
            ):
                group["watch_users"] = info.users
                config_set(edit.draft, "tweet_groups", groups)
                break
        else:
            info.save_error = "未找到默认分组配置"
            return info

        info.save_error = edit.save()
        info.saved = not info.save_error
        return info

    def watch_users_info(self) -> WatchUsersInfo:
        return self._scheduler._watch_users_info()

    @staticmethod
    def should_notify_no_updates(
        result: ScheduledCheckResult,
        notify_no_updates: bool | None,
        group: ScheduleGroup,
    ) -> bool:
        if notify_no_updates is None:
            notify_no_updates = group.notify_no_updates
        return bool(notify_no_updates and result.has_visible_no_update())

    @staticmethod
    def _format_merge_threshold(threshold: int) -> str:
        return format_merge_threshold(threshold)

    @staticmethod
    def _format_group_schedule(group: ScheduleGroup) -> str:
        return format_group_schedule(group)

    @staticmethod
    def _group_subscription_info(group: ScheduleGroup):
        if group.is_tag_group:
            return group.queries_info
        if group.is_list_group:
            return group.lists_info
        return group.users_info

    def append_group_status(
        self,
        lines: list[str],
        group: ScheduleGroup,
        *,
        backend: str,
    ) -> None:
        type_label = (
            "标签" if group.is_tag_group else "列表" if group.is_list_group else "博主"
        )
        account_count = len(group.account_keys)
        lines.append(
            "- "
            f"{group.name} ({group.group_id}): "
            f"{'启用' if group.enabled else '关闭'}，"
            f"类型 {type_label}，"
            f"订阅 {format_subscription_count(account_count, group.group_type)}，"
            f"目标 {len(group.targets)}，"
            f"{self._format_group_schedule(group)}，"
            f"翻译{'开' if group.translate_enabled else '关'}，"
            f"无更新提示{'开' if group.notify_no_updates else '关'}"
        )
        if group.aliases:
            lines.append("  别名: " + self._format_limited_values(group.aliases))
        info = self._group_subscription_info(group)
        subscription_label = {
            "tag": "搜索订阅",
            "list": "List 订阅",
        }.get(group.group_type, "博主订阅")
        lines.append(
            f"  {subscription_label}: {account_count} 个（配置 {info.raw_count} 项，"
            f"重复 {len(info.duplicates)} 项，无效 {len(info.invalid_entries)} 项）"
        )
        lines.append(
            f"  推送目标: {len(group.targets)} 个"
            f"（无效 {len(group.invalid_targets)} 个）"
        )
        lines.append(
            f"  转发过滤: {'开启' if group.filter_reposts_enabled else '关闭'}"
        )
        if group.is_blogger_group:
            if not backend_supports_sensitive_filter(backend):
                lines.append("  敏感推文过滤: 仅 Nitter 对新推文不生效")
            else:
                lines.append(
                    f"  敏感推文过滤: {'开启' if group.filter_sensitive_enabled else '关闭'}"
                )
        daily_times = group.daily_check_times
        if daily_times:
            formatted_times = ", ".join(
                f"{hour:02d}:{minute:02d}" for hour, minute in daily_times
            )
            lines.append(f"  每日时间: {formatted_times}")
        if account_count:
            self._append_subscription_sources(lines, group)
        if group.targets:
            lines.append("  推送目标:")
            for umo in group.targets[:8]:
                lines.append(f"  - {umo}")
            if len(group.targets) > 8:
                lines.append(f"  - ... 还有 {len(group.targets) - 8} 个")
        if group.invalid_targets:
            lines.append(
                "  无效目标: " + self._format_limited_values(group.invalid_targets)
            )

    def _append_subscription_sources(
        self, lines: list[str], group: ScheduleGroup
    ) -> None:
        if group.is_tag_group:
            labels = ("订阅查询", "重复查询", "无效查询")
            values = [f"{item.query} ({item.type})" for item in group.queries]
        elif group.is_list_group:
            labels = ("List ID", "重复 List ID", "无效 List ID")
            values = group.list_ids
        else:
            labels = ("博主订阅源", "重复订阅", "无效订阅")
            values = [
                format_subscription_source(username, group.group_type)
                for username in group.users
            ]
        info = self._group_subscription_info(group)
        limit = 3 if group.is_list_group else 10
        sources = (values, info.duplicates, info.invalid_entries)
        for title, items in zip(labels, sources, strict=True):
            if items:
                lines.append(
                    f"  {title}: {self._format_limited_values(items, limit=limit)}"
                )

    @staticmethod
    def _format_limited_values(values: list[str], limit: int = 10) -> str:
        return _format_limited_values(values, limit=limit)
