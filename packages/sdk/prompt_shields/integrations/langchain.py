"""LangChain callback handler. Requires `langchain-core`.

    import prompt_shields
    from prompt_shields.integrations.langchain import PromptShieldsCallbackHandler

    prompt_shields.instrument(ps_api_key="ps_...")
    handler = PromptShieldsCallbackHandler()
    chain.invoke(inputs, config={"callbacks": [handler]})

One event per chat model / LLM run. The use-case hint is, in order: the
handler's `use_case`, `ps_use_case` in the run's metadata (e.g.
`config={"metadata": {"ps_use_case": "support-bot"}}`), then the name of the
outermost named chain or agent the run belongs to (LangChain's default names,
such as `RunnableSequence` or `AgentExecutor`, are skipped). See
`prompt_shields.integrations` for delivery and double-counting rules.

Inside a LangGraph graph, each event also carries the cost tag
`langgraph_node` (the node that made the call), so the collector can break
usage down per node (see `langgraph_tags`).

With the `opentelemetry` extra installed, the handler also creates spans
(prompt_shields.tracing): `invoke_agent` for the outermost chain or agent
run, `chat` per model run and `execute_tool` per tool run, parented by the
run tree and joined to the active context. Call
`prompt_shields.tracing.instrument_http()` once so a model's request to the
gateway carries its `traceparent` and HTTP calls inside tools become child
spans.
Chat spans carry the (redacted) messages only with content capture on
(`prompt_shields.tracing.capture_content()`).

To attach a handler to every run without passing `callbacks`, call
`register()` (once, after `instrument()`); `unregister()` detaches it. Runs
that already have a `PromptShieldsCallbackHandler` keep only their own.
"""

import logging
import threading
import time
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook

from prompt_shields import tracing
from prompt_shields.instrumentation import (
    _FRAMEWORK_CALL,
    FrameworkCall,
    current_framework_call,
)
from prompt_shields.integrations._common import (
    claim_outer_call,
    emit,
    flush_telemetry,
    framework_platform,
    langgraph_tags,
    normalize_vendor,
    platform_vendor,
    text_of,
)
from prompt_shields.providers import _int, openai_usage_fields
from prompt_shields.tracing import RunSpans

logger = logging.getLogger("prompt_shields.integrations.langchain")


class _Run:
    __slots__ = ("fc", "messages", "model", "platform", "start", "vendor")

    def __init__(self, fc, vendor, model, messages, platform=None):
        self.fc = fc
        self.vendor = vendor
        self.model = model
        self.messages = messages
        self.platform = platform
        self.start = time.monotonic()


