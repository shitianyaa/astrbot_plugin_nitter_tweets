"""日志脱敏、诊断缓冲区与时间显示。"""

from __future__ import annotations

import time
import traceback
from urllib.error import HTTPError
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from command_handlers.manual import ManualCommandMixin
from media_support.client import NitterClient
from media_support.fxtwitter_client import FxTwitterClient, FxTwitterError
from media_support.html_backend.parser import parse_timeline_html
from media_support.status_link import StatusLink
from media_support.status_resolve import _tweet_from_fx
from rendering.tweets import TweetMessageRenderer as R
from scheduler.models import ScheduledCheckResult
from scheduler.runner_send import SchedulerSendMixin
from shared import log_buffer
from shared.observability import (
    format_elapsed,
    redact_instance_urls,
    safe_log,
    safe_task_log,
    sanitize_diagnostic,
    sanitize_sensitive_text,
)
from shared.utils import format_tweet_published

# 日志脱敏与任务摘要


@pytest.mark.parametrize("stage", ["request", "http", "network"])
def test_fx_errors_do_not_expose_private_base_or_response_reason(monkeypatch, stage):
    base = "http://internal.test:8787/private-key/api"

    def fail(*args, **kwargs):
        if stage == "http":
            raise HTTPError(base, 404, "private-key", {}, None)
        raise ValueError("internal.test:8787/private-key")

    target = "Request" if stage == "request" else "safe_urlopen"
    monkeypatch.setattr(f"media_support.fxtwitter_client.{target}", fail)
    with pytest.raises(FxTwitterError) as caught:
        FxTwitterClient(base).fetch_user_timeline("u")
    visible = "".join(traceback.format_exception(caught.value))
    assert "internal.test" not in visible and "private-key" not in visible
    if stage == "http":
        assert caught.value.http_status == 404 and "404" in str(caught.value)


def test_format_elapsed_converts_ms_and_seconds():
    assert format_elapsed(350) == "350 毫秒"
    assert format_elapsed(1500) == "1.5 秒"
    assert format_elapsed(17426) == "17.4 秒"
    assert format_elapsed(0) == "0 毫秒"


def test_sanitize_sensitive_text_masks_credentials():
    assert "Bearer ***" in sanitize_sensitive_text(
        "Authorization: Bearer my_secret_token_123"
    )
    assert "encoded" not in sanitize_sensitive_text("Authorization: Basic encoded")
    assert "private" not in sanitize_diagnostic("socks5://localhost:1080/private")
    assert "***" in sanitize_sensitive_text("api_key: g2a_secret_abc123")
    assert "http://***@example.com" in sanitize_sensitive_text(
        "http://user:password@example.com"
    )
    assert "https://example.com/api?***" == sanitize_sensitive_text(
        "https://example.com/api?sig=secret123&token=abc"
    )


def test_sanitize_diagnostic_truncates_and_strips():
    assert sanitize_diagnostic("  hello \n world  ") == "hello world"
    long_str = "a" * 600
    sanitized = sanitize_diagnostic(long_str)
    assert len(sanitized) == 503
    assert sanitized.endswith("...")


def test_safe_task_log_formats_structured_multiline_chinese_block(monkeypatch):
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    safe_task_log(
        "info",
        "推文检查任务完成",
        operation="list_check",
        group_name="我的关注",
        group_id="group_1",
        group_type="list",
        instance="nitter.tiekoetter.com",
        failover_trace="nitter.top[429] ➔ nitter.tiekoetter.com[成功]",
        tweet_count=1,
        sent_count=1,
        filtered_count=6,
        filtered_label="过滤转发",
        target_success_ratio="1/1",
        result_status="成功",
        elapsed_ms=17426,
    )

    assert mock_logger.info.called
    (message,) = mock_logger.info.call_args.args
    assert message.startswith("[NitterTweets] 推文检查任务完成")
    assert "  分组名称: 我的关注 (group_1)" in message
    assert "  订阅类型: Twitter List" in message
    label = message.split("生效实例: ")[1].splitlines()[0]
    assert label.startswith("实例#")
    assert f"[429] ➔ {label}[成功]" in message
    assert "nitter." not in message
    assert "  推文统计: 新推文 1 条; 实际发送 1 条; 过滤转发 6 条" in message
    assert "  推送结果: 成功推送 1/1 个目标" in message
    assert "  执行状态: 成功" in message
    assert "  任务耗时: 17.4 秒" in message


