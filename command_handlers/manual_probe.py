"""镜像测试命令与实例参数校验。"""

from __future__ import annotations

from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.filter.command import GreedyStr

try:
    from ..delivery import build_plain_reply
    from ..media_support.network import UnsafeUrlError, validate_http_url
    from ..shared import normalize_username
    from ..shared.observability import safe_block_log
except ImportError:
    from delivery import build_plain_reply
    from media_support.network import UnsafeUrlError, validate_http_url
    from shared import normalize_username
    from shared.observability import safe_block_log


async def _cmd_mirror_probe_impl(self, event: AstrMessageEvent, args=GreedyStr):
    """用临时自建 Nitter 实例测试用户时间线。"""
    event.stop_event()

    parsed = self._parse_mirror_probe_args(event, args)
    if parsed[3]:
        await event.send(build_plain_reply(event, parsed[3]))
        return
    username, limit, instance_text, _ = parsed

    cooldown_left = self._cooldown_left(event)
    if cooldown_left > 0:
        await event.send(
            build_plain_reply(event, f"请求太快啦，{cooldown_left:.0f} 秒后再试。")
        )
        return

    self._mark_cooldown(event)
    await event.send(
        build_plain_reply(
            event,
            f"正在测试 {instance_text}：获取 @{username} 最近最多 {limit} 条推文...",
        )
    )

    try:
        instance, tweets = await self.nitter.fetch_user_from_instance(
            instance_text, username, limit, filter_reposts=False
        )
    except Exception as exc:
        safe_block_log(
            "warning",
            f"[NitterTweets] 测试 Nitter 实例失败: username={username}, error={type(exc).__name__}",
        )
        await event.send(
            build_plain_reply(
                event,
                f"通过 {instance_text} 获取 @{username} 推文失败："
                "自建 Nitter 实例不可用，或该用户没有公开推文。",
            )
        )
        return

    if not tweets:
        await event.send(build_plain_reply(event, f"没有找到 @{username} 的公开推文。"))
        return

    await self._send_tweets_response(event, username, instance, tweets)


def _parse_mirror_probe_args(
    self,
    event: AstrMessageEvent,
    args: str,
) -> tuple[str, int, str, str]:
    tokens = self._command_tokens(event, args)
    usage = (
        "用法：/镜像测试 [用户名] [数量] 实例URL\n"
        "实例必须填写完整 http:// 或 https:// 地址\n"
        "例如：/镜像测试 http://nitter:8080\n"
        "也可以：/镜像测试 nasa 3 http://nitter:8080"
    )
    if not tokens:
        return "", 0, "", usage

    instance_index = -1
    for index, token in enumerate(tokens):
        if self._looks_like_instance(token):
            instance_index = index
    if instance_index < 0:
        return (
            "",
            0,
            "",
            ("请提供完整 Nitter 实例地址，例如：/镜像测试 http://nitter:8080"),
        )

    instance_text = tokens[instance_index]
    try:
        instance_text = validate_http_url(instance_text).rstrip("/")
    except UnsafeUrlError:
        return (
            "",
            0,
            "",
            "实例地址格式无效，请使用完整的 http:// 或 https:// 地址",
        )
    extras = tokens[:instance_index] + tokens[instance_index + 1 :]
    if len(extras) > 2:
        return "", 0, "", usage

    username = "nasa"
    requested_limit = self.default_limit
    seen_username = False
    seen_limit = False
    for token in extras:
        if self._looks_like_limit(token):
            if seen_limit:
                return (
                    "",
                    0,
                    "",
                    ("数量只能填写一次，例如：/镜像测试 3 http://nitter:8080"),
                )
            parsed_limit, limit_error = self._parse_command_limit(token)
            if limit_error:
                return "", 0, "", limit_error
            requested_limit = parsed_limit
            seen_limit = True
            continue

        normalized = normalize_username(token)
        if not normalized:
            return "", 0, "", usage
        if seen_username:
            return (
                "",
                0,
                "",
                ("用户名只能填写一次，例如：/镜像测试 nasa http://nitter:8080"),
            )
        username = normalized
        seen_username = True

    return username, requested_limit, instance_text, ""


def _looks_like_instance(value: str) -> bool:
    value = str(value or "").strip()
    if not value or value.startswith("@") or " " in value:
        return False
    try:
        validate_http_url(value)
    except UnsafeUrlError:
        return False
    return True
