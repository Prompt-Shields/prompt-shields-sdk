"""ShieldsClient — drop-in wrappers around LLM provider SDKs.

Two surfaces:
  - ShieldsClient(vendor="openai" | "anthropic" | "google-vertex-ai" |
    "aws-bedrock", ...)                                  — generic
  - ShieldsOpenAI(...) / ShieldsAnthropic(...) / ShieldsAnthropicVertex(...)
    / ShieldsAnthropicBedrock(...)                       — typed convenience

Both produce identical telemetry events. The generic form is useful when
the vendor is configured at runtime; the typed forms make IDE completion
nicer for app developers.

Telemetry is fail-open: every LLM call returns the upstream response even
if telemetry delivery fails. See `telemetry.py` for buffering details.
"""

import hashlib
import os
import re
import time
from collections.abc import Callable
from typing import Any

from prompt_shields import cloud_platforms, count_tokens, otlp, tracing
from prompt_shields.budgets import (
    BudgetStore,
    budget_attributes,
    budget_event_hook,
    estimate_call,
    make_enforcer,
    plain_client_model,
    warn_unapplied_downgrade,
)
from prompt_shields.feedback import (
    attach_call_id,
    call_id_headers,
    new_call_id,
    send_feedback,
)
from prompt_shields.instrumentation import suppress_instrumentation
from prompt_shields.outcome_signals import (
    attach_outcome_signals,
    finish_reasons,
    record_failure,
)
from prompt_shields.pii import scan_messages
from prompt_shields.pricing import (
    add_usage_detail_fields,
    resolve_pricing_model,
    usage_cost,
)
from prompt_shields.prompt_features import PromptFeatures, notify_prompt_features
from prompt_shields.providers import get_adapter
from prompt_shields.pseudonymise import ClientCall, check_on_unsupported
from prompt_shields.streaming import (
    ShieldsStream,
    StreamAccumulator,
    request_openai_stream_usage,
    upstream_accepts_stream_options,
)
from prompt_shields.telemetry import (
    AtlasTelemetrySender,
    TelemetrySender,
    build_atlas_event,
    register_exit_flush,
    unregister_exit_flush,
)
from prompt_shields.types import PSMetadata, RouteHint

# OpenAI reasoning models (o1, o3-mini, o4-mini, gpt-5, ...) reject
# `max_tokens` and take `max_completion_tokens` instead.
_REASONING_MODEL = re.compile(r"^(?:o\d+(?:-|$)|gpt-5)")


def _openai_max_tokens(model: str, max_tokens: int | None, kwargs: dict) -> None:
    """Pass create()'s named `max_tokens` on to an OpenAI chat call, as
    `max_completion_tokens` for reasoning models. An explicit
    `max_completion_tokens` wins."""
    if max_tokens is None or "max_completion_tokens" in kwargs:
        return
    name = model.rsplit("/", 1)[-1] if isinstance(model, str) else ""
    key = "max_completion_tokens" if _REASONING_MODEL.match(name) else "max_tokens"
    kwargs[key] = max_tokens


def _fingerprint(api_key: str) -> str:
    """SHA-256 hash of an API key — never store the raw key in telemetry.

    Truncated to 16 hex chars for brevity. Collisions are not a concern at
    this scale; this is for grouping calls by issuer, not authentication.
    """
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def _resolve_fingerprint(api_key: str | None, credential_fingerprint: str | None) -> str | None:
    """The event's `api_key_fingerprint`: an explicit identity fingerprint
    (argument, else `PS_CREDENTIAL_FINGERPRINT`), else the key hash, else
    None (keyless client without one)."""
    explicit = credential_fingerprint or os.environ.get("PS_CREDENTIAL_FINGERPRINT")
    if explicit:
        return explicit.strip()
    return _fingerprint(api_key) if api_key else None


