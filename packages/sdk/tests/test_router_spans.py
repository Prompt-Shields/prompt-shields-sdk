"""ShieldsRouter spans (#390): one GenAI span per routed call, naming the
provider and model that answered, and one child span per attempt when the
call was retried or failed over, as the gateway does.

No network: the providers are the fake upstreams of the failover and
streaming tests, and spans go to an in-memory exporter.
"""

from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind, StatusCode
from prompt_shields import AsyncShieldsRouter, tracing
from prompt_shields.failover import NoCompliantCandidate

from tests import test_router_streaming as streaming
from tests.test_router_failover import HI, ProviderError, _router, _wire

_EXPORTER = InMemorySpanExporter()
_PROVIDER = TracerProvider()
_PROVIDER.add_span_processor(SimpleSpanProcessor(_EXPORTER))
CONFIDENTIAL = {"data_classification": "confidential"}


@pytest.fixture(autouse=True)
def spans(monkeypatch):
    monkeypatch.setattr(tracing, "_tracer", lambda: _PROVIDER.get_tracer("prompt_shields"))
    _EXPORTER.clear()
    yield _EXPORTER
    _EXPORTER.clear()


def _split(exporter):
    """(the call's GenAI span, its attempt spans in order)."""
    finished = exporter.get_finished_spans()
    calls = [s for s in finished if "gen_ai.operation.name" in s.attributes]
    assert len(calls) == 1, [s.name for s in finished]
    attempts = sorted(
        (s for s in finished if s.name.startswith("attempt ")),
        key=lambda s: s.attributes["ps.attempt.number"],
    )
    assert len(finished) == 1 + len(attempts)
    return calls[0], attempts


def _assert_children(call, attempts):
    ctx = call.get_span_context()
    for a in attempts:
        assert a.context.trace_id == ctx.trace_id
        assert a.parent is not None and a.parent.span_id == ctx.span_id
        assert a.kind == SpanKind.CLIENT
        # Never a GenAI span: a consumer billing GenAI spans sees one call.
        assert not [k for k in a.attributes if k.startswith("gen_ai.")]
        assert call.start_time <= a.start_time <= a.end_time <= call.end_time
    assert [a.start_time for a in attempts] == sorted(a.start_time for a in attempts)


def test_fallback_a_to_b_is_one_trace_two_attempts_one_billed_span(spans):
    router = _router()
    events, _upstreams = _wire(router, {"scaleway": [ProviderError(503)]})
    resp = router.chat.completions.create(
        messages=HI, ps_metadata={"session_id": "sess-1"}, **CONFIDENTIAL
    )
    assert resp.ps.route.provider == "mistral-eu"
    (event,) = events  # one billed usage event

    call, attempts = _split(spans)
    assert call.name == "chat mistral-small-eu"
    assert call.kind == SpanKind.CLIENT
    a = dict(call.attributes)
    # The client vendor of the attempt that answered (as the event bills),
    # and the router provider and model that answered.
    assert a["gen_ai.provider.name"] == "openai"
    assert a["gen_ai.request.model"] == "mistral-small-eu"
    assert a["ps.served.provider"] == "mistral-eu"
    assert a["ps.served.model"] == "mistral-small-eu"
    assert a["gen_ai.usage.input_tokens"] == 10
    assert a["gen_ai.usage.output_tokens"] == 5
    assert a["gen_ai.conversation.id"] == "sess-1"
    assert a["ps.attempt.count"] == 2
    assert list(a["ps.fallback_chain"]) == ["server_error"]
    assert call.status.status_code != StatusCode.ERROR
    assert "error.type" not in a

    _assert_children(call, attempts)
    first, second = attempts
    assert first.name == "attempt 1"
    assert dict(first.attributes) == {
        "ps.attempt.number": 1,
        "ps.attempt.provider": "scaleway",
        "ps.attempt.model": first.attributes["ps.attempt.model"],
        "http.response.status_code": 503,
        "error.type": "server_error",
        "ps.attempt.latency_ms": first.attributes["ps.attempt.latency_ms"],
    }
    assert first.status.status_code == StatusCode.ERROR
    assert first.status.description == "server_error"
    assert second.attributes["ps.attempt.provider"] == "mistral-eu"
    assert second.attributes["ps.attempt.model"] == "mistral-small-eu"
    assert second.attributes["http.request.resend_count"] == 1
    assert "error.type" not in second.attributes
    assert second.status.status_code == StatusCode.UNSET
    # The event's attempts match the spans'.
    assert [x["provider"] for x in event["attempts"]] == [
        first.attributes["ps.attempt.provider"], "mistral-eu"
    ]
    # Metadata only: no content or error message on any span.
    dumped = json.dumps([dict(s.attributes) for s in spans.get_finished_spans()])
    assert "boom" not in dumped


