"""手动查询博主时间线和相册，准备并发送推文。"""

from __future__ import annotations

import asyncio
import time
from inspect import getattr_static

from astrbot.api.all import MessageChain, Plain
from astrbot.api.event import AstrMessageEvent

try:
    from ..ai import batch_plan, translation_task
    from ..config import (
        config_get,
        resolve_hide_original_when_translated,
        resolve_manual_send_interval,
    )
    from ..delivery import DeliveryResult
    from ..media_support.routing import backend_uses_fx, backend_uses_nitter
    from ..shared import normalize_username, sanitize_sensitive_text
    from ..shared.delivery_trace import (
        delivery_reason,
        record_plain_fallback,
        record_warning,
        trace_delivery_task,
    )
    from ..shared.observability import safe_block_log
except ImportError:
    from ai import batch_plan, translation_task
    from config import (
        config_get,
        resolve_hide_original_when_translated,
        resolve_manual_send_interval,
    )
    from delivery import DeliveryResult
    from media_support.routing import backend_uses_fx, backend_uses_nitter
    from shared import normalize_username, sanitize_sensitive_text
    from shared.delivery_trace import (
        delivery_reason,
        record_plain_fallback,
        record_warning,
        trace_delivery_task,
    )
    from shared.observability import safe_block_log


async def _send_manual_with_result(sender, *args, **kwargs) -> DeliveryResult:
    # 静态检查避免旧 sender 的动态属性代理凭空生成一个同名方法。
    if callable(getattr_static(sender, "send_with_result", None)):
        return await sender.send_with_result(*args, **kwargs)
    accepted = await sender.send(*args, **kwargs)
    if accepted:
        return DeliveryResult(True)
    return DeliveryResult(False, getattr(sender, "last_send_rejected", False) is True)


