import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

from ai.provider import TranslationModel, translation_task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,expected",
    [
        ("max_tokens", "length"),
        ("max_output_tokens", "length"),
        ("stop", "network"),
        ("length_unknown", "network"),
    ],
)
async def test_only_explicit_length_errors_trigger_splitting(reason, expected):
    error = RuntimeError(
        f"OpenAI completion has no usable output. finish_reason={reason}"
    )
    model = TranslationModel(
        SimpleNamespace(llm_generate=AsyncMock(side_effect=error)), "test", False
    )
    assert await model.request("test", multiple=False) == (None, expected)


@pytest.mark.asyncio
async def test_only_translation_disables_thinking_on_wire(monkeypatch):
    bodies = []

    async def respond(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "demo",
                "object": "chat.completion",
                "created": 1,
                "model": "running",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "译文"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 3,
                    "total_tokens": 15,
                },
            },
        )

    monkeypatch.setattr(
        ProviderOpenAIOfficial,
        "_create_http_client",
        lambda *_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    config = {
        "api_base": "https://example.invalid/v1",
        "key": ["test"],
        "model": "initial",
        "custom_extra_body": {"temperature": 0.3},
    }
    provider = ProviderOpenAIOfficial(config, {})
    provider.set_model("running")
    ctx = SimpleNamespace(get_provider_by_id=lambda pid: provider)
    model = TranslationModel(ctx, "p", True)
    try:
        results = await asyncio.gather(
            provider.text_chat(prompt="chat"),
            model.request("translation", multiple=True),
        )
        assert results[1][1] == ""
        assert results[1][0].completion_text == "译文"
        assert model.stats.output_tokens == 3
        await provider.text_chat(prompt="after")
        for body in bodies:
            assert body["model"] == "running"
            assert body["temperature"] == 0.3
            if body["messages"][-1]["content"] == "translation":
                assert body["reasoning_effort"] == "none"
            else:
                assert "reasoning_effort" not in body
        assert len(bodies) == 3
        assert config["custom_extra_body"] == {"temperature": 0.3}
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_rejected_parameter_falls_back_once_per_task(monkeypatch):
    warnings = Mock()
    adapter = SimpleNamespace(
        text_chat=AsyncMock(side_effect=ValueError("unsupported reasoning_effort")),
        terminate=AsyncMock(),
    )
    monkeypatch.setattr("ai.provider.safe_block_log", warnings)
    monkeypatch.setattr("ai.provider._isolated_provider", lambda _: adapter)
    ctx = SimpleNamespace(
        llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text="ok"))
    )

    @translation_task
    async def run():
        for _ in range(2):
            model = TranslationModel(ctx, "p", True)
            resp, err = await asyncio.create_task(model.request("demo", multiple=False))
            assert resp.completion_text == "ok" and not err

    await run()
    await run()
    assert adapter.text_chat.await_count == adapter.terminate.await_count == 2
    assert ctx.llm_generate.await_count == 4
    assert warnings.call_count == 2


@pytest.mark.asyncio
async def test_other_errors_and_cancellation_do_not_retry_as_default(monkeypatch):
    adapter = SimpleNamespace(
        text_chat=AsyncMock(
            side_effect=[ValueError("bad request"), asyncio.CancelledError()]
        ),
        terminate=AsyncMock(),
    )
    monkeypatch.setattr("ai.provider._isolated_provider", lambda _: adapter)
    ctx = SimpleNamespace(llm_generate=AsyncMock())
    model = TranslationModel(ctx, "p", True)
    assert (await model.request("x", multiple=True))[1]
    with pytest.raises(asyncio.CancelledError):
        await model.request("x", multiple=True)
    assert adapter.terminate.await_count == 2
    ctx.llm_generate.assert_not_awaited()