def test_safe_task_log_omits_empty_or_unlisted_fields(monkeypatch):
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    safe_task_log(
        "info",
        "日常检查完成",
        group_name="我的关注",
        group_id="group_1",
        unknown_field="secret_val",
        instance="",
    )

    (message,) = mock_logger.info.call_args.args
    assert "unknown_field" not in message
    assert "secret_val" not in message
    assert "生效实例" not in message


def test_manual_task_log_uses_actual_zero_sent_count(monkeypatch):
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    ManualCommandMixin._log_manual_send_task(
        "推文查询完成",
        operation="user_timeline",
        source="@nasa",
        instance="https://nitter.example",
        tweet_count=2,
        sent_count=0,
        started=time.perf_counter(),
    )

    mock_logger.warning.assert_called_once()
    (message,) = mock_logger.warning.call_args.args
    assert "触发原因: 手动命令 (推文)" in message
    assert "！" not in message
    assert "推文统计: 新推文 2 条; 实际发送 0 条" in message
    assert "推送结果: 成功推送 0/1 个目标" in message
    assert "执行状态: 发送失败" in message


def test_safe_log_formats_single_line_diagnostic_event(monkeypatch):
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    safe_log(
        "info",
        "host_failover",
        from_host="nitter.top",
        to_host="nitter.tiekoetter.com",
        reason="HTTP_429",
    )

    assert mock_logger.info.called
    (message,) = mock_logger.info.call_args.args
    assert "from_host=实例#" in message and "to_host=实例#" in message
    assert "nitter." not in message and "reason=HTTP_429" in message


def test_emit_covers_all_level_names_and_unknown_falls_back_to_info(monkeypatch):
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    for level in ("debug", "info", "warning", "error"):
        mock_logger.reset_mock()
        safe_log(level, "level_probe", status="ok")
        expected = getattr(mock_logger, level)
        assert expected.call_count == 1
        (message,) = expected.call_args.args
        assert message == "[NitterTweets] event=level_probe | status=ok"
        for other in ("debug", "info", "warning", "error"):
            if other != level:
                assert not getattr(mock_logger, other).called

    mock_logger.reset_mock()
    safe_log("critical", "level_probe", status="ok")
    # critical 必须同名派发到宿主：环缓冲按 "critical" 记录，宿主侧降级成
    # info 会出现两边级别不一致（审查修正项）
    assert mock_logger.critical.call_count == 1
    (message,) = mock_logger.critical.call_args.args
    assert message == "[NitterTweets] event=level_probe | status=ok"
    assert not mock_logger.debug.called
    assert not mock_logger.info.called
    assert not mock_logger.warning.called
    assert not mock_logger.error.called


# --- has_translation suppression tests (f19d28a regression) ---


def test_manual_log_ai_skipped_when_translation_disabled(monkeypatch):
    """Manual path: translator.enabled=False suppresses all per-tweet AI logs."""
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    host = ManualCommandMixin()
    host.translator = SimpleNamespace(enabled=False)

    host._log_ai_process_results("test", [MagicMock(), MagicMock()], None)
    mock_logger.debug.assert_not_called()


def test_manual_log_ai_emits_when_translation_enabled(monkeypatch):
    """Manual path: translator.enabled=True still logs per-tweet AI summaries."""
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)
    monkeypatch.setattr(
        "command_handlers.manual.format_ai_tweet_summary",
        lambda *a, **kw: "dummy",
    )

    host = ManualCommandMixin()
    host.translator = SimpleNamespace(enabled=True)

    host._log_ai_process_results("test", [MagicMock()], None)
    assert mock_logger.debug.call_count == 1
    mock_logger.info.assert_not_called()


