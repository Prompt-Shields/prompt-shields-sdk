"""Claude on Vertex AI and Bedrock (#388): HTTP cassettes.

Each file in `fixtures/claude_platforms/` is one HTTP exchange with a cloud
platform (the request the Anthropic SDK client sends, the platform's status,
headers and body: JSON, server-sent events, or the AWS event stream chunks of
Bedrock's InvokeModelWithResponseStream), plus the event Prompt Shields must
report for it. `scripts/record_claude_platforms.py` writes them from live
calls; a cassette with `_meta.recorded: false` was reconstructed from the
documented wire format and is waiting for a live recording.

Every cassette is replayed through the real client, sync and async, under
`instrument()`: the client must send the recorded request, and the event must
carry the recorded vendor, model, tokens, region and cost. A two-node
LangGraph graph whose chat model calls those clients reports one event per
node. No network, no cloud credentials.
"""

import asyncio
import base64
import binascii
import json
import struct
from pathlib import Path
from urllib.parse import unquote

import prompt_shields
import pytest

from .test_instrumentation import (  # noqa: F401
    MESSAGES,
    _events,
    _http,
    recording,
)

CASSETTE_DIR = Path(__file__).parent / "fixtures" / "claude_platforms"
CASSETTES = {p.stem: json.loads(p.read_text())
             for p in sorted(CASSETTE_DIR.glob("*.json"))}


def _anthropic():
    return pytest.importorskip("anthropic")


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


def _response_content(response: dict) -> dict:
    """httpx.Response keyword arguments for a cassette's response."""
    if "body" in response:
        return {"content": json.dumps(response["body"]).encode()}
    if "sse" in response:
        text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n"
                       for e in response["sse"])
        return {"content": text.encode()}
    return {"content": b"".join(_aws_event_frame(e)
                                for e in response["eventstream"])}


def replay(http, cassette: dict, seen: list):
    """A mock transport that checks each request against the cassette and
    answers with its recorded response."""
    recorded = cassette["request"]
    response = cassette["response"]

    def handle(request):
        seen.append(request)
        assert request.method == recorded["method"]
        assert request.url.host == recorded["host"]
        assert unquote(request.url.path) == recorded["path"]
        return http.Response(response["status"], headers=response["headers"],
                             **_response_content(response))

    return http.MockTransport(handle)


def client_for(anthropic, cassette: dict, transport, *, is_async: bool):
    http = _http(anthropic)
    spec = cassette["client"]
    client_cls = http.AsyncClient if is_async else http.Client
    if spec["platform"] == "vertex":
        cls = anthropic.AsyncAnthropicVertex if is_async else anthropic.AnthropicVertex
        return cls(project_id=spec["project_id"], region=spec["region"],
                   access_token="ya29.test",
                   http_client=client_cls(transport=transport))
    cls = anthropic.AsyncAnthropicBedrock if is_async else anthropic.AnthropicBedrock
    try:
        return cls(api_key="bedrock-api-key-test", aws_region=spec["aws_region"],
                   http_client=client_cls(transport=transport))
    except TypeError:
        pytest.skip("this anthropic version takes no Bedrock API key")


def _needs(cassette: dict) -> None:
    if "eventstream" in cassette["response"]:
        pytest.importorskip("botocore")


def _call(client, cassette: dict, *, is_async: bool):
    call = cassette["call"]
    kwargs = {"model": call["model"], "max_tokens": 1024, "messages": MESSAGES}
    if not is_async:
        if call["stream"]:
            return "".join(e.delta.text for e in client.messages.create(
                stream=True, **kwargs) if e.type == "content_block_delta")
        return client.messages.create(**kwargs).content[0].text

    async def run():
        if call["stream"]:
            stream = await client.messages.create(stream=True, **kwargs)
            return "".join([e.delta.text async for e in stream
                            if e.type == "content_block_delta"])
        reply = await client.messages.create(**kwargs)
        return reply.content[0].text

    return asyncio.run(run())


def _assert_event(event: dict, cassette: dict) -> None:
    expect = cassette["expect"]
    assert event["model"] == cassette["call"]["model"]
    assert bool(event.get("stream")) is cassette["call"]["stream"]
    for key, value in expect.items():
        if key in ("cost", "cost_derivation"):
            continue
        if value is None:
            assert event.get(key) is None, key
        else:
            assert event.get(key) == value, key
    assert not event.get("tokens_estimated")
    assert event["cost"] == pytest.approx(expect["cost"], abs=1e-9)
    assert event["cost_source"] == "pricing_table"
    assert "model_unpriced" not in event


def _text(cassette: dict) -> str:
    response = cassette["response"]
    if "body" in response:
        return response["body"]["content"][0]["text"]
    events = response.get("sse") or response["eventstream"]
    return "".join(e["delta"]["text"] for e in events
                   if e["type"] == "content_block_delta")


# --- the cassettes themselves ---------------------------------------------------


def test_cassettes_cover_both_platforms_streamed_and_not():
    shapes = {(c["client"]["platform"], c["call"]["stream"])
              for c in CASSETTES.values()}
    assert shapes == {("vertex", False), ("vertex", True),
                      ("bedrock", False), ("bedrock", True)}
    for name, cassette in CASSETTES.items():
        assert isinstance(cassette["_meta"]["recorded"], bool), name
        assert cassette["expect"]["cost"] > 0, name
        assert cassette["expect"]["cost_derivation"], name


