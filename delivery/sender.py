from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from functools import cached_property, wraps

try:
    from ..shared.delivery_trace import (
        record_route,
        record_warning,
        delivery_reason,
        record_rejection,
    )
    from .diagnostics import log_delivery_result
except ImportError:
    from shared.delivery_trace import (
        record_route,
        record_warning,
        delivery_reason,
        record_rejection,
    )
    from delivery.diagnostics import log_delivery_result

try:
    from ..shared.push_control import before_platform_send
except ImportError:
    from shared.push_control import before_platform_send

try:
    import httpx
except ImportError:  # pragma: no cover - optional dependency in some AstrBot envs
    httpx = None

try:
    from aiocqhttp.exceptions import ActionFailed
    from aiocqhttp.exceptions import NetworkError as OneBotNetworkError
except ImportError:  # pragma: no cover - non-OneBot envs
    ActionFailed = None
    OneBotNetworkError = None

try:
    from astrbot.api.all import MessageChain
except ImportError:
    from astrbot.api.event import MessageChain

try:
    from astrbot.api.message_components import Plain
except ImportError:
    from astrbot.core.message.components import Plain

try:
    from ..config import (
        config_get,
        configured_merge_tweet_threshold,
        parse_config_bool,
        resolve_send_image_attachments,
        resolve_send_video_attachments,
    )
    from ..rendering import TweetBatch, TweetMessageRenderer
    from ..shared import TweetItem
    from ..shared.observability import safe_block_log
    from . import sender_capabilities as capabilities
    from . import sender_helpers as helpers
    from .media_transport import MediaTransportPolicy, TransportConfig, TransportMemo
    from .outcomes import (
        UNCERTAIN_DELIVERY_WARNING,
        DeliveryResult,
        MergedSendOutcome,
        SendAttempt,
        SendOutcome,
        send_chunk_with_receipts,
    )
    from .platforms import PlatformDeliveryRegistry, PlatformResolver
    from .sender_direct import DirectDeliveryCoordinator
    from .sender_forward import ForwardDeliveryCoordinator
    from .sender_merged import MergedForwardCoordinator
    from .sender_transport import TransportDeliveryCoordinator
except ImportError:
    from config import (
        config_get,
        configured_merge_tweet_threshold,
        parse_config_bool,
        resolve_send_image_attachments,
        resolve_send_video_attachments,
    )
    from delivery import (
        DeliveryResult,
        MergedSendOutcome,
        PlatformDeliveryRegistry,
        PlatformResolver,
        SendAttempt,
        SendOutcome,
    )
    from delivery import sender_capabilities as capabilities
    from delivery import sender_helpers as helpers
    from delivery.media_transport import (
        MediaTransportPolicy,
        TransportConfig,
        TransportMemo,
    )
    from delivery.outcomes import UNCERTAIN_DELIVERY_WARNING, send_chunk_with_receipts
    from delivery.sender_direct import DirectDeliveryCoordinator
    from delivery.sender_forward import ForwardDeliveryCoordinator
    from delivery.sender_merged import MergedForwardCoordinator
    from delivery.sender_transport import TransportDeliveryCoordinator
    from rendering import TweetBatch, TweetMessageRenderer
    from shared import TweetItem
    from shared.observability import safe_block_log


def _delegate_signature(method):
    """委托沿用协作者的参数签名和注解，保留门面方法自己的名称。"""
    return wraps(method, assigned=("__doc__", "__annotations__"))