def test_scheduler_log_ai_skipped_when_translation_disabled(monkeypatch):
    """A group without a translation report emits no AI logs."""
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)
    monkeypatch.setattr(
        "scheduler.runner_send.format_ai_tweet_summary",
        lambda *a, **kw: "dummy",
    )

    runner = SchedulerSendMixin()
    runner.translator = SimpleNamespace(enabled=False)
    runner._log_ai_process_results("test", [MagicMock(), MagicMock()], None)
    mock_logger.info.assert_not_called()
    mock_logger.debug.assert_not_called()


def test_scheduler_log_ai_debug_does_not_flush_main_ring(monkeypatch):
    from shared import log_buffer

    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)
    monkeypatch.setattr(
        "scheduler.runner_send.format_ai_tweet_summary", lambda *a, **kw: "done"
    )
    log_buffer.clear()
    log_buffer.append("warning", ["keep warning"])
    runner = SchedulerSendMixin()
    runner.translator = SimpleNamespace(enabled=False)
    runner._log_ai_process_results("test", [MagicMock()], MagicMock())
    mock_logger.info.assert_not_called()
    assert log_buffer.snapshot()[0]["lines"] == ["keep warning"]
    assert log_buffer.snapshot(ring="debug")[0]["lines"] == ["done"]
    assert "done" in str(mock_logger.debug.call_args_list)
    log_buffer.clear()


def test_safe_block_log_preserves_session_and_redacts_credentials(monkeypatch):
    from shared import log_buffer
    from shared.observability import safe_block_log

    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)
    log_buffer.clear()
    safe_block_log(
        "error",
        "summary\n  token=hidden https://internal.example/private\nCookie: secret_cookie\ntarget=telegram:FriendMessage:secret_session",
        exc_info=True,
    )
    entry = log_buffer.snapshot()[0]
    text = "\n".join(entry["lines"])
    assert entry["lines"][0] == "summary"
    assert entry["lines"][1].startswith("  token=***")
    assert "target=telegram:FriendMessage:secret_session" in text
    for secret in ("hidden", "internal.example", "secret_cookie"):
        assert secret not in text
    mock_logger.error.assert_called_once_with(text, exc_info=True)
    log_buffer.clear()


def test_manual_task_log_dynamic_operation_labels(monkeypatch):
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    ops_and_expected = [
        ("user_media", "手动命令 (推图)"),
        ("user_timeline", "手动命令 (推文)"),
        ("mirror_test", "手动命令 (镜像测试)"),
        ("unknown_op", "手动命令"),
        ("", "手动命令"),
    ]

    for op, expected in ops_and_expected:
        mock_logger.reset_mock()
        safe_task_log(
            "info",
            "测试任务",
            operation=op,
            trigger="manual_command",
        )
        (msg,) = mock_logger.info.call_args.args
        assert f"触发原因: {expected}" in msg
        assert "！" not in msg


def test_scheduled_check_result_reason_display_manual():
    from scheduler.models import ScheduledCheckResult

    result = ScheduledCheckResult(
        reason="manual:123",
        group_id="g1",
        group_name="测试组",
        group_type="blogger",
        users=["nasa"],
    )
    log = result.format_structured_task_log()
    assert "触发原因: 手动检查" in log
    assert "！" not in log
    assert "推文检查任务完成" in log

    summary = result.format_log_summary()
    assert "reason=手动检查" in summary


def test_safe_task_log_redacts_instance_urls_in_instance_trace_and_error(monkeypatch):
    """Verify safe_task_log redacts bare instance URLs in instance, failover_trace, and error_detail."""
    mock_logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", mock_logger)

    safe_task_log(
        "warning",
        "任务失败",
        operation="fetch",
        instance="https://my-internal.nitter.corp:8443",
        failover_trace="https://h1.lan[429] ➔ https://[fd00::7]:8000[500]",
        error_detail="Timeout connecting to https://secret.backend:8080/api?token=abc",
    )

    assert mock_logger.warning.called
    (message,) = mock_logger.warning.call_args.args
    assert "https://my-internal.nitter.corp:8443" not in message
    assert "https://h1.lan" not in message
    assert "fd00::7" not in message
    assert "https://secret.backend:8080" not in message
    assert "token=abc" not in message
    assert "生效实例: 实例#" in message
    assert "[429] ➔ 实例#" in message and "[500]" in message
    assert "失败详情: Timeout connecting to 实例地址" in message


