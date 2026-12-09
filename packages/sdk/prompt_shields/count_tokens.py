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

Only the plain Anthropic client (vendor ``anthropic``) is counted, not
Claude on Vertex AI or Bedrock. The gateway does the same for calls it
sends to Anthropic (``gateway/src/middlewares/psCountTokens.ts``), with the
same environment variables.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("prompt_shields.count_tokens")

ENV_ENABLED = "PS_ANTHROPIC_COUNT_TOKENS"
ENV_TIMEOUT_MS = "PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS"
DEFAULT_TIMEOUT_MS = 2000
_MAX_TIMEOUT_MS = 30000

USAGE_SOURCE_COUNTED = "counted"

# Request fields the token-counting endpoint takes from a Messages call.
COUNT_FIELDS = ("system", "tools", "tool_choice", "thinking")

# Background counts still running (async tasks are held so they are not
# garbage-collected before they finish).
_tasks: set = set()


def enabled() -> bool:
    return os.environ.get(ENV_ENABLED, "").strip().lower() in ("true", "1", "yes")


def timeout_seconds() -> float:
    try:
        ms = int(os.environ.get(ENV_TIMEOUT_MS, "") or DEFAULT_TIMEOUT_MS)
    except ValueError:
        ms = DEFAULT_TIMEOUT_MS
    if ms <= 0:
        ms = DEFAULT_TIMEOUT_MS
    return min(ms, _MAX_TIMEOUT_MS) / 1000


def count_request(vendor: str, model: Any, messages: Any,
                  kwargs: dict) -> dict | None:
    """The ``count_tokens`` arguments for a streamed Messages call, or None
    when counting is off or the call is not to Anthropic itself."""
    if vendor != "anthropic" or not enabled():
        return None
    if not isinstance(model, str) or not isinstance(messages, list):
        return None
    request = {"model": model, "messages": messages}
    for name in COUNT_FIELDS:
        if kwargs.get(name) is not None:
            request[name] = kwargs[name]
    return request


def _count_method(upstream: Any) -> Callable[..., Any] | None:
    try:
        client = upstream.with_options(timeout=timeout_seconds(), max_retries=0)
    except Exception:  # noqa: BLE001 - not an Anthropic client
        return None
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
        n = result.get("input_tokens")
    return n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None


def count_input_tokens(upstream: Any, request: dict) -> int | None:
    """Anthropic's exact input count, or None on any failure or timeout."""
    try:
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