class ShieldsClient:
    """Generic Prompt Shields wrapper. Specify `vendor` to pick the provider.

    For most apps, prefer the typed convenience subclasses:
        - ShieldsOpenAI    — wraps openai.OpenAI
        - ShieldsAnthropic — wraps anthropic.Anthropic
    """

    def __init__(
        self,
        api_key: str | None,
        ps_api_key: str,
        vendor: str = "openai",
        ps_collector_url: str = "http://localhost:8000",
        # Discovery metadata (sent on every event)
        business_unit: str | None = None,
        use_case: str | None = None,
        owner: str | None = None,
        data_classification: str | None = None,
        environment: str | None = None,
        calling_service: str | None = None,
        # Behavior toggles
        scan_pii: bool = True,
        send_prompt_text: bool = False,
        pricing_table: dict | None = None,
        # Local prompt features (#45): when set, called once per call with
        # PromptFeatures (incl. a local embedding) before the provider call.
        # Nothing from it is added to telemetry.
        on_prompt_features: Callable[[PromptFeatures], Any] | None = None,
        # Optional atlas.ai sink (second destination; collector unchanged).
        # Env fallback: PS_ATLAS_URL / PS_ATLAS_API_KEY. Inactive unless BOTH set.
        atlas_url: str | None = None,
        atlas_api_key: str | None = None,
        # Stable credential fingerprint for keyless auth (#76), e.g. from
        # prompt_shields.credentials; replaces sha256(api_key)[:16].
        # Env fallback: PS_CREDENTIAL_FINGERPRINT.
        credential_fingerprint: str | None = None,
        # Spend budgets (budget.v1, #29): a document (mapping or path) or a
        # BudgetEnforcer. budget_store defaults to an in-process store,
        # which is per-process; see prompt_shields.budgets.
        budgets: Any = None,
        budget_store: BudgetStore | None = None,
        # Let an exhausted downgrade budget switch the call to its
        # downgrade_model. Off by default: a plain client runs no data
        # policy, so the switch is not policy-checked (see
        # prompt_shields.budgets.plain_client_model).
        allow_budget_downgrade: bool = False,
        # Reversible pseudonymisation (#36, off by default): replace the PII
        # the SDK detects with placeholders before each call and restore the
        # answer (prompt_shields.pseudonymise). Not for calls to the gateway.
        pseudonymise: bool = False,
        # With pseudonymise=True: "refuse" (the default) raises
        # PseudonymisationRefused, before anything is sent, for a call with
        # content the SDK cannot see (file-id, URL or base64 documents and
        # files, audio) or provider-side tools, as the gateway's refuse
        # mode does; "passthrough" sends those with what can be seen
        # pseudonymised.
        pseudonymise_on_unsupported: str = "refuse",
        # OpenTelemetry (#385, `opentelemetry` extra): each call is a
        # `chat {model}` span. Its traceparent is sent with the request when
        # base_url is an internal host (a gateway in the same network); True
        # sends it to any base_url, False never (prompt_shields.tracing).
        propagate_trace: bool | None = None,
        **provider_kwargs,
    ):
        self._vendor = vendor
        self._adapter = get_adapter(vendor)
        self._budgets = make_enforcer(budgets, budget_store)
        self._allow_budget_downgrade = allow_budget_downgrade
        self._pseudonymise = bool(pseudonymise)
        self._pseudonymise_on_unsupported = check_on_unsupported(pseudonymise_on_unsupported)
        warn_unapplied_downgrade(self._budgets, allow_budget_downgrade)
        self._ps_api_key = ps_api_key
        self._ps_collector_url = ps_collector_url
        self._telemetry = TelemetrySender(ps_collector_url, ps_api_key)
        atlas_url = atlas_url if atlas_url is not None else os.environ.get("PS_ATLAS_URL")
        atlas_api_key = (
            atlas_api_key if atlas_api_key is not None
            else os.environ.get("PS_ATLAS_API_KEY")
        )
        self._atlas: AtlasTelemetrySender | None = (
            AtlasTelemetrySender(atlas_url, atlas_api_key)
            if atlas_url and atlas_api_key
            else None
        )
        # Best-effort flush of whatever is still buffered (an abandoned
        # stream's event, a failed send) when the interpreter exits.
        register_exit_flush(self._telemetry, self._atlas)
        self._scan_pii = scan_pii
        self._send_prompt_text = send_prompt_text
        self._pricing_table = pricing_table
        self._on_prompt_features = on_prompt_features
        self._api_key_fingerprint = _resolve_fingerprint(api_key, credential_fingerprint)

        # Build immutable per-client metadata (None values are filtered out)
        self._metadata = {
            k: v for k, v in {
                "business_unit": business_unit,
                "use_case": use_case,
                "owner": owner,
                "data_classification": data_classification,
                "environment": environment,
                "calling_service": calling_service,
            }.items() if v is not None
        }

        # Lazy provider client construction — only import what we need
        self._upstream = self._make_upstream(api_key, **provider_kwargs)
        # Claude on Vertex AI / Bedrock (#388): region, jurisdiction, pricing.
        self._platform = cloud_platforms.detect(self._upstream)
        self._propagate_trace = tracing.propagates_to(
            getattr(self._upstream, "base_url", None), propagate_trace
        )
        self.chat = _ChatNamespace(self)

    # --- provider construction --------------------------------------------

    def _make_upstream(self, api_key: str, **provider_kwargs) -> Any:
        if self._vendor == "openai":
            from openai import OpenAI
            return OpenAI(api_key=api_key, **provider_kwargs)
        if self._vendor == "anthropic":
            from anthropic import Anthropic
            return Anthropic(api_key=api_key, **provider_kwargs)
        if self._vendor in cloud_platforms.CLAUDE_PLATFORM_VENDORS:
            return cloud_platforms.make_client(
                self._vendor, api_key, is_async=False, **provider_kwargs
            )
        raise ValueError(f"No upstream factory for vendor {self._vendor!r}")

    # --- event construction -----------------------------------------------

    def _build_event(
        self,
        model: str,
        messages: list,
        response: Any,
        latency_ms: int,
        ps_metadata: PSMetadata | None = None,
        adapter_fields: dict | None = None,
        call_id: str | None = None,
    ) -> dict:
        # Streams pass fields accumulated from their chunks instead.
        if adapter_fields is None:
            adapter_fields = self._adapter.extract(response)
        # Claude on Vertex AI / Bedrock: where it ran prices it (#388). The
        # requested id carries a Bedrock profile prefix the served one lacks.
        platform = getattr(self, "_platform", None)
        adapter_fields = cloud_platforms.with_endpoint_scope(
            adapter_fields, platform, model
        )
        tokens_in = adapter_fields.get("tokens_in")
        tokens_out = adapter_fields.get("tokens_out")

        # requested_model is what the caller asked for (may be "auto" when the
        # gateway chooses); served_model is what actually ran. Their divergence
        # is what lets the collector prove routing savings.
        served_model = adapter_fields.get("served_model") or model

        event = {
            "vendor": self._vendor,
            "model": model,
            "requested_model": model,
            "served_model": served_model,
            "source": "sdk",
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "latency_ms": latency_ms,
            "tool_calls_used": adapter_fields.get("tool_calls_used"),
            # Priced at the served model (#6), the requested one if the
            # served id has no price.
            "cost": usage_cost(
                self._vendor,
                resolve_pricing_model(
                    self._vendor,
                    self._adapter.pricing_candidates(model, served_model),
                    self._pricing_table,
                ),
                adapter_fields,
                pricing_table=self._pricing_table,
            ),
            "api_key_fingerprint": self._api_key_fingerprint,
        }
        if call_id is not None:
            event["call_id"] = call_id
        add_usage_detail_fields(event, adapter_fields)

        # Map SDK field names to collector field names
        field_mapping = {"use_case": "use_case_name", "owner": "owner_email"}
        for sdk_key, collector_key in field_mapping.items():
            if sdk_key in self._metadata:
                event[collector_key] = self._metadata[sdk_key]
        for k, v in self._metadata.items():
            if k not in field_mapping:
                event[k] = v

        # Per-request ps_metadata — wired through to event
        if ps_metadata:
            for key in ("data_sources", "output_destination", "risk_tags",
                        "session_id", "user_id", "team", "project", "tags"):
                if key in ps_metadata:
                    event[key] = ps_metadata[key]

        # Optional prompt content (default: never sent — only PII categories)
        if self._send_prompt_text:
            event["prompt_text"] = " ".join(
                m.get("content", "") if isinstance(m, dict) else ""
                for m in messages
            )

        # PII detection runs locally — only category labels leave the host
        if self._scan_pii:
            categories = scan_messages(messages)
            if categories:
                event["detected_pii_types"] = categories

        cloud_platforms.apply_platform(event, platform, model)
        return event

    # --- feedback -------------------------------------------------------------

    def feedback(self, call_id: str, score: float | bool, reason: str | None = None,
                 *, user_id: str | None = None) -> dict:
        """Record how good a call's answer was (#43): ``score`` from 0 (bad)
        to 1 (good) or a bool, and optionally a ``reason`` label from
        ``FEEDBACK_REASONS``; never free text. ``call_id`` is the call's
        ``response.ps_call_id`` (or ``last_call_id()``). Returns the
        collector's answer; raises ValueError or FeedbackError
        (see prompt_shields.feedback)."""
        return send_feedback(call_id, score, reason, user_id=user_id,
                             ps_api_key=self._ps_api_key,
                             ps_collector_url=self._ps_collector_url)

    # --- telemetry delivery --------------------------------------------------

    def telemetry_stats(self) -> dict:
        """Delivery counters per destination: enqueued, sent, buffered and
        dropped events by reason. "atlas" is None when that sink is off."""
        return {
            "collector": self._telemetry.stats(),
            "atlas": self._atlas.stats() if self._atlas is not None else None,
        }

    def close(self) -> None:
        """Final telemetry flush; anything still unsent is counted as dropped."""
        unregister_exit_flush(self._telemetry, self._atlas)
        self._telemetry.close_sync()
        if self._atlas is not None:
            self._atlas.close_sync()


