"""平台能力判定与 OneBot 合并转发调用，平台类型统一由 PlatformResolver 解析。"""

from __future__ import annotations

try:
    from .outcomes import SendAttempt
    from .platforms import PlatformResolver
except ImportError:
    from delivery import PlatformResolver, SendAttempt


def should_split_direct_videos_for_umo(context, umo: str) -> bool:
    profile = PlatformResolver().from_umo(context, umo)
    return profile.should_split_qq_direct_videos


def should_split_direct_videos_for_event(event) -> bool:
    profile = PlatformResolver().from_event(event)
    return profile.should_split_qq_direct_videos


def platform_inst_from_context(context, platform_id: str):
    return PlatformResolver().platform_inst_from_context(context, platform_id)


def event_platform(event) -> str:
    profile = PlatformResolver().from_event(event)
    return profile.platform_id or (
        profile.platform_types[0] if profile.platform_types else ""
    )


async def send_onebot_forward(adapter, event, raw_nodes: list[dict]) -> bool:
    send_forward = getattr(adapter, "send_event_forward", None)
    if not callable(send_forward):
        return False
    return await send_forward(event, raw_nodes)


async def send_onebot_umo_forward(
    adapter,
    context,
    umo: str,
    raw_nodes: list[dict],
    label: str,
) -> SendAttempt:
    send_forward = getattr(adapter, "send_umo_forward", None)
    if not callable(send_forward):
        return SendAttempt(
            success=False,
            retryable=True,
            error="OneBot call_action unavailable for proactive merged forward",
        )
    return await send_forward(context, umo, raw_nodes, label)


def onebot_call_action_for_umo(context, umo: str):
    return PlatformResolver().from_umo(context, umo).call_action
