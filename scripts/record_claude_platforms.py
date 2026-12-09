#!/usr/bin/env python3
"""Record the Claude on Vertex AI / Bedrock HTTP cassettes (#388).

Makes the calls described by each cassette in
packages/sdk/tests/fixtures/claude_platforms/ against the live platform and
rewrites the cassette with what came back: the request line, the response
status, an allow-list of response headers, and the body (JSON, server-sent
events, or the decoded AWS event stream chunks). `_meta.recorded` becomes
true. The `expect` block keeps its cost; the tokens are taken from the
recorded usage, so check the cost (and its derivation) by hand against the
platform's price page before committing.

Live calls cost money and need credentials:
  Vertex AI: Google ADC (`gcloud auth application-default login`) and
             PS_RECORD_VERTEX_PROJECT (written to the cassette as
             "ps-test-project"); or a token in PS_RECORD_VERTEX_ACCESS_TOKEN
             (`gcloud auth print-access-token`).
  Bedrock:   AWS credentials (or AWS_BEARER_TOKEN_BEDROCK) with model access.

  pip install 'anthropic[vertex,bedrock]' botocore
  python scripts/record_claude_platforms.py [cassette-name ...]
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from urllib.parse import unquote

CASSETTE_DIR = (Path(__file__).resolve().parents[1] / "packages" / "sdk"
                / "tests" / "fixtures" / "claude_platforms")
TEST_PROJECT = "ps-test-project"
KEEP_HEADERS = ("content-type", "x-amzn-requestid", "x-amzn-bedrock-content-type",
                "x-amzn-bedrock-invocation-latency",
                "x-amzn-bedrock-input-token-count",
                "x-amzn-bedrock-output-token-count",
                "x-amzn-bedrock-cache-read-input-token-count",
                "x-amzn-bedrock-cache-write-input-token-count")
PROMPT = [{"role": "user", "content": "Reply with one short sentence."}]


def _http():
    """The httpx-compatible module the installed Anthropic SDK uses (newer
    builds use httpx2)."""
    import anthropic
    import httpx

    return getattr(anthropic._base_client, "httpx2", None) or httpx


def recording_transport(inner=None):
    """A transport that keeps each (request, response, body) it passes on."""
    http = _http()

    class RecordingTransport(http.BaseTransport):
        def __init__(self):
            self.inner = inner or http.HTTPTransport()
            self.exchanges = []

        def handle_request(self, request):
            response = self.inner.handle_request(request)
            body = response.read()
            self.exchanges.append((request, response, body))
            return http.Response(response.status_code, headers=response.headers,
                                 content=body, request=request)

    return RecordingTransport()


def _event_stream_chunks(body: bytes) -> list[dict]:
    from botocore.eventstream import EventStreamBuffer

    buffer = EventStreamBuffer()
    buffer.add_data(body)
    chunks = []
    for message in buffer:
        payload = json.loads(message.payload)
        if "bytes" in payload:
            chunks.append(json.loads(base64.b64decode(payload["bytes"])))
    return chunks


def _sse_events(body: bytes) -> list[dict]:
    return [json.loads(line[5:]) for line in body.decode().splitlines()
            if line.startswith("data:")]


def _client(cassette: dict, transport):
    import anthropic

    spec = cassette["client"]
    http = _http().Client(transport=transport, timeout=120)
    if spec["platform"] == "vertex":
        return anthropic.AnthropicVertex(
            project_id=os.environ["PS_RECORD_VERTEX_PROJECT"],
            region=spec["region"], http_client=http,
            access_token=os.environ.get("PS_RECORD_VERTEX_ACCESS_TOKEN"))
    return anthropic.AnthropicBedrock(aws_region=spec["aws_region"],
                                      http_client=http)


def _redact(text: str) -> str:
    project = os.environ.get("PS_RECORD_VERTEX_PROJECT")
    return text.replace(project, TEST_PROJECT) if project else text


def _usage_tokens(usage: dict) -> dict:
    read = usage.get("cache_read_input_tokens") or 0
    write = usage.get("cache_creation_input_tokens") or 0
    out = {"tokens_in": usage["input_tokens"] + read + write,
           "tokens_out": usage["output_tokens"]}
    if read:
        out["tokens_cached"] = read
    if write:
        out["tokens_cache_write"] = write
    return out


def record(name: str, inner=None) -> None:
    """Re-record cassette `name` (`inner`: the transport to call through,
    the network by default)."""
    path = CASSETTE_DIR / f"{name}.json"
    cassette = json.loads(path.read_text())
    transport = recording_transport(inner)
    client = _client(cassette, transport)
    call = cassette["call"]
    kwargs = {"model": call["model"], "max_tokens": 256, "messages": PROMPT}
    if call["stream"]:
        for _ in client.messages.create(stream=True, **kwargs):
            pass
    else:
        client.messages.create(**kwargs)
    request, response, body = transport.exchanges[-1]
    recorded = {"status": response.status_code,
                "headers": {k: response.headers[k] for k in KEEP_HEADERS
                            if k in response.headers}}
    content_type = response.headers.get("content-type", "")
    if "eventstream" in content_type:
        recorded["eventstream"] = _event_stream_chunks(body)
        events = recorded["eventstream"]
    elif "event-stream" in content_type:
        recorded["sse"] = _sse_events(body)
        events = recorded["sse"]
    else:
        recorded["body"] = json.loads(body)
        events = None
    if events is None:
        usage = dict(recorded["body"]["usage"])
    else:
        usage = dict(next(e for e in events if e["type"] == "message_start")
                     ["message"]["usage"])
        for e in events:
            if e["type"] == "message_delta":
                usage.update({k: v for k, v in (e.get("usage") or {}).items()
                              if isinstance(v, int)})
    cassette["request"] = {"method": request.method, "host": request.url.host,
                           "path": _redact(unquote(request.url.path))}
    cassette["response"] = json.loads(_redact(json.dumps(recorded)))
    expect = cassette["expect"]
    for key in ("tokens_in", "tokens_out", "tokens_cached", "tokens_cache_write"):
        expect.pop(key, None)
    expect.update(_usage_tokens(usage))
    expect["served_model"] = (recorded.get("body") or events[0]["message"])["model"]
    cassette["_meta"] = {"recorded": True,
                         "note": "Recorded from a live call by "
                                 "scripts/record_claude_platforms.py; check "
                                 "expect.cost against the price page.",
                         "client": cassette["_meta"].get("client")}
    path.write_text(json.dumps(cassette, indent=2) + "\n")
    print(f"{name}: {expect}")


def main(argv: list[str]) -> int:
    names = argv or sorted(p.stem for p in CASSETTE_DIR.glob("*.json"))
    for name in names:
        record(name)
    print("Re-check each expect.cost, then run "
          "pytest packages/sdk/tests/test_claude_platform_cassettes.py")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
