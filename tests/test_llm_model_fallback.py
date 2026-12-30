"""Chat calls survive a retired or hanging model when fallbacks are configured."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from brain.config.settings import settings
from brain.llm.providers import openai_compatible as oc


@pytest.fixture
def llm(monkeypatch):
    oc._model_cooldowns.clear()
    monkeypatch.setattr(settings, "DEFAULT_LLM_PROVIDER", "nvidia")
    monkeypatch.setattr(settings, "LLM_FALLBACK_MODELS", "second, third")
    monkeypatch.setattr(settings, "LLM_MAX_RETRIES", 1)
    state = {"calls": [], "reply": {}}

    async def handler(request):
        body = json.loads(request.content)
        model = body["model"]
        state["template"] = body.get("chat_template_kwargs")
        state["calls"].append(model)
        reply = state["reply"].get(model, 200)
        if isinstance(reply, Exception):
            raise reply
        if reply != 200:
            status, text = reply if isinstance(reply, tuple) else (reply, "")
            return httpx.Response(status, text=text)
        return httpx.Response(200, json={"choices": [{"message": {"content": f"from {model}"}}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client(transport=httpx.MockTransport(handler)))
    state["make"] = lambda provider="nvidia": oc.OpenAICompatibleLLMProvider(
        base_url="http://llm.test/v1", model="first", api_key="k", provider=provider)
    yield state
    oc._model_cooldowns.clear()


def ask(provider):
    return asyncio.run(provider.generate_with_metadata("hi"))


def test_working_model_is_used_alone(llm):
    assert ask(llm["make"]())["model"] == "first"
    assert llm["calls"] == ["first"]


@pytest.mark.parametrize("failure", [410, 404, 503, 429, (400, "DEGRADED function cannot be invoked"),
                                     httpx.ReadTimeout("slow")])
def test_failure_switches_and_is_remembered(llm, failure):
    llm["reply"]["first"] = failure
    assert ask(llm["make"]())["text"] == "from second"
    assert ask(llm["make"]())["model"] == "second"  # a new client shares the cooldown
    assert llm["calls"] == ["first", "second", "second"]


@pytest.mark.parametrize("failure", [401, 403, (400, "bad request")])
def test_key_and_request_errors_do_not_burn_through_models(llm, failure):
    llm["reply"]["first"] = failure
    with pytest.raises(httpx.HTTPStatusError):
        ask(llm["make"]())
    assert llm["calls"] == ["first"]


def test_all_models_down_raises_and_recovery_is_noticed(llm):
    llm["reply"].update(first=410, second=503, third=503)
    with pytest.raises(httpx.HTTPStatusError):
        ask(llm["make"]())
    assert llm["calls"] == ["first", "second", "third"]
    llm["reply"].clear()
    assert ask(llm["make"]())["model"] == "first"  # all cooling down: still tried, in order


def test_other_providers_never_get_the_fallback_names(llm):
    llm["reply"]["first"] = 410
    with pytest.raises(httpx.HTTPStatusError):
        ask(llm["make"]("groq"))
    assert llm["calls"] == ["first"]


def test_summarizer_uses_the_same_rotation(llm):
    llm["reply"]["first"] = 410
    summarizer = oc.OpenAICompatibleSummarizerProvider(llm["make"]())
    assert asyncio.run(summarizer.summarize("text")) == "from second"


def test_model_specific_template_options_stay_with_the_configured_model(llm):
    options = {"chat_template_kwargs": {"enable_thinking": False}}
    asyncio.run(llm["make"]().generate("hi", **options))
    assert llm["template"] == {"enable_thinking": False}
    llm["reply"]["first"] = 410
    asyncio.run(llm["make"]().generate("hi", **options))
    assert llm["template"] is None


def test_model_override_has_one_identity(llm):
    llm["reply"]["retired"] = 404
    result = asyncio.run(llm["make"]().generate_with_metadata("hi", model="retired"))
    assert llm["calls"] == ["retired", "second"] and result["model"] == "second"
    assert ask(llm["make"]())["model"] == "first"  # its own cooldown is untouched
