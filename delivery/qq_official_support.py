"""Stateless helpers for QQ Official SDK routing, scene warmup, errors, and chunking."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

try:
    from astrbot.api.message_components import Plain
except ImportError:
    from astrbot.core.message.components import Plain

MARKDOWN_NOT_ALLOWED_ERROR = "不允许发送原生 markdown"
MARKDOWN_NOT_ALLOWED_ERRORS = (
    MARKDOWN_NOT_ALLOWED_ERROR,
    "不允许发送 markdown content",
)
MARKDOWN_NOT_ALLOWED_CODES = frozenset({40034012, 50056})
RATE_LIMIT_CODES = frozenset({40034100, 20028})
RATE_LIMIT_DEFAULT_WAIT_SECONDS = 5.0
RATE_LIMIT_MAX_WAIT_SECONDS = 60.0
RATE_LIMIT_RETRY_PADDING_SECONDS = 1.0
MAX_MESSAGE_CHARS = 3800
_GROUP_OPENID_RE = re.compile(r"^[0-9A-Fa-f]{32}$")


def split_long_text(text: str, limit: int) -> list[str]:
    """Split oversized text at paragraph, line, or soft word boundaries."""

    value = str(text or "")
    if len(value) <= limit:
        return [value] if value else []

    chunks: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current:
            chunks.append(current)
            current = ""

    def append_line_piece(line: str) -> None:
        nonlocal current
        remaining = line
        while remaining:
            if len(remaining) <= limit:
                if not current:
                    current = remaining
                elif len(current) + 1 + len(remaining) <= limit:
                    current = f"{current}\n{remaining}"
                else:
                    flush()
                    current = remaining
                return
            flush()
            window = remaining[:limit]
            cut = limit
            soft_floor = max(1, limit - 200)
            for sep in (" ", "\t"):
                pos = window.rfind(sep)
                if pos >= soft_floor:
                    cut = pos
                    break
            piece = remaining[:cut].rstrip() or remaining[:limit]
            chunks.append(piece)
            remaining = remaining[len(piece) :].lstrip(" \t")

    for paragraph in value.split("\n\n"):
        if not current:
            if len(paragraph) <= limit:
                current = paragraph
                continue
        elif len(current) + 2 + len(paragraph) <= limit:
            current = f"{current}\n\n{paragraph}"
            continue
        else:
            flush()
            if len(paragraph) <= limit:
                current = paragraph
                continue

        for line in paragraph.split("\n"):
            append_line_piece(line)
        flush()

    flush()
    return [chunk for chunk in chunks if chunk]


def split_plain_to_match(text: str, count_target: int, limit: int) -> list[str]:
    """Partition fallback plain text into bounded pieces aligned with Markdown chunks."""

    value = str(text or "")
    if count_target <= 1:
        return [value] if len(value) <= limit else split_long_text(value, limit)[:1]

    pieces = split_long_text(value, limit)
    if len(pieces) == count_target:
        return pieces

    if not value:
        return [""] * count_target

    # Split near proportional boundaries while clamping the lower bound so no
    # trailing text overflows the platform limit when total length fits.
    remaining = value
    aligned: list[str] = []
    for slots_left in range(count_target, 1, -1):
        if not remaining:
            aligned.append("")
            continue
        min_cut = max(1, len(remaining) - limit * (slots_left - 1))
        target = max(min_cut, min(limit, max(1, len(remaining) // slots_left)))
        if len(remaining) <= target:
            aligned.append(remaining)
            remaining = ""
            continue
        cut = target
        window = remaining[: min(len(remaining), limit)]
        low = max(min_cut, target // 2)
        for sep in ("\n\n", "\n", " "):
            pos = window.rfind(sep, low, min(len(window), target + 200))
            if pos >= low:
                cut = pos
                break
        part = remaining[:cut].rstrip()
        if not part:
            part = remaining[:target]
            cut = target
        aligned.append(part)
        remaining = remaining[cut:].lstrip("\n")
    aligned.append(remaining[:limit] if len(remaining) > limit else remaining)
    return aligned


def is_plain_component(component: Any) -> bool:
    if isinstance(component, Plain):
        return True
    # AstrBot reloads and lightweight compatibility adapters can expose a Plain
    # component class from a different module object.
    return type(component).__name__.endswith("Plain") and hasattr(component, "text")


def plain_chain_text(chain: Any) -> str | None:
    components = getattr(chain, "chain", None)
    if components is None:
        components = getattr(chain, "components", ())
    components = list(components or ())
    if not components or not all(
        is_plain_component(component) for component in components
    ):
        return None
    text = "".join(
        str(getattr(component, "text", "") or "") for component in components
    )
    return text or None


def chunk_text_components(
    md_components: list,
    plain_components: list | None = None,
    plain_fallback: str | None = None,
    *,
    limit: int = MAX_MESSAGE_CHARS,
) -> list[tuple[list, str | None]]:
    """Group or split plain text components within QQ's 4000-char limit."""

    if not md_components:
        return []
    if not all(is_plain_component(component) for component in md_components):
        return [(md_components, plain_fallback)]

    full_md = "".join(str(getattr(c, "text", "") or "") for c in md_components)
    if len(full_md) <= limit:
        return [(md_components, plain_fallback)]

    has_paired_plain = (
        plain_components is not None
        and len(plain_components) == len(md_components)
        and all(is_plain_component(c) for c in plain_components)
    )

    chunks: list[tuple[list, str | None]] = []
    current_md: list[str] = []
    current_plain: list[str] = []
    current_len = 0

    def flush_current() -> None:
        nonlocal current_len
        if not current_md:
            return
        md_chunk = "".join(current_md).lstrip("\n")
        plain_chunk = "".join(current_plain).lstrip("\n") if has_paired_plain else None
        if md_chunk:
            chunks.append(([Plain(md_chunk)], plain_chunk))
        current_md.clear()
        current_plain.clear()
        current_len = 0

    for idx, component in enumerate(md_components):
        raw_md = str(getattr(component, "text", "") or "")
        raw_plain = (
            str(getattr(plain_components[idx], "text", "") or "")
            if has_paired_plain and plain_components is not None
            else ""
        )
        candidate_md = raw_md if current_md else raw_md.lstrip("\n")
        candidate_plain = raw_plain if current_plain else raw_plain.lstrip("\n")

        if current_md and current_len + len(candidate_md) <= limit:
            current_md.append(candidate_md)
            if has_paired_plain:
                current_plain.append(candidate_plain)
            current_len += len(candidate_md)
            continue

        flush_current()
        trimmed_md = raw_md.lstrip("\n")
        trimmed_plain = raw_plain.lstrip("\n")
        if len(trimmed_md) <= limit:
            if trimmed_md:
                current_md.append(trimmed_md)
                if has_paired_plain:
                    current_plain.append(trimmed_plain)
                current_len = len(trimmed_md)
            continue

        md_parts = split_long_text(trimmed_md, limit)
        plain_parts = (
            split_plain_to_match(trimmed_plain, len(md_parts), limit)
            if has_paired_plain
            else [None] * len(md_parts)
        )
        for md_part, plain_part in zip(md_parts, plain_parts):
            chunks.append(([Plain(md_part)], plain_part))

    flush_current()

    if not has_paired_plain and plain_fallback is not None and chunks:
        fallback_parts = split_plain_to_match(plain_fallback, len(chunks), limit)
        chunks = [
            (chunk_components, fallback_part)
            for (chunk_components, _), fallback_part in zip(chunks, fallback_parts)
        ]

    return chunks or [(md_components, plain_fallback)]


