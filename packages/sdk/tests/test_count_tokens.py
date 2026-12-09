"""Opt-in exact input counts for Claude streams that end without usage (#389).

Offline: the Anthropic client talks to an httpx MockTransport that serves the
shared fixture (schemas/stream-usage/count-tokens/anthropic.json), the same
one the gateway's regression test uses.
"""

import asyncio
import json
import threading
from pathlib import Path

import httpx
import pytest
from prompt_shields import AsyncShieldsClient, ShieldsClient, count_tokens
from prompt_shields.streaming import StreamAccumulator

from .test_instrumentation_vendors import (  # noqa: F401 - fixtures
    _events,
    recording,
)

anthropic = pytest.importorskip("anthropic")
http = getattr(anthropic._base_client, "httpx2", None) or httpx

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[3]
     / "schemas/stream-usage/count-tokens/anthropic.json").read_text()
)
REQUEST = FIXTURE["request"]
CASES = {c["name"]: c for c in FIXTURE["cases"]}
COUNTED = FIXTURE["count_tokens_response"]["input_tokens"]

# A stream that reports its own usage (message_start input tokens).
WITH_USAGE = CASES["message_start_without_usage"]["stream"].replace(
    '"stop_sequence":null}}', '"stop_sequence":null,"usage":{"input_tokens":30,"output_tokens":1}}}', 1)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv(count_tokens.ENV_ENABLED, raising=False)
    monkeypatch.delenv(count_tokens.ENV_TIMEOUT_MS, raising=False)


def _on(monkeypatch):
    monkeypatch.setenv(count_tokens.ENV_ENABLED, "true")


def _handler(stream_text, seen, count_status=200, count_gate=None):
    def handler(request):
        seen.append(request)
        if request.url.path == FIXTURE["count_tokens_path"]:
            if count_gate is not None:
                # Held until the test has checked the caller, then times out
                # as the transport would after the configured timeout.
                count_gate.wait(5)
                raise http.ReadTimeout("timed out", request=request)
            return http.Response(count_status, json=FIXTURE["count_tokens_response"]
                                 if count_status == 200 else
                                 {"type": "error", "error": {"type": "api_error",
                                                             "message": "x"}})
        return http.Response(200, text=stream_text,
                             headers={"content-type": "text/event-stream"})
    return handler


def _join_counts():
    for t in threading.enumerate():
        if t.name == "ps-count-tokens":
            t.join(10)


def _sync_client(stream_text, seen, **kw):
    client = ShieldsClient(api_key="sk-ant-test", ps_api_key="ps-test",
                           vendor="anthropic")
    events: list[dict] = []
    client._telemetry.enqueue = events.append
    client._telemetry.flush_sync = lambda: None
    client._upstream = anthropic.Anthropic(
        api_key="sk-ant-test", max_retries=0,
        http_client=http.Client(transport=http.MockTransport(
            _handler(stream_text, seen, **kw))))
    return client, events


def _create(client):
    return client.chat.completions.create(
        model=REQUEST["model"], messages=REQUEST["messages"],
        max_tokens=REQUEST["max_tokens"], system=REQUEST["system"], stream=True)


def _consume(stream):
    out = []
    try:
        for chunk in stream:
            out.append(chunk.model_dump())
    except anthropic.APIError:
        pass
    return out


def _count_calls(seen):
    return [r for r in seen if r.url.path == FIXTURE["count_tokens_path"]]