# --- replay through the real clients ----------------------------------------------


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("name", sorted(CASSETTES))
def test_replay_under_instrument(recording, name, is_async):  # noqa: F811
    anthropic = _anthropic()
    cassette = CASSETTES[name]
    _needs(cassette)
    prompt_shields.instrument(ps_api_key="ps_key")
    seen: list = []
    transport = replay(_http(anthropic), cassette, seen)
    client = client_for(anthropic, cassette, transport, is_async=is_async)
    assert _call(client, cassette, is_async=is_async) == _text(cassette)
    assert len(seen) == 1
    (event,) = _events()
    _assert_event(event, cassette)


@pytest.mark.parametrize("name", sorted(CASSETTES))
def test_replay_through_the_factories(name):
    """`ShieldsAnthropicVertex` / `AsyncShieldsAnthropicBedrock` ...: the
    factory's client reports the same event (sync for non-streamed
    cassettes, async for streamed ones)."""
    anthropic = _anthropic()
    cassette = CASSETTES[name]
    _needs(cassette)
    from .test_cloud_platforms import _record

    http = _http(anthropic)
    spec = cassette["client"]
    is_async = cassette["call"]["stream"]
    transport = replay(http, cassette, [])
    client_cls = http.AsyncClient if is_async else http.Client
    kwargs = {"ps_api_key": "ps_key",
              "http_client": client_cls(transport=transport)}
    if spec["platform"] == "vertex":
        factory = (prompt_shields.AsyncShieldsAnthropicVertex if is_async
                   else prompt_shields.ShieldsAnthropicVertex)
        kwargs.update(project_id=spec["project_id"], region=spec["region"],
                      access_token="ya29.test")
    else:
        factory = (prompt_shields.AsyncShieldsAnthropicBedrock if is_async
                   else prompt_shields.ShieldsAnthropicBedrock)
        kwargs.update(api_key="bedrock-api-key-test", aws_region=spec["aws_region"])
    try:
        client = factory(**kwargs)
    except TypeError:
        pytest.skip("this anthropic version takes no Bedrock API key")
    sent = _record(client)
    call = {"model": cassette["call"]["model"], "messages": MESSAGES,
            "max_tokens": 1024}
    if is_async:
        async def run():
            stream = await client.chat.completions.create(stream=True, **call)
            async for _ in stream:
                pass
        asyncio.run(run())
    else:
        client.chat.completions.create(**call)
    (event,) = sent.events
    expect = cassette["expect"]
    assert event["vendor"] == expect["vendor"]
    assert (event["tokens_in"], event["tokens_out"]) == (
        expect["tokens_in"], expect["tokens_out"])
    assert event["region"] == expect["region"]
    assert event["cost"] == pytest.approx(expect["cost"], abs=1e-9)


# --- LangGraph over the platform clients ------------------------------------------


def test_langgraph_nodes_on_vertex_and_bedrock(recording):  # noqa: F811
    """A two-node graph whose chat model calls the Anthropic SDK's Vertex AI
    client (node "draft") and Bedrock client (node "review"), as
    `ChatAnthropicVertex` / `ChatAnthropic`-style wrappers do. `instrument()`
    captures each call with its platform fields and the LangChain handler
    adds the node: one event per node, never two."""
    anthropic = _anthropic()
    pytest.importorskip("langgraph")
    pytest.importorskip("langchain_core")
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langgraph.graph import END, START, StateGraph
    from prompt_shields.integrations.langchain import PromptShieldsCallbackHandler
    from typing_extensions import TypedDict

    vertex = CASSETTES["vertex_regional_message"]
    bedrock = CASSETTES["bedrock_eu_profile_cached_message"]
    http = _http(anthropic)
    clients = {
        "draft": client_for(anthropic, vertex, replay(http, vertex, []),
                            is_async=False),
        "review": client_for(anthropic, bedrock, replay(http, bedrock, []),
                             is_async=False),
    }

    class PlatformClaude(BaseChatModel):
        node: str
        model: str
        provider: str

        @property
        def _llm_type(self):
            return "anthropic-platform-chat"

        def _get_ls_params(self, stop=None, **kwargs):
            return {"ls_provider": self.provider, "ls_model_name": self.model,
                    "ls_model_type": "chat"}

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            reply = clients[self.node].messages.create(
                model=self.model, max_tokens=1024,
                messages=[{"role": "user", "content": str(messages[-1].content)}])
            usage = reply.usage
            message = AIMessage(content=reply.content[0].text, usage_metadata={
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "total_tokens": usage.input_tokens + usage.output_tokens})
            return ChatResult(generations=[ChatGeneration(message=message)])

    models = {
        "draft": PlatformClaude(node="draft", model=vertex["call"]["model"],
                                provider="google_vertexai"),
        "review": PlatformClaude(node="review", model=bedrock["call"]["model"],
                                 provider="amazon_bedrock"),
    }

    class State(TypedDict):
        text: str

    graph = StateGraph(State)
    for node, model in models.items():
        graph.add_node(node, lambda state, m=model: {"text": m.invoke(state["text"]).content})
    graph.add_edge(START, "draft")
    graph.add_edge("draft", "review")
    graph.add_edge("review", END)

    prompt_shields.instrument(ps_api_key="ps_key")
    graph.compile().invoke(
        {"text": "hi"}, config={"callbacks": [PromptShieldsCallbackHandler()]})
    events = _events()
    assert len(events) == 2
    by_node = {e["tags"]["langgraph_node"]: e for e in events}
    assert set(by_node) == {"draft", "review"}
    for node, cassette in (("draft", vertex), ("review", bedrock)):
        event = by_node[node]
        assert event["framework"] == "langchain"
        _assert_event(event, cassette)
