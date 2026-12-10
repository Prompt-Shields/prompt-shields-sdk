"""Exact input counts for Claude streams that ended without usage (#389).

Opt-in: ``PS_ANTHROPIC_COUNT_TOKENS=true``.

A streamed Anthropic response that ends before its ``message_start`` usage
arrives (cut, failed, or a stream that never carried it) gets its input
tokens from the ``claude`` estimate (``prompt_shields.usage_estimate``).
With this on, the SDK then asks Anthropic's token-counting endpoint
(``messages.count_tokens``, ``POST /v1/messages/count_tokens``) for the
exact input count of the request, with the caller's own client. The count
runs after the stream has ended and off the caller's path: on a background
thread (sync clients) or task (async clients), which then builds and sends
the event. It has a timeout (``PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS``,
default 2000) and is never retried; when it fails or times out the estimate
stands. The caller's chunks are never touched.

``usage_source`` then reads ``"counted"`` when the input count came from
the endpoint and every other count from the provider. A count that is
still an estimate (usually the output of a cut stream) keeps it
``"estimated"`` (and ``tokens_estimated``), so a table price of it is still
marked as priced on estimated tokens.

Counted clients (#388), each through the caller's own client object, so
the count goes to the host and region the call went to, with the call's
credentials, and nothing else:

- the plain Anthropic client (vendor ``anthropic``):
  ``messages.count_tokens``;
- Claude on Vertex AI (``AnthropicVertex``, vendor ``google-vertex-ai``):
  ``messages.count_tokens``, which the client sends to
  ``projects/<project>/locations/<region>/publishers/anthropic/models/
  count-tokens:rawPredict`` with its project, region and Google
  credentials;
- Claude on Amazon Bedrock (``AnthropicBedrock``, vendor ``aws-bedrock``):
  Bedrock's ``CountTokens`` (``POST /model/<foundation model>/count-tokens``
  on the client's ``bedrock-runtime`` endpoint), with an InvokeModel body
  built from the call (``input.invokeModel.body``, base64), signed by the
  client as its calls are (SigV4 with its AWS credentials, or its Bedrock
  API key). The Anthropic SDK has no Bedrock count method, so the request
  is sent with the client's own ``post``. Counts are per model, so an
  inference profile (``eu.anthropic...``, ``global.anthropic...``, a
  profile ARN) is counted on its foundation model; an application
  inference profile ARN, whose model is not in its name, is not counted.

Which providers are counted is ``PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS``
(comma-separated ``anthropic``, ``vertex-ai``, ``bedrock``; default
``anthropic`` only, so Vertex AI and Bedrock counts are a separate opt-in).
A request over ``PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES`` (default 4 MiB,
measured as JSON off the caller's path) is not counted.

``AnthropicBedrockMantle`` and boto3 ``bedrock-runtime`` clients are not
counted. The gateway does the same for calls it sends to these providers
(``gateway/src/middlewares/psCountTokens.ts``), with the same environment
variables.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import threading
import urllib.parse
from collections.abc import Callable
from typing import Any

from prompt_shields.cloud_platforms import BEDROCK_VENDOR, VERTEX_VENDOR

logger = logging.getLogger("prompt_shields.count_tokens")

ENV_ENABLED = "PS_ANTHROPIC_COUNT_TOKENS"
ENV_TIMEOUT_MS = "PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS"
ENV_PROVIDERS = "PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS"
ENV_MAX_BODY_BYTES = "PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES"
DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_PROVIDERS = frozenset({"anthropic"})
DEFAULT_TIMEOUT_MS = 2000
_MAX_TIMEOUT_MS = 30000

USAGE_SOURCE_COUNTED = "counted"

# Request fields the token-counting endpoint takes from a Messages call.
COUNT_FIELDS = ("system", "tools", "tool_choice", "thinking")

# Vendors whose streams are counted (see the module doc).
COUNTED_VENDORS = ("anthropic", VERTEX_VENDOR, BEDROCK_VENDOR)

# Bedrock: the InvokeModel body version for Claude, and the shapes of the
# model a count takes (cloud_platforms has the same profile prefixes).
BEDROCK_ANTHROPIC_VERSION = "bedrock-2023-05-31"
_BEDROCK_PROFILE_PREFIX = re.compile(r"^(us-gov|us|eu|apac|au|ca|jp|in|global)\.")
_BEDROCK_NAMED_ARN = re.compile(r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]*:\d*:"
                                r"(foundation-model|inference-profile)/")
_CLAUDE_FOUNDATION_MODEL = re.compile(r"^anthropic\.[A-Za-z0-9._:-]{1,200}$")

# Background counts still running (async tasks are held so they are not
# garbage-collected before they finish).
_tasks: set = set()


def enabled() -> bool:
    return os.environ.get(ENV_ENABLED, "").strip().lower() in ("true", "1", "yes")


# The provider names of PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS (the gateway's)
# for each counted vendor.
_PROVIDER_OF_VENDOR = {"anthropic": "anthropic", VERTEX_VENDOR: "vertex-ai",
                       BEDROCK_VENDOR: "bedrock"}


def providers() -> frozenset:
    """The providers counted (``PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS``)."""
    raw = os.environ.get(ENV_PROVIDERS, "").strip()
    if not raw:
        return DEFAULT_PROVIDERS
    names = {p.strip().lower() for p in raw.split(",")}
    return frozenset(names & set(_PROVIDER_OF_VENDOR.values()))


def max_body_bytes() -> int:
    try:
        n = int(os.environ.get(ENV_MAX_BODY_BYTES, "") or DEFAULT_MAX_BODY_BYTES)
    except ValueError:
        n = DEFAULT_MAX_BODY_BYTES
    return n if n > 0 else DEFAULT_MAX_BODY_BYTES


def _too_big(request: dict) -> bool:
    try:
        size = len(json.dumps(request, default=str).encode())
    except Exception:  # noqa: BLE001 - not measurable: not counted
        return True
    return size > max_body_bytes()


def timeout_seconds() -> float:
    try:
        ms = int(os.environ.get(ENV_TIMEOUT_MS, "") or DEFAULT_TIMEOUT_MS)
    except ValueError:
        ms = DEFAULT_TIMEOUT_MS
    if ms <= 0:
        ms = DEFAULT_TIMEOUT_MS
    return min(ms, _MAX_TIMEOUT_MS) / 1000


def bedrock_foundation_model(model: Any) -> str | None:
    """The foundation model Bedrock's CountTokens takes for a Claude model
    id, inference profile id or ARN, or None (not Claude, or an application
    inference profile whose model is not in its name)."""
    if not isinstance(model, str) or not model:
        return None
    if model.startswith("arn:"):
        if not _BEDROCK_NAMED_ARN.match(model):
            return None
        model = model.rsplit("/", 1)[-1]
    model = _BEDROCK_PROFILE_PREFIX.sub("", model, count=1)
    return model if _CLAUDE_FOUNDATION_MODEL.match(model) else None


def count_request(vendor: str, model: Any, messages: Any,
                  kwargs: dict) -> dict | None:
    """The ``count_tokens`` arguments for a streamed Messages call, or None
    when counting is off or the call is not one this counts. For Bedrock
    they also carry the call's ``max_tokens`` (the InvokeModel body needs
    it)."""
    if vendor not in COUNTED_VENDORS or not enabled():
        return None
    if _PROVIDER_OF_VENDOR[vendor] not in providers():
        return None
    if not isinstance(model, str) or not isinstance(messages, list):
        return None
    if vendor == BEDROCK_VENDOR and bedrock_foundation_model(model) is None:
        return None
    request = {"model": model, "messages": messages}
    for name in COUNT_FIELDS:
        if kwargs.get(name) is not None:
            request[name] = kwargs[name]
    if vendor == BEDROCK_VENDOR:
        max_tokens = kwargs.get("max_tokens")
        request["max_tokens"] = (
            max_tokens if isinstance(max_tokens, int)
            and not isinstance(max_tokens, bool) and max_tokens > 0 else 1024
        )
    return request


def _is_bedrock_client(upstream: Any) -> bool:
    # The Anthropic SDK's AnthropicBedrock / AsyncAnthropicBedrock (not the
    # Mantle clients, which speak another API).
    return any(c.__name__ == "BaseBedrockClient"
               and c.__module__.startswith("anthropic.lib.bedrock")
               for c in type(upstream).__mro__)


def _bedrock_count_method(client: Any) -> Callable[..., Any]:
    """Bedrock CountTokens through the client's own ``post``: its base URL
    (the call's endpoint and region) and its request signing."""

    def count(*, model: str, max_tokens: int, **fields: Any) -> Any:
        foundation = bedrock_foundation_model(model)
        if foundation is None:
            raise ValueError("not a Claude foundation model")
        invoke = {"anthropic_version": BEDROCK_ANTHROPIC_VERSION,
                  "max_tokens": max_tokens, **fields}
        body = {"input": {"invokeModel": {"body": base64.b64encode(
            json.dumps(invoke).encode()).decode()}}}
        # `content`, not `body`: the client adds `anthropic_version` to
        # every JSON body, which CountTokens' own body does not take.
        return client.post(
            f"/model/{urllib.parse.quote(foundation, safe=':')}/count-tokens",
            cast_to=object, content=json.dumps(body).encode(),
            options={"headers": {"content-type": "application/json"}})

    return count


def _count_method(upstream: Any) -> Callable[..., Any] | None:
    try:
        client = upstream.with_options(timeout=timeout_seconds(), max_retries=0)
    except Exception:  # noqa: BLE001 - not an Anthropic client
        return None
    if _is_bedrock_client(upstream):
        return _bedrock_count_method(client)
    for path in (("messages",), ("beta", "messages")):
        obj = client
        for name in path:
            obj = getattr(obj, name, None)
        method = getattr(obj, "count_tokens", None)
        if callable(method):
            return method
    return None


def _input_tokens(result: Any) -> int | None:
    n = getattr(result, "input_tokens", None)
    if n is None and isinstance(result, dict):
        # Bedrock CountTokens answers `inputTokens`.
        n = result.get("input_tokens", result.get("inputTokens"))
    return n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None


def count_input_tokens(upstream: Any, request: dict) -> int | None:
    """The provider's exact input count, or None on any failure or
    timeout."""
    try:
        if _too_big(request):
            return None
        method = _count_method(upstream)
        if method is None:
            return None
        return _input_tokens(method(**request))
    except Exception as e:  # noqa: BLE001 - fail-open: the estimate stands
        logger.debug("count_tokens failed: %s", type(e).__name__)
        return None


async def acount_input_tokens(upstream: Any, request: dict) -> int | None:
    """``count_input_tokens`` for an async client."""
    try:
        if _too_big(request):
            return None
        method = _count_method(upstream)
        if method is None:
            return None
        result = method(**request)
        if hasattr(result, "__await__"):
            result = await asyncio.wait_for(result, timeout_seconds())
        return _input_tokens(result)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - fail-open: the estimate stands
        logger.debug("count_tokens failed: %s", type(e).__name__)
        return None


def with_count(adapter_fields: dict, estimated: frozenset, tokens: int) -> dict:
    """``adapter_fields`` with the exact input count in place of the
    estimate; ``estimated`` names the counts that were estimated."""
    fields = dict(adapter_fields)
    fields["tokens_in"] = tokens
    if not (estimated - {"tokens_in"}):
        fields.pop("tokens_estimated", None)
        fields["usage_source"] = USAGE_SOURCE_COUNTED
    return fields


def _wanted(accumulator: Any, flush: bool) -> bool:
    # flush=False: an abandoned (garbage-collected) or cancelled stream,
    # whose event must only be enqueued, without I/O: not counted.
    return flush and "tokens_in" in getattr(accumulator, "estimated_counts", ())


def deferred(on_finish: Callable[..., Any], accumulator: Any, upstream: Any,
             request: dict | None) -> Callable[..., Any]:
    """Wraps a sync stream's ``on_finish``: when the input count was
    estimated, a background thread counts it, then calls ``on_finish``.

    The thread is not a daemon, so the interpreter waits for it (at most
    the timeout, then the send) before its exit flush.
    """
    if request is None:
        return on_finish

    def finish(adapter_fields: dict, stream_fields: dict, latency_ms: int,
               flush: bool = True) -> None:
        if not _wanted(accumulator, flush):
            if flush:
                on_finish(adapter_fields, stream_fields, latency_ms)
            else:
                on_finish(adapter_fields, stream_fields, latency_ms, flush=False)
            return
        estimated = frozenset(accumulator.estimated_counts)

        def run() -> None:
            fields = adapter_fields
            try:
                n = count_input_tokens(upstream, request)
                if n is not None:
                    fields = with_count(adapter_fields, estimated, n)
            except Exception:  # noqa: BLE001 - fail-open
                fields = adapter_fields
            try:
                on_finish(fields, stream_fields, latency_ms)
            except Exception as e:  # noqa: BLE001 - fail-open
                logger.debug("Stream telemetry emit error: %s", type(e).__name__)

        try:
            threading.Thread(target=run, name="ps-count-tokens",
                             daemon=False).start()
        except Exception:  # noqa: BLE001 - no thread: send the estimate now
            on_finish(adapter_fields, stream_fields, latency_ms)

    return finish


def adeferred(on_finish: Callable[..., Any], accumulator: Any, upstream: Any,
              request: dict | None) -> Callable[..., Any]:
    """``deferred`` for an async stream: the count and the send run in a
    task. A task cancelled while counting (the event loop shutting down)
    enqueues the estimate's event without sending it."""
    if request is None:
        return on_finish

    async def finish(adapter_fields: dict, stream_fields: dict,
                     latency_ms: int, flush: bool = True) -> None:
        if not _wanted(accumulator, flush):
            await on_finish(adapter_fields, stream_fields, latency_ms,
                            flush=flush)
            return
        estimated = frozenset(accumulator.estimated_counts)

        async def run() -> None:
            fields = adapter_fields
            try:
                n = await acount_input_tokens(upstream, request)
                if n is not None:
                    fields = with_count(adapter_fields, estimated, n)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await on_finish(adapter_fields, stream_fields, latency_ms,
                                    flush=False)
                raise
            except Exception:  # noqa: BLE001 - fail-open
                fields = adapter_fields
            try:
                await on_finish(fields, stream_fields, latency_ms)
            except Exception as e:  # noqa: BLE001 - fail-open
                logger.debug("Stream telemetry emit error: %s", type(e).__name__)

        try:
            task = asyncio.get_running_loop().create_task(run())
        except Exception:  # noqa: BLE001 - no loop: send the estimate now
            await on_finish(adapter_fields, stream_fields, latency_ms)
            return
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    return finish
