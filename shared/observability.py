"""Safe, structured logging for NitterTweets task summaries and diagnostics.

Inspired by modern AstrBot plugin observability patterns:
- ``safe_task_log`` emits readable multi-line indented Chinese blocks for high-level tasks.
- ``safe_log`` emits structured single-line diagnostic events with field allow-listing.
"""

from __future__ import annotations

import re
from hashlib import blake2s

from astrbot.api import logger

try:
    from . import log_buffer
except ImportError:
    import log_buffer

LOG_PREFIX = "[NitterTweets]"

ALLOWED_DIAGNOSTIC_FIELDS = {
    "event",
    "host",
    "from_host",
    "to_host",
    "reason",
    "status",
    "http_code",
    "gate",
    "mode",
    "limit",
    "media_kind",
    "encoding",
    "size_bucket",
    "tweets",
    "filtered",
    "group_id",
    "elapsed_ms",
    "source",
    "action",
    "error",
}

TASK_FIELDS = {
    "operation",
    "group_name",
    "group_id",
    "group_type",
    "source",
    "trigger",
    "instance",
    "failover_trace",
    "scanned_count",
    "tweet_count",
    "sent_count",
    "filtered_count",
    "filtered_label",
    "target_success_ratio",
    "ai_translation",
    "media_summary",
    "delivery_trace",
    "result_status",
    "warning_detail",
    "elapsed_ms",
    "error_detail",
}

_GROUP_TYPE_LABELS = {
    "blogger": "博主推文",
    "tag": "标签 / 关键词",
    "list": "Twitter List",
}

_TRIGGER_LABELS = {
    "manual_command": "手动命令",
    "passive_link": "聊天消息中的推文链接",
    "interval": "定时轮询",
    "cron": "Cron 定时",
}

_MANUAL_OP_LABELS = {
    "user_media": "推图",
    "user_timeline": "推文",
    "tweet_search": "推文搜索",
    "tweet_pic_search": "推文搜图",
    "trends": "推特热搜",
    "mirror_test": "镜像测试",
}

_TASK_LABELS = {
    "operation": "操作类型",
    "group": "分组名称",
    "group_type": "订阅类型",
    "source": "目标来源",
    "trigger": "触发原因",
    "instance": "生效实例",
    "failover_trace": "轮换轨迹",
    "tweet_summary": "推文统计",
    "target_success_ratio": "推送结果",
    "ai_translation": "AI 翻译",
    "media_summary": "媒体附件",
    "result_status": "执行状态",
    "elapsed_ms": "任务耗时",
    "error_detail": "失败详情",
}