def platform_candidates(profile: Any) -> tuple[Any, ...]:
    platform = getattr(profile, "platform", None)
    return tuple(
        candidate
        for candidate in (
            platform,
            getattr(platform, "adapter", None),
            getattr(platform, "platform", None),
        )
        if candidate is not None
    )


def official_platform_owner(profile: Any):
    candidates = platform_candidates(profile)
    for candidate in candidates:
        if callable(getattr(candidate, "remember_session_scene", None)) or isinstance(
            getattr(candidate, "_session_scene", None), dict
        ):
            return candidate
    return candidates[0] if candidates else None


def official_client(profile: Any):
    for candidate in platform_candidates(profile):
        if getattr(candidate, "messages", None) is not None:
            return candidate
        client = getattr(candidate, "client", None) or getattr(candidate, "bot", None)
        if client is not None:
            return client
    return None


def official_api(profile: Any):
    """Return the legacy/compat API object without assuming one wrapper shape."""

    for candidate in platform_candidates(profile):
        api = getattr(candidate, "api", None)
        if api is not None:
            return api
        client = getattr(candidate, "client", None) or getattr(candidate, "bot", None)
        api = getattr(client, "api", None)
        if api is not None:
            return api
    return None


def resolve_direct_sender(
    profile: Any, message_type: str
) -> tuple[str, Callable[..., Awaitable[Any]], str] | None:
    """Resolve the official send method, preferring qq-bot-python-sdk (v4.31+)."""

    client = official_client(profile)
    messages = getattr(client, "messages", None)
    if messages is not None:
        sdk_method = getattr(
            messages,
            "send_group" if message_type == "groupmessage" else "send_c2c",
            None,
        )
        if callable(sdk_method):
            return ("sdk", sdk_method, "")

    api = official_api(profile)
    if api is None:
        return None
    if message_type == "groupmessage":
        legacy_method = getattr(api, "post_group_message", None)
        target_key = "group_openid"
    else:
        legacy_method = getattr(api, "post_c2c_message", None)
        target_key = "openid"
    if callable(legacy_method):
        return ("legacy", legacy_method, target_key)
    return None