@trace_delivery_task
async def _cmd_tweets_impl(
    self,
    event: AstrMessageEvent,
    username: str = "",
    limit: str = "",
    *,
    media_type_arg: str = "",
    is_media_only: bool = False,
):
    """获取指定公开 X/Twitter 用户的最近推文或相册媒体推文。"""
    event.stop_event()

    username = normalize_username(username)
    if not username:
        cmd = "/推图" if is_media_only else "/推文"
        hint = (
            f"用法：{cmd} 用户名 [数量] [视频/图片]"
            if is_media_only
            else f"用法：{cmd} 用户名 [数量]"
        )
        await event.send(event.plain_result(f"{hint}\n例如：{cmd} nasa 5"))
        return

    cooldown_left = self._cooldown_left(event)
    if cooldown_left > 0:
        await event.send(
            event.plain_result(f"请求太快啦，{cooldown_left:.0f} 秒后再试。")
        )
        return

    # 解析数量与媒体类型参数（支持 /推图 用户名 5 视频 或 /推图 用户名 视频）
    raw_limit = self._strip_self_at_argument(event, limit)
    raw_type = self._strip_self_at_argument(event, media_type_arg)
    media_filter = ""

    def _parse_filter_tag(val: str) -> str:
        v = str(val or "").strip().lower()
        if v in ("视频", "video", "v", "videos", "gif"):
            return "video"
        if v in ("图片", "图", "image", "photo", "img", "images", "photos"):
            return "image"
        return ""

    if is_media_only:
        # 检查 raw_limit 是否其实是媒体类型（如 /推图 user 视频）
        detected_type = _parse_filter_tag(raw_limit)
        if detected_type:
            media_filter = detected_type
            raw_limit = ""
        elif raw_type:
            media_filter = _parse_filter_tag(raw_type)

    if raw_limit:
        parsed_limit, limit_error = self._parse_command_limit(raw_limit)
        if limit_error:
            await event.send(event.plain_result(limit_error))
            return
        requested_limit = parsed_limit
    else:
        requested_limit = self.default_limit
    limit = requested_limit
    self._mark_cooldown(event)

    is_video_mode = is_media_only and media_filter == "video"
    if is_video_mode:
        desc = "视频推文"
    elif is_media_only:
        desc = "相册图片推文" if media_filter == "image" else "相册媒体推文"
    else:
        desc = "推文"

    await event.send(
        event.plain_result(f"正在获取 @{username} 最近最多 {limit} 条{desc}...")
    )

    started = time.perf_counter()
    backend = self.fetch_backend
    instance = ""
    tweets = []
    fx_error: Exception | None = None
    sensitive_filtered = 0
    op_name = "user_media" if is_media_only else "user_timeline"

    fx = self._get_fxtwitter_client() if backend_uses_fx(backend) else None
    effective_filter_reposts = bool(
        getattr(
            self,
            "filter_reposts_enabled",
            config_get(getattr(self, "config", {}), "filter_reposts_enabled", True),
        )
    )
    effective_max_pages = int(
        getattr(
            self,
            "html_max_pages",
            config_get(getattr(self, "config", {}), "html_max_pages", 3),
        )
        or 3
    )

    if fx is not None:
        try:
            fetch_kw = {
                "count": int(limit),
                "skip_plain_text": is_media_only,
                "filter_reposts": effective_filter_reposts,
                "max_pages": effective_max_pages,
                "allow_partial_fallback": True,
            }
            if media_filter:
                fetch_kw["media_filter"] = media_filter
            fx_tweets, _ = await asyncio.to_thread(
                fx.fetch_user_timeline,
                username,
                **fetch_kw,
            )
            instance = "FxTwitter"
            tweets = fx_tweets
            if self._manual_sensitive_filter_enabled:
                tweets = [
                    tweet
                    for tweet in fx_tweets
                    if getattr(tweet, "possibly_sensitive", None) is not True
                ]
                sensitive_filtered = len(fx_tweets) - len(tweets)
        except Exception as exc:
            fx_error = exc
            if not backend_uses_nitter(backend):
                safe_block_log(
                    "debug",
                    f"[NitterTweets] FxTwitter 手动获取 @{username} 推文失败 (fx模式): {sanitize_sensitive_text(str(exc))}",
                )
                self._log_manual_no_send_task(
                    "推文查询失败",
                    operation=op_name,
                    source=f"@{username}",
                    instance="FxTwitter",
                    started=started,
                    status="抓取失败",
                    error_detail=sanitize_sensitive_text(str(exc)),
                    warning=True,
                )
                await event.send(
                    event.plain_result(f"获取 @{username} 推文失败，请稍后重试。")
                )
                return
            safe_block_log(
                "warning",
                f"[NitterTweets] FxTwitter 手动获取 @{username} 异常，平滑回退自建 Nitter: {sanitize_sensitive_text(str(exc))}",
            )

    if backend_uses_nitter(backend) and (fx is None or fx_error is not None):
        if hasattr(self.nitter, "begin_run_host_skip"):
            self.nitter.begin_run_host_skip()
        try:
            try:
                fetch_kwargs = {"filter_reposts": effective_filter_reposts}
                if is_media_only:
                    fetch_kwargs["skip_plain_text"] = True
                nitter_inst, tweets = await self.nitter.fetch_user(
                    username, limit, **fetch_kwargs
                )
                instance = "Nitter"
            except TypeError:
                nitter_inst, tweets = await self.nitter.fetch_user(
                    username, limit, filter_reposts=effective_filter_reposts
                )
                instance = "Nitter"
                if is_media_only and tweets:
                    tweets = [t for t in tweets if bool(t.media)]
            if (is_video_mode or media_filter == "image") and tweets:
                await self.media.attach_media_with_results(
                    tweets, force_all_media=is_video_mode
                )
            if is_video_mode and tweets:
                tweets = [t for t in tweets if any(m.is_video for m in t.media)]
            elif media_filter == "image" and tweets:
                tweets = [t for t in tweets if any(m.is_image for m in t.media)]
        except Exception as exc:
            safe_block_log(
                "debug",
                f"[NitterTweets] 手动获取 @{sanitize_sensitive_text(username)} 推文失败: {sanitize_sensitive_text(str(exc))}",
            )
            self._log_manual_no_send_task(
                "推文查询失败",
                operation=op_name,
                source=f"@{username}",
                instance=instance or "Nitter",
                started=started,
                status="抓取失败",
                error_detail=sanitize_sensitive_text(str(exc)),
                warning=True,
            )
            await event.send(
                event.plain_result(
                    f"获取 @{username} 推文失败，请检查自建 Nitter 实例。"
                )
            )
            return
        finally:
            if hasattr(self.nitter, "end_run_host_skip"):
                self.nitter.end_run_host_skip()

    if not tweets:
        self._log_manual_no_send_task(
            "推文查询完成",
            operation=op_name,
            source=f"@{username}",
            instance=instance,
            started=started,
            status="敏感推文已过滤" if sensitive_filtered else "无公开推文",
            sensitive_filtered=sensitive_filtered,
        )
        if sensitive_filtered:
            await event.send(event.plain_result("本次查询结果均因敏感标记被过滤。"))
            return
        empty_msg = (
            f"没有找到 @{username} 的{desc}。"
            if is_media_only
            else f"没有找到 @{username} 的公开推文。"
        )
        await event.send(event.plain_result(empty_msg))
        return

    kwargs = {}
    if is_video_mode:
        kwargs["force_media"] = True
    try:
        sent_count = await self._send_tweets_response(
            event, username, instance, tweets, **kwargs
        )
    except TypeError:
        sent_count = await self._send_tweets_response(event, username, instance, tweets)
    self._log_manual_send_task(
        "推文查询完成",
        operation=op_name,
        source=f"@{username}",
        instance=instance,
        tweet_count=len(tweets),
        sent_count=sent_count,
        started=started,
        sensitive_filtered=sensitive_filtered,
    )


