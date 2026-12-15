# Prompt Shields SDK — Developer Guide

A walkthrough for engineers integrating the Prompt Shields Python SDK into a real application. Covers how the SDK works under the hood, when to use each feature, and how to debug what it captures.

> If you're looking for the platform overview, see [README.md](README.md).
> If you're looking for the API reference, see [docs/sdks/python.mdx](docs/sdks/python.mdx) (rendered via Mintlify).

---

## Table of Contents

1. [Installation](#1-installation)
2. [Hello world in 60 seconds](#2-hello-world-in-60-seconds)
3. [How the SDK works](#3-how-the-sdk-works)
4. [Client configuration](#4-client-configuration)
5. [Per-request metadata](#5-per-request-metadata)
6. [Routing (route hints, `ShieldsRouter`)](#6-routing)
7. [Provider switching (OpenAI, Anthropic)](#7-provider-switching)
8. [Sync vs. async](#8-sync-vs-async)
9. [PII detection](#9-pii-detection)
10. [Cost estimation](#10-cost-estimation)
11. [Privacy model](#11-privacy-model)
12. [Fail-open behavior](#12-fail-open-behavior)
13. [Debugging telemetry](#13-debugging-telemetry)
14. [Production deployment patterns](#14-production-deployment-patterns)
15. [Common questions](#15-common-questions)

---

## 1. Installation

The SDK has optional dependencies. Install only the providers you need:

```bash
# OpenAI only
pip install "prompt-shields[openai]"

# Anthropic only
pip install "prompt-shields[anthropic]"

# Both
pip install "prompt-shields[all]"

# OpenTelemetry spans for agent traces (chat, execute_tool, invoke_agent)
pip install "prompt-shields[opentelemetry]"
```

With the `opentelemetry` extra, every client call is a `chat {model}` span in your active trace, and `prompt_shields.tracing` adds tool and agent spans and an httpx/requests hook; your `TracerProvider` decides where they go. See `docs/guides/agent-traces.mdx`.

Requires Python 3.11 or later.

Set environment variables for your secrets:

```bash
export OPENAI_API_KEY=sk-...
export PS_API_KEY=ps-...
export PS_COLLECTOR_URL=https://collector.promptshields.io   # or your self-hosted URL
```

---

## 2. Hello world in 60 seconds

```python
import os
from prompt_shields import ShieldsOpenAI

client = ShieldsOpenAI(
    api_key=os.environ["OPENAI_API_KEY"],
    ps_api_key=os.environ["PS_API_KEY"],
    ps_collector_url=os.environ["PS_COLLECTOR_URL"],
    business_unit="HR",
    use_case="interview-screening",
    owner="jane.doe@acme.com",
)

response = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Summarize this resume in 50 words."}],
)

print(response.choices[0].message.content)
```

That's the entire integration. After this call returns:

- An `AIAsset` row is created in the Prompt Shields registry for `("openai", "gpt-4o", "interview-screening", "HR")` if it doesn't exist
- An `AIUsageEvent` row is appended with tokens, latency, cost, and any detected PII categories
- The Atlas AI dashboard shows the new asset under HR's view

---

## 3. How the SDK works

```mermaid
sequenceDiagram
    participant App as Your App
    participant Client as ShieldsClient
    participant LLM as OpenAI / Anthropic
    participant Buf as Local Buffer
    participant Col as PS Collector

    App->>Client: chat.completions.create(...)
    Client->>LLM: Forward request (untouched)
    LLM-->>Client: Response
    Client->>Client: Extract tokens, tool calls, cost
    Client->>Client: Run local PII scanner
    Client-->>App: Return response (immediately)
    Client->>Buf: Enqueue telemetry event
    Buf->>Col: POST /ingest/events (async)
    Col-->>Buf: 200 OK (or retry)
```

Three guarantees:

1. **Your LLM call is never blocked by telemetry.** The response is returned to your app before telemetry is sent.
2. **No prompt content leaves your host** unless you explicitly opt in with `send_prompt_text=True`. Only token counts, vendor/model, latency, tool call names, and PII category labels are transmitted by default.
3. **Telemetry delivery failures never raise.** Errors are logged at WARN level. The buffer absorbs retries; if it overflows, oldest events are dropped.

---

## 4. Client configuration

Two surfaces, identical behavior:

```python
# Typed convenience (recommended for IDE completion)
from prompt_shields import ShieldsOpenAI, ShieldsAnthropic

# Generic (useful when vendor is configured at runtime)
from prompt_shields import ShieldsClient
client = ShieldsClient(vendor="openai", api_key=..., ps_api_key=...)
```

### All constructor arguments

| Argument | Type | Required | Notes |
|----------|------|----------|-------|
| `api_key` | str | yes | Provider key. Never sent in telemetry — only a SHA-256 fingerprint. |
| `ps_api_key` | str | yes | Prompt Shields tenant key. Used to authenticate to the collector. |
| `vendor` | str | no | `"openai"` (default) or `"anthropic"`. Set by `ShieldsOpenAI` / `ShieldsAnthropic`. |
| `ps_collector_url` | str | no | Defaults to `http://localhost:8000`. Set to your production collector URL. |
| `business_unit` | str | no | Org unit using the AI. Becomes part of the asset merge key. |
| `use_case` | str | no | Business name for this AI use case. Maps to `use_case_name` in the registry. |
| `owner` | str | no | Email of responsible person. Maps to `owner_email`. |
| `data_classification` | str | no | One of `public`, `internal`, `confidential`, `restricted`. Highest classification wins on dedup. |
| `environment` | str | no | `production`, `staging`, `dev`. Separate envs are separate assets. |
| `calling_service` | str | no | Service/app name for dedup fallback when use_case isn't set. |
| `scan_pii` | bool | no | Default `True`. Set `False` to disable local PII detection. |
| `send_prompt_text` | bool | no | Default `False`. Set `True` to log full prompt content (requires explicit security review). |
| `pricing_table` | dict | no | Override default token-to-USD pricing. See [Cost estimation](#10-cost-estimation). |
| `on_prompt_features` | callable | no | Called once per call, before the provider call, with local `PromptFeatures` from `prompt_shields.prompt_features` (complexity features plus a local embedding). Nothing from it is sent; the telemetry event is unchanged. Errors in it are swallowed. |

### Why metadata at the client level?

The constructor metadata is **immutable per client instance** and stamps every event. Use one client per (business_unit, use_case, environment) tuple — for example, one client in your HR screening service, a different one in the legal contract-review service. This is how the registry groups assets correctly.

```python
# DON'T — single global client with mixed use cases
client = ShieldsOpenAI(api_key=..., ps_api_key=...)  # no metadata, no governance value

# DO — one client per logical use case
hr_client = ShieldsOpenAI(
    api_key=..., ps_api_key=...,
    business_unit="HR", use_case="interview-screening",
    owner="jane@acme.com", environment="production",
)

legal_client = ShieldsOpenAI(
    api_key=..., ps_api_key=...,
    business_unit="Legal", use_case="contract-review",
    owner="bob@acme.com", environment="production",
)
```

---

## 5. Per-request metadata

For data that varies per call (session ID, data sources, output destination), use `ps_metadata`:

```python
response = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Review this candidate file..."}],
    ps_metadata={
        "data_sources": ["candidates_db", "linkedin_api"],
        "output_destination": "hiring_dashboard",
        "risk_tags": ["pii", "gdpr"],
        "session_id": "review-2025-04-12-001",
        "user_id": "hr_user_42",
    },
)
```

| Field | Purpose |
|-------|---------|
| `data_sources` | Systems feeding data into this prompt — populates data flow lineage |
| `output_destination` | Where the AI output goes — completes the lineage graph |
| `risk_tags` | Free-form tags for risk filtering (e.g., `gdpr`, `hipaa`, `pii`) |
| `session_id` | Groups related calls in a multi-turn conversation |
| `user_id` | Opaque identifier — hash before passing if you need to anonymize |

All five are optional. Omit what you don't have.

---

## 6. Routing

Most requests are *over-served* — a trivial "classify this sentiment" prompt sent to a frontier model wastes 10–50× the tokens it needs. Routing picks a cheaper model when that is good enough, and keeps sensitive data on the models a policy allows. There are two ways to use it:

- **Route hints** on the ordinary clients (`ShieldsOpenAI`, `ShieldsAnthropic`, ...). These clients do **not** pick a model; they send the hint as `X-PS-*` headers and the **gateway** decides which model runs. This section covers them first.
- **`ShieldsRouter`**, which picks the model in your process under a `route-policy.v1` document and sends the call with your own keys. It is for teams that do not run the gateway; see [Local routing with `ShieldsRouter`](#local-routing-with-shieldsrouter) below.

The full guide, with sensitivity levels, data rules and a worked policy, is [docs/guides/routing.mdx](docs/guides/routing.mdx). `python demo/demo_route.py` runs it end to end offline.

> Route hints only take effect when your `api_key`/`base_url` points at the Prompt Shields gateway. Calling a provider directly still sends the headers, but there's nothing there to act on them — the hint is simply ignored, so it's always safe to add.

### The `RouteHint` object

```python
from prompt_shields import RouteHint, ShieldsOpenAI

client = ShieldsOpenAI(
    api_key=os.environ["OPENAI_API_KEY"],
    ps_api_key=os.environ["PS_API_KEY"],
    base_url=os.environ["PS_GATEWAY_URL"],   # route through the gateway
)

# Transparent: no hint → the gateway's default policy chooses the model.
client.chat.completions.create(model="auto", messages=[...])

# Explicit hint: "this is throwaway — cheap is fine, cap the spend."
client.chat.completions.create(
    model="auto",
    messages=[...],
    route=RouteHint(quality="draft", max_cost=0.005),
)

# Per-route override: force the strong tier, skip the router entirely.
client.chat.completions.create(
    model="auto",
    messages=[...],
    route=RouteHint(model_group="frontier"),
)
```

| Field | Type | Emits header | Meaning |
|-------|------|--------------|---------|
| `quality` | `"draft" \| "balanced" \| "critical"` | `X-PS-Quality` | Intent, **not** a model name. The gateway maps it to a model group. |
| `max_cost` | float | `X-PS-Max-Cost` | Per-call USD ceiling. The gateway downgrades to stay under it. |
| `model_group` | str | `X-PS-Route` | Explicit override — bypasses the router and pins a group. |
| `allow_cache` | bool (default `True`) | `X-PS-Cache: off` when `False` | Opt a creative/non-deterministic call out of the gateway's response caches (exact and semantic). Both are off unless the gateway is configured for them. |

An empty `RouteHint()` emits no headers — behavior is identical to today.

### Precedence

The gateway resolves the model in this order:

```
model_group (explicit override)  >  quality / max_cost (hints)  >  gateway default policy (transparent)
```

So a `RouteHint(model_group="frontier")` always wins; a `quality`/`max_cost` hint steers within policy; and no hint at all leaves the gateway free to optimize transparently.

### `model="auto"`

Passing `model="auto"` is the signal that the gateway should choose. A concrete model name (e.g. `"gpt-4o"`) is treated as a *soft preference* — the router may still downgrade it to honor a `max_cost` ceiling.

### Proving the savings

Every event now records both **`requested_model`** (what you asked for — possibly `"auto"`) and **`served_model`** (what actually ran, read back from the gateway's response). Their divergence is what lets the Atlas dashboard quantify how much routing saved without any change to your application code.

```python
# Telemetry event excerpt:
# {
#   "requested_model": "auto",
#   "served_model": "gpt-4o-mini",   ← gateway downgraded a simple prompt
#   "cost": 0.0004,
#   ...
# }
```

Route hints work identically on the async clients (`AsyncShieldsOpenAI`, etc.).

### Local routing with `ShieldsRouter`

`ShieldsRouter` (and `AsyncShieldsRouter`) decides in your process. Each call gets a sensitivity level (the declared `data_classification`, else the policy's `unclassified_default`, raised by any PII found in the prompt), then only the models the level's data rule allows are considered, then the hints, the use case's quality bar and the `max_cost` clamp pick among them.

```python
from prompt_shields import PolicyViolation, RouteHint, ShieldsRouter

client = ShieldsRouter(
    providers={
        "openai":     {"api_key": os.environ["OPENAI_API_KEY"]},
        "mistral-eu": {"api_key": os.environ["MISTRAL_API_KEY"],
                       "base_url": "https://..."},   # any OpenAI-compatible API
    },
    policy="ps-route.json",          # route-policy.v1; .yaml needs PyYAML
    ps_api_key=os.environ["PS_API_KEY"],
    data_classification="confidential",
)

client.route(messages)               # the decision only; nothing is sent

try:
    resp = client.chat.completions.create(
        model="auto", messages=messages, route=RouteHint(quality="draft"),
    )
    resp.ps.route.model, resp.ps.route.sensitivity_level, resp.ps.cost.usd
except PolicyViolation:
    ...                              # no allowed model: nothing was sent
```

The response is in the OpenAI chat-completions shape whichever provider served it, with the provider's own object as `resp.raw`. `mode="gateway"` sends the call to the gateway with the hints as headers instead.

### Spend budgets

`ShieldsRouter` (local mode) and the plain clients take `budgets=`, a `budget.v1` document ([`schemas/budget/`](schemas/budget/README.md)): a USD (`limit_usd`) or token (`limit_tokens`) limit per tenant, team, project, user, calling service, requested model, business unit, use case, owner, cost tag value or everything, per UTC day, ISO week or month, with mode `warn`, `downgrade` (USD budgets only) or `block`.

| `scope` | Matched on |
|---|---|
| `global` | Every call (with one `namespace` per tenant, the tenant's budget) |
| `team`, `project` | `ps_metadata={"team": ..., "project": ...}` on the call (else the client's metadata) |
| `user` | `ps_metadata["user_id"]`, hashed as `hash_user_id` does (the counter never holds the raw id) |
| `service` | the client's `calling_service` |
| `model` | the model the call asked for (`"auto"` for a router choosing) |
| `business_unit`, `use_case`, `owner` | the client's metadata (a router's `use_case=` per call) |
| `tag:<key>` | the value of cost tag `<key>`: `ps_metadata["tags"]` on the call (`{"env": "prod"}` or `["env=prod"]`), else the client's metadata `tags`, read as the collector reads them (`prompt_shields.budgets.parse_tags`) |

```python
from prompt_shields import BudgetExceeded, RedisBudgetStore, ShieldsRouter

client = ShieldsRouter(
    ...,
    use_case="support-bot",
    budgets={"schema_version": "budget.v1", "budgets": [
        {"id": "support-daily", "scope": "use_case", "subject": "support-bot",
         "window": "day", "limit_usd": 50, "mode": "downgrade"},
    ]},
    budget_store=RedisBudgetStore(url="redis://redis:6379/0"),  # optional
)
```

Token budgets and per-team limits, with a callback when a budget crosses its warning share (`warn_at`, default 0.8) or its limit:

```python
from prompt_shields import BudgetEnforcer, RedisBudgetStore, ShieldsOpenAI

budgets = BudgetEnforcer(
    {"schema_version": "budget.v1", "namespace": "acme", "budgets": [
        {"id": "data-team-tokens", "scope": "team", "subject": "data",
         "window": "month", "limit_tokens": 50_000_000, "mode": "block"},
        {"id": "per-user-daily", "scope": "user", "subject": "*",
         "window": "day", "limit_usd": 5, "mode": "block"},
    ]},
    RedisBudgetStore(url="redis://redis:6379/0"),
    on_threshold=lambda ev: pager.notify(ev.as_dict()),  # BudgetThreshold
)
client = ShieldsOpenAI(api_key=..., ps_api_key=..., budgets=budgets)
client.chat.completions.create(model="gpt-4o-mini", messages=msgs,
                               ps_metadata={"team": "data", "user_id": "alice"})
```

- **block**: once spend reaches the limit, calls raise `BudgetExceeded` and nothing is sent (no failover attempt either).
- **downgrade**: the router clamps each call to the remaining budget, like `max_cost` and within the data policy, and the same ceiling narrows the failover candidates; once exhausted, it serves the cheapest allowed model and fails over only to models that cost no more. Only the attempt that served the call is counted. A plain client switches to the budget's `downgrade_model` only when built with `allow_budget_downgrade=True`: it runs no data policy, so that switch is not policy-checked (and on a multi-vendor OpenAI-compatible endpoint the model id can pick another provider); without the opt-in the call goes unchanged and a warning is logged.
- **warn**: the call is never changed.

Events carry `budget_state` (`ok`, `warn`, `unknown`, `exceeded`), `budget_id` and `budget_action`; `resp.ps.budget` has the same. **The default store is per process**: each worker, replica or pod counts on its own and a restart resets it, so N processes can together spend N times a limit. `RedisBudgetStore` (`pip install 'prompt-shields[optimizer-redis]'`) shares counters across processes, and with the gateway when it uses the same Redis and namespace. If the store cannot be read, calls go ahead (`on_store_error: "open"`, the default) with `budget_state: "unknown"`; set `"closed"` to refuse or downgrade instead.

Enforcement follows the gateway's: before a call the client checks the matching counters (settled spend plus calls in flight), then **reserves the call's pre-call estimate** (the router's `est_cost`, or the pricing table for about 4 characters per input token plus `max_tokens` output, and the same tokens for token budgets). For block budgets the reservation is an atomic check, so concurrent calls, in any process or gateway replica on the same Redis, see each other and cannot all pass the last of a budget. After the call the reservation is settled at the actual cost and tokens (the estimate when the call was not priced); a failed call releases it, and one that is never settled lapses after `reservation_ttl_seconds` (15 minutes). A limit can still be passed by the difference between a call's estimate and its actual usage. `BudgetEnforcer(on_threshold=...)` is called with a `BudgetThreshold` (budget, `warn` or `exceeded`, scope, subject, window, period, unit, limit, spend) once per crossing, and a warning is logged; with a shared Redis exactly one process sees each crossing. The enforcer and both stores are thread-safe, and async clients run Redis calls off the event loop.

### What routing does not do yet

- **Failover stays in the group, and breakers are per process.** On a 5xx, timeout, connection error or 429, `ShieldsRouter` moves to the next model in the chosen group that the data policy allows for the call (for a pinned model, only the same model on another provider). It never tries a non-compliant model, never retries a 4xx or a content-filter refusal, and raises `NoCompliantCandidate` (a `PolicyViolation`) when no candidate is left. `resp.ps.attempts` and `resp.ps.fallback_chain` record what happened, and the telemetry event carries `fallback_chain`. Tune it with `failover=`, `breaker_config=` / `breakers=`, `max_attempts=`, `retry_after_max_wait=` and `rate_limit_retries=` (see the [routing guide](docs/guides/routing.mdx#failover)). The gateway router fails over the same way within the routed group, with the request's own provider credentials; it never retries once a stream has started, and leaves retries to an `x-portkey-config` that has its own fallback or retry settings.
- **Pseudonymisation and learner auto mode run only in the SDK, and are off by default.** `pseudonymise=True` ([guide](docs/guides/pseudonymisation.mdx)) and `learner=AutoLearner(...)` ([guide](docs/guides/routing-learner.mdx#auto-mode)) raise `RouterError` with `mode="gateway"`, as do `budgets=`, `budget_store=` and `baseline=` (the gateway takes those from its own settings). If the learner raises an error, the call keeps the policy's pick and is served. The instrumented clients also take `pseudonymise=True`, and refuse (`ValueError`) a call that would go to the gateway. With `pseudonymise=True`, a call with content the SDK cannot see (file-id, URL or base64 documents and files, audio) or with provider-side tools raises `PseudonymisationRefused` before anything is sent, as at the gateway; `pseudonymise_on_unsupported="passthrough"` sends it ([guide](docs/guides/pseudonymisation.mdx#what-refuse-mode-refuses)).
- **No streaming in local mode.** `stream=True` raises `RouterError`. Gateway mode streams.
- **No tool translation for Anthropic.** Tool messages and OpenAI-only parameters raise `RouterError` when the call is routed to Anthropic.
- **The policy's facts are trusted.** Nothing verifies a tier's `jurisdiction`, `zdr` or `us_cloud_act_exposure`. A missing fact fails closed, so leave out any fact the model catalog has as `null` (unverified).
- **PII escalation is only as good as the detector** ([§9](#9-pii-detection)). Declare `data_classification` rather than relying on it.

---

## 7. Provider switching

The SDK uses the same `chat.completions.create(...)` surface for every vendor, so swapping providers is a one-line change.

### OpenAI

```python
from prompt_shields import ShieldsOpenAI

client = ShieldsOpenAI(api_key="sk-...", ps_api_key="ps-...")
response = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "..."}],
)
```

### Anthropic

```python
from prompt_shields import ShieldsAnthropic

client = ShieldsAnthropic(api_key="sk-ant-...", ps_api_key="ps-...")
response = client.chat.completions.create(
    model="claude-sonnet-4-20250514",
    messages=[{"role": "user", "content": "..."}],
    max_tokens=1024,  # Anthropic requires this; SDK defaults to 1024 if omitted
)
```

Behind the scenes, `ShieldsAnthropic.chat.completions.create(...)` calls `anthropic.Anthropic.messages.create(...)`. The cross-vendor surface is consistent so your app code doesn't change when you switch.

### Tool / function calls

Both vendors' tool-use shapes are parsed automatically. The registry records which tools were called (names only, not arguments):

```python
# OpenAI — function calling
response = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "What's the weather in Paris?"}],
    tools=[{
        "type": "function",
        "function": {
            "name": "get_weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }],
)
# Telemetry will include: tool_calls_used = [{"name": "get_weather", "type": "function"}]
```

```python
# Anthropic — tool use
response = client.chat.completions.create(
    model="claude-sonnet-4-20250514",
    messages=[{"role": "user", "content": "Search the company directory for Jane Doe."}],
    tools=[{
        "name": "search_directory",
        "description": "Search the company directory",
        "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}},
    }],
)
# Telemetry will include: tool_calls_used = [{"name": "search_directory", "type": "tool_use"}]
```

---

## 8. Sync vs. async

Use the async clients if your app already runs in an event loop (FastAPI, asyncio agents). They avoid the threaded fast-path the sync client uses for telemetry flush.

```python
from prompt_shields import AsyncShieldsOpenAI

async def review_candidate(resume_text: str):
    client = AsyncShieldsOpenAI(
        api_key="sk-...",
        ps_api_key="ps-...",
        business_unit="HR",
        use_case="interview-screening",
    )
    response = await client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": resume_text}],
    )
    return response.choices[0].message.content
```

### FastAPI example

```python
from fastapi import FastAPI
from prompt_shields import AsyncShieldsOpenAI

app = FastAPI()

# Build once at startup
ai_client = AsyncShieldsOpenAI(
    api_key=os.environ["OPENAI_API_KEY"],
    ps_api_key=os.environ["PS_API_KEY"],
    business_unit="HR",
    use_case="interview-screening",
    owner="jane@acme.com",
    environment="production",
)

@app.post("/review")
async def review(resume: str, session_id: str):
    response = await ai_client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": resume}],
        ps_metadata={"session_id": session_id, "data_sources": ["resumes_bucket"]},
    )
    return {"summary": response.choices[0].message.content}

@app.on_event("shutdown")
async def shutdown():
    await ai_client.aclose()  # drains the telemetry buffer
```

### When in doubt, use sync

The sync client works fine inside async code — it spawns a daemon thread for the telemetry flush. The async client just avoids the thread overhead, which matters at high RPS. For typical request rates (< 100 RPS), either works.

---

## 9. PII detection

The SDK runs a **local pattern-based PII scanner** on every prompt before sending telemetry. Categories detected are sent as labels — actual content stays on your host.

### Detected categories

| Category | Patterns / Keywords |
|----------|---------------------|
| `email` | Regex match on email-like strings |
| `phone` | International + US phone formats |
| `ssn` | US SSN `123-45-6789` |
| `credit_card` | 13-19 digits with optional separators |
| `ip_address` | IPv4 dotted-quad |
| `iban` | IBAN format |
| `national_id` | Nordic national IDs, checksum- and date-validated: Swedish personnummer, Norwegian fødselsnummer, Danish CPR, Finnish HETU |
| `health_data` | Keywords: `diagnosis`, `prescription`, `medication`, `patient id`, `icd-10`, etc. |
| `financial_data` | Keywords: `account number`, `routing number`, `swift code`, `tax id`, etc. |

### Example output

```python
client = ShieldsOpenAI(api_key="sk-...", ps_api_key="ps-...")
client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Email jane@acme.com about SSN 123-45-6789"}],
)

# Telemetry sent to collector:
# {
#   "vendor": "openai",
#   "model": "gpt-4o",
#   "tokens_in": ..., "tokens_out": ...,
#   "detected_pii_types": ["email", "ssn"],  ← only categories, not content
#   ...
# }
```

### Disabling PII detection

```python
client = ShieldsOpenAI(api_key="sk-...", ps_api_key="ps-...", scan_pii=False)
```

### Calling the scanner directly

You can use the scanner outside the SDK — useful for pre-filtering prompts before sending to AI:

```python
from prompt_shields import detect_pii_categories, scan_messages

detect_pii_categories("Email jane@acme.com")
# → ['email']

scan_messages([
    {"role": "system", "content": "You are helpful."},
    {"role": "user", "content": "My phone is 415-555-0199"},
])
# → ['phone']
```

---

## 10. Cost estimation

The SDK estimates USD cost per call using a built-in pricing table covering common models from OpenAI, Anthropic, and Google.

```python
from prompt_shields import estimate_cost

estimate_cost("openai", "gpt-4o", tokens_in=1000, tokens_out=2000)
# → 0.0225 (USD)

estimate_cost("anthropic", "claude-sonnet-4-20250514", tokens_in=1000, tokens_out=1000)
# → 0.018
```

Returns `None` when the model is unknown — the collector treats this as "unmetered" rather than zero.

### Non-token units

Calls billed by non-token units (transcription seconds, text-to-speech
characters, OCR pages, rerank search units, generated images) are priced with
`estimate_unit_cost`; `usage_unit_type` uses the gateway's names:

```python
from prompt_shields import estimate_unit_cost

estimate_unit_cost("openai", "whisper-1", 90, "seconds")         # → 0.009
estimate_unit_cost("mistral", "mistral-ocr-2512", 10, "pages")   # → 0.02
estimate_unit_cost("openai", "gpt-image-1", 2, "images",
                   image_quality="medium", image_size="1024x1024")  # → 0.084
```

Models billed by tokens (gpt-4o-transcribe, gpt-4o-mini-tts), moving aliases
such as `mistral-ocr-latest`, and unknown image sizes return `None`. A custom
`pricing_table` prices units under `(vendor, model, unit_type)` keys, e.g.
`("openai", "whisper-1", "seconds"): 0.0001` (USD per unit).

### Custom pricing

If you have negotiated rates or are using an internal LLM gateway, override the default table:

```python
custom_pricing = {
    ("openai", "gpt-4o"): (0.0020, 0.0080),  # negotiated rate
    ("custom", "internal-llm-v1"): (0.0001, 0.0002),  # your hosted model
}

client = ShieldsOpenAI(
    api_key="sk-...",
    ps_api_key="ps-...",
    pricing_table=custom_pricing,
)
```

Format: `{(vendor, model): (input_per_1k_tokens, output_per_1k_tokens)}`.

---

## 11. Privacy model

### What's sent by default

| Field | Sent? | Notes |
|-------|-------|-------|
| Vendor name (e.g. `openai`) | Yes | |
| Model name (e.g. `gpt-4o`) | Yes | |
| Token counts | Yes | From provider response |
| Latency (ms) | Yes | Measured at SDK boundary |
| Tool call names | Yes | Names only, not arguments |
| PII category labels | Yes | Only category names, never content |
| Cost (USD) | Yes | Calculated locally |
| API key fingerprint | Yes | SHA-256 truncated to 16 hex chars |
| Business metadata | Yes | Only what you pass in constructor / `ps_metadata` |
| **Prompt content** | **No** | Unless `send_prompt_text=True` |
| **Response content** | **No** | Never, regardless of settings |
| **Raw API key** | **No** | Only the fingerprint |
| **Tool call arguments** | **No** | Only the tool name |
| **Prompt features / embedding** | **No** | Computed locally only for `on_prompt_features` |

### When to enable `send_prompt_text=True`

For governance use cases that require prompt review — for example, you want to detect prompt template drift, audit policy violations, or build a prompt library. **Get security sign-off first** and apply at the tenant level:

```python
client = ShieldsOpenAI(
    api_key="sk-...",
    ps_api_key="ps-...",
    send_prompt_text=True,  # explicit opt-in
)
```

Even with `send_prompt_text=True`, the collector's tenant-level `content_logging_enabled` setting must also be on. Defense in depth.

### API key fingerprinting

Every event includes a SHA-256 fingerprint of the LLM provider API key (truncated to 16 hex chars). The raw key is never transmitted. The fingerprint lets the registry group calls by issuer — useful for detecting unexpected API key usage — without authentication risk.

```python
import hashlib
hashlib.sha256(b"sk-very-secret-key").hexdigest()[:16]
# → e.g. "a3f5c1e8d29b7406"
```

---

## 12. Fail-open behavior

The SDK is designed to never block your LLM calls due to telemetry issues.

### Local buffer

- Holds up to **1000 events** in memory (configurable via `MAX_BUFFER_SIZE`)
- On collector failure, events are re-enqueued for retry
- On buffer overflow, the **oldest** event is dropped (a `WARNING` log is emitted)

### Error swallowing

All telemetry errors are caught and logged at `WARNING` level. Examples:

```
WARNING:prompt_shields.telemetry:Telemetry send failed: 503
WARNING:prompt_shields.telemetry:Telemetry send error: ConnectError(...)
WARNING:prompt_shields.telemetry:Telemetry buffer full, dropping oldest event
```

### What this means in practice

```python
# Even if the collector is completely down...
client = ShieldsOpenAI(
    api_key="sk-...",
    ps_api_key="ps-...",
    ps_collector_url="http://does-not-exist.local:8000",
)

# ...this call still succeeds and returns the OpenAI response
response = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "hi"}],
)
# Latency: equal to OpenAI's latency + 5s (telemetry timeout) at worst
```

The 5-second telemetry timeout is the only added latency in the worst case. Successful telemetry sends add < 100ms typically.

---

## 13. Debugging telemetry

### See what's being sent

Enable DEBUG logging on the `prompt_shields.telemetry` logger:

```python
import logging
logging.basicConfig(level=logging.DEBUG)
logging.getLogger("prompt_shields.telemetry").setLevel(logging.DEBUG)
```

### Verify the event payload

Call `_build_event` directly to inspect what would be sent without making an LLM call:

```python
from unittest.mock import MagicMock
from prompt_shields import ShieldsOpenAI

client = ShieldsOpenAI(
    api_key="sk-test",
    ps_api_key="ps-test",
    business_unit="HR",
    use_case="screening",
)

mock_response = MagicMock()
mock_response.usage.prompt_tokens = 100
mock_response.usage.completion_tokens = 200
mock_response.choices = []

event = client._build_event(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Email jane@acme.com"}],
    response=mock_response,
    latency_ms=150,
    ps_metadata={"session_id": "test-001"},
)
print(event)
```

Output:
```python
{
    'vendor': 'openai',
    'model': 'gpt-4o',
    'source': 'sdk',
    'tokens_in': 100,
    'tokens_out': 200,
    'latency_ms': 150,
    'tool_calls_used': None,
    'cost': 0.00225,
    'api_key_fingerprint': 'fa6c9b7d2a1e8403',
    'business_unit': 'HR',
    'use_case_name': 'screening',
    'session_id': 'test-001',
    'detected_pii_types': ['email'],
}
```

### Check the collector received it

If you're self-hosting the collector, query the registry API:

```bash
curl -H "Authorization: Bearer ps-test" \
  http://localhost:8000/api/v1/registry/assets?business_unit=HR
```

---

## 14. Production deployment patterns

### Pattern 1: One client per service

Best for service-per-use-case architectures. Each microservice owns one client with metadata baked in.

```python
# In hr_screening_service/main.py
ai = ShieldsOpenAI(
    api_key=os.environ["OPENAI_API_KEY"],
    ps_api_key=os.environ["PS_API_KEY"],
    business_unit="HR",
    use_case="interview-screening",
    owner=os.environ["SERVICE_OWNER"],
    environment=os.environ["DEPLOY_ENV"],
    calling_service="hr-screening-service",
)
```

### Pattern 2: Client factory for multi-tenant apps

When one service serves multiple tenants or use cases, build clients on demand:

```python
from functools import lru_cache
from prompt_shields import ShieldsOpenAI

@lru_cache(maxsize=64)
def get_client(business_unit: str, use_case: str) -> ShieldsOpenAI:
    return ShieldsOpenAI(
        api_key=os.environ["OPENAI_API_KEY"],
        ps_api_key=os.environ["PS_API_KEY"],
        business_unit=business_unit,
        use_case=use_case,
        environment=os.environ["DEPLOY_ENV"],
    )

# Usage
client = get_client("HR", "interview-screening")
response = client.chat.completions.create(...)
```

`lru_cache` is fine here — each client holds a small connection pool. 64 cached clients is < 5MB.

### Pattern 3: Centralized via gateway

If you don't want to instrument every service, run the **gateway proxy** instead:

```bash
docker run -p 8080:8080 \
  -e PS_COLLECTOR_URL=https://collector.promptshields.io \
  -e PS_API_KEY=ps-... \
  promptshields/gateway

# In every service
export OPENAI_BASE_URL=http://gateway:8080/v1
```

No SDK changes. Services pass annotations via HTTP headers:

```python
# Standard openai client, no PS SDK
from openai import OpenAI
client = OpenAI()  # picks up OPENAI_BASE_URL automatically

response = client.chat.completions.create(
    model="gpt-4o",
    messages=[...],
    extra_headers={
        "X-PS-Business-Unit": "HR",
        "X-PS-Use-Case": "interview-screening",
        "X-PS-Owner": "jane@acme.com",
    },
)
```

The trade-off: gateway mode gives less control over event shape (no `ps_metadata`, no Python-level PII scanning), but requires zero code changes.

### Pattern 4: Spans to Langfuse or any OTLP backend

Every call can also go out as an OpenTelemetry GenAI span (model, tokens, cost from the price table, session, user hash; no prompt text) next to the collector events:

```python
import prompt_shields

prompt_shields.configure_langfuse()  # LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_HOST
prompt_shields.configure_otlp()      # OTEL_EXPORTER_OTLP_* (Tempo, Honeycomb, an OTel Collector, ...)
```

or `PS_LANGFUSE_EXPORT=true` / `PS_OTLP_EXPORT=true` without code. Export is batched from a background thread, bounded (`OTEL_BSP_MAX_QUEUE_SIZE`) and fail-open. If your own `TracerProvider` already exports the SDK's `chat {model}` spans, the attributes go on those spans instead of a second span per call (`PS_OTLP_SDK_SPANS=export` to send both). See [OTLP export and Langfuse](docs/guides/otlp-langfuse.mdx).

---

## 15. Common questions

### Q: Does this slow down my LLM calls?

Typical overhead: **< 5ms**. The SDK runs the PII scanner locally (regex matching, microseconds) and enqueues telemetry to an in-memory buffer. The collector POST happens after your call returns.

Worst case (collector unreachable): **+ 5 seconds** for the telemetry timeout. Your LLM response is already in your hands by then.

### Q: What if the OpenAI / Anthropic SDK gets a new version?

The Prompt Shields SDK only wraps the public `client.chat.completions.create()` / `client.messages.create()` methods. As long as those signatures stay backwards-compatible (which both vendors maintain), the wrapper works.

If a vendor releases a new method (e.g., `client.responses.create()`), we add an adapter — it doesn't break existing code.

### Q: How do I get telemetry from streaming responses?

Pass `stream=True` as usual. The SDK returns a thin wrapper around the provider's stream: you get the same chunks, unchanged and as soon as they arrive, and one telemetry event is sent when the stream ends. Iteration, `with` / `async with`, and `close()` all work on both the sync and async clients.

- **Usage:** OpenAI and most OpenAI-compatible APIs send token usage on a final chunk only when `stream_options={"include_usage": True}`. When the client talks to a host known to accept it (`api.openai.com`, Azure OpenAI with API version 2024-07-01 or later, Groq, Together, Fireworks, DeepSeek, xAI, OpenRouter; `prompt_shields.streaming.STREAM_USAGE_HOSTS`), the SDK sets this for you if you haven't, and hides that extra usage-only chunk (empty `choices`) so your loop sees exactly what it would have without it. If you set `include_usage` yourself, True or False, the SDK leaves it alone and passes every chunk through. Other hosts (a gateway, a self-hosted server) are left alone, because some OpenAI-compatible servers reject the parameter: list yours in `PS_STREAM_INCLUDE_USAGE_HOSTS` (comma-separated hostnames, e.g. a vLLM server) or pass `stream_options` yourself. `PS_STREAM_INCLUDE_USAGE=false` turns injection off. The Prompt Shields gateway does the same for its OpenAI, Azure OpenAI, DeepSeek and xAI targets (Groq, Together, Fireworks and OpenRouter send usage unasked there). Anthropic usage comes from `message_start` and `message_delta`.
- **Estimates:** when no usage arrives (you set `include_usage: False`, or the stream stopped early), tokens are estimated with a tokenizer-shaped estimate per model family (`o200k` for current OpenAI models, `claude`, `gemini`, `cl100k` for the rest; `prompt_shields.usage_estimate`, the same as the gateway's; `schemas/stream-usage/README.md` has the per-family accuracy) and the event carries `usage_source: "estimated"` (and `tokens_estimated: true`); otherwise `usage_source: "provider"`. A stream closed early or cut off reports the output up to the cut: the larger of the provider's partial count and the estimate of the text read. Spans carry the same value as `ps.usage_source`.
- **Exact Claude input counts (opt-in):** with `PS_ANTHROPIC_COUNT_TOKENS=true`, a stream from the Anthropic client (`ShieldsAnthropic`, `AsyncShieldsAnthropic`, or an instrumented `anthropic.Anthropic`) whose input count had to be estimated (the stream ended before `message_start` reported usage) is counted with Anthropic's token-counting endpoint (`messages.count_tokens`), using your client and key. It runs after the stream ended, on a background thread or task that then sends the event, so your loop is never held up; it times out after `PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS` (default 2000) and is not retried, and the estimate stands if it fails. The event's `usage_source` is `"counted"` when every other count came from Anthropic, else still `"estimated"`. Claude on Vertex AI and Bedrock are counted only when listed in `PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS` (comma-separated `anthropic`, `vertex-ai`, `bedrock`; default `anthropic`). A request over `PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES` (default 4 MiB) is not counted. Once listed, Claude on Vertex AI (`ShieldsAnthropicVertex`, an instrumented `AnthropicVertex`) is counted with Vertex AI's `count-tokens:rawPredict` endpoint for Anthropic models, and Claude on Bedrock (`ShieldsAnthropicBedrock`, an instrumented `AnthropicBedrock`) with Bedrock's `CountTokens` for the call's foundation model (an inference profile such as `eu.anthropic...` is counted on its model; an application inference profile ARN is not counted). Both go through your own client object, so the count goes to the same project, region and endpoint as the call, with the same credentials (Google credentials; AWS SigV4 or a Bedrock API key). Also under `bedrock`: an instrumented `AnthropicBedrockMantle` stream is counted with Mantle's own `messages.count_tokens` (the client's SigV4 signing or Bedrock API key), only when the client uses Mantle's regional host `bedrock-mantle.<aws_region>.api.aws` (a custom `base_url` is not counted); and, under `instrument()`, boto3 / botocore `bedrock-runtime` `converse_stream` and `invoke_model_with_response_stream` calls to a Claude model are counted with Bedrock's `CountTokens` (an `input.converse` body with the call's `messages`, `system`, `toolConfig` and `additionalModelRequestFields`, or the call's own InvokeModel body). The boto3 count is sent by a separate botocore client made for it, with your client's region, configuration and credentials (a snapshot of them), the same timeout for connect and for read, and one attempt; it is only made when your client uses the default `bedrock-runtime` endpoint of its region, so a client with a custom `endpoint_url` (a VPC endpoint, a proxy, a local stub) or on the dual-stack `api.aws` endpoint, an unsigned client, one without AWS credentials, one that authenticates with a Bedrock API key (`AWS_BEARER_TOKEN_BEDROCK`), and one with request hooks of its own (an active botocore `Stubber`, custom `before-send` / `before-sign` / `request-created` / `before-call` handlers) or a replaced HTTP session is not counted. No count follows a redirect. The `Anthropic`, `AnthropicVertex` and `AnthropicBedrock` clients are counted against their own `base_url`, custom or not (the count goes where the call went); only Mantle and boto3 require the provider's own host. `ShieldsRouter` / `AsyncShieldsRouter` streams (local mode) are counted through the serving provider's client in the same way: `stream.ps` is completed from the estimate when the stream ends, and the telemetry event, its cost and the budget spend follow the count. Off by default because it sends the prompt to the provider a second time (the same provider and region, the same data) and, on Vertex AI and Bedrock, needs permission for the count call (for example `bedrock:CountTokens` in your IAM policy).
- **Incomplete streams:** every streamed event has `stream: true` and `stream_completed`. It is `false` when you `break`, `close()` the stream, or exit the `with` block before the end, and when the stream raises (`stream_error` holds the exception type). The exception is re-raised unchanged.
- **Abandoned streams:** a stream that is neither consumed to the end nor closed emits no event. Use `with` or call `close()`.

Telemetry stays fail-open: an error while recording or sending never reaches your loop.

### Q: How do I run a local collector for development?

```bash
git clone https://github.com/Prompt-Shields/prompt-shields-sdk
cd prompt-shields-sdk
docker compose up -d
# Run migrations
PYTHONPATH=packages alembic -c packages/db/alembic.ini upgrade head
# Seed demo tenant
PYTHONPATH=packages python3 demo/seed_data.py
```

Then point your SDK at `http://localhost:8000` with `ps_api_key="ps-demo-key-acme"`.

### Q: How do I onboard a new team / business unit?

You don't — discovery is automatic. The first call from a new `business_unit` value creates a new asset. Owners get auto-assigned from the `owner` field. See it appear in Atlas AI within seconds.

### Q: My LLM provider isn't in the pricing table. What happens?

`cost` is `None` in the telemetry. The registry shows the asset but cost summaries skip it. Add a `pricing_table=` override to fix.

### Q: How do I rotate `ps_api_key` without downtime?

Generate a new key in the Atlas AI dashboard, deploy with the new key, then revoke the old one. Both keys work during the transition window (each call authenticates independently).

### Q: Can I use this without sending any telemetry — just for local development?

Yes — point at a non-existent collector URL. The SDK fails open, your LLM calls succeed, only WARN logs appear:

```python
client = ShieldsOpenAI(
    api_key="sk-...",
    ps_api_key="ps-dev",
    ps_collector_url="http://localhost:0",  # nothing listening
    scan_pii=False,  # skip the local scan if you don't want it
)
```

---

## Further reading

- [README.md](README.md) — platform overview, components, gateway, collector
- [CHANGELOG.md](CHANGELOG.md) — version history and feature additions
- [docs/sdks/python.mdx](docs/sdks/python.mdx) — Mintlify-rendered SDK reference
- [docs/integrations/ardoq.mdx](docs/integrations/ardoq.mdx) — Ardoq Integration Builder setup
- [`packages/sdk/prompt_shields/`](packages/sdk/prompt_shields/) — SDK source code

Questions? Open an issue at [github.com/Prompt-Shields/prompt-shields-sdk/issues](https://github.com/Prompt-Shields/prompt-shields-sdk/issues).
