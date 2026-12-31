"""Validate HTTP(S) syntax for administrator-configured and runtime URLs."""

import re
from urllib.parse import urlsplit


class UnsafeUrlError(ValueError):
    """Raised when a URL is malformed or uses an unsupported protocol."""


_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f\\]")


def validate_http_url(url: str) -> str:
    """Validate an HTTP(S) URL and return its stripped original value."""
    text = str(url or "").strip()
    if not text:
        raise UnsafeUrlError("empty URL")
    if _CONTROL_OR_SPACE_RE.search(text):
        raise UnsafeUrlError("URL contains whitespace or backslash")
    try:
        parsed = urlsplit(text)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise UnsafeUrlError("malformed URL") from exc
    if scheme not in {"http", "https"}:
        raise UnsafeUrlError("only http/https URLs are allowed")
    if not hostname:
        raise UnsafeUrlError("URL has no host")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeUrlError("URL userinfo is not allowed")
    try:
        host = hostname.rstrip(".").encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise UnsafeUrlError("invalid URL host") from exc
    if not host or _CONTROL_OR_SPACE_RE.search(host):
        raise UnsafeUrlError("invalid URL host")
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if effective_port <= 0 or effective_port > 65535:
        raise UnsafeUrlError("invalid URL port")
    return text