def message_type_name(profile: Any) -> str:
    value = getattr(profile, "message_type", "")
    return str(getattr(value, "value", value) or "").strip().lower()


def resolved_session_id(profile: Any, message_type: str) -> str:
    raw = str(getattr(profile, "session_id", "") or "").strip()
    if not raw:
        return ""
    if message_type == "groupmessage":
        # Align with AstrBot unique_session group routing (<user>_<group_openid>).
        return raw.rsplit("_", 1)[-1].strip()
    return raw


def recorded_session_scene(profile: Any, session_id: str) -> str:
    if not session_id:
        return ""
    for candidate in platform_candidates(profile):
        scenes = getattr(candidate, "_session_scene", None)
        if isinstance(scenes, dict):
            value = scenes.get(session_id)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return ""


def looks_like_group_openid(session_id: str) -> bool:
    value = str(session_id or "").strip()
    return bool(_GROUP_OPENID_RE.fullmatch(value)) and not value.isdigit()


def ensure_group_proactive_scene(
    profile: Any,
    *,
    confirmed_group: bool = False,
) -> bool:
    """Warm AstrBot's in-memory group scene so cold-start media sends succeed."""

    if message_type_name(profile) != "groupmessage":
        return False
    session_id = resolved_session_id(profile, "groupmessage")
    if not session_id:
        return False
    recorded = recorded_session_scene(profile, session_id)
    if recorded:
        return recorded == "group"
    if not confirmed_group and not looks_like_group_openid(session_id):
        return False
    owner = official_platform_owner(profile)
    remember = getattr(owner, "remember_session_scene", None)
    if callable(remember):
        remember(session_id, "group")
        return True
    return False


def error_code(exc: Exception) -> int | None:
    raw = getattr(exc, "code", None)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def is_markdown_not_allowed(exc: Exception) -> bool:
    if error_code(exc) in MARKDOWN_NOT_ALLOWED_CODES:
        return True
    text = str(exc or "")
    return any(marker in text for marker in MARKDOWN_NOT_ALLOWED_ERRORS)


def rate_limit_retry_delay(exc: Exception) -> float | None:
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is not None and not isinstance(retry_after, bool):
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass

    code = error_code(exc)
    status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "http_status", None)
    try:
        status_int = (
            int(status) if status is not None and not isinstance(status, bool) else None
        )
    except (TypeError, ValueError):
        status_int = None

    is_rate_limit = (
        type(exc).__name__ in {"RateLimitError", "SequenceNumberError"}
        or status_int == 429
        or code in RATE_LIMIT_CODES
    )
    if not is_rate_limit:
        return None
    return RATE_LIMIT_DEFAULT_WAIT_SECONDS


def rate_limit_wait_seconds(
    exc: Exception,
    delay: float,
    *,
    max_wait: float = RATE_LIMIT_MAX_WAIT_SECONDS,
    padding: float = RATE_LIMIT_RETRY_PADDING_SECONDS,
) -> float:
    has_explicit_retry_after = getattr(exc, "retry_after", None) is not None
    return min(max_wait, delay + (padding if has_explicit_retry_after else 0.0))
