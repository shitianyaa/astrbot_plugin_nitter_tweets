"""Task-local model calls. Never change the shared chat provider."""

from __future__ import annotations

import asyncio
import re
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps

try:
    from ..shared.observability import safe_block_log
except ImportError:
    from shared.observability import safe_block_log


@dataclass
class ModelState:
    fallback: bool = False
    unavailable: bool = False
    retries_left: int = 4
    length_retries_left: int = 16
    failures: int = 0
    rate_limited_key: str | None = field(default=None, repr=False)


# The scheduler runs individual steps in child tasks. They inherit this map.
_states: ContextVar[dict[str, ModelState] | None] = ContextVar(
    "translation_states", default=None
)


def translation_task(fn):
    @wraps(fn)
    async def run(*args, **kwargs):
        token = _states.set({})
        try:
            return await fn(*args, **kwargs)
        finally:
            _states.reset(token)

    return run


def _lookup(context, pid):
    try:
        return context.get_provider_by_id(pid)
    except Exception:
        return None


def _isolated_provider(original, *, disable_thinking):
    """Only adapt the verified Chat Completions implementation, never subclasses."""
    if original is None:
        return None
    try:
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

        if type(original) is not ProviderOpenAIOfficial:
            return None
        config = deepcopy(original.provider_config)
        if disable_thinking:
            body = config.setdefault("custom_extra_body", {})
            if not isinstance(body, dict) or any(
                k in body
                for k in (
                    "reasoning",
                    "think",
                    "enable_thinking",
                    "thinking",
                    "chat_template_kwargs",
                )
            ):
                return None
            body["reasoning_effort"] = "none"
        config["model"] = original.get_model()
        config["key"] = list(original.api_keys)

        class TranslationProvider(ProviderOpenAIOfficial):
            async def _handle_api_error(self, e, *args, **kwargs):
                # text_chat otherwise drops our only message and retries an
                # empty conversation. The planner owns splitting and backoff.
                if _error_kind(e) in ("length", "rate_limit", "unsupported"):
                    raise e
                return await super()._handle_api_error(e, *args, **kwargs)

        provider = TranslationProvider(config, deepcopy(original.provider_settings))
        # request_max_retries only controls AstrBot's wrapper. The SDK would
        # otherwise retry the same key twice before we can switch keys.
        provider.client.max_retries = 0
        return provider
    except Exception:
        return None


_LENGTH_REASONS = ("length", "max_tokens", "max_output_tokens")
_LENGTH_ERROR = re.compile(
    r"\bfinish_reason\s*=\s*(?:" + "|".join(_LENGTH_REASONS) + r")\b"
)


def _error_kind(exc):
    if isinstance(exc, TimeoutError):
        return "timeout"
    code = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    message = str(exc).lower()
    if (
        code in (401, 403)
        or "insufficient_quota" in message
        or "insufficient balance" in message
        or "quota exceeded" in message
    ):
        return "unavailable"
    if code == 429:
        return "rate_limit"
    # AstrBot raises EmptyModelOutputError before returning raw_completion
    # when the token budget is exhausted without any visible output.
    if _LENGTH_ERROR.search(message):
        return "length"
    if code == 413 or any(
        x in message
        for x in (
            "context window",
            "context limit",
            "context length",
            "context_length_exceeded",
            "too many tokens",
        )
    ):
        return "length"
    if "reasoning_effort" in message and any(
        x in message
        for x in (
            "unsupported",
            "not supported",
            "not allowed",
            "not a valid",
            "not available",
            "does not support",
            "unknown",
            "unrecognized",
            "invalid",
            "unexpected",
            "not permitted",
        )
    ):
        return "unsupported"
    if code in (400, 404, 422):
        return "invalid"
    return "network"


@dataclass
class CallStats:
    calls: int = 0
    measured: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def record(self, response):
        usage = getattr(response, "usage", None)
        incoming = getattr(usage, "input", None)
        outgoing = getattr(usage, "output", None)
        if isinstance(incoming, int) and isinstance(outgoing, int):
            self.measured += 1
            self.input_tokens += incoming
            self.output_tokens += outgoing


class TranslationModel:
    def __init__(self, context, pid: str, disable_thinking: bool):
        self.context = context
        self.pid = pid
        self.disable_thinking = disable_thinking
        states = _states.get()
        self.state = (
            states.setdefault(pid, ModelState()) if states is not None else ModelState()
        )
        self.stats = CallStats()

    def _fallback(self):
        self.state.fallback = True
        safe_block_log(
            "warning",
            f"[NitterTweets] 翻译无法关闭思考，已回退默认模式: provider={self.pid}",
        )

    async def request(self, prompt: str, *, multiple: bool):
        if self.state.unavailable:
            return None, "unavailable"
        # The next call may be a retry, a sibling fragment, or the next post.
        if self.state.failures:
            await asyncio.sleep(0.5)
        timeout = 60 if multiple else 15
        original = _lookup(self.context, self.pid)
        while True:
            disable = self.disable_thinking and not self.state.fallback
            scoped = _isolated_provider(original, disable_thinking=disable)
            if disable and scoped is None:
                self._fallback()
                continue
            self.stats.calls += 1
            try:
                if scoped is not None:
                    limited = self.state.rate_limited_key
                    if limited:
                        alternatives = [
                            key for key in scoped.api_keys if key != limited
                        ]
                        if alternatives:
                            scoped.api_keys = alternatives
                    action = scoped.text_chat(prompt=prompt, request_max_retries=1)
                else:
                    action = self.context.llm_generate(
                        chat_provider_id=self.pid, prompt=prompt
                    )
                result = await asyncio.wait_for(action, timeout=timeout)
                self.stats.record(result)
                self.state.failures = 0
                raw = getattr(result, "raw_completion", None)
                choices = (
                    raw.get("choices")
                    if isinstance(raw, dict)
                    else getattr(raw, "choices", None)
                )
                reason = getattr(result, "finish_reason", None)
                if isinstance(choices, (list, tuple)) and choices:
                    choice = choices[0]
                    reason = (
                        choice.get("finish_reason", reason)
                        if isinstance(choice, dict)
                        else getattr(choice, "finish_reason", reason)
                    )
                if reason in _LENGTH_REASONS:
                    return None, "length"
                return result, ""
            except Exception as exc:
                error = _error_kind(exc)
                if error == "unavailable":
                    self.state.unavailable = True
                elif error in ("network", "rate_limit", "timeout"):
                    if error == "rate_limit" and scoped is not None:
                        self.state.rate_limited_key = scoped.client.api_key
                    self.state.failures += 1
                    if self.state.failures >= 2:
                        self.state.unavailable = True
                if not disable or error != "unsupported":
                    return None, error
                self._fallback()
            finally:
                if scoped is not None:
                    try:
                        await scoped.terminate()
                    except Exception:
                        safe_block_log(
                            "warning", "[NitterTweets] 释放临时翻译客户端失败"
                        )
