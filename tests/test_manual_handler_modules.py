"""手动命令必须通过原宿主委托，保留参数、返回值和异步调用约定。"""

from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, Mock

import pytest

from command_handlers import manual, manual_probe, manual_query, manual_search


@pytest.mark.parametrize(
    "module,name",
    [
        (manual_query, "_cmd_tweets_impl"),
        (manual_query, "_send_tweets_response"),
        (manual_query, "_prepare_manual_tweets"),
        (manual_query, "_send_manual_tweets_with_fallback"),
        (manual_query, "_cleanup_manual_media"),
        (manual_query, "_log_ai_process_results"),
        (manual_search, "_cmd_tweet_search_impl"),
        (manual_search, "_parse_search_args"),
        (manual_search, "_cmd_tweet_trends_impl"),
        (manual_search, "_search_session_id"),
        (manual_search, "_search_query_key"),
        (manual_search, "_get_search_session_store"),
        (manual_probe, "_cmd_mirror_probe_impl"),
        (manual_probe, "_parse_mirror_probe_args"),
        (manual_probe, "_looks_like_instance"),
    ],
)
@pytest.mark.asyncio
async def test_manual_facade_forwards_every_argument(monkeypatch, module, name):
    class Host(manual.ManualCommandMixin):
        pass

    host = Host()
    method = getattr(Host, name)
    implementation = getattr(module, name)
    signature = inspect.signature(implementation)
    assert inspect.signature(method) == signature
    is_async = inspect.iscoroutinefunction(implementation)
    assert inspect.iscoroutinefunction(method) == is_async

    # 每个参数使用独立标记，漏传默认参数或调换位置都会失败。
    arguments = {key: object() for key in signature.parameters if key != "self"}
    delegate = AsyncMock() if is_async else Mock()
    monkeypatch.setattr(module, name, delegate)
    result = getattr(host, name)(**arguments)
    if is_async:
        result = await result
        delegate.assert_awaited_once()
    delegate.assert_called_once()
    assert result is delegate.return_value
    if name != "_looks_like_instance":
        arguments["self"] = host
    assert (
        signature.bind(*delegate.call_args.args, **delegate.call_args.kwargs).arguments
        == arguments
    )


def test_legacy_sender_helper_is_reexported():
    assert manual._send_manual_with_result is manual_query._send_manual_with_result
