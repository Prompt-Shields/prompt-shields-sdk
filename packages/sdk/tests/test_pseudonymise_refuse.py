"""What pseudonymisation refuses (#36): the SDK's ``unsupported_reason`` and
the gateway's refuse mode give the same answer for the same request
(``schemas/pseudonymisation/refuse.v1.json``, checked by the gateway in
gateway/src/middlewares/psPseudonymise/refuse.test.ts), and the instrumented
clients and the router refuse those calls before anything is sent unless
``pseudonymise_on_unsupported="passthrough"``.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from openai.types.chat import ChatCompletion
from prompt_shields import (
    AsyncShieldsClient,
    PseudonymisationError,
    PseudonymisationRefused,
    ShieldsClient,
    ShieldsRouter,
    unsupported_reason,
)
from prompt_shields.pseudonymise import _unsupported

ROOT = Path(__file__).resolve().parents[3]
VECTORS = json.loads((ROOT / "schemas/pseudonymisation/refuse.v1.json").read_text("utf-8"))
CASES = VECTORS["cases"]

EMAIL = "kari.nordmann@example.no"
PDF = {"type": "document", "source": {"type": "url", "url": "https://example.com/a.pdf"}}
FILE = {"type": "file", "file": {"file_id": "file-abc"}}


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_vectors(case):
    body = copy.deepcopy(case["body"])
    got = unsupported_reason(body, surface=case["surface"],
                             overrides=case.get("overrides", ()))
    assert body == case["body"]  # read only
    expected = case["expected"]
    if expected is None:
        assert got is None
    else:
        reason, message = got
        assert reason == expected["reason"]
        assert expected["what"] in message
        assert _unsupported(body, case["surface"], case.get("overrides", ())) == (
            expected["reason"], expected["what"])


def test_vectors_cover_every_reason_and_surface():
    reasons = {(c["expected"] or {}).get("reason") for c in CASES}
    assert reasons >= {None, "unseen_content", "provider_side_tools",
                       "provider_state", "token_input"}
    assert {c["surface"] for c in CASES} == {
        "chat", "messages", "responses", "completions", "embeddings"}


def test_sdk_objects_are_read_like_dicts():
    class Part:
        def model_dump(self, **_):
            return dict(FILE)
    assert unsupported_reason({"messages": [{"role": "user", "content": [Part()]}]})[0] == (
        "unseen_content")


def test_unknown_surface_is_an_error():
    with pytest.raises(ValueError):
        unsupported_reason({}, surface="images")


# --- the instrumented clients --------------------------------------------------------


def _completion(content="ok") -> ChatCompletion:
    return ChatCompletion.model_validate({
        "id": "x", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })


def _client(**kwargs):
    client = ShieldsClient(api_key="sk-test", ps_api_key="ps-test",
                           pseudonymise=True, **kwargs)
    client._telemetry.enqueue = lambda e: None
    client._telemetry.flush_sync = lambda: None
    client._upstream = MagicMock()
    client._upstream.base_url = "https://api.openai.com/v1/"
    client._upstream.chat.completions.create.return_value = _completion()
    return client


@pytest.mark.parametrize(("extra", "reason"), [
    ({"messages": [{"role": "user", "content": [{"type": "text", "text": EMAIL}, FILE]}]},
     "unseen_content"),
    ({"messages": [{"role": "user", "content": [PDF]}]}, "unseen_content"),
    ({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:application/pdf;base64,JVBERi0="}}]}]},
     "unseen_content"),
    ({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "gs://bucket/a.png"}}]}]}, "unseen_content"),
    ({"messages": [{"role": "user", "content": EMAIL}], "documents": [{"text": EMAIL}]},
     "unseen_content"),
    ({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/pdf;base64,JVBERi0="}}]}]},
     "unseen_content"),
    ({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://x/doc.png?x=.pdf"}}]}]},
     "unseen_content"),
    ({"messages": [{"role": "user", "content": EMAIL}],
      "tools": [{"type": "function", "function": {"name": "googleSearch", "parameters": {}}}]},
     "provider_side_tools"),
    ({"messages": [{"role": "user", "content": EMAIL}], "web_search_options": {}},
     "provider_side_tools"),
    ({"messages": [{"role": "user", "content": EMAIL}],
      "tools": [{"type": "web_search_20250305", "name": "web_search"}]},
     "provider_side_tools"),
])
def test_client_refuses_before_sending(extra, reason):
    client = _client()
    with pytest.raises(PseudonymisationRefused) as err:
        client.chat.completions.create(model="m", **extra)
    assert err.value.reason == reason
    assert isinstance(err.value, PseudonymisationError)
    client._upstream.chat.completions.create.assert_not_called()


@pytest.mark.parametrize(("extra_body", "reason"), [
    ({"messages": [{"role": "user", "content": EMAIL}]}, "config_override"),
    ({"system": EMAIL}, "config_override"),
    ({"tools": [{"type": "web_search_preview"}]}, "provider_side_tools"),
    ({"web_search_options": {}}, "provider_side_tools"),
    ({"previous_response_id": "resp_1"}, "provider_state"),
    ({"conversation": "conv_1"}, "provider_state"),
    ({"documents": [{"text": EMAIL}]}, "unseen_content"),
    ({"cached_content": "projects/p/cachedContents/c"}, "unseen_content"),
])
def test_client_checks_extra_body(extra_body, reason):
    client = _client()
    with pytest.raises(PseudonymisationRefused) as err:
        client.chat.completions.create(
            model="m", messages=[{"role": "user", "content": "hi"}], extra_body=extra_body)
    assert err.value.reason == reason
    client._upstream.chat.completions.create.assert_not_called()


def test_client_extra_body_without_prompt_fields_is_sent():
    client = _client()
    client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": EMAIL}],
        extra_body={"metadata": {"k": "v"}})
    client._upstream.chat.completions.create.assert_called_once()


def test_client_passthrough_sends_unseen_content_with_the_text_pseudonymised():
    client = _client(pseudonymise_on_unsupported="passthrough")
    client.chat.completions.create(
        model="m",
        messages=[{"role": "user", "content": [{"type": "text", "text": EMAIL}, FILE]}])
    (_, sent), = client._upstream.chat.completions.create.call_args_list
    assert EMAIL not in json.dumps(sent)
    assert sent["messages"][0]["content"][1] == FILE


def test_client_images_are_not_refused():
    client = _client()
    image = {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}
    client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": [{"type": "text", "text": EMAIL},
                                                          image]}])
    (_, sent), = client._upstream.chat.completions.create.call_args_list
    assert EMAIL not in json.dumps(sent)


def test_client_without_pseudonymise_never_refuses():
    client = ShieldsClient(api_key="sk-test", ps_api_key="ps-test")
    client._telemetry.enqueue = lambda e: None
    client._telemetry.flush_sync = lambda: None
    client._upstream = MagicMock()
    client._upstream.chat.completions.create.return_value = _completion()
    client.chat.completions.create(model="m", messages=[{"role": "user", "content": [FILE]}])
    client._upstream.chat.completions.create.assert_called_once()


def test_async_client_refuses_before_sending():
    client = AsyncShieldsClient(api_key="sk-test", ps_api_key="ps-test", vendor="anthropic",
                                pseudonymise=True)
    client._telemetry.enqueue = lambda e: None
    client._upstream = MagicMock()

    async def go():
        await client.chat.completions.create(
            model="m", max_tokens=10,
            messages=[{"role": "user", "content": [
                {"type": "document", "source": {"type": "file", "file_id": "file_1"}}]}])

    with pytest.raises(PseudonymisationRefused) as err:
        asyncio.run(go())
    assert err.value.reason == "unseen_content"
    assert not client._upstream.mock_calls


def test_invalid_on_unsupported_is_refused_at_construction():
    with pytest.raises(ValueError, match="pseudonymise_on_unsupported"):
        ShieldsClient(api_key="sk-test", ps_api_key="ps-test", pseudonymise=True,
                      pseudonymise_on_unsupported="ignore")
    with pytest.raises(ValueError, match="pseudonymise_on_unsupported"):
        ShieldsRouter(ps_api_key="ps-test", pseudonymise=True, policy=NORDIC,
                      providers=NORDIC_PROVIDERS, pseudonymise_on_unsupported="Refuse")


# --- the router ----------------------------------------------------------------------


NORDIC = json.loads((ROOT / "schemas/route-policy/examples/nordic-sovereign.json")
                    .read_text("utf-8"))
NORDIC_PROVIDERS = {
    "openai": {"api_key": "sk-openai"},
    "anthropic": {"api_key": "sk-ant"},
    "scaleway": {"api_key": "sk-scw", "base_url": "https://scw.example/v1"},
    "mistral-eu": {"api_key": "sk-mis", "base_url": "https://mis.example/v1"},
    "berget": {"api_key": "sk-berget", "base_url": "https://api.berget.ai/v1"},
}


def _router(**kwargs):
    router = ShieldsRouter(ps_api_key="ps-test", pseudonymise=True, policy=NORDIC,
                           providers=NORDIC_PROVIDERS, **kwargs)
    sent: list[dict] = []

    def create(**kw):
        sent.append(copy.deepcopy(kw))
        return _completion()

    for name in router._providers:
        client = router._client(name)
        client._telemetry.enqueue = lambda e: None
        client._telemetry.flush_sync = lambda: None
        client._upstream = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
            messages=SimpleNamespace(create=create),
            base_url="https://api.openai.com/v1/")
    return router, sent


def test_router_refuses_before_routing_or_sending():
    router, sent = _router()
    with pytest.raises(PseudonymisationRefused) as err:
        router.chat.completions.create(
            model="auto", messages=[{"role": "user", "content": [PDF]}],
            data_classification="internal")
    assert err.value.reason == "unseen_content"
    assert sent == []
    with pytest.raises(PseudonymisationRefused) as err:
        router.chat.completions.create(
            model="auto", messages=[{"role": "user", "content": EMAIL}],
            tools=[{"type": "mcp", "server_url": "https://m"}],
            data_classification="internal")
    assert err.value.reason == "provider_side_tools"
    assert sent == []


def test_router_passthrough_sends_with_the_text_pseudonymised():
    router, sent = _router(pseudonymise_on_unsupported="passthrough")
    router.chat.completions.create(
        model="auto",
        messages=[{"role": "user", "content": [{"type": "text", "text": EMAIL}, FILE]}],
        data_classification="internal")
    assert len(sent) == 1
    assert EMAIL not in json.dumps(sent)
