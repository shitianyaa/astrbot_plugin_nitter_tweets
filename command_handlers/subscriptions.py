from __future__ import annotations

import re

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.filter.command import GreedyStr

try:
    from ..config.subscriptions import (
        SubscriptionChange,
        default_import_group,
        normalize_import_username,
    )
    from ..scheduler import ScheduleGroup
    from ..scheduler.subscriptions import change_subscriptions_locked
    from ..shared.group_ids import DEFAULT_GROUP_ID, DEFAULT_GROUP_NAME
    from ..shared.observability import safe_log
    from ..shared.scheduler_access import check_lock
    from ..shared.watch_query import normalize_watch_query
except ImportError:
    from config.subscriptions import (
        SubscriptionChange,
        default_import_group,
        normalize_import_username,
    )
    from scheduler import ScheduleGroup
    from scheduler.subscriptions import change_subscriptions_locked
    from shared.group_ids import DEFAULT_GROUP_ID, DEFAULT_GROUP_NAME
    from shared.observability import safe_log
    from shared.scheduler_access import check_lock
    from shared.watch_query import normalize_watch_query


class SubscriptionCommandMixin:
    async def _cmd_tweets_list_impl(self, event: AstrMessageEvent):
        """查看已配置的定时订阅列表（全部分组概览）。"""
        event.stop_event()
        groups = self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)
        if not groups:
            await event.send(event.plain_result("Nitter 订阅列表\n没有可用分组。"))
            return

        total_sources = sum(len(g.account_keys) for g in groups)
        total_targets = sum(len(g.targets) for g in groups)
        lines = [
            "Nitter 订阅列表",
            f"分组: {len(groups)} 个",
            f"订阅源: {total_sources} 个",
            f"推送目标: {total_targets} 个",
        ]
        for group in groups:
            if group.is_tag_group:
                type_label = "标签"
                source_label = f"{len(group.queries)} 个查询"
            elif group.is_list_group:
                type_label = "List"
                source_label = f"{len(group.list_ids)} 个 List"
            else:
                type_label = "博主"
                source_label = f"{len(group.users)} 个博主"
            lines.append(
                f"\n【{group.name or group.group_id}】{type_label}，"
                f"{source_label}，{len(group.targets)} 个目标"
            )
            if group.is_blogger_group and group.users:
                items = [f"@{u}" for u in group.users]
                lines.append("  " + self._format_limited_values(items, limit=5))
            elif group.is_tag_group and group.queries:
                items = [item.query for item in group.queries]
                lines.append("  " + self._format_limited_values(items, limit=5))
            elif group.is_list_group and group.list_ids:
                lines.append(
                    f"  （List ID {len(group.list_ids)} 个，详情见 /推文状态）"
                )
        await event.send(event.plain_result("\n".join(lines)))

    async def _cmd_tweets_export_subscriptions_impl(
        self, event: AstrMessageEvent, args=GreedyStr
    ):
        """按分组导出订阅（博主 users / 标签 queries）。可选分组名。"""
        event.stop_event()
        # GreedyStr is only a command-marker default; runtime empty is "" or non-str.
        group_name = args.strip() if isinstance(args, str) else ""
        groups = self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)
        if group_name:
            group = self.scheduler.config_reader.schedule_group(
                group_name, log_invalid_targets=False
            )
            if group is None:
                await event.send(
                    event.plain_result(
                        f"未找到分组：{group_name}\n"
                        "可用分组: "
                        + self._format_limited_values(self._available_group_labels())
                    )
                )
                return
            groups = [group]

        blogger_count = sum(
            len(group.users) for group in groups if group.is_blogger_group
        )
        query_count = sum(len(group.queries) for group in groups if group.is_tag_group)
        list_count = sum(len(group.list_ids) for group in groups if group.is_list_group)
        logger.info(
            "[NitterTweets] 导出订阅配置: "
            f"groups={len(groups)}, blogger={blogger_count}, queries={query_count}, "
            f"lists={list_count}" + (f", filter={group_name!r}" if group_name else "")
        )
        await event.send(
            event.plain_result("\n".join(self._export_subscription_lines(groups)))
        )

    async def _cmd_tweets_delete_subscriptions_impl(
        self, event: AstrMessageEvent, args=GreedyStr
    ):
        """批量删除定时订阅账号，可指定分组。"""
        await self._run_subscription_command(
            event,
            args,
            tag=False,
            delete=True,
            usage="用法：/订阅删除 nasa,@BBCWorld\n指定分组：/订阅删除 nasa,@BBCWorld 科技",
        )

    async def _cmd_tweets_dedup_impl(self, event: AstrMessageEvent):
        """规范化并去重定时订阅账号列表。"""
        event.stop_event()
        async with check_lock(self.scheduler):
            info = self.scheduler.deduplicate_watch_users()

        lines = [
            "Nitter 订阅账号去重",
            f"原配置项: {info.raw_count} 个",
            f"有效账号: {len(info.users)} 个",
            f"重复项: {len(info.duplicates)} 个",
            f"无效项: {len(info.invalid_entries)} 个",
        ]
        if info.changed:
            if info.saved:
                lines.append("结果: 已规范化并保存到默认分组。")
            else:
                lines.append(f"结果: 保存失败，已回滚：{info.save_error}")
        else:
            lines.append("结果: 默认分组订阅账号已经是去重后的规范列表。")

        if info.users:
            lines.append(
                "账号列表: "
                + self._format_limited_values([f"@{user}" for user in info.users])
            )
        prefix = "已移除" if info.saved else ""
        if info.duplicates:
            lines.append(
                f"{prefix}重复: " + self._format_limited_values(info.duplicates)
            )
        if info.invalid_entries:
            lines.append(
                f"{prefix}无效: " + self._format_limited_values(info.invalid_entries)
            )

        await event.send(event.plain_result("\n".join(lines)))

    async def _cmd_tweets_import_impl(self, event: AstrMessageEvent, args=GreedyStr):
        """批量导入定时订阅账号，可指定分组。"""
        await self._run_subscription_command(
            event,
            args,
            tag=False,
            delete=False,
            usage="用法：/订阅导入 nasa,@BBCWorld,SpaceX\n指定分组：/订阅导入 nasa,@BBCWorld 科技",
        )

    async def _cmd_tag_import_impl(self, event: AstrMessageEvent, args=GreedyStr):
        """批量导入标签分组搜索订阅。"""
        await self._run_subscription_command(
            event,
            args,
            tag=True,
            delete=False,
            usage="用法：/标签导入 #圣娅,python programming 分组名\n必须指定标签分组；前导 # 为标签，否则为短语。",
        )

    async def _cmd_tag_delete_impl(self, event: AstrMessageEvent, args=GreedyStr):
        """批量删除标签分组搜索订阅。"""
        await self._run_subscription_command(
            event,
            args,
            tag=True,
            delete=True,
            usage="用法：/标签删除 #圣娅,python programming 分组名\n必须指定标签分组。",
        )

    async def _run_subscription_command(
        self, event: AstrMessageEvent, args: str, *, tag: bool, delete: bool, usage: str
    ) -> None:
        event.stop_event()
        async with check_lock(self.scheduler):
            entries, group, group_error = self._parse_subscription_import_args(args)
            message = self._subscription_input_error(
                entries, group, group_error, tag=tag, delete=delete, usage=usage
            )
            if not message and group is not None:
                try:
                    change = await change_subscriptions_locked(
                        self.config, self.scheduler, group, entries, delete=delete
                    )
                except RuntimeError as exc:
                    message = str(exc)
                else:
                    message = self._format_subscription_change(
                        group, change, len(entries), delete=delete
                    )
        await event.send(event.plain_result(message))

    def _subscription_input_error(
        self,
        entries: list[str],
        group: ScheduleGroup | None,
        group_error: str,
        *,
        tag: bool,
        delete: bool,
        usage: str,
    ) -> str:
        if not entries:
            return usage
        action = "删除" if delete else "导入"
        if group_error:
            labels = (
                self._available_tag_group_labels()
                if tag
                else self._available_group_labels()
            )
            return (
                f"未找到分组：{group_error}\n可用{'标签' if tag else ''}分组: "
                + self._format_limited_values(labels)
            )
        if tag and (group is None or not group.is_tag_group):
            return (
                "请指定标签分组（group_type=tag）。\n可用标签分组: "
                + self._format_limited_values(self._available_tag_group_labels())
            )
        if not tag and group is not None and not group.is_blogger_group:
            hint = (
                f"该分组是标签分组，请使用 /标签{action}；"
                if group.is_tag_group
                else "该分组是 List 分组，请通过 WebUI 修改 watch_lists；"
            )
            return hint + f"/订阅{action} 仅用于博主分组。"
        if (tag or delete) and len(entries) > 50:
            source = "查询" if tag else "账号"
            return f"单次最多{action} 50 个{source}，本次输入 {len(entries)} 个；请分批{action}。"
        return ""

    def _format_subscription_change(
        self,
        group: ScheduleGroup,
        change: SubscriptionChange,
        count: int,
        *,
        delete: bool,
    ) -> str:
        tag = group.is_tag_group
        action = "删除" if delete else "导入"
        title = ("标签" if tag else "订阅") + action
        source = "查询" if tag else "账号"
        missing_label = "原本未订阅" if tag else "原本未关注"
        duplicate_label = "重复输入" if delete else "已存在或重复输入"
        total_label = "操作后查询数" if tag else "操作后分组关注"
        lines = [
            f"Nitter {title}",
            f"{action}分组: {self._import_group_label(group)}",
            f"输入项: {count} 个",
            f"{'删除' if delete else '新增'}: {len(change.affected)} 个",
        ]
        if delete:
            lines.append(f"{missing_label}: {len(change.missing)} 个")
        lines.extend(
            [
                f"{duplicate_label}: {len(change.duplicates)} 个",
                f"无效: {len(change.invalid)} 个",
                f"{total_label}: {change.total_after} 个",
            ]
        )
        if change.save_error:
            lines.append(f"保存结果: 保存失败，已回滚：{change.save_error}")
        elif change.saved:
            if tag:
                items = [
                    f"{query} ({kind})"
                    for query, kind in map(normalize_watch_query, change.affected)
                ]
                target = f"tweet_groups[{group.group_id}].watch_queries"
            else:
                items = [f"@{user}" for user in change.affected]
                target = self._import_config_target(group)
            lines.append(
                f"{'已删除' if delete else '新增'}{source}: "
                + self._format_limited_values(items)
            )
            lines.append(f"保存结果: 已写入 {target}。")
            if change.sync_error:
                lines.append(
                    f"同步结果: 配置已更新，但数据库同步失败：{change.sync_error}"
                )
        else:
            reason = "没有匹配到可删除" if delete else "没有可新增"
            lines.append(f"保存结果: 未改动配置，{reason}{source}。")
        if change.missing:
            missing = change.missing if tag else [f"@{user}" for user in change.missing]
            lines.append(
                f"{missing_label}{'' if tag else '账号'}: "
                + self._format_limited_values(missing)
            )
        if change.duplicates:
            lines.append(
                f"{duplicate_label}: " + self._format_limited_values(change.duplicates)
            )
        if change.invalid:
            lines.append("无效项: " + self._format_limited_values(change.invalid))

        safe_log(
            "info",
            "subscription_change",
            action=title,
            group_id=group.group_id,
            status=(
                f"input={count}, affected={len(change.affected)}, "
                f"missing={len(change.missing)}, duplicates={len(change.duplicates)}, "
                f"invalid={len(change.invalid)}, total={change.total_after}, "
                f"saved={change.saved}, sync_error={bool(change.sync_error)}"
            ),
        )
        return "\n".join(lines)

    def _available_tag_group_labels(self) -> list[str]:
        groups = self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)
        return [
            f"{group.name} ({group.group_id})" for group in groups if group.is_tag_group
        ]

    def _parse_subscription_import_args(
        self, args: str
    ) -> tuple[list[str], ScheduleGroup | None, str]:
        raw_text = str(args or "").strip()
        group: ScheduleGroup | None = None
        group_error = ""

        entries_text = raw_text
        match = re.match(r"(?s)^(.+?)\s+([^\s,]+)$", raw_text)
        if match:
            candidate = match.group(2).strip()
            resolved_group = self._resolve_import_group(candidate)
            if resolved_group is not None:
                group = resolved_group
                entries_text = match.group(1).strip()
            elif "," in match.group(1) and not self._normalize_import_username(
                candidate
            ):
                group_error = candidate

        entries = [item.strip() for item in entries_text.split(",") if item.strip()]
        if entries and group is None and not group_error:
            group = default_import_group(self.scheduler.config_reader)
        return entries, group, group_error

    def _resolve_import_group(self, group_name: str) -> ScheduleGroup | None:
        group_name = str(group_name or "").strip()
        if not group_name:
            return None
        return self.scheduler.config_reader.schedule_group(
            group_name, log_invalid_targets=False
        )

    def _resolve_check_group_for_target(
        self, group_name: str, target_umo: str
    ) -> tuple[ScheduleGroup | None, str]:
        group_name = str(group_name or "").strip()
        target_umo = str(target_umo or "").strip()
        if not target_umo or target_umo == "unknown":
            return None, "无法识别当前对话，不能执行 /推文检查。"

        if group_name:
            group = self.scheduler.config_reader.schedule_group(
                group_name,
                log_invalid_targets=False,
            )
            if group is None:
                return (
                    None,
                    "未找到分组："
                    f"{group_name}\n可用分组: "
                    + self._format_limited_values(self._available_group_labels()),
                )
            if not group.enabled:
                return None, f"分组已禁用：{self._check_group_label(group)}"
            if target_umo not in group.targets:
                return (
                    None,
                    (
                        "当前对话不属于分组："
                        f"{self._check_group_label(group)}\n"
                        f"当前对话: {target_umo}"
                    ),
                )
            return group, ""

        matches = [
            group
            for group in self.scheduler.config_reader.schedule_groups(
                log_invalid_targets=False
            )
            if (target_umo in group.targets and group.enabled)
        ]
        if matches:
            if len(matches) > 1:
                labels = [self._check_group_label(group) for group in matches]
                return (
                    None,
                    "当前对话匹配到多个推文分组，请使用 /推文检查 分组名 指定。\n"
                    "匹配分组: " + self._format_limited_values(labels),
                )
            return matches[0], ""

        return (
            None,
            (
                "当前对话不在任何已启用推送分组的 push_targets 中，"
                "不会执行 /推文检查。\n"
                f"当前对话: {target_umo}"
            ),
        )

    def _available_group_labels(self) -> list[str]:
        groups = self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)
        return [f"{group.name} ({group.group_id})" for group in groups]

    def _export_subscription_lines(
        self, groups: list[ScheduleGroup] | None = None
    ) -> list[str]:
        groups = (
            self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)
            if groups is None
            else groups
        )
        blogger_count = sum(
            len(group.users) for group in groups if group.is_blogger_group
        )
        query_count = sum(len(group.queries) for group in groups if group.is_tag_group)
        list_count = sum(len(group.list_ids) for group in groups if group.is_list_group)
        lines = [
            "Nitter 订阅导出",
            f"分组数: {len(groups)} 个",
            f"博主订阅: {blogger_count} 个",
            f"搜索订阅: {query_count} 个",
            f"List 订阅: {list_count} 个",
        ]
        if not groups:
            lines.append("没有可导出的分组。")
            return lines

        lines.append("订阅列表:")
        for group in groups:
            lines.append(self._format_export_group_line(group))
        lines.append("提示: 博主组 /订阅导入；标签组 /标签导入；List 组请在 WebUI 配置")
        return lines

    def _format_export_group_line(self, group: ScheduleGroup) -> str:
        label = self._export_group_label(group)
        if group.is_tag_group:
            items = (
                ",".join(item.query for item in group.queries)
                if group.queries
                else "（空）"
            )
            return f"{label} ({group.group_id}, 标签, {len(group.queries)} 个): {items}"
        if group.is_list_group:
            items = ",".join(group.list_ids) if group.list_ids else "（空）"
            return (
                f"{label} ({group.group_id}, List, {len(group.list_ids)} 个): {items}"
            )
        items = ",".join(group.users) if group.users else "（空）"
        return f"{label} ({group.group_id}, 博主, {len(group.users)} 个): {items}"

    @staticmethod
    def _export_group_label(group: ScheduleGroup) -> str:
        if group.group_id == DEFAULT_GROUP_ID:
            return DEFAULT_GROUP_NAME
        return group.name or group.group_id

    @staticmethod
    def _import_group_label(group: ScheduleGroup | None) -> str:
        if group is None or group.group_id == DEFAULT_GROUP_ID:
            return f"{DEFAULT_GROUP_NAME} ({DEFAULT_GROUP_ID})"
        return f"{group.name} ({group.group_id})"

    @staticmethod
    def _check_group_label(group: ScheduleGroup) -> str:
        return f"{group.name} ({group.group_id})"

    @staticmethod
    def _import_config_target(group: ScheduleGroup | None) -> str:
        if group is None:
            return f"tweet_groups[{DEFAULT_GROUP_ID}].watch_users"
        return f"tweet_groups[{group.group_id}].watch_users"

    @staticmethod
    def _normalize_import_username(value: str) -> str:
        return normalize_import_username(value)

    @staticmethod
    def _format_limited_values(values: list[str], limit: int = 10) -> str:
        shown = [str(item) for item in values[:limit]]
        if len(values) > limit:
            shown.append(f"... 还有 {len(values) - limit} 个")
        return ", ".join(shown)