@translation_task
async def _send_tweets_response(
    self,
    event: AstrMessageEvent,
    username: str,
    instance: str,
    tweets,
    on_sent_progress=None,
    force_media: bool = False,
) -> int:
    hide_original = resolve_hide_original_when_translated(self.config)
    plan = batch_plan(
        getattr(self, "translator", None), tweets, event.unified_msg_origin
    )
    if self.sender.should_merge_for_event(event, len(tweets)):
        notices = []
        sent_count = 0

        def record_sent(count: int) -> None:
            nonlocal sent_count
            try:
                confirmed = max(0, min(len(tweets), int(count)))
            except (TypeError, ValueError, OverflowError):
                return
            if confirmed <= sent_count:
                return
            sent_count = confirmed
            if callable(on_sent_progress):
                try:
                    on_sent_progress(sent_count)
                except Exception as exc:
                    safe_block_log(
                        "warning",
                        f"[NitterTweets] 手动发送进度记录失败: {delivery_reason(exc)}",
                    )

        try:
            for tweet_index, tweet in enumerate(tweets, 1):
                notices.extend(
                    await self._prepare_manual_tweets(
                        [tweet],
                        event.unified_msg_origin,
                        username=username,
                        plan=plan,
                        progress_index=tweet_index,
                        progress_total=len(tweets),
                        force_all_media=force_media,
                    )
                )
            sent = await self._send_manual_tweets_with_fallback(
                event,
                username,
                instance,
                tweets,
                notices=self._dedupe_texts(notices),
                hide_original_when_translated=hide_original,
                on_sent_progress=record_sent,
                force_media=force_media,
            )
            # Preserve compatibility with older overrides that returned
            # None/True without invoking the new progress callback.
            if sent is not False and sent_count == 0:
                record_sent(len(tweets))
            return sent_count
        finally:
            await self._cleanup_manual_media(tweets)

    # Sequential path: interval applies to all platforms before adapter send.
    send_interval = resolve_manual_send_interval(self.config)
    sent_notices: set[str] = set()
    total = len(tweets)
    sent_count = 0
    for index, tweet in enumerate(tweets, 1):
        if index > 1 and send_interval > 0:
            await asyncio.sleep(send_interval)
        try:
            notices = await self._prepare_manual_tweets(
                [tweet],
                event.unified_msg_origin,
                username=username,
                plan=plan,
                progress_index=index,
                progress_total=total,
                force_all_media=force_media,
            )
            notices = [notice for notice in notices if notice not in sent_notices]
            sent_notices.update(notices)
            sent = await self._send_manual_tweets_with_fallback(
                event,
                username,
                instance,
                [tweet],
                notices=notices,
                tweet_start_index=1,
                hide_original_when_translated=hide_original,
                force_media=force_media,
            )
            # Keep compatibility with pre-reservation overrides that
            # returned None after a successful send.
            if sent is False:
                break
            sent_count += 1
            if callable(on_sent_progress):
                on_sent_progress(sent_count)
        except Exception as exc:
            safe_block_log(
                "warning",
                f"[NitterTweets] 手动推文准备/发送失败: username={username}, "
                f"index={index}, error={delivery_reason(exc)}",
            )
            break
        finally:
            await self._cleanup_manual_media([tweet])
    return sent_count


async def _cleanup_manual_media(self, tweets) -> None:
    """Keep cleanup failures from changing an already confirmed send."""
    try:
        await asyncio.to_thread(self.media.cleanup_after_send, tweets)
    except Exception as exc:
        safe_block_log(
            "warning",
            f"[NitterTweets] 手动推文媒体清理失败: {delivery_reason(exc)}",
        )


