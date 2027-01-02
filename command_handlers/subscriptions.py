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
    from ..delivery import build_plain_reply
    from ..scheduler import ScheduleGroup
    from ..scheduler.subscriptions import change_subscriptions_locked
    from ..shared.group_ids import DEFAULT_GROUP_ID, DEFAULT_GROUP_NAME
    from ..shared.observability import safe_log
    from ..shared.scheduler_access import check_lock
except ImportError:
    from config.subscriptions import (
        SubscriptionChange,
        default_import_group,
        normalize_import_username,
    )
    from delivery import build_plain_reply
    from scheduler import ScheduleGroup
    from scheduler.subscriptions import change_subscriptions_locked
    from shared.group_ids import DEFAULT_GROUP_ID, DEFAULT_GROUP_NAME
    from shared.observability import safe_log
    from shared.scheduler_access import check_lock


class SubscriptionCommandMixin:
    async def _cmd_tweets_list_impl(self, event: AstrMessageEvent):
        """查看已配置的定时订阅列表（全部分组概览）。"""
        event.stop_event()
        groups = self.scheduler.config_reader.schedule_groups(log_invalid_targets=False)
        if not groups:
            await event.send(
                build_plain_reply(event, "Nitter 订阅列表\n没有可用分组。")
            )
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
            if group.is_list_group:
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
            elif group.is_list_group and group.list_ids:
                lines.append(
                    f"  （List ID {len(group.list_ids)} 个，详情见 /推文状态）"
                )
        await event.send(build_plain_reply(event, "\n".join(lines)))

    async def _cmd_tweets_export_subscriptions_impl(
        self, event: AstrMessageEvent, args=GreedyStr
    ):
        """按分组导出订阅（博主与 List）。可选分组名。"""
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
                    build_plain_reply(
                        event,
                        f"未找到分组：{group_name}\n"
                        "可用分组: "
                        + self._format_limited_values(self._available_group_labels()),
                    )
                )
                return
            groups = [group]

        blogger_count = sum(
            len(group.users) for group in groups if group.is_blogger_group
        )
        list_count = sum(len(group.list_ids) for group in groups if group.is_list_group)
        logger.info(
            "[NitterTweets] 导出订阅配置: "
            f"groups={len(groups)}, blogger={blogger_count}, "
            f"lists={list_count}" + (f", filter={group_name!r}" if group_name else "")
        )
        await event.send(
            build_plain_reply(event, "\n".join(self._export_subscription_lines(groups)))
        )

    async def _cmd_tweets_delete_subscriptions_impl(
        self, event: AstrMessageEvent, args=GreedyStr
    ):
        """批量删除定时订阅账号，可指定分组。"""
        await self._run_subscription_command(
            event,
            args,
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

        await event.send(build_plain_reply(event, "\n".join(lines)))

    async def _cmd_tweets_import_impl(self, event: AstrMessageEvent, args=GreedyStr):
        """批量导入定时订阅账号，可指定分组。"""
        await self._run_subscription_command(
            event,
            args,
            delete=False,
            usage="用法：/订阅导入 nasa,@BBCWorld,SpaceX\n指定分组：/订阅导入 nasa,@BBCWorld 科技",
        )

    async def _run_subscription_command(
        self, event: AstrMessageEvent, args: str, *, delete: bool, usage: str
    ) -> None:
        event.stop_event()
        async with check_lock(self.scheduler):
            entries, group, group_error = self._parse_subscription_import_args(args)
            message = self._subscription_input_error(
                entries, group, group_error, delete=delete, usage=usage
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
        await event.send(build_plain_reply(event, message))

    def _subscription_input_error(
        self,
        entries: list[str],
        group: ScheduleGroup | None,
        group_error: str,
        *,
        delete: bool,
        usage: str,
    ) -> str:
        if not entries:
            return usage
        action = "删除" if delete else "导入"
        if group_error:
            labels = self._available_group_labels()
            return (
                f"未找到分组：{group_error}\n可用分组: "
                + self._format_limited_values(labels)
            )
        if group is not None and not group.is_blogger_group:
            return f"该分组是 List 分组，请通过 WebUI 修改 watch_lists；/订阅{action} 仅用于博主分组。"
        if delete and len(entries) > 50:
            return f"单次最多{action} 50 个账号，本次输入 {len(entries)} 个；请分批{action}。"
        return ""

    def _format_subscription_change(
        self,
        group: ScheduleGroup,
        change: SubscriptionChange,
        count: int,
        *,
        delete: bool,
    ) -> str:
        action = "删除" if delete else "导入"
        duplicate_label = "重复输入" if delete else "已存在或重复输入"
        lines = [
            f"Nitter 订阅{action}",
            f"{action}分组: {self._import_group_label(group)}",
            f"输入项: {count} 个",
            f"{'删除' if delete else '新增'}: {len(change.affected)} 个",
        ]
        if delete:
            lines.append(f"原本未关注: {len(change.missing)} 个")
        lines.extend(
            [
                f"{duplicate_label}: {len(change.duplicates)} 个",
                f"无效: {len(change.invalid)} 个",
                f"操作后分组关注: {change.total_after} 个",
            ]
        )
        if change.save_error:
            lines.append(f"保存结果: 保存失败，已回滚：{change.save_error}")
        elif change.saved:
            items = [f"@{user}" for user in change.affected]
            target = self._import_config_target(group)
            lines.append(
                f"{'已删除' if delete else '新增'}账号: "
                + self._format_limited_values(items)
            )
            lines.append(f"保存结果: 已写入 {target}。")
            if change.sync_error:
                lines.append(
                    f"同步结果: 配置已更新，但数据库同步失败：{change.sync_error}"
                )
        else:
            reason = "没有匹配到可删除" if delete else "没有可新增"
            lines.append(f"保存结果: 未改动配置，{reason}账号。")
        if change.missing:
            missing = [f"@{user}" for user in change.missing]
            lines.append("原本未关注账号: " + self._format_limited_values(missing))
        if change.duplicates:
            lines.append(
                f"{duplicate_label}: " + self._format_limited_values(change.duplicates)
            )
        if change.invalid:
            lines.append("无效项: " + self._format_limited_values(change.invalid))

        safe_log(
            "info",
            "subscription_change",
            action=f"订阅{action}",
            group_id=group.group_id,
            status=(
                f"input={count}, affected={len(change.affected)}, "
                f"missing={len(change.missing)}, duplicates={len(change.duplicates)}, "
                f"invalid={len(change.invalid)}, total={change.total_after}, "
                f"saved={change.saved}, sync_error={bool(change.sync_error)}"
            ),
        )
        return "\n".join(lines)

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
        list_count = sum(len(group.list_ids) for group in groups if group.is_list_group)
        lines = [
            "Nitter 订阅导出",
            f"分组数: {len(groups)} 个",
            f"博主订阅: {blogger_count} 个",
            f"List 订阅: {list_count} 个",
        ]
        if not groups:
            lines.append("没有可导出的分组。")
            return lines

        lines.append("订阅列表:")
        for group in groups:
            lines.append(self._format_export_group_line(group))
        lines.append("提示: 博主组 /订阅导入；List 组请在 WebUI 配置")
        return lines

    def _format_export_group_line(self, group: ScheduleGroup) -> str:
        label = self._export_group_label(group)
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