_KEY_RE = re.compile(r"g2a_[A-Za-z0-9_]+")
# Match folded data before splitting a block into lines. Stop before the
# next field (target=..., Cookie: ..., URL) rather than eating its key.
_B64_RE = re.compile(
    r"base64(?:://|,)\s*[a-z0-9+/_-]+=*"
    r"(?:\s+(?!bearer\b|[a-z0-9_./+-]+(?:[:.]|=[^=,;)\]\s]))[a-z0-9+/_-]+=*)*",
    re.IGNORECASE,
)
_USERINFO_RE = re.compile(r"(://)([^/@\s]+)@")
_AUTH_RE = re.compile(
    r"""(?i)(\bauthorization["']?\s*[:=]\s*["']?(?:(?:Basic|Bearer)\s+)?)[^\s,;"'}]+"""
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret|"
    r"signature|credential|client_secret|session_token)"
    r"([\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)
_URL_QUERY_RE = re.compile(r"(https?://[^\s/?#]+(?:/[^\s?#]*)?)\?[^\s)]+")
_BARE_URL_RE = re.compile(r"(?:https?|socks[45]h?)://[^\s,;<>\"']+", re.IGNORECASE)
_PUBLIC_STATUS = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/[a-z0-9_]{1,15}/status(?:es)?/[0-9]+(?=[/?#]|$)",
    re.IGNORECASE | re.ASCII,
)
_WS_RE = re.compile(r"\s+")
_COOKIE_RE = re.compile(r"""(?im)\b(?:set-cookie|cookie)["']?\s*[:=].*$""")
_HOST_RE = re.compile(
    r"(?:https?://(?:\[[0-9a-f:]*:[0-9a-f:]+\][^\s\[]*|[^\s\[]+)"
    r"|(?:[a-z0-9_-]+\.)+[a-z0-9_-]+(?::\d+)?(?:/[^\s\[]*)?"
    r"|\[[0-9a-f:]*:[0-9a-f:]+\](?::\d+)?|[\w-]+:\d+)",
    re.IGNORECASE,
)


def _instance_label(value: str) -> str:
    """Use the same opaque label for an instance and its failover entries."""
    host = value.split("://", 1)[-1].rstrip("/")
    return "实例#" + blake2s(host.encode(), digest_size=3).hexdigest()


def _instance_trace(value: str) -> str:
    return _HOST_RE.sub(lambda match: _instance_label(match[0]), value)


def format_elapsed(milliseconds: float | int) -> str:
    """Format milliseconds into human-friendly Chinese duration string."""
    try:
        ms = float(milliseconds)
    except (TypeError, ValueError):
        return "0 毫秒"
    if ms < 0:
        return "0 毫秒"
    if ms >= 1000:
        return f"{ms / 1000:.1f} 秒"
    return f"{int(round(ms))} 毫秒"


def sanitize_sensitive_text(text: str) -> str:
    """Mask tokens, passwords, and sensitive keys in log strings."""
    if not text:
        return ""
    text = _B64_RE.sub("***", text)
    text = _USERINFO_RE.sub(r"\1***@", text)
    text = _URL_QUERY_RE.sub(r"\1?***", text)
    text = _KEY_RE.sub("***", text)
    text = _JWT_RE.sub("***", text)
    text = _AUTH_RE.sub(r"\1***", text)
    text = _BEARER_RE.sub("Bearer ***", text)
    text = _SENSITIVE_ASSIGNMENT_RE.sub(r"\1\2***", text)
    return text


def redact_instance_urls(text: str) -> str:
    """Replace bare instance URLs with a placeholder.

    Defense-in-depth for aggregated fetch-error text: 自建实例地址不得进入
    摘要消息或日志，序号化遗漏的残余 URL（含异常文本里嵌入的请求地址）在此兜底。
    """
    if not text:
        return ""

    def replace_url(match):
        public = _PUBLIC_STATUS.match(match[0])
        return public[0] if public else "实例地址"

    return _BARE_URL_RE.sub(replace_url, str(text))


def _redact_log_text(text: str) -> str:
    text = _COOKIE_RE.sub("Cookie: ***", text)
    return redact_instance_urls(sanitize_sensitive_text(text))


def sanitize_diagnostic(value: object) -> str:
    """Strip secrets and control characters from diagnostic values."""
    text = _redact_log_text(str(value))
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > 500:
        text = text[:500].rstrip() + "..."
    return text


_LEVELS = ("debug", "info", "warning", "error", "critical")


def _normalize_level(level: int | str) -> str:
    """把整数级别或级别名归一成 ``_LEVELS`` 里的名字。

    运行时模块严禁 ``import logging``，调用方统一传名字字符串；整数形式保留
    兼容，供历史调用点与测试使用。未知值降级为 info。
    """
    if isinstance(level, str):
        name = level.strip().lower()
        if name == "warn":
            return "warning"
        return name if name in _LEVELS else "info"
    try:
        value = int(level)
    except (TypeError, ValueError):
        return "info"
    return {
        10: "debug",
        20: "info",
        30: "warning",
        40: "error",
        50: "critical",
    }.get(value, "info")


def _emit(
    level: int | str,
    message: str,
    *,
    lines: list[str] | None = None,
    exc_info: bool = False,
) -> None:
    """统一出口：写宿主 logger，并把同一份文本放进 WebUI 环缓冲。"""
    name = _normalize_level(level)
    # 按名派发而非 logger.log：astrbot 的插件 logger 是上下文代理，
    # 走具名方法才能稳定命中调用方插件自己的 logger。
    kwargs = {"exc_info": True} if exc_info else {}
    if name == "debug":
        logger.debug(message, **kwargs)
    elif name == "warning":
        logger.warning(message, **kwargs)
    elif name == "error":
        logger.error(message, **kwargs)
    elif name == "critical":
        # 环缓冲按原名记 critical，宿主侧若降级成 info 会出现两边级别不一致
        logger.critical(message, **kwargs)
    else:
        logger.info(message, **kwargs)
    log_buffer.append(name, lines if lines is not None else [message])


def safe_block_log(level: int | str, text: str, *, exc_info: bool = False) -> None:
    """安全输出现成文本块；原始异常堆栈只交给宿主，不进入诊断环。"""
    lines = []
    for line in _B64_RE.sub("***", str(text or "")).splitlines():
        line = _redact_log_text(line)
        # 保留换行和缩进，不允许控制字符伪造终端内容。
        line = "".join(ch for ch in line if ch == "\t" or ord(ch) >= 32)
        lines.append(line)
    if any(line.strip() for line in lines):
        _emit(level, "\n".join(lines), lines=lines, exc_info=exc_info)


def safe_task_log(level: int | str, title: str, **fields: object) -> None:
    """Emit a clean, indented multi-line Chinese task summary block.

    ``level`` is a logger method name: "debug" / "info" / "warning" / "error".
    """
    fields = {key: value for key, value in fields.items() if key in TASK_FIELDS}
    lines = [f"{LOG_PREFIX} {sanitize_diagnostic(title)}"]

    # 1. Combined Group Name & ID
    group_name = fields.get("group_name")
    group_id = fields.get("group_id")
    if group_name or group_id:
        group_display = (
            f"{group_name} ({group_id})"
            if (group_name and group_id)
            else str(group_name or group_id)
        )
        lines.append(f"  分组名称: {sanitize_diagnostic(group_display)}")

    # 2. Group Type
    group_type = fields.get("group_type")
    if group_type:
        type_str = str(group_type).strip()
        type_label = _GROUP_TYPE_LABELS.get(type_str, type_str)
        lines.append(f"  订阅类型: {type_label}")

    # 3. Source (User/Query/List)
    source = fields.get("source")
    if source:
        lines.append(f"  目标来源: {sanitize_diagnostic(source)}")

    # 4. Trigger Reason
    trigger = fields.get("trigger")
    if trigger:
        trigger_str = str(trigger).strip()
        trigger_label = _TRIGGER_LABELS.get(trigger_str, trigger_str)
        if trigger_str == "manual_command":
            op = str(fields.get("operation") or "").strip()
            if op in _MANUAL_OP_LABELS:
                trigger_label = f"手动命令 ({_MANUAL_OP_LABELS[op]})"
            else:
                trigger_label = "手动命令"
        lines.append(f"  触发原因: {trigger_label}")

    # 5. Effective Instance
    instance = fields.get("instance")
    if instance:
        inst_str = str(instance).strip()
        if inst_str:
            lines.append(
                f"  生效实例: {sanitize_diagnostic(_instance_trace(inst_str))}"
            )

    # 6. Failover Trace
    failover_trace = fields.get("failover_trace")
    if failover_trace:
        trace_str = str(failover_trace).strip()
        if trace_str:
            lines.append(
                f"  轮换轨迹: {sanitize_diagnostic(_instance_trace(trace_str))}"
            )

    # 7. Tweet Summary
    tweet_count = fields.get("tweet_count")
    sent_count = fields.get("sent_count")
    trace = fields.get("delivery_trace")
    scanned_count = fields.get("scanned_count")
    filtered_count = fields.get("filtered_count")
    if tweet_count is not None or sent_count is not None or scanned_count is not None:
        parts: list[str] = []
        if scanned_count is not None:
            parts.append(f"扫描 {scanned_count} 条")
        if tweet_count is not None:
            try:
                tc = int(tweet_count)
                parts.append(f"新推文 {tc} 条" if tc > 0 else "无新推文")
            except (TypeError, ValueError):
                parts.append(f"获取 {sanitize_diagnostic(tweet_count)} 条")
        if sent_count is not None:
            sent_label = (
                "已提交" if trace and "送达待核实" in trace.warnings else "实际发送"
            )
            try:
                parts.append(f"{sent_label} {max(0, int(sent_count))} 条")
            except (TypeError, ValueError):
                parts.append(f"{sent_label} {sanitize_diagnostic(sent_count)} 条")
        if filtered_count is not None:
            try:
                fc = int(filtered_count)
                if fc > 0:
                    filtered_label = sanitize_diagnostic(
                        fields.get("filtered_label") or "已过滤"
                    )
                    parts.append(f"{filtered_label} {fc} 条")
            except (TypeError, ValueError):
                pass
        if parts:
            lines.append(f"  推文统计: {'; '.join(parts)}")

    # 8. Push Target Success Ratio
    target_success_ratio = fields.get("target_success_ratio")
    if target_success_ratio is not None and not (trace and trace.warnings):
        lines.append(f"  推送结果: 成功推送 {target_success_ratio} 个目标")

    # 9. AI Translation
    ai_translation = fields.get("ai_translation")
    if ai_translation:
        lines.append(f"  AI 翻译: {sanitize_diagnostic(ai_translation)}")

    # 10. Media Summary
    media_summary = fields.get("media_summary")
    if media_summary:
        lines.append(f"  媒体附件: {sanitize_diagnostic(media_summary)}")

    result_status = fields.get("result_status")
    if trace is not None:
        lines.extend(trace.lines())
        if (
            result_status == "成功"
            and not trace.warnings
            and ("纯文本补发" in trace.routes or trace.recoveries)
        ):
            result_status = "成功（已恢复）"
        if trace.warnings:
            if _normalize_level(level) == "info":
                level = "warning"
            if result_status in {"成功", "成功（含告警）"}:
                if "送达待核实" in trace.warnings:
                    result_status = "待核实"
                elif trace.warnings == {"遇到平台拒收"}:
                    result_status = "已完成（曾遇拒收）"
                else:
                    result_status = "部分送达"
    if result_status:
        lines.append(f"  执行状态: {sanitize_diagnostic(result_status)}")

    warning_detail = fields.get("warning_detail")
    if warning_detail:
        lines.append(f"  状态提示: {sanitize_diagnostic(warning_detail)}")

    # 11. Error Details (if any)
    error_detail = fields.get("error_detail")
    if error_detail:
        lines.append(
            f"  失败详情: {sanitize_diagnostic(redact_instance_urls(str(error_detail)))}"
        )

    # 12. Elapsed Time
    elapsed_ms = fields.get("elapsed_ms")
    if elapsed_ms is not None:
        lines.append(f"  任务耗时: {format_elapsed(elapsed_ms)}")

    _emit(level, "\n".join(lines), lines=lines)


def safe_log(level: int | str, event_name: str, **fields: object) -> None:
    """Emit a structured single-line diagnostic log event.

    ``level`` is a logger method name: "debug" / "info" / "warning" / "error".
    """
    parts = [f"event={sanitize_diagnostic(event_name)}"]
    for key, value in fields.items():
        if key not in ALLOWED_DIAGNOSTIC_FIELDS:
            continue
        if key in {"host", "from_host", "to_host"} and value:
            value = _instance_label(str(value))
        sanitized = sanitize_diagnostic(value)
        parts.append(f"{key}={sanitized}")
    _emit(level, f"{LOG_PREFIX} " + " | ".join(parts))


__all__ = [
    "LOG_PREFIX",
    "format_elapsed",
    "sanitize_sensitive_text",
    "sanitize_diagnostic",
    "safe_task_log",
    "safe_block_log",
    "safe_log",
]
