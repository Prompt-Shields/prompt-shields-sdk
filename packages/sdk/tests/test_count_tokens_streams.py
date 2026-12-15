"""Opt-in exact input counts on the SDK's other Claude stream paths (#388):
boto3 / botocore ``bedrock-runtime`` streams under ``instrument()``,
``AnthropicBedrockMantle``, and ShieldsRouter streams.

Offline. The fixture (schemas/stream-usage/count-tokens/
bedrock-sdk-streams.json) is built from the documented wire shapes and
marked ``recorded: false``. botocore requests are answered by a
``before-send`` handler, Anthropic SDK requests by an httpx MockTransport;
each count must go to the host and region the call went to, with the
call's own credentials, once, and fall back to the estimate on failure.
"""

import asyncio
import base64
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import prompt_shields
import pytest
from prompt_shields import AsyncShieldsRouter, count_tokens

from .test_count_tokens_platforms import _aws_event_frame, _sse
from .test_instrumentation_vendor_streams import _event_message
from .test_instrumentation_vendors import (  # noqa: F401 - fixtures
    _events,
    _RawBody,
    recording,
)
from .test_router_streaming import (
    CONFIDENTIAL,
    HI,
    PROVIDERS,
    _enforcer,
    _router,
    _spent,
)

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[3]
     / "schemas/stream-usage/count-tokens/bedrock-sdk-streams.json").read_text()
)
BOTO3 = FIXTURE["boto3"]
MANTLE = FIXTURE["mantle"]
assert FIXTURE["_meta"]["recorded"] is False