def test_redact_instance_urls_replaces_bare_urls():
    text = "http://64.112.40.168:8080: timed out (轮次 1/2); https://nitter.example: timed out"
    redacted = redact_instance_urls(text)
    assert "http://" not in redacted
    assert "https://" not in redacted
    assert "64.112.40.168" not in redacted
    assert "实例地址 timed out" in redacted


def test_redact_instance_urls_keeps_plain_text():
    assert (
        redact_instance_urls("#1: timed out (轮次 1/2)") == "#1: timed out (轮次 1/2)"
    )
    assert redact_instance_urls("") == ""
    assert redact_instance_urls(None) == ""


def test_fetch_error_summary_redacts_leftover_urls():
    client = NitterClient({"instances": ["https://a.example", "https://b.example"]})
    message = client._format_fetch_errors(
        ["http://64.112.40.168:8080: timed out (轮次 1/2)"], total_count=1
    )
    assert "http://" not in message
    assert "64.112.40.168" not in message
    assert "实例地址" in message


def test_fetch_error_summary_multi_round_copy():
    client = NitterClient({"instances": ["https://a.example", "https://b.example"]})
    message = client._format_fetch_errors(
        ["#1: timed out (轮次 1/2)", "#1: timed out (轮次 2/2)"], total_count=1
    )
    assert "已尝试 1 个 Nitter 实例共 2 次请求（含重试）" in message
    assert "2/1" not in message


def test_fetch_error_summary_single_round_copy():
    client = NitterClient({"instances": ["https://a.example", "https://b.example"]})
    message = client._format_fetch_errors(["#1: timed out (轮次 1/2)"], total_count=2)
    assert "已尝试 1/2 个 Nitter 实例" in message


def test_summary_failure_line_redacts_instance_urls():
    result = ScheduledCheckResult(
        reason="manual_command",
        group_name="qqcoser",
        group_id="group_1",
        failed_users={
            "@KOKOMO5512": "已尝试 2/1 个 Nitter 实例，未获得可用 RSS；错误: http://64.112.40.168:8080: timed out (轮次 1/2)"
        },
    )
    message = result.format_message()
    assert "http://" not in message
    assert "64.112.40.168" not in message
    assert "失败: @KOKOMO5512" in message


def test_summary_baseline_rebuild_failed_line_redacts_urls():
    result = ScheduledCheckResult(
        reason="manual_command",
        baseline_rebuild_failed_users={"@nasa": "http://64.112.40.168:8080: timed out"},
    )
    message = result.format_message()
    assert "http://" not in message
    assert "64.112.40.168" not in message


def test_primary_fetch_has_no_fallback_trace():
    result = ScheduledCheckResult(
        reason="interval",
        users=["alice"],
        source_attempts={"alice": ["FxTwitter=成功"]},
    )
    summary = result.format_structured_task_log()
    assert "生效实例: FxTwitter" in summary
    assert "轮换轨迹" not in summary


