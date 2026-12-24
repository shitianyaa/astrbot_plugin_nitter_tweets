from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai.enrichment import DEFAULT_TRANSLATE_PROMPT, TweetTranslator
from shared.utils import TweetItem, TweetMedia


class _Context:
    def __init__(self):
        self.provider_calls = 0
        self.llm_calls = 0

    async def get_current_chat_provider_id(self, *, umo):
        del umo
        self.provider_calls += 1
        return "provider"

    async def llm_generate(self, **kwargs):
        self.prompt = kwargs["prompt"]
        self.llm_calls += 1
        return SimpleNamespace(completion_text="translated")


def _translator(context: _Context) -> TweetTranslator:
    return TweetTranslator(
        context,
        {
            "translate_enabled": True,
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "(无正文)", "（无正文）"])
async def test_empty_tweet_body_skips_provider_and_llm(text):
    context = _Context()
    translator = _translator(context)
    tweet = TweetItem(
        text=text,
        link="https://x.com/yureiyks/status/2082364407330341030",
        published="2026-07-29 15:15:37",
        media=[TweetMedia("video", "https://video.twimg.com/video.mp4")],
    )

    report = await translator.attach_translations([tweet], "telegram:GroupMessage:1")

    assert context.provider_calls == 0
    assert context.llm_calls == 0
    assert report.translated == 0
    assert report.skipped == 1
    assert report.tweet_results[0].status == "skipped"
    assert report.tweet_results[0].reason == "empty_body"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "#GirlsFrontline",
        "#少女前线 #ドルフロ",
        "＠username ＃GirlsFrontline ❤️",
        "@username #GirlsFrontline https://example.org/hello",
        "❤️❤️❤️❤️❤️",
        "123456789",
    ],
)
async def test_no_translatable_text_skips_model(text):
    context = _Context()
    tweet = TweetItem(text=text, link="", published="")
    report = await _translator(context).attach_translations([tweet], "manual")
    assert report.skipped == 1
    assert not tweet.translation
    assert context.provider_calls == context.llm_calls == 0


def test_translation_prompt_ignores_retired_system_and_template_fields():
    legacy = {
        "translate_system_prompt": "Old system",
        "translate_prompt_template": "Old {text}",
    }
    config = {**legacy, "ai_translation": dict(legacy)}
    assert (
        TweetTranslator(_Context(), config).prompt_template == DEFAULT_TRANSLATE_PROMPT
    )
    config["ai_translation"]["translate_prompt"] = "  "
    assert (
        TweetTranslator(_Context(), config).prompt_template == DEFAULT_TRANSLATE_PROMPT
    )
    config["ai_translation"]["translate_prompt"] = "  Custom {text}  "
    assert TweetTranslator(_Context(), config).prompt_template == "Custom {text}"


@pytest.mark.asyncio
async def test_translation_preserves_tags_and_default_prompt():
    context = _Context()
    translator = _translator(context)
    schema = json.loads(
        (Path(__file__).parents[1] / "_conf_schema.json").read_text(encoding="utf8")
    )
    assert (
        translator.prompt_template
        == schema["ai_translation"]["items"]["translate_prompt"]["default"]
    )
    text = "#GirlsFrontline Happy birthday!"
    tweet = TweetItem(text=text, link="", published="")
    report = await translator.attach_translations([tweet], "manual")
    assert context.prompt.endswith(text)
    assert context.provider_calls == context.llm_calls == 1
    assert tweet.translation == "translated"
    assert report.translated == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("subscription", [True, False])
async def test_group_and_manual_translation_are_independent(manual, subscription):
    import asyncio

    context = _Context()
    translator = TweetTranslator(context, {"translate_enabled": manual})
    tweets = [
        TweetItem(
            text="a long English sentence",
            link=f"https://x.com/user/status/{i}",
            published="",
        )
        for i in (1, 2)
    ]
    await asyncio.gather(
        translator.attach_translations([tweets[0]], "manual"),
        translator.attach_translations(
            [tweets[1]], "subscription", enabled=subscription
        ),
    )
    assert [bool(tweet.translation) for tweet in tweets] == [manual, subscription]
    assert translator.enabled is manual
    assert context.llm_calls == int(manual) + int(subscription)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [TimeoutError("secret-response"), RuntimeError("secret-response")]
)
async def test_group_translation_failures_use_safe_logs(monkeypatch, error):
    from unittest.mock import AsyncMock, MagicMock

    host, ring = MagicMock(), MagicMock()
    monkeypatch.setattr("shared.observability.logger", host)
    monkeypatch.setattr("shared.observability.log_buffer.append", ring)
    context = _Context()
    context.llm_generate = AsyncMock(side_effect=error)
    translator = TweetTranslator(
        context,
        {
            "translate_enabled": False,
            "translation_provider_id": "example https://secret.host/api?token=abc",
        },
    )
    tweets = [
        TweetItem(
            text="This tweet has a long English message.",
            link=f"https://x.com/u/status/{i}",
            published="",
        )
        for i in [1, 2]
    ]
    report = await translator.attach_translations(tweets, enabled=True)
    assert report.failed == 2
    for dest in [host, ring]:
        text = str(dest.mock_calls)
        assert "provider=example" in text
        assert "secret" not in text and "token=abc" not in text