class PromptShieldsCallbackHandler(BaseCallbackHandler):
    """Emits a Prompt Shields event per LangChain model run. Never raises."""

    # Run in the caller's context (also under async managers) so the
    # FrameworkCall set on start is visible to the provider SDK call.
    run_inline = True

    def __init__(self, use_case: str | None = None):
        super().__init__()
        self._use_case = use_case
        self._roots: dict[UUID, str | None] = {}  # run -> outermost chain name
        self._runs: dict[UUID, _Run] = {}
        self._spans = RunSpans()  # OpenTelemetry spans (#385)

    # --- chains, agents and tools: track the outermost name -----------------

    def _enter(self, serialized: Any, run_id: UUID, parent_run_id: UUID | None,
               kwargs: dict) -> None:
        try:
            inherited = (self._roots.get(parent_run_id)
                         if parent_run_id is not None else None)
            self._roots[run_id] = inherited or _meaningful(
                kwargs.get("name") or _name(serialized))
        except Exception as e:  # noqa: BLE001 - fail-open
            logger.debug(f"LangChain handler error: {e}")

    def _exit(self, run_id: UUID) -> None:
        try:
            self._roots.pop(run_id, None)
        except Exception as e:  # noqa: BLE001 - fail-open
            logger.debug(f"LangChain handler error: {e}")

    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None,
                       metadata=None, **kwargs):
        self._enter(serialized, run_id, parent_run_id, kwargs)
        try:
            if parent_run_id is None:
                # The outermost run is the agent turn: one span for it.
                self._spans.start(
                    run_id, None, "agent", kwargs.get("name") or _name(serialized),
                    session_id=_session(metadata),
                )
            else:
                self._spans.track(run_id, parent_run_id)
        except Exception as e:  # noqa: BLE001 - fail-open
            logger.debug(f"LangChain handler error: {e}")

    def on_chain_end(self, outputs, *, run_id, **kwargs):
        self._exit(run_id)
        self._spans.end(run_id)

    def on_chain_error(self, error, *, run_id, **kwargs):
        self._exit(run_id)
        self._spans.end(run_id, error=error)

    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None,
                      metadata=None, **kwargs):
        self._enter(serialized, run_id, parent_run_id, kwargs)
        self._spans.start(
            run_id, parent_run_id, "tool", kwargs.get("name") or _name(serialized),
            session_id=_session(metadata),
        )

    def on_tool_end(self, output, *, run_id, **kwargs):
        self._exit(run_id)
        self._spans.end(run_id)

    def on_tool_error(self, error, *, run_id, **kwargs):
        self._exit(run_id)
        self._spans.end(run_id, error=error)

    # --- model runs ---------------------------------------------------------

    def on_chat_model_start(self, serialized, messages, *, run_id,
                            parent_run_id=None, metadata=None, **kwargs):
        try:
            flat = [
                {"role": getattr(m, "type", None), "content": text_of(
                    getattr(m, "content", None))}
                for batch in messages or [] for m in batch
            ]
        except Exception:  # noqa: BLE001 - fail-open
            flat = []
        self._start(run_id, parent_run_id, metadata, kwargs, flat, serialized)

    def on_llm_start(self, serialized, prompts, *, run_id, parent_run_id=None,
                     metadata=None, **kwargs):
        try:
            flat = [{"role": "user", "content": p} for p in prompts or []
                    if isinstance(p, str)]
        except Exception:  # noqa: BLE001 - fail-open
            flat = []
        self._start(run_id, parent_run_id, metadata, kwargs, flat, serialized)

    def _start(self, run_id, parent_run_id, metadata, kwargs, messages,
               serialized=None):
        try:
            metadata = metadata or {}
            invocation = kwargs.get("invocation_params") or {}
            hint = (
                self._use_case
                or metadata.get("ps_use_case")
                or self._roots.get(parent_run_id)
            )
            # A LangChain model called from another framework's LLM call
            # (LlamaIndex's LangChainLLM) reports it in place of that one.
            outer = claim_outer_call("langchain")
            if outer is not None and not hint:
                hint = outer.use_case_hint
            fc = FrameworkCall("langchain", hint,
                               previous=current_framework_call(),
                               tags=langgraph_tags(metadata))
            _FRAMEWORK_CALL.set(fc)
            model = (metadata.get("ls_model_name")
                     or invocation.get("model")
                     or invocation.get("model_name"))
            vendor = normalize_vendor(metadata.get("ls_provider")
                                      or invocation.get("_type"))
            vendor = platform_vendor(vendor, model)
            # Claude on Vertex AI / Bedrock (#388): region, project and
            # pricing endpoint scope from the model's configuration.
            platform = framework_platform(
                vendor, model, invocation,
                serialized.get("kwargs") if isinstance(serialized, dict) else None,
            )
            run = self._runs[run_id] = _Run(fc, vendor, model, messages, platform)
            self._spans.start(run_id, parent_run_id, "chat", None,
                              vendor=run.vendor, model=run.model,
                              session_id=_session(metadata))
        except Exception as e:  # noqa: BLE001 - fail-open
            logger.debug(f"LangChain handler error: {e}")

    def _finish(self, run_id: UUID) -> _Run | None:
        run = self._runs.pop(run_id, None)
        if run is None:
            return None
        run.fc.finished = True
        try:
            # Unwind finished calls (batch runs end in any order).
            current = top = _FRAMEWORK_CALL.get()
            while current is not None and current.finished:
                current = current.previous
            if current is not top:
                _FRAMEWORK_CALL.set(current)
        except Exception:  # noqa: BLE001, S110 - fail-open
            pass
        return run

    def on_llm_end(self, response, *, run_id, **kwargs):
        try:
            run = self._finish(run_id)
            fields = _extract(response) if run is not None else None
            emitted = False
            try:
                if run is not None and not run.fc.captured:
                    latency_ms = int((time.monotonic() - run.start) * 1000)
                    # Before the run's span ends, so the OTLP export (#386)
                    # can put its attributes on it instead of a second span;
                    # the flush (I/O) waits until the span has ended.
                    emitted = emit(run.fc, vendor=run.vendor, model=run.model,
                                   messages=run.messages, latency_ms=latency_ms,
                                   adapter_fields=fields,
                                   sdk_span=self._spans.span_of(run_id),
                                   flush=False, platform=run.platform)
            finally:
                self._spans.end(
                    run_id, fields=fields,
                    messages=run.messages if run is not None else None,
                    outputs=_outputs(response) if tracing.capture_content() else None)
            if emitted:
                flush_telemetry()
        except Exception as e:  # noqa: BLE001 - fail-open
            logger.debug(f"LangChain handler error: {e}")

    def on_llm_error(self, error, *, run_id, **kwargs):
        try:
            self._finish(run_id)
            self._spans.end(run_id, error=error)
        except Exception as e:  # noqa: BLE001 - fail-open
            logger.debug(f"LangChain handler error: {e}")


