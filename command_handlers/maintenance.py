from __future__ import annotations

import asyncio

from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.filter.command import GreedyStr

try:
    from ..delivery import TweetSender, build_plain_reply
    from ..media_support.routing import resolve_fetch_backend
    from ..shared import safe_block_log
    from ..shared.scheduler_access import try_acquire_check_lock
except ImportError:
    from delivery import TweetSender, build_plain_reply
    from media_support.routing import resolve_fetch_backend
    from shared import safe_block_log
    from shared.scheduler_access import try_acquire_check_lock


class MaintenanceCommandMixin:
    @property
    def fetch_backend(self) -> str:
        return resolve_fetch_backend(getattr(self, "config", None))

    async def _cmd_tweets_status_impl(self, event: AstrMessageEvent):
        """查看定时推文检查状态。"""
        event.stop_event()
        self.scheduler.start(reason="status_command")
        await event.send(
            build_plain_reply(event, await self.scheduler.status_summary())
        )

    async def _cmd_tweets_pause_impl(
        self, event: AstrMessageEvent, args, *, paused: bool
    ):
        event.stop_event()
        group_name = " ".join(
            self._command_tokens(event, args if isinstance(args, str) else "")
        )
        try:
            scope = await self.scheduler.set_push_paused(
                group_name, paused, origin="聊天指令"
            )
        except ValueError:
            message = "未找到指定分组。请用 /推文状态 查看分组。"
        except Exception as exc:
            safe_block_log("warning", f"[NitterTweets] 订阅推送控制保存失败: {exc}")
            message = (
                "暂停保存失败，请查看日志并重试。"
                if paused
                else "恢复保存失败，暂停状态保持。"
            )
        else:
            if paused:
                message = f"已暂停订阅推送：{scope}。已提交的平台请求会完成。"
            elif group_name and self.scheduler._push_paused:
                message = f"已解除 {scope} 的分组暂停；全局暂停仍然生效。"
            else:
                message = (
                    f"已解除订阅推送暂停：{scope}。受影响的订阅源下次检查先重建基线。"
                )
        await event.send(build_plain_reply(event, message))

    async def _cmd_tweets_check_impl(
        self,
        event: AstrMessageEvent,
        group_name: str = "",
    ):
        """立即执行一次定时推文检查。"""
        event.stop_event()
        group_name = self._strip_self_at_argument(event, group_name)
        target_umo = TweetSender.event_target(event)
        group, error = self._resolve_check_group_for_target(group_name, target_umo)
        if error:
            await event.send(build_plain_reply(event, error))
            return

        self.scheduler.start(reason="manual_check")
        group_label = self._check_group_label(group)
        await event.send(
            build_plain_reply(event, f"正在执行 Nitter 定时检查：{group_label}...")
        )
        result = await self.scheduler.run_check(
            reason="manual_command",
            notify_no_updates=False,
            group_name=group.group_id,
            target_override=[target_umo],
        )
        await event.send(build_plain_reply(event, result.format_message()))

    async def _cmd_tweets_clear_cache_impl(self, event: AstrMessageEvent):
        """清理普通图片/视频缓存。"""
        event.stop_event()
        result = await asyncio.to_thread(self.media.clear_cache)
        await event.send(
            build_plain_reply(
                event,
                "Nitter 普通媒体缓存清理完成\n"
                f"已删除文件: {result.removed}\n"
                f"删除失败: {result.failed}\n"
                f"已跳过目录: {result.skipped_dirs}",
            )
        )

    async def _cmd_tweets_clear_seen_impl(
        self, event: AstrMessageEvent, args=GreedyStr
    ):
        """重置指定或全部分组的推送进度，保留推送历史和订阅。"""
        event.stop_event()
        tokens = self._command_tokens(event, args if isinstance(args, str) else "")
        group_name = " ".join(tokens).strip()
        group = None
        if group_name and group_name.lower() not in {"all", "全部"}:
            group = self.scheduler.config_reader.schedule_group(
                group_name,
                log_invalid_targets=False,
            )
            if group is None:
                await event.send(
                    build_plain_reply(
                        event,
                        "未找到分组："
                        f"{group_name}\n可用分组: "
                        + self._format_limited_values(self._available_group_labels())
                        + "\n用法：/推文记录清理 [分组名]；不填分组名时重置全部分组。",
                    )
                )
                return

        async with try_acquire_check_lock(self.scheduler) as acquired:
            if not acquired:
                await event.send(
                    build_plain_reply(
                        event,
                        "后台检查或分组操作正在进行，本次未清理推送进度，请稍后重试。",
                    )
                )
                return
            deleted = await self.scheduler.storage.clear_seen_records(
                group.group_id if group else None
            )
            legacy_deleted = await self.scheduler.storage.delete_legacy_seen_kv()
        scope = self._check_group_label(group) if group else "全部分组"
        await event.send(
            build_plain_reply(
                event,
                "Nitter 推送进度已重置\n"
                f"范围: {scope}\n"
                f"已清除已处理推文记录: {deleted} 条\n"
                f"旧版记录清理: {'已执行' if legacy_deleted else '无记录或不支持'}\n"
                "下次检查只记录当前推文，不发送；之后继续推送新内容。\n"
                "面板推送历史、订阅和媒体文件保留。",
            )
        )