class ShieldsOpenAI(ShieldsClient):
    """Typed convenience: ShieldsOpenAI(api_key=..., ps_api_key=...)."""

    def __init__(self, **kwargs):
        kwargs.setdefault("vendor", "openai")
        super().__init__(**kwargs)


class ShieldsAnthropic(ShieldsClient):
    """Typed convenience: ShieldsAnthropic(api_key=..., ps_api_key=...).

    Anthropic does not have a `chat.completions.create` surface — it uses
    `messages.create`. We keep the same `client.chat.completions.create(...)`
    call shape on the wrapper for cross-vendor consistency, internally
    dispatching to the right upstream method.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("vendor", "anthropic")
        super().__init__(**kwargs)


class ShieldsAnthropicVertex(ShieldsClient):
    """Claude on Google Vertex AI (#388): ShieldsAnthropicVertex(
    ps_api_key=..., project_id=..., region="global"). Wraps
    `anthropic.AnthropicVertex` (Google credentials; no API key); events
    report vendor "google-vertex-ai" with the region and project."""

    def __init__(self, **kwargs):
        kwargs.setdefault("vendor", cloud_platforms.VERTEX_VENDOR)
        kwargs.setdefault("api_key", None)
        super().__init__(**kwargs)


class ShieldsAnthropicBedrock(ShieldsClient):
    """Claude on Amazon Bedrock (#388): ShieldsAnthropicBedrock(
    ps_api_key=..., aws_region=...). Wraps `anthropic.AnthropicBedrock`
    (AWS credentials, or a Bedrock API key as `api_key`); events report
    vendor "aws-bedrock" with the region."""

    def __init__(self, **kwargs):
        kwargs.setdefault("vendor", cloud_platforms.BEDROCK_VENDOR)
        kwargs.setdefault("api_key", None)
        super().__init__(**kwargs)


# --- chat namespace --------------------------------------------------------


class _ChatNamespace:
    def __init__(self, parent: ShieldsClient):
        self._parent = parent
        self.completions = _CompletionsNamespace(parent)


class _CompletionsNamespace:
    def __init__(self, parent: ShieldsClient):
        self._parent = parent

    def create(
        self,
        *,
        model: str,
        messages: list,
        ps_metadata: PSMetadata | None = None,
        route: RouteHint | None = None,
        max_tokens: int | None = None,
        **kwargs,
    ):
        return self._create(model=model, messages=messages,
                            ps_metadata=ps_metadata, route=route,
                            max_tokens=max_tokens, **kwargs)

    def _create(
        self,
        *,
        model: str,
        messages: list,
        ps_metadata: PSMetadata | None = None,
        route: RouteHint | None = None,
        max_tokens: int | None = None,
        _event_hook: Callable[[dict], None] | None = None,
        _stream_lazy_start: bool = False,
        _span: tracing.ChatSpan | None = None,
        _stream_preview: Callable[[dict], None] | None = None,
        **kwargs,
    ):
        """`create`, plus `_event_hook(event)` called on the telemetry event
        before it is sent (ShieldsRouter adds its route decision there)."""
        # Route hints travel as X-PS-* headers; the gateway acts on them, the
        # provider ignores them. Merge over any caller-supplied extra_headers.
        if route is not None:
            kwargs["extra_headers"] = {
                **kwargs.get("extra_headers", {}),
                **route.to_headers(),
            }
        # One id per call (#43): on the event, sent upstream so a gateway
        # reports the call under it, and returned on the response.
        call_id = new_call_id(ps_metadata)
        call_id_headers(kwargs, call_id)

        # Pseudonymisation (#36): from here on only the placeholders are
        # sent, put on telemetry or handed to callbacks; the mapping stays
        # on `pseudo` and is dropped when the call (or its stream) is done.
        pseudo = None
        if self._parent._pseudonymise:
            pseudo = ClientCall(
                messages, kwargs, scan_pii=self._parent._scan_pii,
                on_unsupported=self._parent._pseudonymise_on_unsupported,
                surface="messages" if self._parent._vendor.startswith("anthropic") else "chat",
            )
            messages = pseudo.messages
            _event_hook = pseudo.event_hook(_event_hook)
            if _stream_preview is not None:
                _stream_preview = pseudo.event_hook(_stream_preview)
        try:
            return self._send_call(
                model=model, messages=messages, ps_metadata=ps_metadata,
                max_tokens=max_tokens, call_id=call_id, pseudo=pseudo,
                _event_hook=_event_hook, _stream_lazy_start=_stream_lazy_start,
                _span=_span, _stream_preview=_stream_preview,
                **kwargs,
            )
        except BaseException:
            if pseudo is not None:
                pseudo.clear()
            raise

    def _send_call(
        self,
        *,
        model: str,
        messages: list,
        ps_metadata: PSMetadata | None,
        max_tokens: int | None,
        call_id: str,
        pseudo: ClientCall | None,
        _event_hook: Callable[[dict], None] | None,
        _stream_lazy_start: bool = False,
        _span: tracing.ChatSpan | None = None,
        _stream_preview: Callable[[dict], None] | None = None,
        **kwargs,
    ):
        streaming = kwargs.get("stream") is True
        hide_usage_chunk = False
        if (
            streaming
            and self._parent._vendor == "openai"
            and upstream_accepts_stream_options(self._parent._upstream)
        ):
            hide_usage_chunk = request_openai_stream_usage(kwargs)

        # Spend budgets (#29): refuse (block) or, with
        # allow_budget_downgrade, switch to downgrade_model before anything
        # is sent; the cost is recorded from the telemetry event.
        budgets = self._parent._budgets
        if budgets is not None:
            attrs = budget_attributes(self._parent._metadata, ps_metadata, model)
            check = budgets.check(attrs)
            budgets.raise_if_blocked(check)
            model, requested, budget_action = plain_client_model(
                check, model, self._parent._allow_budget_downgrade
            )
            # Hold the pre-call estimate (an atomic check for block
            # budgets); the event hook settles it with the actual usage.
            est_cost, est_tokens = estimate_call(
                self._parent._vendor, model, messages,
                max_tokens if max_tokens is not None
                else kwargs.get("max_completion_tokens"),
            )
            check = budgets.reserve(check, est_cost, est_tokens)
            budgets.raise_if_blocked(check)
            _event_hook = budget_event_hook(
                _event_hook, budgets, check, budget_action, requested
            )

        notify_prompt_features(
            self._parent._on_prompt_features,
            messages,
            self._parent._metadata.get("use_case"),
        )

        # OpenTelemetry chat span (#385): current while the provider call
        # runs; its traceparent goes to a gateway.
        # ShieldsRouter (#390) passes its call span's view for this attempt.
        span = _span if _span is not None else tracing.start_chat_span(
            self._parent._vendor, model,
            session_id=(ps_metadata or {}).get("session_id"),
        )
        if span is not None and self._parent._propagate_trace:
            trace_headers = span.inject({})
            if trace_headers:
                kwargs["extra_headers"] = {**(kwargs.get("extra_headers") or {}),
                                           **trace_headers}

        start = time.monotonic()
        # This client emits its own event; keep instrument() from adding one.
        with suppress_instrumentation(), tracing.activate(span, http=False):
            try:
                response = self._call_upstream(model=model, messages=messages,
                                                max_tokens=max_tokens, **kwargs)
            except Exception as exc:
                record_failure(model, messages, (ps_metadata or {}).get("session_id"))
                if budgets is not None:
                    budgets.release(check)
                if span is not None:
                    span.fail(exc)
                    span.finish()
                raise

        if streaming:
            stream = attach_call_id(self._wrap_stream(
                response, model=model, messages=messages,
                ps_metadata=ps_metadata, start=start,
                hide_usage_chunk=hide_usage_chunk, event_hook=_event_hook,
                call_id=call_id, lazy_start=_stream_lazy_start, span=span,
                # ShieldsRouter (lazy start) counts only with a preview hook,
                # which fills in its route result when the stream ends.
                count_request=None
                if _stream_lazy_start and _stream_preview is None
                else count_tokens.count_request(
                    self._parent._vendor, model, messages,
                    {**kwargs, "max_tokens": max_tokens}),
                preview=_stream_preview,
            ), call_id)
            if pseudo is not None:
                stream = attach_call_id(pseudo.stream(stream), call_id)
            return stream

        latency_ms = int((time.monotonic() - start) * 1000)

        event = self._parent._build_event(
            model=model,
            messages=messages,
            response=response,
            latency_ms=latency_ms,
            ps_metadata=ps_metadata,
            call_id=call_id,
        )
        if _event_hook is not None:
            _event_hook(event)
        # OTLP export (#386), before the SDK span ends: an exporter may put its
        # attributes on that span instead of exporting a second one. No I/O.
        otlp.export_event(event, messages, sdk_span=span)
        if span is not None:
            span.finish({**event, "finish_reasons": finish_reasons(response)},
                        messages=messages,
                        outputs=tracing.response_texts(response)
                        if tracing.capture_content() else None)
        attach_outcome_signals(event, model=model, messages=messages,
                               response=response, request=kwargs)
        self._send(event, messages)
        if pseudo is not None:
            # After telemetry: the event and outcome signals saw placeholders.
            response = pseudo.response(response)
        return attach_call_id(response, call_id)

    def _send(self, event: dict, messages: list, flush: bool = True) -> None:
        self._parent._telemetry.enqueue(event)
        if flush:
            self._parent._telemetry.flush_sync()

        if self._parent._atlas is not None:
            self._parent._atlas.enqueue(build_atlas_event(event, messages))
            if flush:
                self._parent._atlas.flush_sync()

    def _wrap_stream(self, response: Any, *, model: str, messages: list,
                     ps_metadata: PSMetadata | None, start: float,
                     hide_usage_chunk: bool,
                     event_hook: Callable[[dict], None] | None = None,
                     call_id: str | None = None,
                     lazy_start: bool = False,
                     span: tracing.ChatSpan | None = None,
                     count_request: dict | None = None,
                     preview: Callable[[dict], None] | None = None) -> Any:
        """Wrap a stream so one event is emitted when it ends. Fail-open.

        ``lazy_start`` (ShieldsRouter): an error before the first chunk is a
        failed request, as if ``create()`` had raised, so no event is
        emitted for it; the router may then fail over.

        ``count_request`` (opt-in, #389): when the stream ends with an
        estimated input count, the provider counts it exactly on a background
        thread before the event is sent (``prompt_shields.count_tokens``).
        ``preview(event)`` (ShieldsRouter) is then called at once with the
        estimate's event (not sent), so the router can fill in its result.
        """
        failed_start = None
        if lazy_start:
            def failed_start() -> None:
                record_failure(model, messages, (ps_metadata or {}).get("session_id"))
                if span is not None:
                    span.finish()

        def base_event(adapter_fields: dict, stream_fields: dict,
                       latency_ms: int) -> dict:
            event = self._parent._build_event(
                model=model, messages=messages, response=None,
                latency_ms=latency_ms, ps_metadata=ps_metadata,
                adapter_fields=adapter_fields, call_id=call_id,
            )
            event.update(stream_fields)
            if adapter_fields.get("tokens_estimated"):
                event["tokens_estimated"] = True
            if adapter_fields.get("usage_source"):
                event["usage_source"] = adapter_fields["usage_source"]
            return event

        on_deferred = None
        if preview is not None:
            def on_deferred(adapter_fields: dict, stream_fields: dict,
                            latency_ms: int) -> None:
                event = base_event(adapter_fields, stream_fields, latency_ms)
                preview(event)
                attach_outcome_signals(
                    event, model=model, messages=messages,
                    reasons=adapter_fields.get("finish_reasons") or [])

        def on_finish(adapter_fields: dict, stream_fields: dict,
                      latency_ms: int, flush: bool = True) -> None:
            event = base_event(adapter_fields, stream_fields, latency_ms)
            if event_hook is not None:
                event_hook(event)
            # OTLP export (#386), before the SDK span ends: an exporter may put its
            # attributes on that span instead of exporting a second one. No I/O.
            otlp.export_event(event, messages, sdk_span=span)
            if span is not None:
                span.finish({**event, "finish_reasons": adapter_fields.get("finish_reasons")},
                            messages=messages)
            attach_outcome_signals(
                event, model=model, messages=messages,
                reasons=adapter_fields.get("finish_reasons") or [])
            self._send(event, messages, flush=flush)

        try:
            accumulator = StreamAccumulator(
                cloud_platforms.stream_vendor(self._parent._vendor),
                messages,
                model,
            )
            return ShieldsStream(
                response,
                accumulator,
                count_tokens.deferred(on_finish, accumulator,
                                      self._parent._upstream, count_request,
                                      on_deferred),
                start,
                hide_usage_chunk=hide_usage_chunk,
                on_failed_start=failed_start,
                # Garbage-collected unfinished: enqueued, sent by a later
                # flush (no I/O inside the garbage collector).
                on_abandon=lambda *args: on_finish(*args, flush=False),
            )
        except Exception:  # noqa: BLE001 - fail-open: return the raw stream
            if span is not None:
                span.finish()
            return response

    def _call_upstream(self, *, model: str, messages: list,
                       max_tokens: int | None = None, **kwargs):
        upstream = self._parent._upstream
        vendor = self._parent._vendor

        if vendor == "openai":
            # max_tokens is a named parameter of create(); pass it on.
            _openai_max_tokens(model, max_tokens, kwargs)
            return upstream.chat.completions.create(
                model=model, messages=messages, **kwargs
            )
        if vendor == "anthropic" or vendor in cloud_platforms.CLAUDE_PLATFORM_VENDORS:
            # Anthropic requires max_tokens; default to 1024 if not provided
            return upstream.messages.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens if max_tokens is not None else 1024,
                **kwargs,
            )
        raise ValueError(f"No upstream dispatch for vendor {vendor!r}")

