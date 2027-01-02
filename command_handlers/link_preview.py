"""Passive X/Twitter status link preview handler."""

from __future__ import annotations

try:
    from ..shared.delivery_trace import trace_delivery_task, take_delivery_trace
except ImportError:
    from shared.delivery_trace import trace_delivery_task, take_delivery_trace

import asyncio
import time

from astrbot.api.event import AstrMessageEvent

try:
    from ..ai import translation_task
    from ..config import (
        config_get,
        fetch_proxy_url,
        parse_config_bool,
        resolve_hide_original_when_translated,
    )
    from ..delivery import build_plain_reply
    from ..delivery.platforms import PlatformResolver
    from ..media_support.status_link import extract_status_links
    from ..media_support.status_resolve import (
        StatusResolveError,
        resolve_status_tweet_async,
    )
    from ..shared.arbiter import ArbiterContext, EmojiLikeArbiter
    from ..shared.observability import safe_block_log, safe_task_log
except ImportError:
    from ai import translation_task
    from config import (
        config_get,
        fetch_proxy_url,
        parse_config_bool,
        resolve_hide_original_when_translated,
    )
    from delivery import build_plain_reply
    from delivery.platforms import PlatformResolver
    from media_support.status_link import extract_status_links
    from media_support.status_resolve import (
        StatusResolveError,
        resolve_status_tweet_async,
    )
    from shared.arbiter import ArbiterContext, EmojiLikeArbiter
    from shared.observability import safe_block_log, safe_task_log

LINK_PREVIEW_MAX_LINKS = 3
LINK_PREVIEW_DEBOUNCE_SECONDS = 60.0
LINK_PREVIEW_SOURCE = "status-link"


