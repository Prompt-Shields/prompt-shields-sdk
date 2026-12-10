"""Opt-in exact input counts for Claude on Vertex AI and Bedrock (#388/#389).

Offline: the Anthropic SDK's platform clients talk to an httpx MockTransport
that serves the shared fixture
(schemas/stream-usage/count-tokens/claude-platforms.json, `recorded: false`),
the same one the gateway's regression test uses. Each count must go to the
host the call went to, with the call's credentials.
"""

import asyncio
import base64
import binascii
import json
import struct
import threading
from pathlib import Path
from urllib.parse import unquote

import pytest
from prompt_shields import count_tokens
from prompt_shields.async_client import AsyncShieldsAnthropicBedrock
from prompt_shields.client import ShieldsAnthropicBedrock, ShieldsAnthropicVertex

from .test_instrumentation_vendors import (  # noqa: F401 - fixtures
    _events,
    recording,
)

anthropic = pytest.importorskip("anthropic")
http = getattr(anthropic._base_client, "httpx2", None)
if http is None:
    import httpx as http

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[3]
     / "schemas/stream-usage/count-tokens/claude-platforms.json").read_text()
)
VERTEX = FIXTURE["vertex"]
BEDROCK = FIXTURE["bedrock"]
assert FIXTURE["_meta"]["recorded"] is False


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv(count_tokens.ENV_ENABLED, raising=False)
    monkeypatch.delenv(count_tokens.ENV_TIMEOUT_MS, raising=False)
    monkeypatch.delenv(count_tokens.ENV_PROVIDERS, raising=False)
    monkeypatch.delenv(count_tokens.ENV_MAX_BODY_BYTES, raising=False)


def _on(monkeypatch):
    # Vertex AI and Bedrock are a separate opt-in from the flag.
    monkeypatch.setenv(count_tokens.ENV_ENABLED, "true")
    monkeypatch.setenv(count_tokens.ENV_PROVIDERS, "anthropic,vertex-ai,bedrock")


def _sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n"
                   for e in events).encode()


def _aws_event_frame(payload: dict) -> bytes:
    """One AWS event stream message carrying `payload` as a Bedrock chunk."""
    def header(name, value):
        n, v = name.encode(), value.encode()
        return bytes([len(n)]) + n + b"\x07" + struct.pack(">H", len(v)) + v

    headers = (header(":event-type", "chunk")
               + header(":content-type", "application/json")
               + header(":message-type", "event"))
    body = json.dumps({"bytes": base64.b64encode(
        json.dumps(payload).encode()).decode()}).encode()
    total = 12 + len(headers) + len(body) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude += struct.pack(">I", binascii.crc32(prelude) & 0xFFFFFFFF)
    message = prelude + headers + body
    return message + struct.pack(">I", binascii.crc32(message) & 0xFFFFFFFF)


def _handler(platform, seen, count_status=200):
    def handler(request):
        seen.append(request)
        path = unquote(request.url.path)
        assert request.url.host == platform["host"]
        if path == platform["count_tokens_path"]:
            if count_status != 200:
                return http.Response(count_status, json={"message": "x"})
            return http.Response(200, json=platform["count_tokens_response"])
        assert path == platform["stream_path"]
        if platform is VERTEX:
            return http.Response(200, content=_sse(VERTEX["sse"]),
                                 headers={"content-type": "text/event-stream"})
        return http.Response(
            200, content=b"".join(_aws_event_frame(e) for e in BEDROCK["eventstream"]),
            headers={"content-type": "application/vnd.amazon.eventstream"})
    return handler


def _join_counts():
    for t in threading.enumerate():
        if t.name == "ps-count-tokens":
            t.join(10)


def _count_calls(platform, seen):
    return [r for r in seen if unquote(r.url.path) == platform["count_tokens_path"]]


def _capture(client):
    events: list[dict] = []
    client._telemetry.enqueue = events.append
    client._telemetry.flush_sync = lambda: None
    return events


