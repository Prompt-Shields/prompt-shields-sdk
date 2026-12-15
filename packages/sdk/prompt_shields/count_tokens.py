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

The Anthropic, Vertex AI and ``AnthropicBedrock`` clients are counted
against their own ``base_url``, custom or not: the count goes wherever the
call went (only Mantle and boto3 require the provider's own host).

Which providers are counted is ``PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS``
(comma-separated ``anthropic``, ``vertex-ai``, ``bedrock``; default
``anthropic`` only, so Vertex AI and Bedrock counts are a separate opt-in).
A request over ``PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES`` (default 4 MiB,
measured as JSON off the caller's path) is not counted.

Also counted, under the ``bedrock`` provider:

- Claude through Bedrock Mantle (``AnthropicBedrockMantle``, vendor
  ``aws-bedrock``), which speaks the Messages API: the client's own
  ``messages.count_tokens`` (``POST /anthropic/v1/messages/count_tokens``),
  with its SigV4 signing or Bedrock API key, on the call's model, never
  following a redirect. Only a
  client on Mantle's own regional host
  (``bedrock-mantle.<aws_region>.api.aws``, https) is counted: a custom
  ``base_url`` is not.
- boto3 / botocore ``bedrock-runtime`` streams (vendor ``bedrock``) under
  ``instrument()``: ``converse_stream`` (counted with an ``input.converse``
  body: the call's ``messages``, ``system``, ``toolConfig`` and
  ``additionalModelRequestFields``) and ``invoke_model_with_response_stream``
  (``input.invokeModel.body``: the call's own body, unchanged), on a Claude
  model (an inference profile is counted on its foundation model). The
  count is Bedrock's ``CountTokens`` sent by a separate botocore client
  made for it: the caller's client's region and configuration (proxies,
  the FIPS choice) with a timeout and a single attempt, signed (SigV4)
  with the caller's client's own credentials (a snapshot of them at count
  time). It is only made when the caller's client uses the default
  ``bedrock-runtime`` endpoint of its region (standard or FIPS, on
  ``amazonaws.com``) and the new client resolves the same endpoint. Not
  counted: a client with a custom ``endpoint_url`` (a VPC endpoint, a
  proxy, a local stub) or on the dual-stack ``api.aws`` endpoint; an
  unsigned client, a client without AWS credentials, and a client that
  authenticates (or may, with ``AWS_BEARER_TOKEN_BEDROCK`` set) with a
  Bedrock API key, since the count would then be signed by a different
  principal; and a client with request hooks a fresh client lacks (a
  botocore ``Stubber``, custom ``before-send`` / ``before-sign`` /
  ``request-created`` / ``before-call`` ... handlers) or a replaced HTTP
  session, since the count would bypass them.

ShieldsRouter streams (``stream=True``, local mode) are counted through the
serving provider's client the same way. The route result (``ps``) is filled
in when the stream ends, from the estimate; the telemetry event, its cost
and the budget spend wait for the count.

The gateway does the same for calls it sends to the Anthropic, Vertex AI and
Bedrock providers (``gateway/src/middlewares/psCountTokens.ts``), with the
same environment variables.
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


def _json_size_default(value: Any) -> Any:
    # Binary values go on the wire base64-encoded (botocore blobs).
    if isinstance(value, (bytes, bytearray)):
        return "x" * (4 * ((len(value) + 2) // 3))
    return str(value)


def _too_big(request: dict) -> bool:
    try:
        size = len(json.dumps(request, default=_json_size_default).encode())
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
    # A shallow copy: a caller appending to its own list after the call
    # does not change what is counted.
    request = {"model": model, "messages": list(messages)}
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


def boto3_count_request(operation: Any, params: Any) -> dict | None:
    """The botocore ``count_tokens`` arguments for a boto3
    ``bedrock-runtime`` stream (``ConverseStream`` or
    ``InvokeModelWithResponseStream``), or None when counting is off for
    Bedrock or the call is not a Claude call this counts. Lists are copied
    (shallow), so a caller appending to its own ``messages`` after the call
    does not change what is counted; nothing is serialised on the caller's
    path."""
    if not enabled() or "bedrock" not in providers():
        return None
    if not isinstance(params, dict):
        return None
    foundation = bedrock_foundation_model(params.get("modelId"))
    if foundation is None:
        return None
    if operation == "ConverseStream":
        messages = params.get("messages")
        if not isinstance(messages, list):
            return None
        converse: dict = {"messages": list(messages)}
        for name in ("system", "toolConfig", "additionalModelRequestFields"):
            value = params.get(name)
            if value is not None:
                converse[name] = list(value) if isinstance(value, list) else value
        return {"modelId": foundation, "input": {"converse": converse}}
    if operation == "InvokeModelWithResponseStream":
        body = params.get("body")
        # A file-like body is the caller's stream: never read, not counted.
        if isinstance(body, str):
            body = body.encode()  # as botocore sends it (base64 of the bytes)
        if not isinstance(body, (bytes, bytearray)):
            return None
        return {"modelId": foundation,
                "input": {"invokeModel": {"body": bytes(body)}}}
    return None


def _is_mantle_client(upstream: Any) -> bool:
    # The Anthropic SDK's AnthropicBedrockMantle / AsyncAnthropicBedrockMantle.
    return any(c.__name__ == "BaseMantleClient"
               and c.__module__.startswith("anthropic.lib.bedrock")
               for c in type(upstream).__mro__)


_AWS_REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d{1,2}$")


def _mantle_on_own_host(client: Any) -> bool:
    """The Mantle client calls Mantle's own regional host over https (not a
    custom ``base_url``)."""
    try:
        region = client.aws_region
        url = client.base_url
        return (isinstance(region, str) and bool(_AWS_REGION.match(region))
                and url.scheme == "https"
                and url.host == f"bedrock-mantle.{region}.api.aws"
                and url.port in (None, 443))
    except Exception:  # noqa: BLE001 - unknown shape: not counted
        return False


def _no_redirect_options() -> dict | None:
    """Request options that make an Anthropic SDK client refuse to follow a
    redirect (``follow_redirects=False``), or None when this SDK version
    cannot (then nothing is counted: a redirect would re-send the prompt
    and the call's credentials to another host)."""
    try:
        from anthropic._models import FinalRequestOptions

        fields = (getattr(FinalRequestOptions, "model_fields", None)
                  or getattr(FinalRequestOptions, "__fields__", {}))
    except Exception:  # noqa: BLE001 - not the Anthropic SDK we know
        return None
    return {"follow_redirects": False} if "follow_redirects" in fields else None


def _messages_count_method(client: Any) -> Callable[..., Any] | None:
    """``POST /v1/messages/count_tokens`` through the client's own ``post``
    (its base URL, auth, and for Vertex AI its rewrite to
    ``count-tokens:rawPredict``), never following a redirect. The
    Bedrock-only ``max_tokens`` is not part of it."""
    options = _no_redirect_options()
    post = getattr(client, "post", None)
    if options is None or not callable(post):
        return None

    def count(*, max_tokens: int = 0, **fields: Any) -> Any:
        return post("/v1/messages/count_tokens", cast_to=object, body=fields,
                    options=dict(options))

    return count


def _is_boto3_bedrock(upstream: Any) -> bool:
    try:
        return upstream.meta.service_model.service_name == "bedrock-runtime"
    except Exception:  # noqa: BLE001 - not a botocore client
        return False


# The default bedrock-runtime endpoint of a region (standard or FIPS, the
# aws and aws-cn partitions); anything else is a custom endpoint_url.
_BOTO3_ENDPOINT = re.compile(
    r"^https://bedrock-runtime(?:-fips)?\.(?P<region>[a-z]{2}(?:-[a-z]+)+-\d{1,2})"
    r"\.amazonaws\.com(?P<cn>\.cn)?/?$")
_botocore_lock = threading.Lock()
_botocore_session: Any = None


def _new_botocore_session() -> Any:
    import botocore.session

    return botocore.session.Session()


def _boto3_default_endpoint(endpoint: Any, region: Any) -> bool:
    if not isinstance(endpoint, str) or not isinstance(region, str):
        return False
    m = _BOTO3_ENDPOINT.match(endpoint)
    return (m is not None and m.group("region") == region
            and bool(m.group("cn")) == region.startswith("cn-"))


def _boto3_count_client(upstream: Any) -> Any:
    """A botocore ``bedrock-runtime`` client for one count: the caller's
    client's region and configuration, a timeout and one attempt, its
    credentials; None when the caller's client is not one this counts
    (see the module doc)."""
    global _botocore_session
    import botocore
    import botocore.config

    meta = upstream.meta
    region, endpoint = meta.region_name, meta.endpoint_url
    if not _boto3_default_endpoint(endpoint, region):
        return None
    if meta.config.signature_version not in (None, "v4"):
        return None  # unsigned, bearer, or another signer set in code
    signer = getattr(upstream, "_request_signer", None)
    # A Bedrock API key: the call goes out as Bearer (botocore resolves it
    # at client creation, and again at request time from the environment).
    # Signing the count with IAM credentials would use another principal.
    if (getattr(signer, "_auth_token", None) is not None
            or os.environ.get("AWS_BEARER_TOKEN_BEDROCK")):
        return None
    # botocore keeps the client's credentials on its request signer (also
    # what its private `_get_credentials()` returns).
    credentials = getattr(signer, "_credentials", None)
    if credentials is None:
        return None
    frozen = credentials.get_frozen_credentials()
    if not frozen.access_key or not frozen.secret_key:
        return None
    timeout = timeout_seconds()
    config = meta.config.merge(botocore.config.Config(
        connect_timeout=timeout, read_timeout=timeout,
        retries={"total_max_attempts": 1, "mode": "standard"}))
    with _botocore_lock:  # a botocore session is not thread-safe
        if _botocore_session is None:
            _botocore_session = _new_botocore_session()
        client = _botocore_session.create_client(
            "bedrock-runtime", region_name=region,
            aws_access_key_id=frozen.access_key,
            aws_secret_access_key=frozen.secret_key,
            aws_session_token=frozen.token, config=config)
    # The endpoint the caller's call went to, or no count.
    if client.meta.endpoint_url != endpoint or client.meta.region_name != region:
        return None
    # The caller's request hooks (a Stubber, a custom before-send ...) would
    # not run on the count client: then the count would reach AWS where the
    # caller's own calls do not. Count only when there are none.
    if _extra_handlers(upstream, client):
        return None
    # Likewise a replaced HTTP session (a custom transport, a test double).
    if not _same_http_session(upstream, client):
        return None
    return client


def _same_http_session(caller: Any, fresh: Any) -> bool:
    """The caller's client sends through botocore's own HTTP session class,
    as the count client does (False when it cannot be read)."""
    try:
        from botocore.httpsession import URLLib3Session

        session_type = type(caller._endpoint.http_session)
        return (session_type is URLLib3Session
                and type(fresh._endpoint.http_session) is session_type)
    except Exception:  # noqa: BLE001 - unknown client shape: not counted
        return False


# The botocore events a request goes through before it is sent, for the
# operations a count concerns.
_HOOK_EVENTS = ("provide-client-params", "before-parameter-build",
                "before-endpoint-resolution", "before-call", "request-created",
                "choose-signer", "before-sign", "before-send")
_HOOK_OPERATIONS = ("CountTokens", "ConverseStream", "InvokeModelWithResponseStream")


def _handler_key(handler: Any) -> Any:
    func = getattr(handler, "func", None)  # functools.partial
    if func is not None and not hasattr(handler, "__func__"):
        return ("partial", _handler_key(func))
    owner = getattr(handler, "__self__", None)
    if owner is not None:
        return (type(owner).__module__, type(owner).__qualname__,
                getattr(handler, "__qualname__", repr(handler)))
    return (getattr(handler, "__module__", None),
            getattr(handler, "__qualname__", repr(handler)))


def _handlers(client: Any, event: str) -> list:
    emitter = client.meta.events
    inner = getattr(emitter, "_emitter", emitter)
    return list(inner._handlers.prefix_search(event))


def _extra_handlers(caller: Any, fresh: Any) -> bool:
    """The caller's client has request handlers the fresh count client
    lacks (or they cannot be compared: then as if it had)."""
    try:
        for event in _HOOK_EVENTS:
            for operation in _HOOK_OPERATIONS:
                name = f"{event}.bedrock-runtime.{operation}"
                known = {_handler_key(h) for h in _handlers(fresh, name)}
                if any(_handler_key(h) not in known
                       for h in _handlers(caller, name)):
                    return True
    except Exception:  # noqa: BLE001 - unknown emitter: assume hooks
        return True
    return False


def _boto3_count_method(upstream: Any) -> Callable[..., Any] | None:
    client = _boto3_count_client(upstream)
    if client is None:
        return None

    return client.count_tokens


def _is_bedrock_client(upstream: Any) -> bool:
    # The Anthropic SDK's AnthropicBedrock / AsyncAnthropicBedrock (not the
    # Mantle clients, which speak another API).
    return any(c.__name__ == "BaseBedrockClient"
               and c.__module__.startswith("anthropic.lib.bedrock")
               for c in type(upstream).__mro__)


def _bedrock_count_method(client: Any) -> Callable[..., Any] | None:
    """Bedrock CountTokens through the client's own ``post``: its base URL
    (the call's endpoint and region) and its request signing, never
    following a redirect."""
    options = _no_redirect_options()
    if options is None:
        return None

    def count(*, model: str, max_tokens: int, **fields: Any) -> Any:
        foundation = bedrock_foundation_model(model)
        if foundation is None:
            raise ValueError("not a Claude foundation model")
        invoke = {"anthropic_version": BEDROCK_ANTHROPIC_VERSION,
                  "max_tokens": max_tokens, **fields}
        content = json.dumps({"input": {"invokeModel": {"body": base64.b64encode(
            json.dumps(invoke).encode()).decode()}}}).encode()
        if len(content) > max_body_bytes():  # the base64 body is larger
            raise ValueError("count body over the cap")
        # `content`, not `body`: the client adds `anthropic_version` to
        # every JSON body, which CountTokens' own body does not take.
        return client.post(
            f"/model/{urllib.parse.quote(foundation, safe=':')}/count-tokens",
            cast_to=object, content=content,
            options={**options, "headers": {"content-type": "application/json"}})

    return count


def _count_method(upstream: Any) -> Callable[..., Any] | None:
    if _is_boto3_bedrock(upstream):
        return _boto3_count_method(upstream)
    try:
        client = upstream.with_options(timeout=timeout_seconds(), max_retries=0)
    except Exception:  # noqa: BLE001 - not an Anthropic client
        return None
    if _is_bedrock_client(upstream):
        return _bedrock_count_method(client)
    if _is_mantle_client(upstream) and not _mantle_on_own_host(client):
        return None
    return _messages_count_method(client)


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


def _preview(on_deferred: Callable[..., Any] | None, adapter_fields: dict,
             stream_fields: dict, latency_ms: int) -> None:
    if on_deferred is None:
        return
    try:
        on_deferred(dict(adapter_fields), dict(stream_fields), latency_ms)
    except Exception as e:  # noqa: BLE001 - fail-open
        logger.debug("count_tokens preview error: %s", type(e).__name__)


def deferred(on_finish: Callable[..., Any], accumulator: Any, upstream: Any,
             request: dict | None,
             on_deferred: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """Wraps a sync stream's ``on_finish``: when the input count was
    estimated, a background thread counts it, then calls ``on_finish``.

    ``on_deferred(adapter_fields, stream_fields, latency_ms)``, when given,
    is called with the estimate's fields when a count is started, before
    the stream returns to the caller (ShieldsRouter fills in its route
    result from them); it must not do I/O.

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
        _preview(on_deferred, adapter_fields, stream_fields, latency_ms)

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
              request: dict | None,
              on_deferred: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """``deferred`` for an async stream: the count and the send run in a
    task (``on_deferred`` is synchronous, as there). A task cancelled while
    counting (the event loop shutting down) enqueues the estimate's event
    without sending it."""
    if request is None:
        return on_finish

    async def finish(adapter_fields: dict, stream_fields: dict,
                     latency_ms: int, flush: bool = True) -> None:
        if not _wanted(accumulator, flush):
            await on_finish(adapter_fields, stream_fields, latency_ms,
                            flush=flush)
            return
        estimated = frozenset(accumulator.estimated_counts)
        _preview(on_deferred, adapter_fields, stream_fields, latency_ms)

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