def test_log_destinations_keep_diagnostics_without_media_or_credentials(monkeypatch):
    from shared.observability import safe_block_log

    host, ring = MagicMock(), MagicMock()
    monkeypatch.setattr("shared.observability.logger", host)
    monkeypatch.setattr("shared.observability.log_buffer.append", ring)
    secret = (
        "base64://YWJj+123== data:image/png;base64,XXYZ ZGVm\nR0hJ JEU=, "
        "bot:GroupMessage:98765 target=54321 https://private.example/path "
        "https://x.com/sky/status/1?token=hidden-token Cookie: hidden-session"
    )
    for text in [
        secret,
        r"C:\Users\private\cache.jpg",
        "/srv/private/cache.gif",
        "file:///private/cache.png",
    ]:
        safe_block_log("warning", text)
        safe_log("debug", "failure", error=text)
        safe_task_log("warning", "失败", warning_detail=text)
    for dest in (host, ring):
        output = str(dest.mock_calls)
        for value in (
            "YWJj",
            "XXYZ",
            "ZGVm",
            "R0hJ",
            "JEU",
            "private.example",
            "hidden-session",
            "hidden-token",
        ):
            assert value not in output
        for value in (
            "bot:GroupMessage:98765",
            "target=54321",
            "cache.jpg",
            "/srv/private/cache.gif",
            "file:///private/cache.png",
            "https://x.com/sky/status/1",
        ):
            assert value in output


def test_delivery_trace_isolated_between_tasks_and_previews():
    import asyncio

    from shared.delivery_trace import (
        record_warning,
        take_delivery_trace,
        trace_delivery_task,
    )

    @trace_delivery_task
    async def check(reason):
        record_warning(reason)
        await asyncio.sleep(0)
        assert take_delivery_trace().warnings == {reason}
        assert not take_delivery_trace().lines()

    async def run():
        await asyncio.gather(check("图片未送达"), check("送达待核实"))
        assert not take_delivery_trace().lines()

    asyncio.run(run())


def test_scheduled_summary_distinguishes_recovery_from_partial_delivery():
    from shared.delivery_trace import DeliveryTrace

    result = ScheduledCheckResult(reason="interval", users=["nasa"])
    trace = DeliveryTrace(routes={"OneBot 合并转发"}, recoveries={"本地路径 → Base64"})
    summary = result.format_structured_task_log(delivery_trace=trace)
    assert "发送方式: OneBot 合并转发" in summary
    assert "传输恢复: 本地路径 → Base64" in summary
    assert "执行状态: 正常完成" in summary
    trace.warnings.add("部分内容未送达")
    summary = result.format_structured_task_log(delivery_trace=trace)
    assert "执行状态: 需关注" in summary
    assert "投递提示: 部分内容未送达" in summary
    assert "正常完成" not in summary


def test_uncertain_preview_does_not_claim_success(monkeypatch):
    from shared.delivery_trace import DeliveryTrace

    logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", logger)
    safe_task_log(
        "info",
        "推文链接解析完成",
        sent_count=1,
        target_success_ratio="1/1",
        result_status="成功",
        delivery_trace=DeliveryTrace(warnings={"送达待核实"}),
    )
    text = logger.warning.call_args.args[0]
    assert "送达待核实" in text
    assert "已提交 1 条" in text
    assert "实际发送" not in text
    assert "成功" not in text


def test_failed_fetch_avoids_false_no_update_and_repeated_reasons():
    attempts = [
        "FxTwitter=失败: HTTP 500",
        "单账号RSS=失败: HTTP 404; HTTP 429",
        "HTML=失败: cooldown",
    ]
    result = ScheduledCheckResult(
        reason="interval",
        users=["alice"],
        failed_users={"alice": "; ".join(reversed(attempts[1:]))},
        source_attempts={"alice": attempts},
    )
    summary = result.format_structured_task_log()
    assert "无新推文" not in summary
    assert "未能确认更新" in summary
    assert "未触发推送（抓取失败）" in summary
    assert summary.count("HTTP 429") == 1
    result.users.append("bob")
    result.no_new_users.append("bob")
    result.failed_users["alice"] = "独立错误"
    summary = result.format_structured_task_log()
    assert "部分来源抓取失败" in summary
    assert "独立错误" in summary