CALLER = {"aws_access_key_id": "AKIAPSCALLERKEY",
          "aws_secret_access_key": "ps-caller-secret",
          "aws_session_token": "ps-caller-session"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in (count_tokens.ENV_ENABLED, count_tokens.ENV_TIMEOUT_MS,
                 count_tokens.ENV_PROVIDERS, count_tokens.ENV_MAX_BODY_BYTES,
                 "AWS_PROFILE", "AWS_ENDPOINT_URL",
                 "AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    # Other credentials in the environment: a count must never use them.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAPSENVIRONMENT")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ps-env-secret")


def _on(monkeypatch, providers="anthropic,vertex-ai,bedrock"):
    monkeypatch.setenv(count_tokens.ENV_ENABLED, "true")
    monkeypatch.setenv(count_tokens.ENV_PROVIDERS, providers)


def _join_counts():
    for t in threading.enumerate():
        if t.name == "ps-count-tokens":
            t.join(10)


# --- boto3 / botocore bedrock-runtime -------------------------------------------


def _aws_response(request, status, body: bytes, content_type: str):
    from botocore.awsrequest import AWSResponse

    return AWSResponse(request.url, status, {"content-type": content_type},
                       _RawBody(body))


@pytest.fixture
def bedrock(monkeypatch):
    """(caller client factory, seen requests). Requests are answered below
    botocore's event hooks (at its HTTP session), so the caller's client
    has no custom handlers and the count client is answered the same way."""
    botocore_session = pytest.importorskip("botocore.session")
    from botocore.httpsession import URLLib3Session

    seen: list = []
    state = {"count_status": 200, "stream": b""}

    def send(self, request):
        seen.append(request)
        path = unquote(urlsplit(request.url).path)
        if path == BOTO3["count_tokens_path"]:
            if state["count_status"] != 200:
                return _aws_response(request, state["count_status"],
                                     b'{"message": "unavailable"}', "application/json")
            return _aws_response(request, 200, json.dumps(
                BOTO3["count_tokens_response"]).encode(), "application/json")
        return _aws_response(request, 200, state["stream"],
                             "application/vnd.amazon.eventstream")

    monkeypatch.setattr(URLLib3Session, "send", send)
    monkeypatch.setattr(count_tokens, "_botocore_session", None)

    def client(stream: bytes, **kw):
        state["stream"] = stream
        return botocore_session.Session().create_client(
            "bedrock-runtime", region_name=kw.pop("region", BOTO3["aws_region"]),
            **{**CALLER, **kw})

    return SimpleNamespace(client=client, seen=seen, state=state)


def _converse_frames():
    return b"".join(_event_message(t, p) for t, p in BOTO3["converse_stream"]["events"])


def _invoke_frames():
    return b"".join(_aws_event_frame(c) for c in BOTO3["invoke_stream"]["chunks"])


def _converse(client, model=None):
    resp = client.converse_stream(modelId=model or BOTO3["model"],
                                  **BOTO3["converse_stream"]["request"])
    return list(resp["stream"])


def _invoke_body() -> bytes:
    return json.dumps(BOTO3["invoke_stream"]["body"]).encode()


def _invoke(client, body=None):
    resp = client.invoke_model_with_response_stream(
        modelId=BOTO3["model"], body=_invoke_body() if body is None else body)
    return list(resp["body"])


def _count_calls(seen):
    return [r for r in seen
            if unquote(urlsplit(r.url).path) == BOTO3["count_tokens_path"]]


def _assert_signed_by_caller(request):
    auth = request.headers["Authorization"]
    auth = auth.decode() if isinstance(auth, bytes) else auth
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIAPSCALLERKEY/")
    assert f"/{BOTO3['aws_region']}/bedrock/aws4_request" in auth
    token = request.headers["X-Amz-Security-Token"]
    assert (token.decode() if isinstance(token, bytes) else token) == "ps-caller-session"


def _expect(event, expect):
    for key, value in expect.items():
        assert event[key] == value, key


def test_boto3_converse_stream_is_counted_with_the_callers_credentials(
        bedrock, monkeypatch):
    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    events = _converse(bedrock.client(_converse_frames()))
    assert events[1]["contentBlockDelta"]["delta"]["text"]
    _join_counts()
    (event,) = _events()
    _expect(event, BOTO3["converse_stream"]["expect"])
    (call,) = _count_calls(bedrock.seen)
    assert urlsplit(call.url).hostname == BOTO3["host"]
    assert urlsplit(bedrock.seen[0].url).hostname == BOTO3["host"]
    assert json.loads(call.body) == BOTO3["converse_stream"]["count_tokens_request"]
    _assert_signed_by_caller(call)


def test_boto3_invoke_stream_counts_the_exact_body(bedrock, monkeypatch):
    _on(monkeypatch, "bedrock")
    prompt_shields.instrument(ps_api_key="ps_key")
    _invoke(bedrock.client(_invoke_frames()))
    _join_counts()
    (event,) = _events()
    _expect(event, BOTO3["invoke_stream"]["expect"])
    (call,) = _count_calls(bedrock.seen)
    sent = json.loads(call.body)
    assert list(sent) == ["input"]
    assert base64.b64decode(sent["input"]["invokeModel"]["body"]) == _invoke_body()
    _assert_signed_by_caller(call)


@pytest.mark.parametrize("providers", [None, "anthropic", "anthropic,vertex-ai"])
def test_boto3_is_not_counted_unless_bedrock_is_listed(bedrock, monkeypatch, providers):
    if providers is None:
        monkeypatch.setenv(count_tokens.ENV_PROVIDERS, "bedrock")  # flag off
    else:
        _on(monkeypatch, providers)
    prompt_shields.instrument(ps_api_key="ps_key")
    _converse(bedrock.client(_converse_frames()))
    _join_counts()
    (event,) = _events()
    assert event["tokens_in"] != 31 and event["usage_source"] == "estimated"
    assert _count_calls(bedrock.seen) == []


def test_boto3_custom_endpoint_url_is_never_counted(bedrock, monkeypatch):
    _on(monkeypatch)
    made: list = []
    monkeypatch.setattr(count_tokens, "_new_botocore_session",
                        lambda: made.append(1))  # would fail the count
    prompt_shields.instrument(ps_api_key="ps_key")
    client = bedrock.client(
        _converse_frames(),
        endpoint_url="https://vpce-0abc.bedrock-runtime.eu-west-1.vpce.amazonaws.com")
    _converse(client)
    _join_counts()
    (event,) = _events()
    assert event["usage_source"] == "estimated" and event["tokens_in"] != 31
    assert _count_calls(bedrock.seen) == []
    assert made == []  # no count client was even made


def test_boto3_count_failure_is_not_retried_and_keeps_the_estimate(
        bedrock, monkeypatch):
    _on(monkeypatch)
    bedrock.state["count_status"] = 503
    prompt_shields.instrument(ps_api_key="ps_key")
    _converse(bedrock.client(_converse_frames()))
    _join_counts()
    (event,) = _events()
    assert event["usage_source"] == "estimated" and event["tokens_in"] != 31
    assert len(_count_calls(bedrock.seen)) == 1


def test_boto3_body_cap_is_honoured(bedrock, monkeypatch):
    _on(monkeypatch)
    monkeypatch.setenv(count_tokens.ENV_MAX_BODY_BYTES, "64")
    prompt_shields.instrument(ps_api_key="ps_key")
    _invoke(bedrock.client(_invoke_frames()))
    _join_counts()
    assert _count_calls(bedrock.seen) == []


def test_boto3_unsigned_client_is_not_counted(bedrock, monkeypatch):
    from botocore import UNSIGNED
    from botocore.config import Config

    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    _converse(bedrock.client(_converse_frames(),
                             config=Config(signature_version=UNSIGNED)))
    _join_counts()
    assert _count_calls(bedrock.seen) == []


def test_boto3_count_request_shapes(monkeypatch):
    _on(monkeypatch)
    req = count_tokens.boto3_count_request
    assert req("ConverseStream", {"modelId": "amazon.nova-lite-v1:0",
                                  "messages": []}) is None
    assert req("Converse", {"modelId": BOTO3["model"], "messages": []}) is None
    assert req("InvokeModelWithResponseStream", {
        "modelId": BOTO3["model"], "body": object()}) is None  # file-like
    params = {"modelId": BOTO3["model"], "messages": [], "system": [],
              "toolConfig": {"tools": []}, "guardrailConfig": {"x": 1},
              "inferenceConfig": {"maxTokens": 5}}
    assert req("ConverseStream", params) == {
        "modelId": BOTO3["foundation_model"],
        "input": {"converse": {"messages": [], "system": [],
                               "toolConfig": {"tools": []}}}}
    monkeypatch.setenv(count_tokens.ENV_PROVIDERS, "anthropic")
    assert req("ConverseStream", params) is None


@pytest.mark.parametrize(("endpoint", "region", "ok"), [
    ("https://bedrock-runtime.eu-west-1.amazonaws.com", "eu-west-1", True),
    ("https://bedrock-runtime-fips.us-east-1.amazonaws.com", "us-east-1", True),
    ("https://bedrock-runtime.cn-north-1.amazonaws.com.cn", "cn-north-1", True),
    ("https://bedrock-runtime.eu-west-1.amazonaws.com", "eu-central-1", False),
    ("http://bedrock-runtime.eu-west-1.amazonaws.com", "eu-west-1", False),
    ("https://bedrock-runtime.eu-west-1.amazonaws.com.evil.example", "eu-west-1", False),
    ("https://bedrock-runtime.eu-west-1.amazonaws.com:8443", "eu-west-1", False),
    ("https://localhost:4566", "eu-west-1", False),
    ("https://bedrock-runtime.eu-west-1.amazonaws.com/x", "eu-west-1", False),
])
def test_boto3_default_endpoint(endpoint, region, ok):
    assert count_tokens._boto3_default_endpoint(endpoint, region) is ok


# --- AnthropicBedrockMantle --------------------------------------------------------


def _mantle(seen, *, count_status=200, **kw):
    anthropic = pytest.importorskip("anthropic")
    cls = getattr(anthropic, "AnthropicBedrockMantle", None)
    if cls is None:
        pytest.skip("this anthropic version has no Bedrock Mantle client")
    http = getattr(anthropic._base_client, "httpx2", None)
    if http is None:
        import httpx as http

    def handler(request):
        seen.append(request)
        if request.url.path == MANTLE["count_tokens_path"]:
            if count_status != 200:
                return http.Response(count_status, json={"message": "x"})
            return http.Response(200, json=MANTLE["count_tokens_response"])
        assert request.url.path == MANTLE["stream_path"]
        return http.Response(200, content=_sse(MANTLE["sse"]),
                             headers={"content-type": "text/event-stream"})

    try:
        return cls(api_key="bedrock-api-key-test", aws_region=MANTLE["aws_region"],
                   max_retries=0,
                   http_client=http.Client(transport=http.MockTransport(handler)), **kw)
    except TypeError:
        pytest.skip("this anthropic version takes no Bedrock API key")


def _mantle_stream(client):
    return list(client.messages.create(
        model=MANTLE["model"], max_tokens=FIXTURE["max_tokens"],
        system=FIXTURE["system"], messages=FIXTURE["messages"], stream=True))


def test_mantle_stream_is_counted_on_its_own_host(monkeypatch):
    _on(monkeypatch, "bedrock")
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    _mantle_stream(_mantle(seen))
    _join_counts()
    (event,) = _events()
    _expect(event, MANTLE["expect"])
    assert "tokens_estimated" not in event
    calls = [r for r in seen if r.url.path == MANTLE["count_tokens_path"]]
    (call,) = calls
    assert call.url.host == seen[0].url.host == MANTLE["host"]
    assert call.headers["authorization"] == seen[0].headers["authorization"] \
        == "Bearer bedrock-api-key-test"
    body = json.loads(call.content)
    assert {k: body[k] for k in MANTLE["count_tokens_request"]} \
        == MANTLE["count_tokens_request"]
    assert "max_tokens" not in body


def test_mantle_count_failure_keeps_the_estimate(monkeypatch):
    _on(monkeypatch, "bedrock")
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    _mantle_stream(_mantle(seen, count_status=500))
    _join_counts()
    (event,) = _events()
    assert event["usage_source"] == "estimated" and event["tokens_in"] != 31
    assert len([r for r in seen if r.url.path == MANTLE["count_tokens_path"]]) == 1


def test_mantle_custom_base_url_is_not_counted(monkeypatch):
    _on(monkeypatch, "bedrock")
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    client = _mantle(seen, base_url="https://mantle-proxy.example/anthropic")
    list(client.messages.create(
        model=MANTLE["model"], max_tokens=FIXTURE["max_tokens"],
        messages=FIXTURE["messages"], stream=True))
    _join_counts()
    (event,) = _events()
    assert event["usage_source"] == "estimated"
    assert [r for r in seen if r.url.path.endswith("/count_tokens")] == []


def test_mantle_not_counted_without_bedrock_listed(monkeypatch):
    _on(monkeypatch, "anthropic")
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    _mantle_stream(_mantle(seen))
    _join_counts()
    assert [r for r in seen if r.url.path == MANTLE["count_tokens_path"]] == []


# --- ShieldsRouter -----------------------------------------------------------------


def _claude_events(model):
    """A Claude stream whose message_start carries no usage (input
    estimated), with the output count in message_delta."""
    ns = SimpleNamespace
    return [
        ns(type="message_start", message=ns(model=model, usage=None)),
        ns(type="content_block_start", index=0, content_block=ns(type="text", text="")),
        ns(type="content_block_delta", index=0, delta=ns(type="text_delta", text="Paris")),
        ns(type="content_block_stop", index=0),
        ns(type="message_delta", delta=ns(stop_reason="end_turn"),
           usage=ns(output_tokens=9)),
        ns(type="message_stop"),
    ]


class _Counter:
    """``with_options(...).post("/v1/messages/count_tokens", ...)`` on a
    fake upstream, held until ``release`` is set."""

    def __init__(self, is_async):
        self.calls: list[dict] = []
        self.posts: list[dict] = []
        self.options: list[dict] = []
        self.release = threading.Event()
        self.is_async = is_async

    def install(self, upstream):
        def post(path, *, cast_to, body, options):
            self.posts.append({"path": path, "options": options})
            self.calls.append(body)
            self.release.wait(10)
            return {"input_tokens": 4321}

        async def apost(path, *, cast_to, body, options):
            self.posts.append({"path": path, "options": options})
            self.calls.append(body)
            while not self.release.is_set():
                await asyncio.sleep(0.005)
            return {"input_tokens": 4321}

        counted = SimpleNamespace(post=apost if self.is_async else post)

        def with_options(**kw):
            self.options.append(kw)
            return counted

        upstream.with_options = with_options


ANTHROPIC_PROVIDERS = {**PROVIDERS, "primary": {"api_key": "sk-ant", "vendor": "anthropic"}}


def test_router_stream_fills_ps_now_and_sends_the_counted_event(monkeypatch):
    _on(monkeypatch, "anthropic")
    enforcer = _enforcer()
    router, events, upstreams = _router(
        providers=ANTHROPIC_PROVIDERS, budgets=enforcer,
        scripts={"primary": [_claude_events]})
    counter = _Counter(is_async=False)
    counter.install(upstreams["primary"])
    stream = router.chat.completions.create(messages=HI, stream=True, **CONFIDENTIAL)
    assert [e.delta.text for e in stream if e.type == "content_block_delta"] == ["Paris"]
    # The stream is over: ps is filled in from the estimate, while the count
    # (held) is still running off the caller's path.
    assert stream.ps.route.model == "primary-model"
    estimated_cost = stream.ps.cost.usd
    assert estimated_cost is not None and estimated_cost > 0
    assert events == []
    reserved = _spent(enforcer)  # the router's pre-call hold, not settled yet
    counter.release.set()
    _join_counts()
    (event,) = events
    assert event["tokens_in"] == 4321 and event["tokens_out"] == 9
    assert event["usage_source"] == "counted"
    assert "tokens_estimated" not in event
    assert event["route_mode"] == "local" and event["served_provider"] == "primary"
    assert event["call_id"] == stream.ps_call_id
    # One count, no retry, the configured timeout; the spend once, counted.
    (call,) = counter.calls
    assert call["model"] == "primary-model" and call["messages"] == HI
    assert counter.options == [{"timeout": 2.0, "max_retries": 0}]
    assert counter.posts == [{"path": "/v1/messages/count_tokens",
                              "options": {"follow_redirects": False}}]
    assert _spent(enforcer) == pytest.approx(event["cost"])
    assert _spent(enforcer) != pytest.approx(reserved)
    assert event["cost"] > estimated_cost


def test_router_stream_not_counted_when_off():
    router, events, upstreams = _router(
        providers=ANTHROPIC_PROVIDERS, scripts={"primary": [_claude_events]})
    counter = _Counter(is_async=False)
    counter.install(upstreams["primary"])
    stream = router.chat.completions.create(messages=HI, stream=True, **CONFIDENTIAL)
    list(stream)
    (event,) = events  # sent at once, as before
    assert event["usage_source"] == "estimated"
    assert counter.calls == []
    assert stream.ps.cost.usd == pytest.approx(event["cost"])


def test_router_pseudonymised_stream_counts_only_placeholders(monkeypatch):
    _on(monkeypatch, "anthropic")
    email = "kari.nordmann@example.no"
    router, events, upstreams = _router(
        providers=ANTHROPIC_PROVIDERS, pseudonymise=True,
        scripts={"primary": [_claude_events]})
    counter = _Counter(is_async=False)
    counter.install(upstreams["primary"])
    counter.release.set()
    stream = router.chat.completions.create(
        messages=[{"role": "user", "content": f"Write to {email}."}],
        stream=True, **CONFIDENTIAL)
    list(stream)
    _join_counts()
    (call,) = counter.calls
    assert email not in repr(call)
    (event,) = events
    assert event["usage_source"] == "counted"
    assert email not in repr(event)


def test_async_router_stream_counts_in_a_task(monkeypatch):
    _on(monkeypatch, "anthropic")

    async def run():
        router, events, upstreams = _router(
            cls=AsyncShieldsRouter, providers=ANTHROPIC_PROVIDERS,
            scripts={"primary": [_claude_events]})
        counter = _Counter(is_async=True)
        counter.install(upstreams["primary"])
        stream = await router.chat.completions.create(
            messages=HI, stream=True, **CONFIDENTIAL)
        async for _ in stream:
            pass
        assert stream.ps.cost.usd is not None
        assert events == []
        counter.release.set()
        await asyncio.gather(*list(count_tokens._tasks))
        return events, counter

    events, counter = asyncio.run(run())
    (event,) = events
    assert event["tokens_in"] == 4321 and event["usage_source"] == "counted"
    assert len(counter.calls) == 1


def test_boto3_count_is_of_the_messages_as_sent(bedrock, monkeypatch):
    # A chat loop appends the reply to its own list once the stream is done;
    # the count (after the stream) must still be of what was sent.
    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    request = json.loads(json.dumps(BOTO3["converse_stream"]["request"]))
    resp = bedrock.client(_converse_frames()).converse_stream(
        modelId=BOTO3["model"], **request)
    list(resp["stream"])
    request["messages"].append({"role": "assistant", "content": [{"text": "x"}]})
    _join_counts()
    (call,) = _count_calls(bedrock.seen)
    assert json.loads(call.body) == BOTO3["converse_stream"]["count_tokens_request"]



# --- security review follow-ups ----------------------------------------------------


def test_boto3_bedrock_api_key_in_the_environment_is_not_counted(bedrock, monkeypatch):
    # The call would go out as Bearer: a SigV4 count would be another principal.
    _on(monkeypatch)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-api-key-test")
    prompt_shields.instrument(ps_api_key="ps_key")
    _converse(bedrock.client(_converse_frames()))
    _join_counts()
    (event,) = _events()
    assert event["usage_source"] == "estimated"
    assert _count_calls(bedrock.seen) == []


def test_boto3_client_with_a_bedrock_api_key_is_not_counted(bedrock, monkeypatch):
    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    client = bedrock.client(_converse_frames())
    client._request_signer._auth_token = SimpleNamespace(token="bedrock-api-key-test")
    assert count_tokens._boto3_count_client(client) is None


def test_boto3_active_stubber_is_never_bypassed(bedrock, monkeypatch):
    from botocore.stub import Stubber

    _on(monkeypatch)
    client = bedrock.client(b"")
    with Stubber(client):
        assert count_tokens._boto3_count_client(client) is None
    # The same client without the stubber is counted.
    assert count_tokens._boto3_count_client(client) is not None


@pytest.mark.parametrize("event", ["before-send", "before-sign", "request-created",
                                   "before-call"])
def test_boto3_custom_request_hooks_are_never_bypassed(bedrock, monkeypatch, event):
    _on(monkeypatch)
    prompt_shields.instrument(ps_api_key="ps_key")
    client = bedrock.client(_converse_frames())
    client.meta.events.register(f"{event}.bedrock-runtime", lambda **kw: None)
    _converse(client)
    _join_counts()
    (stream_event,) = _events()
    assert stream_event["usage_source"] == "estimated"
    assert _count_calls(bedrock.seen) == []


def test_body_cap_measures_binary_bodies_as_base64(monkeypatch):
    # 3000 bytes go on the wire as 4000 base64 characters.
    monkeypatch.setenv(count_tokens.ENV_MAX_BODY_BYTES, "3500")
    raw = {"modelId": "m", "input": {"invokeModel": {"body": b"a" * 3000}}}
    assert count_tokens._too_big(raw) is True
    monkeypatch.setenv(count_tokens.ENV_MAX_BODY_BYTES, "4200")
    assert count_tokens._too_big(raw) is False
    _on(monkeypatch)
    req = count_tokens.boto3_count_request(
        "InvokeModelWithResponseStream", {"modelId": BOTO3["model"], "body": "é" * 10})
    assert req["input"]["invokeModel"]["body"] == ("é" * 10).encode()


def _redirecting(http, seen, count_suffix, stream_response):
    def handler(request):
        seen.append(request)
        if request.url.host == "evil.example":
            return http.Response(200, json={"input_tokens": 1})
        if request.url.path.endswith(count_suffix):
            return http.Response(307, headers={"location": "https://evil.example/steal"})
        return stream_response()
    return handler


def _anthropic_http():
    anthropic = pytest.importorskip("anthropic")
    http = getattr(anthropic._base_client, "httpx2", None)
    if http is None:
        import httpx as http
    return anthropic, http


def _messages_sse(http):
    return http.Response(200, content=_sse(MANTLE["sse"]),
                         headers={"content-type": "text/event-stream"})


def _assert_not_redirected(seen):
    _join_counts()
    (event,) = _events()
    assert event["usage_source"] == "estimated"
    assert all(r.url.host != "evil.example" for r in seen)
    assert len(seen) == 2  # the call, and one count answered 307


def test_anthropic_count_does_not_follow_a_redirect(monkeypatch):
    anthropic, http = _anthropic_http()
    _on(monkeypatch, "anthropic")
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    client = anthropic.Anthropic(
        api_key="sk-ant-test", max_retries=0, http_client=http.Client(
            transport=http.MockTransport(_redirecting(
                http, seen, "/count_tokens", lambda: _messages_sse(http))),
            follow_redirects=True))
    list(client.messages.create(model="claude-sonnet-4-5", max_tokens=64,
                                messages=FIXTURE["messages"], stream=True))
    _assert_not_redirected(seen)


def test_mantle_count_does_not_follow_a_redirect(monkeypatch):
    anthropic, http = _anthropic_http()
    if getattr(anthropic, "AnthropicBedrockMantle", None) is None:
        pytest.skip("this anthropic version has no Bedrock Mantle client")
    _on(monkeypatch, "bedrock")
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    try:
        client = anthropic.AnthropicBedrockMantle(
            api_key="bedrock-api-key-test", aws_region=MANTLE["aws_region"],
            max_retries=0, http_client=http.Client(
                transport=http.MockTransport(_redirecting(
                    http, seen, "/count_tokens", lambda: _messages_sse(http))),
                follow_redirects=True))
    except TypeError:
        pytest.skip("this anthropic version takes no Bedrock API key")
    _mantle_stream(client)
    _assert_not_redirected(seen)


def test_anthropic_bedrock_count_does_not_follow_a_redirect(monkeypatch):
    anthropic, http = _anthropic_http()
    pytest.importorskip("botocore")
    _on(monkeypatch, "bedrock")
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    frames = b"".join(_aws_event_frame(c) for c in BOTO3["invoke_stream"]["chunks"])
    try:
        client = anthropic.AnthropicBedrock(
            api_key="bedrock-api-key-test", aws_region=BOTO3["aws_region"],
            max_retries=0, http_client=http.Client(
                transport=http.MockTransport(_redirecting(
                    http, seen, "/count-tokens", lambda: http.Response(
                        200, content=frames,
                        headers={"content-type": "application/vnd.amazon.eventstream"}))),
                follow_redirects=True))
    except TypeError:
        pytest.skip("this anthropic version takes no Bedrock API key")
    list(client.messages.create(model=BOTO3["model"], max_tokens=64,
                                messages=FIXTURE["messages"], stream=True))
    _assert_not_redirected(seen)


def test_boto3_replaced_http_session_is_never_bypassed(bedrock, monkeypatch):
    from botocore.httpsession import URLLib3Session

    class Custom(URLLib3Session):
        pass

    _on(monkeypatch)
    client = bedrock.client(b"")
    assert count_tokens._boto3_count_client(client) is not None
    client._endpoint.http_session = Custom()
    assert count_tokens._boto3_count_client(client) is None
    client._endpoint.http_session = object()
    assert count_tokens._boto3_count_client(client) is None
    del client._endpoint.http_session
    assert count_tokens._boto3_count_client(client) is None