class TweetSender:
    """统一发送门面。协作者按当前实例绑定，浅副本只使用自己的渲染器与媒体开关。"""

    FORWARD_TWEET_CHUNK_SIZE = 8
    # When NapCat/OneBot rejects a forward (often retcode 1200 / res_id fail),
    # recursively split the tweet list and retry smaller merges.
    FORWARD_SPLIT_MIN_TWEETS = 1
    UNCERTAIN_DELIVERY_WARNING = UNCERTAIN_DELIVERY_WARNING

    def __init__(self, config=None):
        config = config or {}
        self.send_image_attachments = resolve_send_image_attachments(config)
        self.send_video_attachments = resolve_send_video_attachments(config)
        self.merge_tweet_threshold = configured_merge_tweet_threshold(config)
        self.forward_reject_plain_fallback_enabled = parse_config_bool(
            config_get(config, "forward_reject_plain_fallback_enabled", False),
            False,
        )
        self.send_batch_summary_enabled = parse_config_bool(
            config_get(config, "send_batch_summary_enabled", True),
            True,
        )
        self.renderer = TweetMessageRenderer(
            send_image_attachments=self.send_image_attachments,
            send_video_attachments=self.send_video_attachments,
            send_batch_summary_enabled=self.send_batch_summary_enabled,
        )
        self.platform_resolver = PlatformResolver()
        self.delivery_registry = PlatformDeliveryRegistry()
        self.transport_policy = MediaTransportPolicy(
            TransportConfig.from_config(config)
        )
        # Instance state, not module-global: keeps parallel senders and tests isolated.
        self.transport_memo = TransportMemo()

    @property
    def _direct(self) -> DirectDeliveryCoordinator:
        return DirectDeliveryCoordinator(self)

    @property
    def _forward(self) -> ForwardDeliveryCoordinator:
        return ForwardDeliveryCoordinator(self)

    @property
    def _merged(self) -> MergedForwardCoordinator:
        return MergedForwardCoordinator(self)

    @property
    def _transport(self) -> TransportDeliveryCoordinator:
        return TransportDeliveryCoordinator(self)

    @cached_property
    def _send_rejection(self) -> ContextVar[bool | None]:
        # 只存不可变值，子任务继承上下文后也不会改写父任务的状态。
        return ContextVar("tweet_send_rejected", default=None)

    @property
    def last_send_rejected(self) -> bool:
        """发送中只读当前作用域，发送外兼容旧调用方的单次结果断言。"""
        rejected = self._send_rejection.get()
        if rejected is None:
            return self.__dict__.get("_last_send_rejected", False)
        return rejected

    @last_send_rejected.setter
    def last_send_rejected(self, value: bool) -> None:
        if self._send_rejection.get() is None:
            self._last_send_rejected = bool(value)
        else:
            self._send_rejection.set(bool(value))

    @contextmanager
    def _rejection_scope(self, *, publish: bool = False) -> Iterator[None]:
        """仅正常结束的公开发送更新兼容值，拆包、异常和取消均恢复外层。"""
        state = self._send_rejection
        token = state.set(False)
        try:
            yield
            if publish:
                self._last_send_rejected = self.last_send_rejected
        finally:
            state.reset(token)

    _count_attached_videos = staticmethod(helpers.count_attached_videos)
    _count_batch_tweets = staticmethod(helpers.count_batch_tweets)
    _has_attached_videos = staticmethod(helpers.has_attached_videos)
    _has_attached_images = staticmethod(helpers.has_attached_images)
    _notify_sent_progress = staticmethod(helpers.notify_sent_progress)
    _notify_delivered = staticmethod(helpers.notify_delivered)
    _send_chunked_bool = staticmethod(helpers.send_chunked_bool)
    _status_ids_from_tweets = staticmethod(helpers.status_ids_from_tweets)
    _dedupe_status_ids = staticmethod(helpers.dedupe_status_ids)
    _normalized_delivery_status = staticmethod(helpers.normalized_delivery_status)
    _batches_without_status_ids = staticmethod(helpers.batches_without_status_ids)

    @classmethod
    def event_target(cls, event) -> str:
        return cls._event_target(event)

    @classmethod
    def _event_target(cls, event) -> str:
        return helpers.event_target(event, cls._event_platform)

    def _merged_forward_has_video(self, batches: list[TweetBatch]) -> bool:
        return helpers.merged_forward_has_video(batches, self.send_video_attachments)

    def _should_use_merge_for_count(self, tweet_count: int) -> bool:
        return helpers.should_use_merge_for_count(
            tweet_count, self.merge_tweet_threshold
        )

    def _should_chunk_forward_tweets(self, tweet_count: int) -> bool:
        return helpers.should_chunk_forward_tweets(
            tweet_count, self.FORWARD_TWEET_CHUNK_SIZE
        )

    def _split_tweets_for_forward_retry(
        self, tweets: list[TweetItem]
    ) -> list[list[TweetItem]] | None:
        return helpers.split_tweets_for_forward_retry(
            tweets, self.FORWARD_SPLIT_MIN_TWEETS
        )

    def _tweet_chunks(self, tweets: list[TweetItem]) -> list[list[TweetItem]]:
        return helpers.tweet_chunks(tweets, self.FORWARD_TWEET_CHUNK_SIZE)

    @classmethod
    def _status_ids_from_batches(cls, batches: list[TweetBatch]) -> tuple[str, ...]:
        ids: list[str] = []
        for _username, _instance, tweets in batches:
            ids.extend(cls._status_ids_from_tweets(tweets))
        return tuple(ids)

    def _batch_chunks(self, batches: list[TweetBatch]) -> list[list[TweetBatch]]:
        return helpers.batch_chunks(
            batches, self.FORWARD_TWEET_CHUNK_SIZE, self._tweet_chunks
        )

    def _split_batches_for_forward_retry(
        self, batches: list[TweetBatch]
    ) -> list[list[TweetBatch]] | None:
        return helpers.split_batches_for_forward_retry(
            batches, self.FORWARD_SPLIT_MIN_TWEETS, self._count_batch_tweets(batches)
        )

    @classmethod
    def _merged_replay_uncertain(cls, outcome: MergedSendOutcome) -> bool:
        return (
            outcome.mode == "uncertain_delivery"
            or cls._normalized_delivery_status(outcome) == "uncertain"
        )

    @staticmethod
    def resolve_link_style(platform_name: str = "") -> str:
        name = str(platform_name or "").strip().lower()
        if name in {"telegram", "tg"}:
            return "telegram_md"
        return "plain"

    def _sender_for_media(self, force_media: bool) -> TweetSender:
        """Return a sender with per-call media flags without mutating shared state."""
        if not force_media:
            return self
        sender = copy(self)
        sender.send_image_attachments = True
        sender.send_video_attachments = True
        sender.renderer = TweetMessageRenderer(
            send_image_attachments=True,
            send_video_attachments=True,
            send_batch_summary_enabled=self.send_batch_summary_enabled,
        )
        return sender

    def without_media_text(self) -> TweetSender:
        """Use a per-call renderer; concurrent groups keep their own text policy."""
        sender = copy(self)
        sender.send_batch_summary_enabled = False
        sender.renderer = copy(self.renderer)
        sender.renderer.send_batch_summary_enabled = False
        sender.renderer.hide_media_text = True
        return sender

    # A False event result may still be recovered by the manual command.
    # The manual and link-preview handlers report the final outcome.
    async def send(
        self,
        event,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        notices: list[str] | None = None,
        header_text: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        on_sent_progress=None,
        force_media: bool = False,
    ) -> bool:
        result = await self.send_with_result(
            event,
            username,
            instance,
            tweets,
            notices=notices,
            header_text=header_text,
            tweet_start_index=tweet_start_index,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
            on_sent_progress=on_sent_progress,
            force_media=force_media,
        )
        return bool(result.accepted)

    async def send_with_result(
        self,
        event,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        notices: list[str] | None = None,
        header_text: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        on_sent_progress=None,
        force_media: bool = False,
    ) -> DeliveryResult:
        # 先建立作用域，强制媒体的浅副本与原 sender 共用本次调用的 ContextVar。
        with self._rejection_scope(publish=True):
            sender = self._sender_for_media(force_media)
            accepted = await sender._send_with_current_media_flags(
                event,
                username,
                instance,
                tweets,
                notices=notices,
                header_text=header_text,
                tweet_start_index=tweet_start_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
                on_sent_progress=on_sent_progress,
            )
            return DeliveryResult(bool(accepted), self.last_send_rejected)

    async def _send_with_current_media_flags(
        self,
        event,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        notices: list[str] | None = None,
        header_text: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        on_sent_progress=None,
    ) -> bool:
        sent_count = 0
        total = len(tweets)

        def record_delivered(delta: int) -> None:
            nonlocal sent_count
            try:
                delivered = max(0, int(delta))
            except (TypeError, ValueError, OverflowError):
                return
            if delivered <= 0 or sent_count >= total:
                return
            sent_count = min(total, sent_count + delivered)
            self._notify_sent_progress(on_sent_progress, sent_count)

        adapter = self._delivery_adapter_for_event(event)
        if link_style == "plain":
            platform_name = getattr(adapter, "name", "") or ""
            link_style = self.resolve_link_style(platform_name)
        merged = adapter.supports_merged_forward and self._should_use_merge_for_count(
            len(tweets)
        )
        record_route(adapter, merged)
        if not merged:
            accepted = await self._send_direct_event(
                event,
                username,
                instance,
                tweets,
                notices=notices,
                header_text=header_text,
                tweet_start_index=tweet_start_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            if accepted:
                record_delivered(total)
            return accepted

        if self._should_chunk_forward_tweets(len(tweets)):
            accepted = await self._send_event_forward_chunks(
                event,
                username,
                instance,
                tweets,
                notices=notices,
                tweet_start_index=tweet_start_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
                on_delivered=record_delivered,
            )
            if accepted and sent_count < total:
                record_delivered(total - sent_count)
            return accepted

        accepted = await self._send_event_forward_chunk(
            event,
            username,
            instance,
            tweets,
            notices=notices,
            tweet_start_index=tweet_start_index,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
            on_delivered=record_delivered,
        )
        if accepted and sent_count < total:
            record_delivered(total - sent_count)
        return accepted

    def supports_merged_forward_for_umo(self, context, umo: str) -> bool:
        return self._delivery_adapter_for_umo(context, umo).supports_merged_forward

    def _delivery_adapter_for_umo(self, context, umo: str):
        profile = self.platform_resolver.from_umo(context, umo)
        return self.delivery_registry.adapter_for(self, profile)

    def _delivery_adapter_for_event(self, event):
        profile = self.platform_resolver.from_event(event)
        return self.delivery_registry.adapter_for(self, profile)

    @classmethod
    def _should_split_direct_videos_for_umo(cls, context, umo: str) -> bool:
        return capabilities.should_split_direct_videos_for_umo(context, umo)

    @classmethod
    def _should_split_direct_videos_for_event(cls, event) -> bool:
        return capabilities.should_split_direct_videos_for_event(event)

    @classmethod
    def _platform_inst_from_context(cls, context, platform_id: str):
        return capabilities.platform_inst_from_context(context, platform_id)

    @classmethod
    def _event_platform(cls, event) -> str:
        return capabilities.event_platform(event)

    async def _send_onebot_forward(self, event, raw_nodes: list[dict]) -> bool:
        return await capabilities.send_onebot_forward(
            self._delivery_adapter_for_event(event), event, raw_nodes
        )

    async def _send_onebot_umo_forward(
        self,
        context,
        umo: str,
        raw_nodes: list[dict],
        label: str,
    ) -> SendAttempt:
        return await capabilities.send_onebot_umo_forward(
            self._delivery_adapter_for_umo(context, umo), context, umo, raw_nodes, label
        )

    @classmethod
    def _onebot_call_action_for_umo(cls, context, umo: str):
        return capabilities.onebot_call_action_for_umo(context, umo)

    def should_merge_for_event(self, event, tweet_count: int) -> bool:
        return self._delivery_adapter_for_event(
            event
        ).supports_merged_forward and self._should_use_merge_for_count(tweet_count)

    async def send_to_umo(
        self,
        context,
        umo: str,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        group_label: str = "",
        header_text: str = "",
        batch_summary: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> bool:
        result = await self.send_to_umo_with_result(
            context,
            umo,
            username,
            instance,
            tweets,
            group_label=group_label,
            header_text=header_text,
            batch_summary=batch_summary,
            tweet_start_index=tweet_start_index,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
        )
        return bool(result.accepted)

    async def send_to_target(self, context, target: str, *args, **kwargs) -> bool:
        result = await self.send_to_target_with_result(context, target, *args, **kwargs)
        return bool(result.accepted)

    async def send_to_target_with_result(
        self, context, target: str, *args, **kwargs
    ) -> DeliveryResult:
        """主动发送的 target 为完整 UMO，其余参数与 send_to_umo 相同。"""
        return await self.send_to_umo_with_result(context, target, *args, **kwargs)

    async def send_to_umo_with_result(
        self,
        context,
        umo: str,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        group_label: str = "",
        header_text: str = "",
        batch_summary: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> DeliveryResult:
        with self._rejection_scope(publish=True):
            outcome = await self._send_to_umo(
                context,
                umo,
                username,
                instance,
                tweets,
                group_label=group_label,
                header_text=header_text,
                batch_summary=batch_summary,
                tweet_start_index=tweet_start_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            return DeliveryResult(bool(outcome.success), self.last_send_rejected)

    async def send_to_umo_with_outcome(
        self,
        context,
        umo: str,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        group_label: str = "",
        header_text: str = "",
        batch_summary: str = "",
        tweet_start_index: int = 1,
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> SendOutcome:
        with self._rejection_scope(publish=True):
            return await self._send_to_umo(
                context,
                umo,
                username,
                instance,
                tweets,
                group_label=group_label,
                header_text=header_text,
                batch_summary=batch_summary,
                tweet_start_index=tweet_start_index,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )

    @log_delivery_result
    async def _send_to_umo(
        self, context, umo, username, instance, tweets, *, link_style, **options
    ) -> SendOutcome:
        adapter = self._delivery_adapter_for_umo(context, umo)
        if link_style == "plain":
            link_style = self.resolve_link_style(getattr(adapter, "name", ""))
        merged = adapter.supports_merged_forward and self._should_use_merge_for_count(
            len(tweets)
        )
        record_route(adapter, merged)
        if not merged:
            send = self._send_direct_to_umo
        elif self._should_chunk_forward_tweets(len(tweets)):
            send = self._send_forward_chunks_to_umo
        else:
            send = self._send_forward_chunk_to_umo
        return await send(
            context, umo, username, instance, tweets, link_style=link_style, **options
        )

    @log_delivery_result
    async def send_merged_to_umo(
        self,
        context,
        umo: str,
        batches: list[TweetBatch],
        group_label: str = "",
        batch_summary: str = "",
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        *,
        replay: bool = False,
    ) -> MergedSendOutcome:
        with self._rejection_scope(publish=True):
            adapter = self._delivery_adapter_for_umo(context, umo)
            if link_style == "plain":
                link_style = self.resolve_link_style(getattr(adapter, "name", ""))
            tweet_count = self._count_batch_tweets(batches)
            merged = (
                adapter.supports_merged_forward
                and self._should_use_merge_for_count(tweet_count)
            )
            record_route(adapter, merged)
            if not merged:
                return await self._send_merged_direct_to_umo(
                    context,
                    umo,
                    batches,
                    group_label,
                    batch_summary,
                    media_only=media_only,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                )

            return await self._send_merged_forward_to_umo(
                context,
                umo,
                batches,
                group_label,
                batch_summary,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
                replay=replay,
                tweet_count=tweet_count,
            )

    @_delegate_signature(send_merged_to_umo)
    async def send_merged_to_umo_with_outcome(
        self, *args, **kwargs
    ) -> MergedSendOutcome:
        return await self.send_merged_to_umo(*args, **kwargs)

    async def _send_merged_forward_to_umo(
        self,
        context,
        umo: str,
        batches: list[TweetBatch],
        group_label: str = "",
        batch_summary: str = "",
        *,
        tweet_count: int | None = None,
        **options,
    ) -> MergedSendOutcome:
        if tweet_count is None:
            tweet_count = self._count_batch_tweets(batches)
        send = (
            self._send_merged_forward_chunks_to_umo
            if self._should_chunk_forward_tweets(tweet_count)
            else self._send_merged_forward_chunk_to_umo
        )
        return await send(context, umo, batches, group_label, batch_summary, **options)

    async def send_summary_to_umo(self, context, umo: str, summary: str) -> SendOutcome:
        with self._rejection_scope(publish=True):
            adapter = self._delivery_adapter_for_umo(context, umo)
            return await adapter.send_summary_to_umo(context, umo, summary)

    async def _send_umo_chunk(self, status_ids: tuple[str, ...], send):
        # 主动发送仍由原回执协议结算。只汇总拒收标记，不改写调度器使用的 outcome。
        with self._rejection_scope():
            outcome = await send_chunk_with_receipts(status_ids, send)
            rejected = self.last_send_rejected
        if rejected:
            self.last_send_rejected = True
        return outcome

    @_delegate_signature(DirectDeliveryCoordinator.send_event)
    async def _send_direct_event(self, *args, **kwargs) -> bool:
        return await self._direct.send_event(*args, **kwargs)

    @_delegate_signature(DirectDeliveryCoordinator.send_default_event)
    async def _send_default_direct_event(self, *args, **kwargs) -> bool:
        return await self._direct.send_default_event(*args, **kwargs)

    @_delegate_signature(DirectDeliveryCoordinator.send_to_umo)
    async def _send_direct_to_umo(self, *args, **kwargs) -> SendOutcome:
        return await self._direct.send_to_umo(*args, **kwargs)

    @_delegate_signature(DirectDeliveryCoordinator.send_default_to_umo)
    async def _send_default_direct_to_umo(self, *args, **kwargs) -> SendOutcome:
        return await self._direct.send_default_to_umo(*args, **kwargs)

    @_delegate_signature(DirectDeliveryCoordinator.send_merged_to_umo)
    async def _send_merged_direct_to_umo(self, *args, **kwargs) -> MergedSendOutcome:
        return await self._direct.send_merged_to_umo(*args, **kwargs)

    def _classify_forward_send_exception(
        self,
        exc: Exception,
        label: str,
        target: str,
        *,
        tweet_count: int | None = None,
    ) -> str:
        return self._forward.classify_exception(
            exc, label, target, tweet_count=tweet_count
        )

    @_delegate_signature(ForwardDeliveryCoordinator.send_event_part)
    async def _send_event_forward_part(self, *args, **kwargs) -> DeliveryResult:
        return await self._forward.send_event_part(*args, **kwargs)

    @_delegate_signature(ForwardDeliveryCoordinator.send_event_chunks)
    async def _send_event_forward_chunks(self, *args, **kwargs) -> bool:
        return await self._forward.send_event_chunks(*args, **kwargs)

    @_delegate_signature(ForwardDeliveryCoordinator.send_event_chunk)
    async def _send_event_forward_chunk(self, *args, **kwargs) -> bool:
        return await self._forward.send_event_chunk(*args, **kwargs)

    @_delegate_signature(ForwardDeliveryCoordinator.send_chunks_to_umo)
    async def _send_forward_chunks_to_umo(self, *args, **kwargs) -> SendOutcome:
        return await self._forward.send_chunks_to_umo(*args, **kwargs)

    @_delegate_signature(ForwardDeliveryCoordinator.send_chunk_to_umo)
    async def _send_forward_chunk_to_umo(self, *args, **kwargs) -> SendOutcome:
        return await self._forward.send_chunk_to_umo(*args, **kwargs)

    @_delegate_signature(MergedForwardCoordinator.send_chunks_to_umo)
    async def _send_merged_forward_chunks_to_umo(
        self, *args, **kwargs
    ) -> MergedSendOutcome:
        return await self._merged.send_chunks_to_umo(*args, **kwargs)

    @_delegate_signature(MergedForwardCoordinator.send_chunk_to_umo)
    async def _send_merged_forward_chunk_to_umo(
        self, *args, **kwargs
    ) -> MergedSendOutcome:
        return await self._merged.send_chunk_to_umo(*args, **kwargs)

    def _forward_transport_ladder(self, adapter, tweets) -> tuple[str, ...]:
        return self._transport.forward_ladder(adapter, tweets)

    async def _forward_segment_builder(self, tweets, encoding: str):
        return await self._transport.segment_builder(tweets, encoding)

    async def _collect_base64_payloads(self, tweets) -> dict[str, str]:
        return await self._transport.collect_base64_payloads(tweets)

    async def _retry_forward_with_transport(
        self,
        adapter_factory,
        tweets,
        *,
        rebuild_and_send,
        last_error=None,
        last_attempt=None,
    ):
        return await self._transport.retry_forward(
            adapter_factory,
            tweets,
            rebuild_and_send=rebuild_and_send,
            last_error=last_error,
            last_attempt=last_attempt,
        )

    async def _send_umo_chain(
        self, context, umo: str, chain: MessageChain, label: str
    ) -> SendAttempt:
        return await self._send_context_message(context, umo, chain, label)

    async def _send_context_message(
        self,
        context,
        umo: str,
        chain: MessageChain,
        label: str,
    ) -> SendAttempt:
        if self.renderer.hide_media_text and not any(
            not isinstance(component, Plain) or component.text.strip()
            for component in chain.chain
        ):
            return SendAttempt(success=True)
        adapter = self._delivery_adapter_for_umo(context, umo)
        custom_send = getattr(adapter, "send_context_chain", None)
        if callable(custom_send):
            handled = await custom_send(context, umo, chain, label)
            if handled is not None:
                return handled

        target = umo
        try:
            sent = await self._submit_context_message(context, umo, chain)
        except Exception as exc:
            flood_attempt = await self._adapter_flood_control_attempt(
                adapter,
                lambda: self._submit_context_message(context, umo, chain),
                label,
                target,
                exc,
            )
            if flood_attempt is not None:
                return flood_attempt
            return self._send_exception_attempt(exc, label, target)

        if sent is False:
            error = "未找到目标平台或平台不支持主动发送"
            safe_block_log("warning", f"[NitterTweets] 发送失败: {error}")
            return SendAttempt(success=False, retryable=True, error=error)

        return SendAttempt(success=True)

    @staticmethod
    async def _submit_context_message(context, umo, chain):
        await before_platform_send()
        return await context.send_message(umo, chain)

    async def _send_event_chain(
        self,
        event,
        chain: MessageChain,
        label: str,
    ) -> SendAttempt:
        adapter = self._delivery_adapter_for_event(event)
        custom_send = getattr(adapter, "send_event_chain", None)
        if callable(custom_send):
            handled = await custom_send(event, chain, label)
            if handled is not None:
                return handled

        target = self._event_target(event)
        try:
            await event.send(chain)
        except Exception as exc:
            flood_attempt = await self._adapter_flood_control_attempt(
                adapter,
                lambda: event.send(chain),
                label,
                target,
                exc,
            )
            if flood_attempt is not None:
                return flood_attempt
            return self._send_exception_attempt(exc, label, target)
        return SendAttempt(success=True)

    async def _adapter_flood_control_attempt(
        self,
        adapter,
        send_call,
        label: str,
        target: str,
        exc: Exception,
    ) -> SendAttempt | None:
        retry_after_flood_control = getattr(adapter, "retry_after_flood_control", None)
        if not callable(retry_after_flood_control):
            return None
        return await retry_after_flood_control(send_call, label, target, exc)

    def _send_exception_attempt(
        self,
        exc: Exception,
        label: str,
        target: str = "",
    ) -> SendAttempt:
        error = str(exc)
        forward_rejected = self._is_forward_payload_rejected_error(exc)
        # 优先识别拒收签名，避免其中的 Timeout 字样触发普通超时处理。
        if self._is_content_rejected_error(exc) or forward_rejected:
            self.last_send_rejected = True
            if self._is_snowluma_receipt_error(exc):
                # 后台拆分会从 SendAttempt.error 重新判定，异常文本可能不含结构化字段。
                clean_reason = self._forward_rejection_description(exc)
                error = f"retcode=100 no message receipt ({clean_reason})"
            else:
                clean_reason = (
                    "合并转发被平台拒收 (retcode 1200 / res_id 校验失败)"
                    if ("res_id" in error.lower() or "1200" in error)
                    else "内容被目标平台拒收"
                )
            safe_block_log(
                record_rejection(self._is_snowluma_receipt_error(exc)),
                f"[NitterTweets] 不再重发相同内容: {clean_reason}",
            )
            # 只表达「同样的字节别再发一遍」。retryable 保持 True，让既有的
            # 有损降级链（去视频、拆分、降级直发、纯文本）照常运行——那些都是
            # 换内容而不是换字节，拒收不代表它们也发不出去。
            return SendAttempt(
                success=False,
                retryable=True,
                rejected=True,
                forward_rejected=forward_rejected,
                error=error,
            )
        if self._is_uncertain_delivery_error(exc):
            warning = self.UNCERTAIN_DELIVERY_WARNING
            self._log_uncertain_delivery(label, target, exc)
            return SendAttempt(
                success=False,
                retryable=False,
                uncertain=True,
                error=error,
                warning=warning,
            )
        safe_block_log(
            "debug", f"[NitterTweets] 本次发送尝试失败: {delivery_reason(exc)}"
        )
        return SendAttempt(success=False, retryable=True, error=error)

    def _is_rejected_send_error(self, exc: Exception | None) -> bool:
        """异常是否命中明确拒收或 SnowLuma 特定疑似风控签名。"""
        if exc is None:
            return False
        return bool(
            self._is_content_rejected_error(exc)
            or self._is_forward_payload_rejected_error(exc)
        )

    def _classify_send_error(self, exc: Exception) -> str:
        """按拒收优先于不确定送达的顺序分类发送异常。

        返回 ``rejected`` / ``uncertain`` / ``retryable``。拒收签名文本可能
        含 Timeout 字样，必须先于普通超时判定，否则会误判成可能已送达。
        """
        if self._is_rejected_send_error(exc):
            return "rejected"
        if self._is_uncertain_delivery_error(exc):
            return "uncertain"
        return "retryable"

    @classmethod
    def _attempt_forward_rejected(cls, attempt) -> bool:
        """该次发送尝试是否命中可触发二分拆分的合并转发拒收。"""
        if attempt is None:
            return False
        if bool(getattr(attempt, "forward_rejected", False)):
            return True
        error = getattr(attempt, "error", "")
        return bool(error) and cls._is_forward_payload_rejected_error(
            Exception(str(error))
        )

    @classmethod
    def _forward_rejection_description(cls, exc: Exception) -> str:
        if cls._is_snowluma_receipt_error(exc):
            return "QQ 未返回发送回执，疑似平台风控"
        return "被平台拒收"

    @staticmethod
    def _is_snowluma_receipt_error(exc: Exception) -> bool:
        """仅对 SnowLuma 特定的回执缺失按疑似拒收处理。"""
        if isinstance(exc, TimeoutError):
            return False
        text = str(exc).lower()
        code = getattr(exc, "retcode", None)
        if code is None:
            match = re.search(r"""\bretcode['"]?\s*[:=]\s*['"]?(\d+)\b""", text)
            code = match.group(1) if match else None
        if str(code) != "100":
            return False
        wording = str(getattr(exc, "wording", "") or "").lower()
        detail = f"{text} {wording}"
        if any(marker in detail for marker in ("no such file", "enoent", "copyfile")):
            return False
        return "delivery was not confirmed" in detail or "no message receipt" in detail

    @classmethod
    def _is_content_rejected_error(cls, exc: Exception | None) -> bool:
        """将明确拒收和 SnowLuma 特定的疑似风控按内容拒收处理。

        NapCat（OneBot retcode 1200）的两个已知签名：

        - 群媒体上传后收不到回执：``Timeout: NTEvent ... sendMsg`` 且
          ``result: 0`` / ``errMsg`` 为空。调用本身没报错，是服务端静默丢弃。
        - 合并转发被拒：``res_id ... 失败``。

        SnowLuma 返回 ``retcode=100`` 且含 ``delivery was not confirmed`` 或
        ``no message receipt`` 时按疑似平台风控处理，由
        ``_is_snowluma_receipt_error`` 判定。

        本地文件读不到导致的 1200（ENOENT copyfile）不属于此类，那是传输
        问题，交给无损编码梯度重试，见 ``_is_forward_payload_rejected_error``。
        """
        if exc is None:
            return False
        text = str(exc or "")
        lowered = text.lower()
        if any(marker in lowered for marker in ("no such file", "enoent", "copyfile")):
            return False
        if cls._is_snowluma_receipt_error(exc):
            return True
        if "ntevent" in lowered and "sendmsg" in lowered:
            return True
        if "res_id" in lowered and ("失败" in text or "fail" in lowered):
            return True
        return False

    @classmethod
    def _log_uncertain_delivery(
        cls,
        label: str = "",
        target: str = "",
        exc: Exception | None = None,
    ) -> None:
        advice = ""
        if exc is not None and (
            cls._is_uncertain_delivery_error(exc)
            or cls._error_chain_contains_timeout(exc)
        ):
            advice = (
                "；若因大文件/视频发送超时，建议在配置中将「媒体画质偏好」(media_quality) "
                "设为 medium/low，或调小「单个媒体大小上限 MB」(media_max_size_mb)"
            )
        record_warning("送达待核实")
        safe_block_log(
            "warning", f"[NitterTweets] 发送状态不确定，跳过降级重试{advice}"
        )

    @classmethod
    def _is_uncertain_delivery_error(cls, exc: Exception) -> bool:
        if ActionFailed is not None and isinstance(exc, ActionFailed):
            return False

        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return True

        if httpx is not None and isinstance(exc, httpx.TimeoutException):
            return True

        if OneBotNetworkError is not None and isinstance(exc, OneBotNetworkError):
            return cls._error_chain_contains_timeout(exc)

        return cls._error_chain_contains_timeout(exc)

    @staticmethod
    def _error_chain_contains_timeout(exc: BaseException) -> bool:
        timeout_markers = (
            "timeout",
            "timed out",
            "readtimeout",
            "websocket api call timeout",
        )
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            text = (
                f"{type(current).__module__}.{type(current).__name__}: {current}"
            ).lower()
            if any(marker in text for marker in timeout_markers):
                return True
            current = current.__cause__ or current.__context__
        return False

    @classmethod
    def _is_forward_payload_rejected_error(cls, exc: Exception | None) -> bool:
        """OneBot merged-forward errors eligible for split retry.

        Covers NapCat retcode 1200 / ``res_id`` rejections and SnowLuma
        ``retcode=100`` receipt-missing errors. NapCat also wraps per-element
        local-file failures as 1200 (ENOENT copyfile); those are transport
        problems the lossless encoding ladder can fix, so they are not payload
        rejects here.
        """
        if exc is None:
            return False
        text = str(exc or "")
        lowered = text.lower()
        if any(marker in lowered for marker in ("no such file", "enoent", "copyfile")):
            return False
        if cls._is_snowluma_receipt_error(exc):
            return True
        if ActionFailed is not None and isinstance(exc, ActionFailed):
            retcode = getattr(exc, "retcode", None)
            try:
                if int(retcode) == 1200:
                    return True
            except (TypeError, ValueError):
                pass
        if "retcode=1200" in lowered or "retcode': 1200" in lowered:
            return True
        if "res_id" in lowered and ("失败" in text or "fail" in lowered):
            return True
        return bool("发送转发消息" in text and "失败" in text)