async def _prepare_manual_tweets(
    self,
    tweets,
    umo: str | None,
    username: str = "",
    progress_index: int = 0,
    progress_total: int = 0,
    force_all_media: bool = False,
    plan=None,
) -> list[str]:
    translation_report = (
        await plan.prepare(progress_index - 1)
        if plan is not None
        else await self.translator.attach_translations(tweets, umo)
    )
    await self.media.attach_media_with_results(tweets, force_all_media=force_all_media)
    if username:
        self._log_ai_process_results(
            username,
            tweets,
            translation_report,
            progress_index,
            progress_total,
        )
    return []


def _log_ai_process_results(
    self,
    username: str,
    tweets,
    translation_report=None,
    progress_index: int = 0,
    progress_total: int = 0,
) -> None:
    # Skip per-tweet AI log when translation is off — the
    # "translation=off" line adds no value and clutters the log
    # for every tweet in the batch.
    if not getattr(self.translator, "enabled", True):
        return
    total = progress_total or len(tweets)
    start = progress_index or 1
    for offset, tweet in enumerate(tweets):
        self._log_manual_ai_summary(
            username, tweet, translation_report, start + offset, total
        )


async def _send_manual_tweets_with_fallback(
    self,
    event: AstrMessageEvent,
    username: str,
    instance: str,
    tweets,
    notices: list[str] | None = None,
    header_text: str = "",
    tweet_start_index: int = 1,
    hide_original_when_translated: bool = False,
    on_sent_progress=None,
    force_media: bool = False,
) -> bool:
    notices = notices or []
    sent_count = 0

    def record_sent(count: int) -> None:
        nonlocal sent_count
        try:
            confirmed = max(0, min(len(tweets), int(count)))
        except (TypeError, ValueError, OverflowError):
            return
        if confirmed <= sent_count:
            return
        sent_count = confirmed
        if callable(on_sent_progress):
            on_sent_progress(sent_count)

    result = await _send_manual_with_result(
        self.sender,
        event,
        username,
        instance,
        tweets,
        notices=notices,
        header_text=header_text,
        tweet_start_index=tweet_start_index,
        hide_original_when_translated=hide_original_when_translated,
        on_sent_progress=record_sent,
        force_media=force_media,
    )
    if result.accepted:
        record_sent(len(tweets))
        return True
    remaining = list(tweets[sent_count:])
    if not remaining:
        return True

    if result.rejected and not getattr(
        self.sender, "forward_reject_plain_fallback_enabled", False
    ):
        notice = (
            "⚠️ 部分推文触发平台风控，已自动略过。"
            if sent_count > 0
            else "⚠️ 内容触发平台风控，已自动略过。"
        )
        try:
            if hasattr(event, "plain_result"):
                await event.send(event.plain_result(notice))
            else:
                await event.send(MessageChain([Plain(notice)]))
        except Exception as exc:
            safe_block_log(
                "warning",
                f"[NitterTweets] 发送风控略过提示失败: {delivery_reason(exc)}",
            )
        return sent_count > 0

    remaining_start_index = tweet_start_index + sent_count
    remaining_notices = notices if sent_count == 0 else []
    remaining_header = header_text if sent_count == 0 else ""
    fallback_text = self.sender.renderer.format_plain(
        username,
        instance,
        remaining,
        start_index=remaining_start_index,
        notices=remaining_notices,
        header_text=remaining_header,
        hide_original_when_translated=hide_original_when_translated,
    )
    try:
        record_plain_fallback()
        await event.send(MessageChain([Plain(fallback_text)]))
        if any(getattr(tweet, "media", None) for tweet in remaining):
            record_warning("已降级为纯文本")
        record_sent(len(tweets))
        return True
    except Exception as exc:
        safe_block_log(
            "warning",
            f"[NitterTweets] 发送手动推文降级消息失败: {delivery_reason(exc)}",
        )
        try:
            await event.send(
                MessageChain(
                    [
                        Plain(
                            f"已获取 @{username} 的推文，但发送失败。"
                            "请查看插件日志或稍后重试。"
                        )
                    ]
                )
            )
        except Exception as notice_exc:
            safe_block_log(
                "warning",
                f"[NitterTweets] 发送手动推文失败提示失败: {delivery_reason(notice_exc)}",
            )
        return False
