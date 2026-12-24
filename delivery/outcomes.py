from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

try:
    from ..shared.push_control import send_platform_chunk
except ImportError:
    from shared.push_control import send_platform_chunk


UNCERTAIN_DELIVERY_WARNING = (
    "发送状态不确定，已跳过降级重试"
    "（若因大文件/视频发送超时，建议在配置中将「媒体画质偏好」(media_quality) "
    "设为 medium/low，或调小「单个媒体大小上限 MB」(media_max_size_mb)）。"
)


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """单次发送的结果，供调用方在发送结束后判断是否降级。"""

    accepted: bool
    rejected: bool = False


@dataclass(slots=True)
class SendAttempt:
    success: bool
    retryable: bool = False
    uncertain: bool = False
    #: 目标平台事实上拒收了这份内容，重发同样的字节不会有不同结果。
    #: 与 retryable=True 一起返回；消费方按 rejected 分支决定是否换字节重发，
    #: 不再靠 retryable=False 截断有损降级链。
    rejected: bool = False
    #: 合并转发 payload 被拒收，可触发二分拆分；与普通内容拒收区分，
    #: 避免把仅图片/媒体拒收扩大成合并转发拆分。
    forward_rejected: bool = False
    error: str = ""
    warning: str = ""


@dataclass(slots=True)
class SendOutcome:
    success: bool
    mode: str = ""
    error: str = ""
    warning: str = ""
    delivery_status: str = "success"
    delivery_error: str = ""
    delivered_status_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class MergedSendOutcome:
    success: bool
    mode: str
    omitted_videos: int = 0
    error: str = ""
    warning: str = ""
    delivery_status: str = "success"
    delivery_error: str = ""
    delivered_status_ids: tuple[str, ...] = ()
    rejected: bool = False
    # When a replay stops early, only these IDs reached a completed chunk.
    attempted_status_ids: tuple[str, ...] | None = None


class TweetDeliveryReceipt(NamedTuple):
    status_id: str
    status: str
    error: str
    record_history: bool


@dataclass(frozen=True, slots=True)
class ChunkDeliveryReceipt:
    status_ids: tuple[str, ...]
    tweets: tuple[TweetDeliveryReceipt, ...]
    aggregate: bool


def build_chunk_receipt(status_ids, outcome) -> ChunkDeliveryReceipt:
    """Resolve a platform result to the receipts that can be persisted."""
    status_ids = tuple(status_ids)
    attempted = getattr(outcome, "attempted_status_ids", None)
    ids = status_ids
    if attempted is not None:
        issued = set(attempted)
        ids = tuple(status_id for status_id in status_ids if status_id in issued)
    history_ids = set(delivery_history_ids(outcome, ids))
    status = delivery_history_status(outcome)
    error = delivery_history_error(outcome)
    rejected = getattr(outcome, "rejected", False) and not outcome.success
    return ChunkDeliveryReceipt(
        status_ids,
        tuple(
            TweetDeliveryReceipt(
                status_id,
                "failed" if rejected and status_id not in history_ids else status,
                error,
                bool(rejected or status_id in history_ids),
            )
            for status_id in ids
        ),
        aggregate=attempted is not None,
    )


async def send_chunk_with_receipts(status_ids: tuple[str, ...], send):
    return await send_platform_chunk(status_ids, send, receipt=build_chunk_receipt)


def delivery_history_ids(outcome, available) -> tuple[str, ...]:
    available = tuple(available)
    if delivery_is_complete(outcome):
        return available
    status = str(getattr(outcome, "delivery_status", "") or "").strip().lower()
    if status != "partial_failed":
        return available
    delivered = {
        str(status_id or "")
        for status_id in getattr(outcome, "delivered_status_ids", ()) or ()
        if str(status_id or "")
    }
    if not delivered:
        return available
    return tuple(status_id for status_id in available if status_id in delivered)


def delivery_uncertain(outcome) -> bool:
    if (
        getattr(outcome, "uncertain", False)
        or str(getattr(outcome, "delivery_status", "") or "").strip().lower()
        == "uncertain"
        or getattr(outcome, "mode", "") == "uncertain_delivery"
    ):
        return True
    try:
        warning = getattr(outcome, "warning", "")
    except Exception:
        # Optional diagnostic text cannot invalidate the platform receipt.
        return False
    return UNCERTAIN_DELIVERY_WARNING in str(warning or "")


def delivery_history_status(outcome) -> str:
    status = str(getattr(outcome, "delivery_status", "") or "").strip().lower()
    if delivery_uncertain(outcome):
        return "uncertain"
    if status == "partial_failed":
        if not delivery_is_complete(outcome) and not getattr(
            outcome, "delivered_status_ids", ()
        ):
            return "failed"
        return status
    return "success" if delivery_is_complete(outcome) else "failed"


def delivery_history_error(outcome) -> str:
    status = str(getattr(outcome, "delivery_status", "") or "").strip().lower()
    if delivery_history_status(outcome) == "uncertain":
        return str(
            getattr(outcome, "warning", "")
            or getattr(outcome, "error", "")
            or "平台回执待核实"
        )
    if delivery_is_complete(outcome) and status != "partial_failed":
        return ""
    if status == "partial_failed":
        return str(
            getattr(outcome, "delivery_error", "")
            or getattr(outcome, "error", "")
            or ""
        )
    return str(
        getattr(outcome, "delivery_error", "")
        or getattr(outcome, "error", "")
        or "send failed"
    )


def combine_warnings(*warnings: str) -> str:
    return "; ".join(dict.fromkeys(w for w in warnings if w))


def split_delivery_status(previous: str, part) -> str:
    """Keep the worst final child result, excluding the superseded parent attempt."""
    if previous == "uncertain" or delivery_uncertain(part):
        return "uncertain"
    if (
        previous == "partial_failed"
        or getattr(part, "omitted_videos", 0)
        or delivery_history_status(part) != "success"
    ):
        return "partial_failed"
    return "success"


def delivery_is_complete(outcome) -> bool:
    """Whether processing completed, including handled partial deliveries."""
    return (
        bool(getattr(outcome, "success", False))
        and not delivery_uncertain(outcome)
        and str(getattr(outcome, "delivery_status", "success") or "success")
        .strip()
        .lower()
        != "failed"
    )
