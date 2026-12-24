"""Compatibility exports for the shared watch query helpers."""

try:
    from ...shared.watch_query import (
        MAX_QUERY_LENGTH,
        WATCH_QUERY_STORAGE_PREFIX,
        QueryKind,
        decode_watch_query,
        encode_watch_query,
        normalize_query,
        normalize_watch_query,
        query_kind,
        seen_account_key_for_query,
    )
except ImportError:
    from shared.watch_query import (
        MAX_QUERY_LENGTH,
        WATCH_QUERY_STORAGE_PREFIX,
        QueryKind,
        decode_watch_query,
        encode_watch_query,
        normalize_query,
        normalize_watch_query,
        query_kind,
        seen_account_key_for_query,
    )

__all__ = [
    "MAX_QUERY_LENGTH",
    "WATCH_QUERY_STORAGE_PREFIX",
    "QueryKind",
    "decode_watch_query",
    "encode_watch_query",
    "normalize_query",
    "normalize_watch_query",
    "query_kind",
    "seen_account_key_for_query",
]