def test_recovered_fetch_has_one_info_summary(monkeypatch, make_scheduler):
    logger = MagicMock()
    monkeypatch.setattr("shared.observability.logger", logger)
    result = ScheduledCheckResult(
        reason="interval",
        users=["alice"],
        source_attempts={"alice": ["FxTwitter=失败: HTTP 500", "单账号RSS=成功"]},
        source_instance_numbers={"alice": 2},
    )
    make_scheduler()._log_check_result(result)
    logger.warning.assert_not_called()
    logger.info.assert_called_once()
    message = logger.info.call_args.args[0]
    assert "正常完成（已恢复）" in message
    assert "生效实例: Nitter #2" in message
    assert "轮换轨迹" in message and message.index("FxTwitter") < message.index(
        "单账号RSS"
    )
    assert "HTTP 500" in message


# 日志环形缓冲区


class TestLogBuffer:
    @pytest.fixture(autouse=True)
    def _reset_buffer(self):
        log_buffer.clear()
        yield
        log_buffer.clear()

    def test_level_name_maps_standard_levels(self):
        assert log_buffer.level_name(10) == "debug"
        assert log_buffer.level_name(20) == "info"
        assert log_buffer.level_name(30) == "warning"
        assert log_buffer.level_name(40) == "error"
        assert log_buffer.level_name(50) == "critical"

    def test_level_name_falls_back_to_info_for_unknown_input(self):
        assert log_buffer.level_name(0) == "info"
        assert log_buffer.level_name(None) == "info"
        assert log_buffer.level_name("not-a-level") == "info"

    def test_level_name_accepts_level_name_strings(self):
        """运行时模块禁止 import logging，调用方传的是级别名字符串。

        回归：level_name 曾只做 int() 转换，字符串 "warning" 转换失败被降级成
        info，导致面板终端里所有 warning/error 事件都显示成 INFO。
        """
        assert log_buffer.level_name("debug") == "debug"
        assert log_buffer.level_name("info") == "info"
        assert log_buffer.level_name("warning") == "warning"
        assert log_buffer.level_name("error") == "error"
        assert log_buffer.level_name("critical") == "critical"
        assert log_buffer.level_name("warn") == "warning"
        assert log_buffer.level_name("WARNING") == "warning"

    def test_append_accepts_level_name_strings(self):
        log_buffer.append("warning", ["实例超时"])
        log_buffer.append("error", ["boom"])

        entries = log_buffer.snapshot()
        assert [e["level"] for e in entries] == ["warning", "error"]

    def test_append_records_sanitized_lines_with_monotonic_seq(self):
        log_buffer.append(20, ["first line", "second line"])
        log_buffer.append(40, ["boom"])

        entries = log_buffer.snapshot()
        assert [e["seq"] for e in entries] == [1, 2]
        assert entries[0]["level"] == "info"
        assert entries[0]["lines"] == ["first line", "second line"]
        assert entries[1]["level"] == "error"
        assert all(isinstance(e["ts"], float) for e in entries)

    def test_append_skips_entries_without_content(self):
        log_buffer.append(20, [])
        log_buffer.append(20, ["   ", ""])
        assert log_buffer.snapshot() == []

    def test_snapshot_after_seq_returns_only_newer_entries(self):
        for i in range(3):
            log_buffer.append(20, [f"line {i}"])

        assert [e["lines"][0] for e in log_buffer.snapshot(1)] == ["line 1", "line 2"]
        assert log_buffer.snapshot(3) == []

    def test_ring_buffer_evicts_oldest_beyond_capacity(self):
        for i in range(log_buffer.MAX_ENTRIES + 5):
            log_buffer.append(20, [f"line {i}"])

        entries = log_buffer.snapshot()
        assert len(entries) == log_buffer.MAX_ENTRIES
        # 最早的 5 条被淘汰，窗口从第 6 条开始
        assert entries[0]["lines"] == ["line 5"]
        assert entries[-1]["lines"] == [f"line {log_buffer.MAX_ENTRIES + 4}"]

    def test_snapshot_limit_keeps_newest(self):
        for i in range(10):
            log_buffer.append(20, [f"line {i}"])

        entries = log_buffer.snapshot(0, limit=3)
        assert [e["lines"][0] for e in entries] == ["line 7", "line 8", "line 9"]

    def test_clear_resets_sequence(self):
        log_buffer.append(20, ["before"])
        log_buffer.clear()
        log_buffer.append(20, ["after"])

        entries = log_buffer.snapshot()
        assert len(entries) == 1
        assert entries[0]["seq"] == 1
        assert entries[0]["lines"] == ["after"]

    def test_debug_ring_is_independent_and_sequence_is_global(self):
        log_buffer.append("warning", ["main warning"])
        for i in range(log_buffer.MAX_DEBUG_ENTRIES + 5):
            log_buffer.append("debug", [str(i)])
        log_buffer.append("error", ["main error"])
        assert [e["lines"] for e in log_buffer.snapshot()] == [
            ["main warning"],
            ["main error"],
        ]
        debug = log_buffer.snapshot(ring="debug")
        assert len(debug) == log_buffer.MAX_DEBUG_ENTRIES
        assert debug[0]["lines"] == ["5"]
        assert debug[-1]["seq"] < log_buffer.snapshot()[-1]["seq"]
        assert log_buffer.snapshot(ring="invalid") == log_buffer.snapshot()
        log_buffer.clear()
        assert log_buffer.snapshot(ring="debug") == []
        assert log_buffer.next_seq() == 1

    def test_snapshot_returns_copies(self):
        log_buffer.append(20, ["original"])
        entries = log_buffer.snapshot()
        entries[0]["lines"].append("mutated")

        assert log_buffer.snapshot()[0]["lines"] == ["original"]


