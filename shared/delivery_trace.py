"""Task-local delivery diagnostics. Never store messages, addresses or exceptions."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps

try:
    from .observability import sanitize_diagnostic
except ImportError:
    from shared.observability import sanitize_diagnostic


@dataclass
class DeliveryTrace:
    routes: set[str] = field(default_factory=set)
    recoveries: set[str] = field(default_factory=set)
    warnings: set[str] = field(default_factory=set)

    rejections: set[str] = field(default_factory=set)
    splits: int = 0
    skipped: set[tuple[str, str]] = field(default_factory=set)

    def lines(self) -> list[str]:
        lines = [
            f"  {label}: {'、'.join(sorted(values))}"
            for label, values in (
                ("发送方式", self.routes),
                ("传输恢复", self.recoveries),
                ("投递提示", self.warnings),
            )
            if values
        ]
        if self.splits:
            lines.append(f"  拆分重试: {self.splits} 次")
        if self.rejections:
            lines.append("  平台反馈: " + "、".join(sorted(self.rejections)))
        if self.skipped:
            details = "，".join(
                f"{sanitize_diagnostic(target)} / {sanitize_diagnostic(sid)}"
                for target, sid in sorted(self.skipped)[:5]
            )
            lines.append(
                f"  跳过投递: {len(self.skipped)} 次（目标 / 推文 ID: {details}）"
            )
        return lines


_current: ContextVar[DeliveryTrace | None] = ContextVar("delivery_trace", default=None)


def trace_delivery_task(func):
    """One check or command may send to several targets concurrently."""

    @wraps(func)
    async def wrapped(*args, **kwargs):
        token = _current.set(DeliveryTrace())
        try:
            return await func(*args, **kwargs)
        finally:
            _current.reset(token)

    return wrapped


def take_delivery_trace() -> DeliveryTrace:
    trace = _current.get()
    if trace is not None:
        # A passive preview command emits a separate summary per link.
        _current.set(DeliveryTrace())
    return trace or DeliveryTrace()


def record_route(adapter, merged: bool) -> None:
    trace = _current.get()
    if trace is not None:
        platform = {
            "onebot": "OneBot",
            "qq_official": "QQ 官方",
            "telegram": "Telegram",
            "lark": "飞书",
        }.get(getattr(adapter, "name", ""), "通用")
        trace.routes.add(platform + (" 合并转发" if merged else " 直发"))


def record_rejection(suspected: bool) -> str:
    trace = _current.get()
    if trace is None:
        return "warning"
    trace.rejections.add("QQ 未返回发送回执，疑似平台风控" if suspected else "平台拒收")
    return "debug"


def record_split() -> None:
    trace = _current.get()
    if trace is not None:
        trace.splits += 1


def was_skipped(target: str, status_id: str) -> bool:
    trace = _current.get()
    return trace is not None and (target, status_id) in trace.skipped


def record_skipped(target: str, ids) -> str:
    trace = _current.get()
    if trace is None:
        return "warning"
    trace.skipped.update((target, sid) for sid in ids)
    trace.warnings.add("部分内容未送达")
    return "debug"


def record_plain_fallback() -> None:
    trace = _current.get()
    if trace is not None:
        trace.routes.add("纯文本补发")


def record_warning(reason: str) -> bool:
    """Return whether the task summary will report this warning."""
    trace = _current.get()
    if trace is not None:
        trace.warnings.add(reason)
        return True
    return False


def record_recovery(encodings: list[str]) -> None:
    trace = _current.get()
    if trace is not None and len(encodings) > 1:
        names = {
            "path": "本地路径",
            "base64": "Base64",
            "url": "URL",
            "mixed": "混合编码",
            "component": "组件链",
        }
        trace.recoveries.add(" → ".join(names.get(item, "其他") for item in encodings))


def delivery_reason(error: object) -> str:
    """Classify protocol failures without echoing payloads or response bodies."""
    text = str(error)[:2048].lower()
    if "enoent" in text or "no such file" in text or "cannot read file" in text:
        return "协议端无法读取文件"
    if "permission denied" in text or "eacces" in text:
        return "文件访问被拒绝"
    if "timeout" in text or "timed out" in text:
        return "请求超时"
    if "connection" in text or "network" in text:
        return "连接异常"
    if "too large" in text or "413" in text:
        return "消息过大"
    return "平台调用失败"