def _vertex_client(seen, **kw):
    client = ShieldsAnthropicVertex(
        ps_api_key="ps-test", project_id=VERTEX["project_id"],
        region=VERTEX["region"], access_token="ya29.test", max_retries=0,
        http_client=http.Client(transport=http.MockTransport(_handler(VERTEX, seen, **kw))))
    return client, _capture(client)


def _bedrock_client(seen, credentials=None, **kw):
    pytest.importorskip("botocore")
    auth = credentials or {"api_key": "bedrock-api-key-test"}
    try:
        client = ShieldsAnthropicBedrock(
            ps_api_key="ps-test", aws_region=BEDROCK["aws_region"], max_retries=0,
            http_client=http.Client(transport=http.MockTransport(
                _handler(BEDROCK, seen, **kw))), **auth)
    except TypeError:
        pytest.skip("this anthropic version takes no Bedrock API key")
    return client, _capture(client)


def _create(client, model):
    return client.chat.completions.create(
        model=model, messages=FIXTURE["messages"],
        max_tokens=FIXTURE["max_tokens"], system=FIXTURE["system"], stream=True)


def _consume(stream):
    return [chunk.model_dump() for chunk in stream]


def _assert_counted(event, platform):
    for key, value in platform["expect"].items():
        assert event[key] == value, key
    assert "tokens_estimated" not in event


# --- Vertex AI -------------------------------------------------------------