# Names LangChain gives unnamed runnables and agents: not a use case.
_GENERIC_NAMES = frozenset({"AgentExecutor", "LangGraph"})


def _meaningful(name: Any) -> str | None:
    """`name` unless it is a LangChain default (`RunnableSequence`, ...)."""
    if not isinstance(name, str) or not name or name in _GENERIC_NAMES \
            or name.startswith("Runnable"):
        return None
    return name


def _session(metadata: Any) -> str | None:
    """`ps_session_id` (or LangGraph's `thread_id`) from run metadata."""
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("ps_session_id") or metadata.get("thread_id")
    return value if isinstance(value, str) else None


def _name(serialized: Any) -> str | None:
    if not isinstance(serialized, dict):
        return None
    if isinstance(serialized.get("name"), str):
        return serialized["name"]
    ids = serialized.get("id")
    if isinstance(ids, list) and ids and isinstance(ids[-1], str):
        return ids[-1]
    return None


def _outputs(result: Any) -> list[str]:
    """The answer texts of an `LLMResult` (content capture only)."""
    texts = []
    for batch in getattr(result, "generations", None) or []:
        for gen in batch or []:
            text = getattr(gen, "text", None)
            if isinstance(text, str) and text:
                texts.append(text)
    return texts


def _extract(result: Any) -> dict:
    """Usage, tool calls and served model from an `LLMResult`."""
    totals = {"tokens_in": None, "tokens_out": None, "tokens_cached": None,
              "tokens_cache_write": None, "tokens_reasoning": None}
    tool_calls: list[dict] = []
    served_model = None

    def add(key: str, value: Any) -> None:
        value = _int(value)
        if value is not None:
            totals[key] = (totals[key] or 0) + value

    for batch in getattr(result, "generations", None) or []:
        for gen in batch or []:
            message = getattr(gen, "message", None)
            if message is None:
                continue
            usage = getattr(message, "usage_metadata", None)
            if isinstance(usage, dict):
                add("tokens_in", usage.get("input_tokens"))
                add("tokens_out", usage.get("output_tokens"))
                in_details = usage.get("input_token_details") or {}
                out_details = usage.get("output_token_details") or {}
                add("tokens_cached", in_details.get("cache_read"))
                add("tokens_cache_write", in_details.get("cache_creation"))
                add("tokens_reasoning", out_details.get("reasoning"))
            for call in getattr(message, "tool_calls", None) or []:
                name = call.get("name") if isinstance(call, dict) else None
                tool_calls.append({"name": name, "type": "function"})
            meta = getattr(message, "response_metadata", None) or {}
            served_model = served_model or meta.get("model_name") or meta.get("model")

    llm_output = getattr(result, "llm_output", None) or {}
    if totals["tokens_in"] is None and totals["tokens_out"] is None:
        usage = llm_output.get("token_usage") or llm_output.get("usage")
        if usage:
            totals = openai_usage_fields(usage)
    served_model = served_model or llm_output.get("model_name")
    return {
        **totals,
        "tool_calls_used": tool_calls or None,
        "served_model": served_model if isinstance(served_model, str) else None,
    }


# --- attach globally ----------------------------------------------------------------

_registered: PromptShieldsCallbackHandler | None = None
_register_lock = threading.Lock()
_hook_installed = False


class _GlobalHandler:
    """What LangChain's configure hook reads: the registered handler or None.

    LangChain only calls `.get()` on it. Unlike a ContextVar, it has the same
    value in every thread and task, and `unregister()` can clear it (hooks
    cannot be removed).
    """

    def get(self) -> PromptShieldsCallbackHandler | None:
        return _registered


def register(use_case: str | None = None) -> PromptShieldsCallbackHandler:
    """Add a `PromptShieldsCallbackHandler` to every LangChain run; return it.

    Idempotent: a second call returns the same handler.
    """
    global _registered, _hook_installed
    with _register_lock:
        if not _hook_installed:
            # Inheritable, so child runs (the model inside a chain) get it.
            register_configure_hook(_GlobalHandler(), True,
                                    PromptShieldsCallbackHandler)
            _hook_installed = True
        if _registered is None:
            _registered = PromptShieldsCallbackHandler(use_case=use_case)
        return _registered


def unregister() -> None:
    """Stop adding the handler from `register()` to new runs."""
    global _registered
    with _register_lock:
        _registered = None