def test_first_attempt_answers_one_span_no_attempt_spans(spans):
    router = _router()
    _wire(router)
    router.chat.completions.create(messages=HI, **CONFIDENTIAL)
    call, attempts = _split(spans)
    assert attempts == []
    a = call.attributes
    assert a["ps.served.provider"] == "scaleway"
    assert "ps.attempt.count" not in a and "ps.fallback_chain" not in a


def test_failover_off_is_one_span(spans):
    router = _router(failover=False)
    _wire(router)
    router.chat.completions.create(messages=HI, **CONFIDENTIAL)
    call, attempts = _split(spans)
    assert attempts == []
    assert call.attributes["ps.served.provider"] == "scaleway"


def test_every_attempt_failing_ends_the_call_span_with_error_type(spans):
    router = _router()
    _wire(router, {"scaleway": [ProviderError(503)], "mistral-eu": [ProviderError(502)]})
    with pytest.raises(NoCompliantCandidate):
        router.chat.completions.create(messages=HI, **CONFIDENTIAL)
    call, attempts = _split(spans)
    assert call.status.status_code == StatusCode.ERROR
    assert call.attributes["error.type"] == "NoCompliantCandidate"
    assert "ps.served.provider" not in call.attributes
    assert "gen_ai.usage.input_tokens" not in call.attributes
    assert call.attributes["ps.attempt.count"] == len(attempts) >= 2
    assert all(a.attributes["error.type"] == "server_error" for a in attempts)
    _assert_children(call, attempts)


def test_rate_limit_retry_of_the_same_candidate_is_two_attempts(spans):
    router = _router(retry_after_max_wait=0)
    _wire(router, {"scaleway": [ProviderError(429, headers={"retry-after": "0"})]})
    router.chat.completions.create(messages=HI, **CONFIDENTIAL)
    call, attempts = _split(spans)
    assert [a.attributes["ps.attempt.provider"] for a in attempts] == ["scaleway"] * 2
    assert attempts[0].attributes["error.type"] == "rate_limited"
    assert list(call.attributes["ps.fallback_chain"]) == ["rate_limited"]


def test_call_span_joins_the_apps_trace(spans):
    router = _router()
    _wire(router, {"scaleway": [ProviderError(503)]})
    with _PROVIDER.get_tracer("app").start_as_current_span("turn") as turn:
        router.chat.completions.create(messages=HI, **CONFIDENTIAL)
    finished = {s.name: s for s in spans.get_finished_spans()}
    call = next(s for s in finished.values() if "gen_ai.operation.name" in s.attributes)
    assert call.parent.span_id == turn.get_span_context().span_id
    assert call.context.trace_id == turn.get_span_context().trace_id


def test_async_router_fallback_spans(spans):
    router = _router(AsyncShieldsRouter)
    events, _ = _wire(router, {"scaleway": [ProviderError(503)]}, is_async=True)
    asyncio.run(router.chat.completions.create(messages=HI, **CONFIDENTIAL))
    assert len(events) == 1
    call, attempts = _split(spans)
    assert call.attributes["ps.served.provider"] == "mistral-eu"
    assert call.attributes["ps.attempt.count"] == 2
    assert [a.attributes.get("error.type") for a in attempts] == ["server_error", None]
    _assert_children(call, attempts)


def test_streamed_fallback_ends_the_call_span_with_the_stream(spans):
    router, events, _upstreams = streaming._router(
        scripts={"primary": [ProviderError(503)]}
    )
    stream = router.chat.completions.create(messages=HI, stream=True, **CONFIDENTIAL)
    assert spans.get_finished_spans() == ()  # open until the stream ends
    assert streaming._text(list(stream)) == "ok"
    (event,) = events
    call, attempts = _split(spans)
    assert call.attributes["ps.served.provider"] == "backup"
    assert call.attributes["ps.served.model"] == "backup-model"
    assert call.attributes["gen_ai.usage.input_tokens"] == event["tokens_in"]
    assert call.attributes["ps.attempt.count"] == 2
    assert [a.attributes["ps.attempt.provider"] for a in attempts] == ["primary", "backup"]
    _assert_children(call, attempts)


def test_async_streamed_fallback(spans):
    router, _events, _ = streaming._router(
        AsyncShieldsRouter, scripts={"primary": [ProviderError(503)]}
    )

    async def run():
        stream = await router.chat.completions.create(
            messages=HI, stream=True, **CONFIDENTIAL
        )
        return [c async for c in stream]

    assert streaming._text(asyncio.run(run())) == "ok"
    call, attempts = _split(spans)
    assert call.attributes["ps.served.provider"] == "backup"
    assert len(attempts) == 2


def test_router_without_opentelemetry_has_no_spans(monkeypatch, spans):
    monkeypatch.setattr(tracing, "AVAILABLE", False)
    assert tracing.start_routed_span("s") is None
    router = _router()
    events, _ = _wire(router, {"scaleway": [ProviderError(503)]})
    router.chat.completions.create(messages=HI, **CONFIDENTIAL)
    assert len(events) == 1
    assert spans.get_finished_spans() == ()
