"""OpenTelemetry spans (#385) from `instrument()` (patched provider SDKs and
MCP `call_tool`), the LlamaIndex and LiteLLM integrations, and opt-in
(redacted) content capture on SDK chat spans.

The LlamaIndex and LiteLLM tests are skipped when those packages are not
installed. No network: SDKs answer through httpx.MockTransport or fakes.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from types import SimpleNamespace as S
from unittest.mock import MagicMock

import httpx
import prompt_shields
import pytest

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind, StatusCode
from prompt_shields import ShieldsOpenAI, otlp, tracing

from .test_instrumentation import (  # noqa: F401 - fixtures
    MESSAGES,
    RecordingSender,
    _events,
    _http,
    fakes,
    recording,
)
from .test_instrumentation_mcp import mcp_session  # noqa: F401

SECRET = "my ssn is 123-45-6789, mail jane@example.com"
_EXPORTER = InMemorySpanExporter()
_PROVIDER = TracerProvider()
_PROVIDER.add_span_processor(SimpleSpanProcessor(_EXPORTER))

CHAT_BODY = {
    "id": "c1", "object": "chat.completion", "created": 0,
    "model": "gpt-4o-2024-08-06",
    "choices": [{"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": "call 555-123-4567"}}],
    "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
}


@pytest.fixture(autouse=True)
def spans(monkeypatch):
    monkeypatch.setattr(tracing, "_tracer", lambda: _PROVIDER.get_tracer("prompt_shields"))
    for var in (tracing.CAPTURE_CONTENT_ENV, tracing.OTEL_CAPTURE_CONTENT_ENV):
        monkeypatch.delenv(var, raising=False)
    tracing.configure(capture_content=None)
    _EXPORTER.clear()
    yield _EXPORTER
    _EXPORTER.clear()
    tracing.configure(capture_content=None)
    tracing.uninstrument_http()


def _app_tracer():
    return _PROVIDER.get_tracer("app")


def _chat_spans(exporter, name="chat gpt-4o"):
    return [s for s in exporter.get_finished_spans() if s.name == name]


def _traceparent(span) -> str:
    ctx = span.get_span_context()
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}"


def _no_content(exporter):
    for span in exporter.get_finished_spans():
        attrs = json.dumps(dict(span.attributes or {}))
        assert "jane@example.com" not in attrs and "123-45-6789" not in attrs
        assert "gen_ai.input.messages" not in attrs


def _openai_client(openai, seen, base_url="http://gateway.internal:8787/v1",
                   body=CHAT_BODY, status=200, is_async=False):
    http = _http(openai)

    def handler(request):
        seen.append(request)
        return http.Response(status, json=body)

    transport = http.MockTransport(handler)
    if is_async:
        return openai.AsyncOpenAI(api_key="sk-test", base_url=base_url, max_retries=0,
                                  http_client=http.AsyncClient(transport=transport))
    return openai.OpenAI(api_key="sk-test", base_url=base_url, max_retries=0,
                         http_client=http.Client(transport=transport))


# ── instrument(): provider SDK calls ─────────────────────────────────────


def test_instrument_chat_span_joins_the_trace_and_goes_to_the_gateway(recording, spans):  # noqa: F811
    openai = pytest.importorskip("openai")
    prompt_shields.instrument(ps_api_key="ps_key", vendors=("openai",))
    seen = []
    client = _openai_client(openai, seen)
    with _app_tracer().start_as_current_span("app turn") as app:
        client.chat.completions.create(
            model="gpt-4o", messages=[{"role": "user", "content": SECRET}])
    (chat,) = _chat_spans(spans)
    assert chat.kind == SpanKind.CLIENT
    assert chat.parent.span_id == app.get_span_context().span_id
    a = dict(chat.attributes)
    assert a["gen_ai.operation.name"] == "chat"
    assert a["gen_ai.provider.name"] == "openai"
    assert a["gen_ai.request.model"] == "gpt-4o"
    assert a["gen_ai.response.model"] == "gpt-4o-2024-08-06"
    assert (a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"]) == (9, 2)
    assert a["gen_ai.response.finish_reasons"] == ("stop",)
    assert seen[0].headers["traceparent"][:-3] == _traceparent(chat)
    assert len(_events()) == 1  # telemetry unchanged
    _no_content(spans)


def test_instrument_traceparent_policy(recording, spans):  # noqa: F811
    openai = pytest.importorskip("openai")
    prompt_shields.instrument(ps_api_key="ps_key", vendors=("openai",))
    seen = []
    _openai_client(openai, seen, base_url="https://api.openai.com/v1") \
        .chat.completions.create(model="gpt-4o", messages=MESSAGES)
    assert "traceparent" not in seen[0].headers
    assert len(_chat_spans(spans)) == 1
    prompt_shields.uninstrument()

    prompt_shields.instrument(ps_api_key="ps_key", vendors=("openai",),
                              propagate_trace=False)
    _openai_client(openai, seen).chat.completions.create(model="gpt-4o",
                                                         messages=MESSAGES)
    assert "traceparent" not in seen[1].headers
    prompt_shields.uninstrument()

    prompt_shields.instrument(ps_api_key="ps_key", vendors=("openai",),
                              propagate_trace=True)
    _openai_client(openai, seen, base_url="https://gw.example.com/v1") \
        .chat.completions.create(model="gpt-4o", messages=MESSAGES)
    assert "traceparent" in seen[2].headers


def test_instrument_async_failed_and_streamed_calls(recording, spans):  # noqa: F811
    openai = pytest.importorskip("openai")
    prompt_shields.instrument(ps_api_key="ps_key", vendors=("openai",))
    seen = []

    async def run():
        client = _openai_client(openai, seen, is_async=True)
        with _app_tracer().start_as_current_span("app turn") as app:
            await client.chat.completions.create(model="gpt-4o", messages=MESSAGES)
        return app

    app = asyncio.run(run())
    (chat,) = _chat_spans(spans)
    assert chat.parent.span_id == app.get_span_context().span_id
    assert seen[0].headers["traceparent"][:-3] == _traceparent(chat)
    assert dict(chat.attributes)["gen_ai.usage.input_tokens"] == 9

    spans.clear()
    with pytest.raises(openai.APIStatusError):
        _openai_client(openai, seen, status=500, body={"error": {"message": "x"}}) \
            .chat.completions.create(model="gpt-4o", messages=MESSAGES)
    (failed,) = _chat_spans(spans)
    assert failed.status.status_code == StatusCode.ERROR
    assert dict(failed.attributes)["error.type"] == "InternalServerError"

    spans.clear()
    http = _http(openai)
    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0,
             "model": "gpt-4o-2024-08-06",
             "choices": [{"index": 0, "delta": {"content": "hello"},
                          "finish_reason": "stop"}]}
    sse = http.MockTransport(lambda r: http.Response(
        200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
        headers={"content-type": "text/event-stream"}))
    client = openai.OpenAI(api_key="sk-test", http_client=http.Client(transport=sse))
    stream = client.chat.completions.create(model="gpt-4o", messages=MESSAGES,
                                            stream=True)
    assert _chat_spans(spans) == []  # open until the stream ends
    list(stream)
    (streamed,) = _chat_spans(spans)
    assert dict(streamed.attributes)["gen_ai.usage.output_tokens"] >= 1


def test_instrument_under_a_framework_chat_span_adds_no_second_span(fakes, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key")
    outer = tracing.start_chat_span("openai", "gpt-4o")
    with outer.activate():
        fakes.chat.Completions().create(model="gpt-4o", messages=MESSAGES)
    outer.finish()
    assert len(_chat_spans(spans)) == 1
    assert len(_events()) == 1


def test_instrument_spans_for_other_apis(fakes, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key")
    fakes.messages.Messages().create(model="claude-3-5-sonnet", messages=MESSAGES,
                                     max_tokens=10)
    (chat,) = _chat_spans(spans, "chat claude-3-5-sonnet")
    assert dict(chat.attributes)["gen_ai.provider.name"] == "anthropic"


def test_otlp_exporter_attaches_to_the_instrument_span(recording, spans):  # noqa: F811
    openai = pytest.importorskip("openai")
    otlp.shutdown_otlp(timeout=0)
    otlp._env_checked = True
    calls = []
    exporter = otlp.configure_otlp(
        otlp.OTLPConfig(endpoint="http://otel.test/v1/traces", protocol="http/json"),
        transport=lambda *a: calls.append(a) or (200, {}), start_thread=False)
    try:
        prompt_shields.instrument(ps_api_key="ps_key", vendors=("openai",))
        _openai_client(openai, []).chat.completions.create(model="gpt-4o",
                                                           messages=MESSAGES)
        exporter.flush()
        assert calls == []  # one span per call: attached, not exported twice
        assert exporter.stats()["attached_to_sdk_spans"] == 1
        assert "gen_ai.usage.cost" in dict(_chat_spans(spans)[0].attributes)
    finally:
        otlp.shutdown_otlp(timeout=0)


def test_mcp_call_tool_spans(mcp_session, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key")

    async def run():
        session = mcp_session.ClientSession()
        await session.initialize()
        with _app_tracer().start_as_current_span("app turn") as app:
            await session.call_tool("create_issue", {"token": "secret-arg"})
            await session.call_tool("fails", {})
            with pytest.raises(RuntimeError):
                await session.call_tool("explode", {})
        return app

    app = asyncio.run(run())
    by_name = {s.name: s for s in spans.get_finished_spans()}
    ok = by_name["execute_tool create_issue"]
    assert ok.parent.span_id == app.get_span_context().span_id
    a = dict(ok.attributes)
    assert a["gen_ai.tool.name"] == "create_issue"
    assert a["gen_ai.tool.type"] == "extension"
    assert a["mcp.method.name"] == "tools/call"
    assert ok.status.status_code != StatusCode.ERROR
    assert dict(by_name["execute_tool fails"].attributes)["error.type"] == "tool_error"
    assert dict(by_name["execute_tool explode"].attributes)["error.type"] == "RuntimeError"
    assert "secret-arg" not in json.dumps([dict(s.attributes) for s in by_name.values()])


# ── content capture (opt-in, redacted) ───────────────────────────────────


def test_content_capture_is_off_by_default_and_follows_env(monkeypatch):
    assert tracing.capture_content() is False
    monkeypatch.setenv(tracing.CAPTURE_CONTENT_ENV, "true")
    assert tracing.capture_content() is True
    monkeypatch.delenv(tracing.CAPTURE_CONTENT_ENV)
    monkeypatch.setenv(tracing.OTEL_CAPTURE_CONTENT_ENV, "1")
    assert tracing.capture_content() is True
    tracing.configure(capture_content=False)
    assert tracing.capture_content() is False


def test_content_attributes_are_redacted_and_semconv_shaped():
    attrs = tracing.content_attributes(
        [{"role": "system", "content": "be terse, admin@corp.com"},
         {"role": "human", "content": [{"type": "text", "text": SECRET},
                                       {"type": "image_url", "image_url": "x"}]},
         {"role": "assistant", "content": ""}],
        ["call 555-123-4567"], ["stop"])
    assert json.loads(attrs["gen_ai.system_instructions"]) == [
        {"type": "text", "content": "be terse, [EMAIL]"}]
    assert json.loads(attrs["gen_ai.input.messages"]) == [
        {"role": "user", "parts": [
            {"type": "text", "content": "my ssn is [SSN], mail [EMAIL]"}]}]
    assert json.loads(attrs["gen_ai.output.messages"]) == [
        {"role": "assistant", "finish_reason": "stop",
         "parts": [{"type": "text", "content": "call [PHONE]"}]}]
    assert tracing.content_attributes(None, None) == {}


@pytest.mark.parametrize(
    ("response", "texts"),
    [
        ({"choices": [{"message": {"content": "a"}}]}, ["a"]),
        ({"output": [{"type": "message",
                      "content": [{"type": "output_text", "text": "b"}]}]}, ["b"]),
        (S(content=[S(type="text", text="c"), S(type="tool_use", text=None)]), ["c"]),
        ({"candidates": [{"content": {"parts": [{"text": "d"}]}}]}, ["d"]),
        ({"message": {"content": [{"type": "text", "text": "e"}]}}, ["e"]),
        ({"output": {"message": {"content": [{"text": "f"}]}}}, ["f"]),
        ({"text": "g"}, ["g"]),
        (None, []),
    ],
)
def test_response_texts(response, texts):
    assert tracing.response_texts(response) == texts


def test_content_capture_on_instrument_and_client_spans(recording, spans):  # noqa: F811
    openai = pytest.importorskip("openai")
    tracing.configure(capture_content=True)
    prompt_shields.instrument(ps_api_key="ps_key", vendors=("openai",))
    _openai_client(openai, []).chat.completions.create(
        model="gpt-4o", messages=[{"role": "system", "content": "sys"},
                                  {"role": "user", "content": SECRET}])
    client = ShieldsOpenAI(
        api_key="sk-test", ps_api_key="ps-test", base_url="http://gw.internal/v1",
        max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=CHAT_BODY))))
    client._telemetry = MagicMock()
    client.chat.completions.create(model="gpt-4o",
                                   messages=[{"role": "user", "content": SECRET}])
    instrumented, own = _chat_spans(spans)
    for span in (instrumented, own):
        a = dict(span.attributes)
        assert "[SSN]" in a["gen_ai.input.messages"]
        assert "123-45-6789" not in json.dumps(a)
        assert "jane@example.com" not in json.dumps(a)
        assert json.loads(a["gen_ai.output.messages"])[0]["parts"][0]["content"] \
            == "call [PHONE]"
    assert json.loads(dict(instrumented.attributes)["gen_ai.system_instructions"]) \
        == [{"type": "text", "content": "sys"}]


def test_run_spans_capture_content_only_when_on(spans):
    runs = tracing.RunSpans()
    runs.start("r1", None, "chat", None, vendor="openai", model="gpt-4o")
    runs.end("r1", fields={"tokens_in": 1},
             messages=[{"role": "user", "content": SECRET}], outputs=["x"])
    tracing.configure(capture_content=True)
    runs.start("r2", None, "chat", None, vendor="openai", model="gpt-4o")
    runs.end("r2", messages=[{"role": "user", "content": SECRET}], outputs=["x"])
    off, on = _chat_spans(spans)
    assert "gen_ai.input.messages" not in dict(off.attributes)
    assert "[SSN]" in dict(on.attributes)["gen_ai.input.messages"]


def test_run_spans_deactivate_and_retry(spans):
    runs = tracing.RunSpans()
    runs.start("r", None, "chat", None, vendor="openai", model="gpt-4o")
    assert tracing.current_chat_span() is runs.span_of("r")
    runs.deactivate("r")
    assert tracing.current_chat_span() is None
    runs.start("r", None, "chat", None, vendor="openai", model="gpt-4o")  # retry
    assert tracing.current_chat_span() is runs.span_of("r")
    runs.end("r", error="_OTHER")
    assert tracing.current_chat_span() is None
    (span,) = _chat_spans(spans)
    assert span.status.status_code == StatusCode.ERROR


# ── LlamaIndex ───────────────────────────────────────────────────────────


@pytest.fixture
def li():
    pytest.importorskip("llama_index.core")
    from prompt_shields.integrations import llamaindex

    from . import test_integrations_llamaindex as t

    llamaindex.register()
    yield S(mod=llamaindex, t=t)
    llamaindex.unregister()


def test_llamaindex_chat_span(fakes, li, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key", vendors=())
    with _app_tracer().start_as_current_span("app turn") as app:
        li.t.LocalLLM().chat(li.t.PROMPT)
    (chat,) = _chat_spans(spans)
    assert chat.parent.span_id == app.get_span_context().span_id
    a = dict(chat.attributes)
    assert a["gen_ai.provider.name"] == "openai"
    assert (a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"]) == (100, 20)
    assert tracing.current_chat_span() is None
    assert len(_events()) == 1
    _no_content(spans)


@pytest.mark.parametrize("mode", ["sync", "async", "stream"])
def test_llamaindex_with_instrument_has_one_span_per_call(fakes, li, spans, mode):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key")
    if mode == "sync":
        li.t.LocalLLM(resource=fakes.chat.Completions()).chat(li.t.PROMPT)
    elif mode == "async":
        asyncio.run(li.t.LocalLLM(resource=fakes.chat.AsyncCompletions())
                    .achat(li.t.PROMPT))
    else:
        list(li.t.LocalLLM(resource=fakes.chat.Completions()).stream_chat(li.t.PROMPT))
    assert len(_chat_spans(spans)) == 1
    assert len(_events()) == 1


def test_llamaindex_error_span(fakes, li, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key", vendors=())
    with pytest.raises(RuntimeError):
        li.t.LocalLLM(fail=True).chat(li.t.PROMPT)
    (chat,) = _chat_spans(spans)
    assert chat.status.status_code == StatusCode.ERROR
    assert tracing.current_chat_span() is None


def test_llamaindex_content_capture(fakes, li, spans):  # noqa: F811
    tracing.configure(capture_content=True)
    prompt_shields.instrument(ps_api_key="ps_key", vendors=())
    li.t.LocalLLM().chat(li.t.PROMPT)
    a = dict(_chat_spans(spans)[0].attributes)
    assert "[EMAIL]" in a["gen_ai.input.messages"]
    assert json.loads(a["gen_ai.output.messages"])[0]["parts"][0]["content"] == "ok"


# ── LiteLLM ──────────────────────────────────────────────────────────────

_T0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
_T1 = _T0 + datetime.timedelta(milliseconds=250)


@pytest.fixture
def ll():
    litellm = pytest.importorskip("litellm")
    from prompt_shields.integrations import litellm as ll_mod

    saved = list(litellm.callbacks)
    yield S(litellm=litellm, mod=ll_mod)
    ll_mod.unregister()
    litellm.callbacks[:] = saved


def _kwargs(call_id="c1", **extra):
    return {"litellm_call_id": call_id, "model": "gpt-4o",
            "litellm_params": {"custom_llm_provider": "openai", "metadata": {}},
            "messages": [{"role": "user", "content": SECRET}], **extra}


def _response():
    return S(model="gpt-4o-2024-08-06",
             choices=[S(message=S(content="sure"), finish_reason="stop")],
             usage=S(prompt_tokens=7, completion_tokens=3))


def test_litellm_span_from_pre_call_to_success(fakes, ll, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key", vendors=())
    logger = ll.mod.PromptShieldsLogger()
    with _app_tracer().start_as_current_span("app turn") as app:
        logger.log_pre_api_call("gpt-4o", [], _kwargs())
        assert tracing.current_chat_span() is not None  # current for the SDK call
        logger.log_post_api_call(_kwargs(), None, _T0, _T1)
        assert tracing.current_chat_span() is None
    logger.log_success_event(_kwargs(), _response(), _T0, _T1)
    (chat,) = _chat_spans(spans)
    assert chat.parent.span_id == app.get_span_context().span_id
    a = dict(chat.attributes)
    assert (a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"]) == (7, 3)
    assert a["gen_ai.provider.name"] == "openai"
    assert len(_events()) == 1
    _no_content(spans)


def test_litellm_span_without_pre_call_uses_litellm_times(fakes, ll, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key", vendors=())
    ll.mod.PromptShieldsLogger().log_success_event(_kwargs(), _response(), _T0, _T1)
    (chat,) = _chat_spans(spans)
    assert chat.start_time == int(_T0.timestamp() * 1e9)
    assert chat.end_time - chat.start_time == 250_000_000


def test_litellm_failure_span_and_captured_calls(fakes, ll, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key")
    logger = ll.mod.PromptShieldsLogger()
    logger.log_pre_api_call("gpt-4o", [], _kwargs("bad"))
    logger.log_failure_event(_kwargs("bad", exception=ValueError("x")), None, _T0, _T1)
    (failed,) = _chat_spans(spans)
    assert dict(failed.attributes)["error.type"] == "ValueError"
    assert tracing.current_chat_span() is None

    # The provider SDK patched by instrument() runs under LiteLLM's span:
    # one span, one event.
    spans.clear()
    logger.log_pre_api_call("gpt-4o", [], _kwargs("ok"))
    fakes.chat.Completions().create(model="gpt-4o", messages=MESSAGES)
    logger.log_post_api_call(_kwargs("ok"), None, _T0, _T1)
    logger.log_success_event(_kwargs("ok"), _response(), _T0, _T1)
    assert len(_chat_spans(spans)) == 1
    assert len(_events()) == 1


def test_litellm_content_capture(fakes, ll, spans):  # noqa: F811
    tracing.configure(capture_content=True)
    prompt_shields.instrument(ps_api_key="ps_key", vendors=())
    ll.mod.PromptShieldsLogger().log_success_event(_kwargs(), _response(), _T0, _T1)
    a = dict(_chat_spans(spans)[0].attributes)
    assert "[SSN]" in a["gen_ai.input.messages"] and "123-45-6789" not in json.dumps(a)
    assert "sure" in a["gen_ai.output.messages"]


def test_litellm_completion_end_to_end(fakes, ll, spans):  # noqa: F811
    prompt_shields.instrument(ps_api_key="ps_key", vendors=())
    ll.mod.register()
    with _app_tracer().start_as_current_span("app turn") as app:
        ll.litellm.completion(model="gpt-4o", mock_response="hi",
                              messages=[{"role": "user", "content": "x"}])
    for _ in range(250):
        if _chat_spans(spans):
            break
        import time
        time.sleep(0.02)
    (chat,) = _chat_spans(spans)
    assert chat.context.trace_id == app.get_span_context().trace_id
    assert tracing.current_chat_span() is None
