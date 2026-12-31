"""手动查询和订阅共用的抓取策略。List 固定走 Nitter。"""

from __future__ import annotations

from typing import Literal

try:
    from ..config import config_get
    from .client import NitterClient
    from .fxtwitter_client import FxTwitterClient
except ImportError:
    from config import config_get
    from media_support.client import NitterClient
    from media_support.fxtwitter_client import FxTwitterClient


def normalize_fetch_backend(value: object) -> str:
    return str(value or "").strip().lower() or "mix"


def resolve_fetch_backend(config) -> str:
    return normalize_fetch_backend(config_get(config, "fetch_backend"))


def backend_uses_fx(backend: str) -> bool:
    return normalize_fetch_backend(backend) in ("mix", "fx")


def backend_uses_nitter(backend: str) -> bool:
    return normalize_fetch_backend(backend) in ("mix", "nitter")


def backend_supports_sensitive_filter(backend: str) -> bool:
    return backend_uses_fx(backend)


def resolve_fxtwitter_client(
    host,
    *,
    create_if_missing: bool = True,
    cache_on_host: bool = False,
    source: Literal["scheduler", "manual"] = "scheduler",
) -> FxTwitterClient | None:
    """优先复用已有实例，仅缓存本次创建的客户端。"""
    client = getattr(host, "fxtwitter", None)
    if client is None and source == "scheduler":
        client = getattr(getattr(host, "owner", None), "fxtwitter", None)
    if client is not None:
        return client
    nitter = getattr(host, "nitter", None)
    client = getattr(nitter, "fxtwitter", None)
    if client is not None or not create_if_missing:
        return client

    config = getattr(host, "config", None)
    raw_backend = str(config_get(config, "fetch_backend") or "").strip()
    backend = normalize_fetch_backend(
        getattr(host, "fetch_backend", None) or raw_backend
    )
    # 没有显式策略且只有简化版 Nitter 接口的宿主，沿用其原有抓取能力。
    has_nitter_client = isinstance(nitter, NitterClient)
    if backend != "fx" and not has_nitter_client:
        if not raw_backend or not backend_uses_fx(raw_backend):
            return None

    if source == "scheduler" and backend != "fx" and has_nitter_client:
        client = FxTwitterClient.from_config(
            config, timeout=getattr(nitter, "timeout", 15.0)
        )
    else:
        client = FxTwitterClient.from_config(config)
    if cache_on_host:
        host.fxtwitter = client
    return client