# 推文发布时间与时区


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Tue Jul 28 05:15:34 +0000 2026", "2026-07-28 13:15:34"),
        ("2026-07-28 13:15:34", "2026-07-28 13:15:34"),
        ("Jul 28, 2026 · 5:15 AM UTC", "2026-07-28 13:15:00"),
        ("Jul 23, 2026", "2026-07-23 08:00:00"),
        ("", ""),
        ("not-a-date", "not-a-date"),
    ],
)
def test_format_tweet_published(raw, expected):
    assert format_tweet_published(raw) == expected


def test_status_resolve_fx_uses_shanghai():
    link = StatusLink("Moliww", "1", "https://x.com/Moliww/status/1")
    tw = _tweet_from_fx(
        link,
        {
            "tweet": {
                "text": "#BlueArchive",
                "created_at": "Tue Jul 28 05:15:34 +0000 2026",
                "author": {"screen_name": "Moliww"},
                "url": link.canonical_url,
                "media": {"all": []},
            }
        },
    )
    assert tw is not None
    assert tw.published == "2026-07-28 13:15:34"


def test_html_list_parser_normalizes_title():
    html = """
    <div class="timeline-item">
      <a href="/Moliww/status/2081971805074620572">link</a>
      <div class="tweet-content">#BlueArchive</div>
      <span class="tweet-date"><a title="Jul 28, 2026 · 5:15 AM UTC">date</a></span>
    </div>
    """
    page = parse_timeline_html(html, "https://nitter.example")
    assert page.tweets, "expected at least one parsed item"
    assert page.tweets[0].published == "2026-07-28 13:15:00"


def test_client_rss_format_pub_date_delegates_to_shared():
    from media_support.client import NitterClient

    assert (
        NitterClient._format_pub_date("Tue Jul 28 05:15:34 +0000 2026")
        == "2026-07-28 13:15:34"
    )
    assert NitterClient._format_pub_date("2026-07-28 13:15:34") == "2026-07-28 13:15:34"
    assert NitterClient._format_pub_date("") == ""


def test_renderer_header_converts_utc_string():
    tw = SimpleNamespace(
        status_id="1",
        username="nasa",
        text="hi",
        x_url="https://x.com/nasa/status/1",
        link="https://x.com/nasa/status/1",
        published="Tue Jul 28 05:15:34 +0000 2026",
        media=[],
        translation="",
        ai_warnings=[],
        media_warnings=[],
        is_repost=False,
    )
    out = R.format_tweet(0, "nasa", tw, omit_status_url=True, link_style="plain")
    assert out == "@nasa · 2026-07-28 13:15\n\nhi"
