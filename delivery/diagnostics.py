"""Delivery logging at the public sender boundary."""

from functools import wraps

try:
    from .outcomes import delivery_uncertain
    from ..shared.delivery_trace import record_warning
    from ..shared.observability import safe_block_log
except ImportError:
    from delivery.outcomes import delivery_uncertain
    from shared.delivery_trace import record_warning
    from shared.observability import safe_block_log


def log_delivery_result(send):
    @wraps(send)
    async def wrapped(*args, **kwargs):
        result = await send(*args, **kwargs)
        status = getattr(result, "delivery_status", "")
        if delivery_uncertain(result):
            reason = "送达待核实"
        elif status == "partial_failed" or getattr(result, "omitted_videos", 0):
            reason = "部分内容未送达"
        elif status == "failed" or not getattr(result, "success", result):
            reason = "发送失败"
        else:
            return result
        if not record_warning(reason):
            safe_block_log("warning", f"[NitterTweets] {reason}")
        return result

    return wrapped