def test_vertex_stream_is_counted_on_the_same_host_with_the_same_token(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _vertex_client(seen)
    chunks = _consume(_create(client, VERTEX["model"]))
    _join_counts()

    (event,) = events
    _assert_counted(event, VERTEX)
    (call,) = _count_calls(VERTEX, seen)
    body = json.loads(call.content)
    body.pop("anthropic_version", None)  # the client's own version string
    assert body == VERTEX["count_tokens_request"]
    assert call.url.host == seen[0].url.host == VERTEX["host"]
    assert call.headers["authorization"] == seen[0].headers["authorization"] \
        == "Bearer ya29.test"
    # After the stream, which the caller got unchanged.
    assert seen.index(call) == len(seen) - 1
    monkeypatch.delenv(count_tokens.ENV_ENABLED)
    plain, _ = _vertex_client([])
    assert _consume(_create(plain, VERTEX["model"])) == chunks


def test_vertex_off_by_default(monkeypatch):
    seen: list = []
    client, events = _vertex_client(seen)
    _consume(_create(client, VERTEX["model"]))
    (event,) = events
    assert _count_calls(VERTEX, seen) == []
    assert event["usage_source"] == "estimated"


def test_flag_alone_counts_anthropic_only(monkeypatch):
    monkeypatch.setenv(count_tokens.ENV_ENABLED, "true")
    seen: list = []
    client, events = _vertex_client(seen)
    _consume(_create(client, VERTEX["model"]))
    _join_counts()
    (event,) = events
    assert _count_calls(VERTEX, seen) == []
    assert event["usage_source"] == "estimated"
    assert count_tokens.count_request("anthropic", "m", [], {}) is not None
    assert count_tokens.count_request("aws-bedrock", BEDROCK["model"], [], {}) is None
    monkeypatch.setenv(count_tokens.ENV_PROVIDERS, " Bedrock ")
    assert count_tokens.count_request("aws-bedrock", BEDROCK["model"], [], {}) is not None
    assert count_tokens.count_request("google-vertex-ai", "c@1", [], {}) is None
    assert count_tokens.count_request("anthropic", "m", [], {}) is None


def test_request_over_the_size_cap_is_not_counted(monkeypatch):
    _on(monkeypatch)
    monkeypatch.setenv(count_tokens.ENV_MAX_BODY_BYTES, "64")
    seen: list = []
    client, events = _vertex_client(seen)
    _consume(_create(client, VERTEX["model"]))
    _join_counts()
    (event,) = events
    assert _count_calls(VERTEX, seen) == []
    assert event["usage_source"] == "estimated"


def test_vertex_count_failure_keeps_the_estimate(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _vertex_client(seen, count_status=403)
    _consume(_create(client, VERTEX["model"]))
    _join_counts()
    (event,) = events
    assert len(_count_calls(VERTEX, seen)) == 1
    assert event["usage_source"] == "estimated"
    assert event["tokens_in"] != VERTEX["count_tokens_response"]["input_tokens"]


def test_instrument_counts_vertex_streams(monkeypatch):
    import prompt_shields

    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    client = anthropic.AnthropicVertex(
        project_id=VERTEX["project_id"], region=VERTEX["region"],
        access_token="ya29.test", max_retries=0,
        http_client=http.Client(transport=http.MockTransport(_handler(VERTEX, seen))))
    list(client.messages.create(
        model=VERTEX["model"], max_tokens=FIXTURE["max_tokens"],
        system=FIXTURE["system"], messages=FIXTURE["messages"], stream=True))
    _join_counts()
    (event,) = _events()
    _assert_counted(event, VERTEX)
    assert len(_count_calls(VERTEX, seen)) == 1


# --- Bedrock ---------------------------------------------------------------


def _assert_bedrock_count(call, stream_call):
    assert call.url.host == stream_call.url.host == BEDROCK["host"]
    body = json.loads(call.content)
    assert set(body) == {"input"}
    invoke = json.loads(base64.b64decode(body["input"]["invokeModel"]["body"]))
    assert invoke == BEDROCK["count_tokens_invoke_body"]


def test_bedrock_stream_is_counted_with_the_api_key(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _bedrock_client(seen)
    chunks = _consume(_create(client, BEDROCK["model"]))
    _join_counts()

    (event,) = events
    _assert_counted(event, BEDROCK)
    (call,) = _count_calls(BEDROCK, seen)
    _assert_bedrock_count(call, seen[0])
    assert call.headers["authorization"] == seen[0].headers["authorization"] \
        == "Bearer bedrock-api-key-test"
    assert seen.index(call) == len(seen) - 1
    monkeypatch.delenv(count_tokens.ENV_ENABLED)
    plain, _ = _bedrock_client([])
    assert _consume(_create(plain, BEDROCK["model"])) == chunks


def test_bedrock_count_is_sigv4_signed_for_the_call_region(monkeypatch):
    pytest.importorskip("boto3")
    _on(monkeypatch)
    seen: list = []
    client, events = _bedrock_client(seen, credentials={
        "aws_access_key": "AKIAPSTESTKEY", "aws_secret_key": "ps-test-secret",
        "aws_session_token": "ps-test-session"})
    _consume(_create(client, BEDROCK["model"]))
    _join_counts()
    (event,) = events
    _assert_counted(event, BEDROCK)
    (call,) = _count_calls(BEDROCK, seen)
    _assert_bedrock_count(call, seen[0])
    scope = f"/{BEDROCK['aws_region']}/bedrock/aws4_request"
    for request in (seen[0], call):
        auth = request.headers["authorization"]
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIAPSTESTKEY/")
        assert scope in auth
        assert request.headers["x-amz-security-token"] == "ps-test-session"


def test_bedrock_application_inference_profile_is_not_counted(monkeypatch):
    _on(monkeypatch)
    arn = "arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/a1b2c3"
    assert count_tokens.count_request(
        "aws-bedrock", arn, FIXTURE["messages"], {}) is None


def test_bedrock_count_failure_keeps_the_estimate(monkeypatch):
    _on(monkeypatch)
    seen: list = []
    client, events = _bedrock_client(seen, count_status=400)
    _consume(_create(client, BEDROCK["model"]))
    _join_counts()
    (event,) = events
    assert len(_count_calls(BEDROCK, seen)) == 1
    assert event["usage_source"] == "estimated"


def test_async_bedrock_counts_in_a_task(monkeypatch):
    pytest.importorskip("botocore")
    _on(monkeypatch)
    seen: list = []

    async def run():
        try:
            client = AsyncShieldsAnthropicBedrock(
                ps_api_key="ps-test", aws_region=BEDROCK["aws_region"],
                api_key="bedrock-api-key-test", max_retries=0,
                http_client=http.AsyncClient(transport=http.MockTransport(
                    _handler(BEDROCK, seen))))
        except TypeError:
            pytest.skip("this anthropic version takes no Bedrock API key")
        events: list[dict] = []
        client._telemetry.enqueue = events.append

        async def noop():
            return None

        client._telemetry.flush = noop
        stream = await client.chat.completions.create(
            model=BEDROCK["model"], messages=FIXTURE["messages"],
            max_tokens=FIXTURE["max_tokens"], system=FIXTURE["system"], stream=True)
        async for _ in stream:
            pass
        await asyncio.gather(*list(count_tokens._tasks))
        return events

    (event,) = asyncio.run(run())
    _assert_counted(event, BEDROCK)
    (call,) = _count_calls(BEDROCK, seen)
    _assert_bedrock_count(call, seen[0])


def test_instrument_counts_bedrock_streams(monkeypatch):
    import prompt_shields

    pytest.importorskip("botocore")
    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    try:
        client = anthropic.AnthropicBedrock(
            aws_region=BEDROCK["aws_region"], api_key="bedrock-api-key-test",
            max_retries=0,
            http_client=http.Client(transport=http.MockTransport(_handler(BEDROCK, seen))))
    except TypeError:
        pytest.skip("this anthropic version takes no Bedrock API key")
    list(client.messages.create(
        model=BEDROCK["model"], max_tokens=FIXTURE["max_tokens"],
        system=FIXTURE["system"], messages=FIXTURE["messages"], stream=True))
    _join_counts()
    (event,) = _events()
    _assert_counted(event, BEDROCK)
    (call,) = _count_calls(BEDROCK, seen)
    _assert_bedrock_count(call, seen[0])


# --- units -----------------------------------------------------------------


@pytest.mark.parametrize(("model", "foundation"), [
    ("anthropic.claude-sonnet-4-20250514-v1:0", "anthropic.claude-sonnet-4-20250514-v1:0"),
    ("eu.anthropic.claude-sonnet-4-20250514-v1:0", "anthropic.claude-sonnet-4-20250514-v1:0"),
    ("global.anthropic.claude-sonnet-4-5-20250929-v1:0",
     "anthropic.claude-sonnet-4-5-20250929-v1:0"),
    ("us-gov.anthropic.claude-3-5-sonnet-20240620-v1:0",
     "anthropic.claude-3-5-sonnet-20240620-v1:0"),
    (("arn:aws:bedrock:eu-west-1:123456789012:inference-profile/"
      "eu.anthropic.claude-sonnet-4-20250514-v1:0"), "anthropic.claude-sonnet-4-20250514-v1:0"),
    ("arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0",
     "anthropic.claude-3-haiku-20240307-v1:0"),
    ("arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/a1b2c3", None),
    ("meta.llama3-70b-instruct-v1:0", None),
    ("anthropic.claude/../../x", None),
])
def test_bedrock_foundation_model(model, foundation):
    assert count_tokens.bedrock_foundation_model(model) == foundation


def test_count_request_vendors(monkeypatch):
    kwargs = {"system": "s", "max_tokens": 5, "stream": True}
    _on(monkeypatch)
    assert count_tokens.count_request("google-vertex-ai", "claude-x@1", [], kwargs) == {
        "model": "claude-x@1", "messages": [], "system": "s"}
    assert count_tokens.count_request(
        "aws-bedrock", BEDROCK["model"], [], kwargs) == {
        "model": BEDROCK["model"], "messages": [], "system": "s", "max_tokens": 5}
    assert count_tokens.count_request(
        "aws-bedrock", BEDROCK["model"], [], {"max_tokens": None})["max_tokens"] == 1024
    for vendor in ("bedrock", "openai", "azure_openai"):
        assert count_tokens.count_request(vendor, BEDROCK["model"], [], kwargs) is None


def test_mantle_client_is_not_sent_a_bedrock_count():
    class BaseMantleClient:
        __module__ = "anthropic.lib.bedrock._mantle"

    assert count_tokens._is_bedrock_client(BaseMantleClient()) is False