class LinkPreviewMixin:
    """Mixin: auto-parse public status URLs in chat messages."""

    def _link_preview_enabled(self) -> bool:
        return parse_config_bool(
            config_get(self.config, "auto_parse_tweet_links_enabled", False),
            False,
        )

    def _link_preview_debounce_store(self) -> dict[str, float]:
        store = getattr(self, "_link_preview_debounce", None)
        if store is None:
            store = {}
            self._link_preview_debounce = store
        return store

    def _link_preview_debounce_hit(self, umo: str, status_id: str) -> bool:
        key = f"{umo}|{status_id}"
        now = time.monotonic()
        store = self._link_preview_debounce_store()
        expire_before = now - LINK_PREVIEW_DEBOUNCE_SECONDS
        for old_key, ts in list(store.items()):
            if ts < expire_before:
                store.pop(old_key, None)
        return key in store and store[key] >= expire_before

    def _record_link_preview_debounce(self, umo: str, status_id: str) -> None:
        self._link_preview_debounce_store()[f"{umo}|{status_id}"] = time.monotonic()

    def _link_preview_inflight_store(self) -> set[str]:
        store = getattr(self, "_link_preview_inflight", None)
        if store is None:
            store = set()
            self._link_preview_inflight = store
        return store

    def _claim_link_preview(self, umo: str, status_id: str) -> bool:
        key = f"{umo}|{status_id}"
        store = self._link_preview_inflight_store()
        if key in store:
            return False
        store.add(key)
        return True

    def _release_link_preview(self, umo: str, status_id: str) -> None:
        self._link_preview_inflight_store().discard(f"{umo}|{status_id}")

    def _is_bot_self_message(self, event: AstrMessageEvent) -> bool:
        try:
            sender = str(event.get_sender_id() or "").strip()
            self_id = str(event.get_self_id() or "").strip()
        except Exception:
            return False
        return bool(sender and self_id and sender == self_id)

    def _link_preview_group_allowed(self, event) -> bool:
        mode = config_get(self.config, "link_preview_group_mode", "不限制")
        if mode not in ("黑名单", "白名单"):
            return True
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        parts = umo.split(":", 2)
        if len(parts) == 3 and parts[1] == "FriendMessage":
            return True
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        is_group = len(parts) == 3 and parts[1] == "GroupMessage"
        session = parts[2].strip() if is_group else ""
        if not session and not group_id:
            if mode != "白名单":
                return True
            # A malformed UMO must not grant whitelist access. An adapter
            # can still identify a private conversation independently.
            try:
                return not is_group and event.is_private_chat() is True
            except Exception:
                return False
        entries = config_get(self.config, "link_preview_groups", [])
        if isinstance(entries, str):
            entries = entries.splitlines()
        groups = (
            {str(v).strip() for v in entries if str(v).strip()}
            if isinstance(entries, list)
            else set()
        )
        match = any(value in groups for value in (umo, session, group_id) if value)
        return match if mode == "白名单" else not match

    @trace_delivery_task
    @translation_task
    async def _cmd_link_preview_impl(self, event: AstrMessageEvent):
        """Handle passive status-link preview for one message."""
        if not self._link_preview_enabled():
            return
        if self._is_bot_self_message(event) or not self._link_preview_group_allowed(
            event
        ):
            return

        text = ""
        try:
            text = str(event.get_message_str() or event.message_str or "")
        except Exception:
            text = str(getattr(event, "message_str", "") or "")

        links = extract_status_links(text)
        if not links:
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "")

        # 跨 Bot 仲裁：仅 OneBot 群聊，赢了才 stop_event 继续解析，输了直接 return
        if parse_config_bool(
            config_get(self.config, "link_preview_arbiter_enabled", True), True
        ):
            profile = PlatformResolver().from_event(event)
            if profile.is_onebot and "GroupMessage" in umo:
                raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
                if isinstance(raw, dict) and all(
                    k in raw for k in ("message_id", "time", "self_id")
                ):
                    try:
                        if not await EmojiLikeArbiter().compete(
                            event.bot,
                            ArbiterContext(
                                int(raw["message_id"]),
                                int(raw["time"]),
                                int(raw["self_id"]),
                            ),
                        ):
                            safe_block_log(
                                "debug",
                                "[NitterTweets] link preview arbiter lost, skipping",
                            )
                            return
                    except Exception as exc:
                        safe_block_log(
                            "debug",
                            f"[NitterTweets] link preview arbiter error, proceeding without arbitration ({type(exc).__name__})",
                        )

        event.stop_event()
        links = links[:LINK_PREVIEW_MAX_LINKS]
        hide_original = resolve_hide_original_when_translated(self.config)
        filter_sensitive = parse_config_bool(
            config_get(
                self.config, "filter_manual_and_preview_sensitive_enabled", True
            ),
            True,
        )

        preferred_source = config_get(
            self.config, "link_preview_preferred_source", "FxTwitter"
        )
        for link in links:
            if self._link_preview_debounce_hit(umo, link.status_id):
                safe_block_log(
                    "debug",
                    f"[NitterTweets] link preview debounced: status_id={link.status_id}",
                )
                continue

            if not self._claim_link_preview(umo, link.status_id):
                safe_block_log(
                    "debug",
                    f"[NitterTweets] link preview already in flight: status_id={link.status_id}",
                )
                continue

            try:
                link_started = time.perf_counter()
                tweet = None
                task_warnings: list[str] = []
                source_trace: list[str] = []
                try:
                    tweet = await resolve_status_tweet_async(
                        link,
                        media_quality=str(
                            config_get(self.config, "media_quality", "high") or "high"
                        ),
                        proxy_url=fetch_proxy_url(self.config, "api"),
                        fxtwitter_base_url=config_get(
                            self.config, "fxtwitter_base_url", ""
                        ),
                        preferred_source=preferred_source,
                        source_trace=source_trace,
                    )
                except StatusResolveError as exc:
                    safe_block_log(
                        "debug",
                        "[NitterTweets] link preview resolve failed: "
                        f"status_id={link.status_id} error={exc}",
                    )
                    safe_task_log(
                        "warning",
                        "推文链接解析失败",
                        operation="link_preview",
                        source=f"@{link.username or 'unknown'} / {link.status_id}",
                        trigger="passive_link",
                        tweet_count=0,
                        sent_count=0,
                        result_status="解析失败",
                        error_detail=str(exc),
                        elapsed_ms=(time.perf_counter() - link_started) * 1000,
                    )
                    try:
                        await event.send(
                            build_plain_reply(
                                event,
                                f"推文链接解析失败：{link.canonical_url}",
                            )
                        )
                    except Exception as send_exc:
                        safe_block_log(
                            "debug",
                            f"[NitterTweets] link preview failure notice send failed ({type(send_exc).__name__})",
                        )
                    continue
                except Exception as exc:
                    safe_block_log(
                        "debug",
                        "[NitterTweets] link preview resolve error: "
                        f"status_id={link.status_id} error={exc}",
                        exc_info=True,
                    )
                    safe_task_log(
                        "warning",
                        "推文链接解析失败",
                        operation="link_preview",
                        source=f"@{link.username or 'unknown'} / {link.status_id}",
                        trigger="passive_link",
                        tweet_count=0,
                        sent_count=0,
                        result_status="解析异常",
                        error_detail=str(exc),
                        elapsed_ms=(time.perf_counter() - link_started) * 1000,
                    )
                    try:
                        await event.send(
                            build_plain_reply(
                                event,
                                f"推文链接解析失败：{link.canonical_url}",
                            )
                        )
                    except Exception as send_exc:
                        safe_block_log(
                            "debug",
                            f"[NitterTweets] link preview failure notice send failed ({type(send_exc).__name__})",
                        )
                    continue

                resolution = {
                    "instance": source_trace[-1] if source_trace else "",
                    "failover_trace": " → ".join(source_trace)
                    if len(source_trace) > 1
                    else "",
                }
                hide_quote = (
                    filter_sensitive
                    and tweet.quote is not None
                    and tweet.quote.possibly_sensitive is True
                )
                if hide_quote:
                    tweet.quote = None
                if (filter_sensitive and tweet.possibly_sensitive is True) or (
                    hide_quote
                    and not (tweet.text or tweet.media or tweet.media_candidates)
                ):
                    safe_task_log(
                        "info",
                        "推文链接解析完成",
                        operation="link_preview",
                        trigger="passive_link",
                        tweet_count=1,
                        sent_count=0,
                        filtered_count=1,
                        filtered_label="过滤敏感推文",
                        **resolution,
                        result_status="敏感推文已过滤",
                        elapsed_ms=(time.perf_counter() - link_started) * 1000,
                    )
                    continue

                try:
                    try:
                        await self.translator.attach_translations([tweet], umo)
                    except Exception as exc:
                        task_warnings.append(f"翻译失败: {type(exc).__name__}")
                        safe_block_log(
                            "debug",
                            f"[NitterTweets] link preview translate failed: status_id={link.status_id} ({type(exc).__name__})",
                        )

                    try:
                        await self.media.attach_media_with_results(
                            [tweet], force_all_media=True
                        )
                    except Exception as exc:
                        task_warnings.append(f"媒体准备失败: {type(exc).__name__}")
                        safe_block_log(
                            "debug",
                            f"[NitterTweets] link preview media failed: status_id={link.status_id} ({type(exc).__name__})",
                        )

                    username = tweet.username or link.username or "unknown"
                    sent = await self.sender.send(
                        event,
                        username,
                        LINK_PREVIEW_SOURCE,
                        [tweet],
                        omit_status_url=True,
                        hide_original_when_translated=hide_original,
                        force_media=True,
                    )
                    if sent:
                        self._record_link_preview_debounce(umo, link.status_id)
                        elapsed_ms = (time.perf_counter() - link_started) * 1000
                        media_items = getattr(tweet, "media", []) or []
                        photo_count = sum(
                            1 for m in media_items if getattr(m, "is_image", False)
                        )
                        video_count = sum(
                            1 for m in media_items if getattr(m, "is_video", False)
                        )
                        media_desc = (
                            f"图片 {photo_count} 张"
                            if photo_count and not video_count
                            else f"视频 {video_count} 条"
                            if video_count and not photo_count
                            else f"图片 {photo_count} 张, 视频 {video_count} 条"
                            if photo_count and video_count
                            else "纯文本"
                        )
                        safe_task_log(
                            "warning" if task_warnings else "info",
                            "推文链接解析完成",
                            operation="link_preview",
                            source=f"@{username} / {link.status_id}",
                            trigger="passive_link",
                            tweet_count=1,
                            sent_count=1,
                            media_summary=media_desc,
                            delivery_trace=take_delivery_trace(),
                            **resolution,
                            target_success_ratio="1/1",
                            result_status="成功（含告警）" if task_warnings else "成功",
                            filtered_count=int(hide_quote),
                            filtered_label="隐藏敏感引用",
                            warning_detail="; ".join(task_warnings),
                            elapsed_ms=elapsed_ms,
                        )
                    else:
                        safe_task_log(
                            "warning",
                            "推文链接解析完成",
                            operation="link_preview",
                            source=f"@{username} / {link.status_id}",
                            trigger="passive_link",
                            tweet_count=1,
                            sent_count=0,
                            delivery_trace=take_delivery_trace(),
                            **resolution,
                            target_success_ratio="0/1",
                            result_status="发送失败",
                            warning_detail="; ".join(
                                [*task_warnings, "发送器返回未送达"]
                            ),
                            elapsed_ms=(time.perf_counter() - link_started) * 1000,
                        )
                finally:
                    try:
                        await asyncio.to_thread(self.media.cleanup_after_send, [tweet])
                    except Exception as cleanup_exc:
                        safe_block_log(
                            "debug",
                            f"[NitterTweets] link preview async cleanup failed ({type(cleanup_exc).__name__})",
                        )
                        try:
                            self.media.cleanup_after_send([tweet])
                        except Exception as cleanup_exc2:
                            safe_block_log(
                                "debug",
                                f"[NitterTweets] link preview sync cleanup failed ({type(cleanup_exc2).__name__})",
                            )
            finally:
                self._release_link_preview(umo, link.status_id)