def test_message_start_without_usage_is_counted(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _sync_client(CASES["message_start_without_usage"]["stream"], seen)
    chunks = _consume(_create(client))
    _join_counts()

    (event,) = events
    expect = CASES["message_start_without_usage"]["expect"]
    assert event["tokens_in"] == expect["tokens_in"]
    assert event["tokens_out"] == expect["tokens_out"]
    assert event["usage_source"] == "counted"
    assert "tokens_estimated" not in event

    (call,) = _count_calls(seen)
    assert json.loads(call.content) == FIXTURE["count_tokens_request"]
    # The caller's own client and credential.
    for name in ("x-api-key", "authorization"):
        assert call.headers.get(name) == seen[0].headers.get(name)
    # The count comes after the stream, which the caller got unchanged.
    assert seen.index(call) == len(seen) - 1
    off_seen: list = []
    monkeypatch.delenv(count_tokens.ENV_ENABLED)
    plain, _ = _sync_client(CASES["message_start_without_usage"]["stream"], off_seen)
    assert _consume(_create(plain)) == chunks


def test_error_before_message_start_counts_input_keeps_output_estimated(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _sync_client(CASES["error_before_message_start"]["stream"], seen)
    _consume(_create(client))
    _join_counts()
    (event,) = events
    assert event["tokens_in"] == COUNTED
    assert event["usage_source"] == "estimated"
    assert event["tokens_estimated"] is True
    assert event["stream_completed"] is False


def test_off_by_default(monkeypatch):
    seen: list = []
    client, events = _sync_client(CASES["message_start_without_usage"]["stream"], seen)
    _consume(_create(client))
    (event,) = events
    assert _count_calls(seen) == []
    assert event["usage_source"] == "estimated"


def test_provider_usage_is_not_recounted(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _sync_client(WITH_USAGE, seen)
    _consume(_create(client))
    _join_counts()
    (event,) = events
    assert _count_calls(seen) == []
    assert (event["tokens_in"], event["usage_source"]) == (30, "provider")


def test_count_failure_keeps_the_estimate_and_is_not_retried(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _sync_client(
        CASES["message_start_without_usage"]["stream"], seen, count_status=500)
    _consume(_create(client))
    _join_counts()
    (event,) = events
    assert len(_count_calls(seen)) == 1
    assert event["usage_source"] == "estimated"
    assert event["tokens_in"] != COUNTED


def test_count_timeout_keeps_the_estimate_and_does_not_block_the_caller(monkeypatch):
    _on(monkeypatch)
    monkeypatch.setenv(count_tokens.ENV_TIMEOUT_MS, "100")
    gate = threading.Event()
    seen: list = []
    client, events = _sync_client(
        CASES["message_start_without_usage"]["stream"], seen, count_gate=gate)
    chunks = _consume(_create(client))
    # The caller has every chunk while the count is still pending.
    assert chunks and events == []
    gate.set()
    _join_counts()
    (event,) = events
    assert event["usage_source"] == "estimated"
    (call,) = _count_calls(seen)
    assert call.extensions["timeout"]["read"] == pytest.approx(0.1)


def test_async_client_counts_in_a_task(monkeypatch):
    _on(monkeypatch)
    seen: list = []

    async def run():
        client = AsyncShieldsClient(api_key="sk-ant-test", ps_api_key="ps-test",
                                    vendor="anthropic")
        events: list[dict] = []
        client._telemetry.enqueue = events.append

        async def noop():
            return None

        client._telemetry.flush = noop
        client._upstream = anthropic.AsyncAnthropic(
            api_key="sk-ant-test", max_retries=0,
            http_client=http.AsyncClient(transport=http.MockTransport(
                _handler(CASES["message_start_without_usage"]["stream"], seen))))
        stream = await client.chat.completions.create(
            model=REQUEST["model"], messages=REQUEST["messages"],
            max_tokens=REQUEST["max_tokens"], system=REQUEST["system"], stream=True)
        async for _ in stream:
            pass
        await asyncio.gather(*list(count_tokens._tasks))
        return events

    (event,) = asyncio.run(run())
    assert (event["tokens_in"], event["usage_source"]) == (COUNTED, "counted")
    (call,) = _count_calls(seen)
    assert json.loads(call.content) == FIXTURE["count_tokens_request"]


def test_instrument_counts_anthropic_streams(monkeypatch):
    import prompt_shields

    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    client = anthropic.Anthropic(api_key="sk-ant-test", max_retries=0, http_client=http.Client(
        transport=http.MockTransport(
            _handler(CASES["message_start_without_usage"]["stream"], seen))))
    stream = client.messages.create(**REQUEST)
    list(stream)
    _join_counts()
    (event,) = _events()
    assert (event["tokens_in"], event["usage_source"]) == (COUNTED, "counted")
    (call,) = _count_calls(seen)
    assert json.loads(call.content) == FIXTURE["count_tokens_request"]


def test_with_count_precedence():
    fields = {"tokens_in": 5, "tokens_out": 3, "tokens_estimated": True,
              "usage_source": "estimated"}
    out = count_tokens.with_count(fields, frozenset({"tokens_in"}), 40)
    assert out == {"tokens_in": 40, "tokens_out": 3, "usage_source": "counted"}
    out = count_tokens.with_count(fields, frozenset({"tokens_in", "tokens_out"}), 40)
    assert out["usage_source"] == "estimated" and out["tokens_estimated"] is True


def test_count_request_only_for_anthropic(monkeypatch):
    kwargs = {"system": "s", "tools": [{"name": "t"}], "max_tokens": 5, "stream": True}
    assert count_tokens.count_request("anthropic", "m", [], kwargs) is None
    _on(monkeypatch)
    assert count_tokens.count_request("anthropic", "m", [], kwargs) == {
        "model": "m", "messages": [], "system": "s", "tools": [{"name": "t"}]}
    for vendor in ("vertex_ai", "bedrock", "openai"):
        assert count_tokens.count_request(vendor, "m", [], kwargs) is None


def test_accumulator_names_estimated_counts():
    acc = StreamAccumulator("anthropic", REQUEST["messages"], REQUEST["model"])
    acc.adapter_fields()
    assert acc.estimated_counts == {"tokens_in", "tokens_out"}
