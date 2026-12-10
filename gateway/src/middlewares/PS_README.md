# Prompt Shields Gateway Extensions

This directory contains Prompt Shields-specific middleware added on top of the Portkey AI Gateway.

## ps-telemetry.ts

Intercepts all LLM requests flowing through the gateway and sends discovery telemetry
to the Prompt Shields collector service. This enables zero-code-change AI asset discovery
for any application that routes LLM traffic through the gateway.

### How it works

1. **Before request:** Reads `X-PS-*` headers for business metadata from the incoming request. The
   gateway strips every `X-PS-*` header (any case) from the upstream request where upstream headers
   are finalised (`stripPSInternalHeaders` in `src/utils/psInternalHeaders.ts`, applied in
   `constructRequestHeaders` and the realtime handlers), so they never reach the provider
2. **After response:** Captures vendor, model, token usage, latency, and sends to collector
3. **Fail-open:** Telemetry failures never block LLM requests

### Configuration

Set these environment variables:
- `PS_COLLECTOR_URL` — URL of the Prompt Shields collector (default: `http://localhost:8000`)
  It must pass `isSafeUpstreamURL`, and redirects are not followed. Public
  hosts and in-cluster service names (`http://prompt-shields-collector:8000`,
  `*.svc.cluster.local`) work as they are. A loopback host (`localhost`,
  `127.0.0.1`) works only while `TRUSTED_CUSTOM_HOSTS` is unset or lists it,
  and an IP literal in a private range (`10.0.0.5`) only when it is listed.
  Otherwise events are dropped (`send_failed`, one warning in the log).
- `PS_API_KEY` — Prompt Shields API key for authentication
- `PS_TELEMETRY_MAX_ATTEMPTS` — collector send attempts per event (default 3);
  `PS_TELEMETRY_RETRY_BASE_MS` — first retry delay, doubled per attempt
  (default 200; a 429 waits its `Retry-After`, at most 300 s);
  `PS_TELEMETRY_MAX_PENDING` — events awaiting delivery before new ones are
  dropped (default 1000)
- Payload logging (#352, `psPayloadLogging/`; the tenant's setting arrives in
  the central policy bundle, so it needs `PS_POLICY_PULL_ENABLED`):
  `PS_PAYLOAD_LOGGING_MAX_PENDING` — payloads waiting or in flight before new
  ones are dropped (default 100); `PS_PAYLOAD_LOGGING_MAX_BYTES` — size cap
  per payload (default 1000000, at most 4000000); `PS_PAYLOAD_LOGGING_DISABLED`
  — `true` stops this gateway posting payloads

### Event-loss accounting

Like the Python SDK, every collector request carries a `metadata` object
(`psTelemetrySender.ts`): `client_id` (random, stable for the process),
`seq` (monotonic per request body, a retry included), `enqueued_total` and
`dropped` — cumulative events that never reached the collector, by reason
(`buffer_overflow`, `send_failed`, `rate_limited`, `server_skipped`,
`serialization_failed`) — with `sdk: "gateway"`. The collector reconciles
them in `GET /telemetry/loss` and reports gateway coverage as its own source.

### X-PS-* Headers

Applications can annotate requests with business context via HTTP headers:
- `X-PS-Business-Unit` — e.g., "HR", "Legal"
- `X-PS-Use-Case` — e.g., "interview-screening"
- `X-PS-Owner` — e.g., "jane.doe@acme.com"
- `X-PS-Data-Classification` — e.g., "confidential"
- `X-PS-Environment` — e.g., "production"

## psOtel.ts (OpenTelemetry GenAI spans, #70)

Opt-in. With `PS_OTEL_ENDPOINT` (or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) set,
the gateway emits one CLIENT span per LLM call as OTLP/HTTP JSON, using GenAI
semantic conventions 1.40: `gen_ai.operation.name`, `gen_ai.provider.name`
(`aws.bedrock`, `gcp.vertex_ai`, ...), `gen_ai.request.model` and sampling
params, `gen_ai.response.model`/`id`/`finish_reasons` (normalised to `stop`,
`length`, `tool_call`, `content_filter`, `error`), `gen_ai.usage.*` and
`error.type`. `X-PS-*` business context goes to `ps.*` span attributes and
`X-PS-Environment` to the `deployment.environment.name` resource attribute.
An inbound `traceparent` makes the span a child of the caller's span.
When the call made more than one upstream attempt (retries, fallbacks; psAttempts), the
span has `ps.attempt.count` and `ps.fallback_chain`, and each attempt gets a
child CLIENT span `attempt <n>` (`ps.attempt.number`/`provider`/`model`,
`http.request.resend_count`, status, latency, `error.type`). The children have
no `gen_ai.*` attributes, so a request is still one billed GenAI span (#390;
docs/guides/fallbacks-and-retries.mdx).

Trace context (`psTraceContext.ts`, #385, always on): every request gets one
gateway span id in the caller's trace (inbound `traceparent`, else a new
trace), the gateway's spans use it, and every response carries
`traceparent: 00-<trace id>-<gateway span id>-<flags>`.

- `PS_OTEL_PROPAGATE_UPSTREAM` — `true` also sends `traceparent` (the gateway
  span as parent) and the caller's `tracestate` to the provider and to MCP
  servers. Off by default: a trace id lets a provider correlate a tenant's
  calls, and most providers do not trace. Off, the gateway adds nothing;
  headers a caller forwards itself (`forward_headers`, the `/v1/proxy`
  pass-through) behave as before.

- `PS_OTEL_ENDPOINT` — full traces URL, e.g. `http://collector:8000/ingest/otel/v1/traces`
- `PS_OTEL_HEADERS` / `OTEL_EXPORTER_OTLP_TRACES_HEADERS` — `k=v,k2=v2`; when the endpoint comes from `PS_OTEL_ENDPOINT`, `PS_API_KEY` is sent as a bearer token unless an `Authorization` header is given. It is never added for an endpoint taken from `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`.
- `OTEL_SERVICE_NAME` — default `prompt-shields-gateway`
- `PS_OTEL_CAPTURE_CONTENT` / `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` — `true` adds `gen_ai.input.messages`, `gen_ai.output.messages` and `gen_ai.system_instructions` (non-streamed calls only). Off by default.
- `PS_OTEL_MAX_BATCH` (64), `PS_OTEL_FLUSH_MS` (5000), `PS_OTEL_MAX_QUEUE` (2048) — batching on Node. On Workers each request flushes the queue under `waitUntil`.
- `PS_OTEL_LANGFUSE` — `true` adds the `langfuse.*` attributes (#386); with no endpoint set, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_HOST` (default `https://cloud.langfuse.com`) give the endpoint (`/api/public/otel/v1/traces`) and Basic auth. Every span carries `gen_ai.usage.cost` (shared price table), `X-PS-Session-Id` as `session.id` / `gen_ai.conversation.id`, and a user hash (`user.id`: OIDC subject hash, else the hash of `X-PS-User-Id`, which is caller-declared and unverified, ignored when the request has a verified OIDC identity, and read by nothing but the span). Captured content is PII-redacted as in `/log/stream`. See `docs/guides/otlp-langfuse.mdx`.
- `PS_USER_HASH_SALT` — secret key for the `X-PS-User-Id` span hash: HMAC-SHA-256, the same algorithm and variable as the SDK's OTLP user hash. Unset (default), the hash stays plain SHA-256 as before, which can be reversed for guessable ids such as emails, and a warning is logged once. See `docs/guides/otlp-langfuse.mdx` (User hash salt).

Export never blocks or fails a request; failed batches are dropped.
The endpoint must pass `isSafeUpstreamURL` (list a private or loopback host in
`TRUSTED_CUSTOM_HOSTS`), and redirects are never followed. Spans for a refused
endpoint are dropped and counted in
`ps_gateway_telemetry_dropped_total{sink="otel",reason="unsafe_endpoint"}`.

**Do not point this exporter at the Prompt Shields collector while `PS_API_KEY`
telemetry (`ps-telemetry.ts`) is also on.** Both paths ingest the same call, so
usage and token counts are doubled, and because this exporter uses semconv
provider names (`aws.bedrock`) while `/ingest/events` uses gateway ids
(`bedrock`), some calls also show up as two separate assets. Use OTel for a
third-party backend, or for the collector instead of `PS_API_KEY` telemetry. The
gateway logs a warning at startup when both target the collector.

## Cost-aware routing (spec)

User-facing guide, with a worked policy and the current limits:
`docs/guides/routing.mdx`. In short, what the gateway router does **not** do
yet:

- **Fail over across providers' credentials.** Router failover (below)
  changes the model only; every attempt uses the request's own provider and
  credentials (`x-portkey-provider` + `Authorization`, or a single-target
  config).
- **Run the routing learner in auto mode, or pseudonymise.** Both run only
  in the SDK: auto mode in `ShieldsRouter` (local mode), pseudonymisation
  there and in the instrumented clients. Both refuse them for calls sent to
  the gateway. The gateway classifies and routes what it receives.

The SDK's ordinary clients never pick a model (`ShieldsRouter` is the opt-in
exception). They express *intent*; the gateway owns the
decision, the model catalog, pricing, and policy. This keeps routing in one
place instead of scattered across every service.

**Design:** explicit hints in the SDK, **transparent-by-default at the gateway
with a per-route override.**

### Routing headers (SDK → gateway)

| Header | Values | Meaning |
|--------|--------|---------|
| `X-PS-Quality` | `draft` \| `balanced` \| `critical` | Intent, not a model name. Gateway maps it to a model group. |
| `X-PS-Max-Cost` | USD float, e.g. `0.02` | Per-call ceiling. The router downgrades to stay under it. |
| `X-PS-Route` | group name, e.g. `frontier` | Explicit override — bypasses the router and pins a group. |
| `X-PS-Cache` | `on` \| `semantic` \| `off` \| `refresh` | The exact-match response cache, or the semantic cache (`semantic`, see `gateway/docs/semantic-cache.md`; `PS_CACHE_DEFAULT` applies when absent); not part of routing. |
| `X-PS-Data-Classification` | a sensitivity level, e.g. `confidential` | Declared level for the policy stages below (also telemetry). Does not engage routing by itself. |
| `X-PS-Use-Case` | use-case name | Selects the policy's per-use-case quality bar (also telemetry). |

A request whose model is `auto` signals "gateway, you choose." A concrete
model name is a *soft preference* the router may downgrade to honor `X-PS-Max-Cost`.

### Response header (gateway → SDK)

- `X-PS-Served-Model` — **not implemented.** The gateway does not set this
  header. The served model is in the response body's `model` field, and the
  gateway's own telemetry records it as `served_model` alongside
  `requested_model`.

### Resolution precedence

```
data policy (sensitivity level -> allowed candidates; fail closed)
  >  X-PS-Route (explicit override)
  >  X-PS-Quality / X-PS-Max-Cost (hints)
  >  use-case quality bar (X-PS-Use-Case)
  >  gateway default policy (transparent)
```

### Policy stages (sensitivity, data policy, quality bar)

They run only when the `RoutePolicy` has a `sensitivity`, `dataPolicy` or
`useCases` section (route-policy.v1 `sensitivity`, `data_policy`,
`use_cases`; `fromRoutePolicyDoc` converts a v1 document). Without them
routing is unchanged. `resolveRoute` then calls `resolvePolicyRoute`, a port
of `resolve_policy_route` in `packages/sdk/prompt_shields/route_policy.py`;
both pass the golden vectors in `schemas/route-policy/vectors/`.

1. **Sensitivity (#18).** Level = max(`X-PS-Data-Classification`, or
   `unclassified_default` when it is missing or not a known level, the
   `pii_escalation` level of every PII category detected in the request text).
   Escalate-only. Detection (`router/pii.ts`) is a port of the SDK's pattern
   detector (`pii.py`, `national_ids.py`) and runs only when the policy maps
   PII categories. The source is `declared`, `default` or `pii_escalated`.
2. **Data policy (#19).** Only candidates that meet the level's rule are
   considered, in every group and in the `X-PS-Max-Cost` clamp. Facts come
   from the policy's model tiers (`provider`, `jurisdiction`, `zdr`,
   `usCloudActExposure`); a missing fact fails closed (`any` jurisdiction
   aside). `EEA` in a rule allows EEA member countries. A custom
   `RouterStrategy` only sees allowed tiers.
3. **Quality bar (#23).** Off the explicit path, `minGroup` raises the group
   (by `groupOrder`) and an `evalSet` limits candidates to `eligibleModels`.

No allowed candidate is a `PolicyViolation`: `router/hono.ts` answers 403
(`error.type: permission_error`, `error.code: policy_violation`) before any
upstream call and records a `policy.denied` security event
(`no_compliant_candidate`). Under a policy with a `dataPolicy`, any other
routing error also fails closed.

The data policy also applies to calls the router does not decide
(`router/dataPolicyGate.ts`): a concrete model with no hint, a config
`override_params.model` (or fallback / load-balance target) that replaces
the routed model, and every model endpoint (Responses, Messages,
completions, embeddings, images, audio, proxied bodies naming a model;
realtime via its `model` query). Under a policy with a `dataPolicy` section
the Hono adapter classifies every request (PII found in any request text:
messages, `system`, Responses `input` / `instructions`, `prompt`, tool
arguments and outputs) and `tryPost` checks the model each target actually
runs (after `override_params`, plus the Azure deployment name) before hooks,
cache or upstream. The facts come from the policy tiers that list that
model name; a model the policy does not list has no facts and fails closed
(only a rule allowing `any` jurisdiction with no other condition lets it
through), so list Azure deployment names as tier models. Same 403 and
security event as above. Calls with no model on a non-model endpoint
(files, batches) are not checked.

### router/ (implemented)

`router/` runs **before** ps-telemetry and **before**
the cache middleware (so the cache key reflects the resolved model). A pluggable
`RouterStrategy` resolves a `RouteRequest` → `RouteDecision`:

| File | Responsibility |
|------|----------------|
| `router/types.ts` | `RouteRequest`, `RouteDecision`, `RouterStrategy`, `ModelTier`, `RoutePolicy` |
| `router/policy.ts` | `defaultPolicy` (from the generated `router/defaultPolicy.json`), token/cost estimation, `pickCheapestIn`, `cheapestUnderBudget` |
| `router/heuristic.ts` | `HeuristicStrategy` — the ship-first decision function |
| `router/index.ts` | `parseRouteHeaders`, `buildRouteRequest`, `resolveRoute` (precedence), `resolvePolicyRoute` |
| `router/constraints.ts` | `classifySensitivity`, `tierComplies`, `PolicyViolation`, `fromRoutePolicyDoc` |
| `router/pii.ts` | `detectPiiCategories` — PII categories for sensitivity escalation |
| `router/middleware.ts` | `psRouterMiddleware` — `beforeRequest` hook that rewrites `body.model` |

- `HeuristicStrategy` (shipped): input-token count, code-fence / JSON-schema
  detection → cheap vs. frontier group; clamps down across groups under
  `X-PS-Max-Cost`. <1ms, explainable.
- `LearnedStrategy` (later): embed → classifier (RouteLLM-style), same
  `RouterStrategy` interface, trained on the gateway's own telemetry. Swap it
  into `psRouterMiddleware(policy, strategy)` with no handler changes.

**Engagement:** transparent routing engages only when the request model is
`auto`; a concrete model with no hint is left untouched. Any `X-PS-*` hint
(quality / max-cost / route) also engages it. Fail-open — any routing error
leaves the request unchanged, except under a data policy (fail closed, above).

Model groups (`cheap` / `balanced` / `frontier`) and the `defaultGroup` are
defined by a `RoutePolicy`. The mounted router uses `defaultPolicy`; there is
no per-deployment or per-key policy configuration yet (`psRouter(policy)`
takes one in code). The per-request override is `X-PS-Route`.
`defaultPolicy` is generated from the model catalog
(`router/defaultPolicy.json`, written by `scripts/build_catalog.py` from
`schemas/catalog/source.v1.json`), so its prices match the SDK's. Do not
edit the JSON by hand; CI fails on drift (`docs/guides/model-catalog.mdx`).

**Wiring (done):** `router/hono.ts` exports `psRouter()`, a Hono middleware
mounted in `src/index.ts` via `app.use('*', psRouter())`, gated on
`PS_ROUTER_ENABLED=true`. It runs **before** `hooks` and `memoryCache` so the
resolved model flows into cache-key computation and the downstream handler.

**Route policy file (#336):** `PS_ROUTE_POLICY_FILE` names a
`route-policy.v1` JSON document (`schemas/route-policy/`). When it is set,
`src/index.ts` mounts `psRouter(loadedRoutePolicy)` whether or not
`PS_ROUTER_ENABLED` is set, so the policy stages and the data-policy gate
run in a stock gateway. `src/start-server.ts` loads the file before serving
(`router/policyFileLoader.ts`): it is checked against the schema (a copy in
`router/route-policy.v1.schema.json`, kept equal to the shared one by a
test) and against the cross-field rules in the schema's description
(`router/policyDoc.ts`), and an unreadable or invalid file stops the gateway
with exit code 1. After that the file is re-read on `SIGHUP` and, with
`PS_ROUTE_POLICY_RELOAD_SECONDS=N`, every N seconds; a reload that fails is
logged (`route policy reload failed, keeping the last good policy`) and the
previous policy stays active. `psBudget` downgrades within the router's
active policy. Without the variable nothing changes (`defaultPolicy`, no data
rules). Node only: edge builds do not read files. The Helm chart sets it from
`gateway.routePolicy`.

Hono 4.x re-parses the body on each `c.req.json()`, so in-place mutation does
not propagate; the adapter overwrites `c.req.bodyCache.json` with the rewritten
object (only when a decision was made). The decision is also exposed on the
context as `c.get('psRoute')` for a telemetry middleware to read.

`ps-telemetry.ts` also exports `psTelemetry()`, a Hono middleware mounted in
`src/index.ts` (`app.use('*', psTelemetry())`) **after** `psRouter`, gated on
`PS_API_KEY` being set. After the response is produced it:

- parses token usage + served model from a non-streaming JSON body; for a
  streamed response it reads them from the stream's final events and sends the
  event once the stream has ended (`psStreamObserver.ts`). Counts the stream
  did not report (no usage sent, or the stream was cut before it) are
  estimated (`psUsageEstimate.ts`) and the event says `usage_source:
  "estimated"` (else `"provider"`);
- merges business `X-PS-*` headers (`extractPSHeaders`);
- folds in the routing decision from `c.get('psRoute')` →
  `requested_model` / `served_model` / `route_group` / `route_reason` / `route_est_cost`.

Stream usage (#389, `psStreamUsage.ts`): for streamed Chat Completions and
Completions requests to `openai`, `azure-openai` (API version 2024-07-01 or
later, or `v1`), `deepseek` and `x-ai`, the gateway sets `stream_options.include_usage` when the client
did not set `include_usage`, and removes what that adds from the client stream
(the usage-only chunk, `"usage":null`), so the client gets the same bytes.
Providers that send usage on every stream unasked (Anthropic, Vertex AI,
Bedrock, Groq, Together, Fireworks, OpenRouter) are not sent the parameter.
Estimates use per-family parameters: `o200k`, `cl100k`, `claude`, `gemini`
(`schemas/stream-usage/README.md`).

- `PS_STREAM_INCLUDE_USAGE` — `false` turns injection off.
- `PS_STREAM_INCLUDE_USAGE_PROVIDERS` — comma-separated provider ids replacing
  the default list (`openai,azure-openai,deepseek,x-ai`). Only add providers
  that forward `stream_options`, send usage only when asked and pass the
  OpenAI chunk stream through unchanged.
- `PS_STREAM_INCLUDE_USAGE_HOSTS` — exact hostnames of custom hosts (e.g. a
  vLLM server) that accept the parameter; other custom hosts are left alone.

Exact Claude input counts (opt-in, `psCountTokens.ts`): with
`PS_ANTHROPIC_COUNT_TOKENS=true`, a streamed call to Anthropic (provider
`anthropic`, no custom host) whose input count had to be estimated is counted
by Anthropic's `POST /v1/messages/count_tokens`, with the call's own
credential and version headers, after the client's stream has ended. The
count times out after `PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS` (default 2000,
at most 30000) and is not retried; on any failure the estimate stands.
`usage_source` is then `counted` when every other count is the provider's,
else still `estimated`. Budgets, rate limits, metrics and spans that wait for
the stream summary wait for the count too (at most the timeout).

The same flag counts Claude on Vertex AI and Bedrock (#388), always on the
host (so the region) the call went to and with the call's own credential:

- provider `vertex-ai`, a `:streamRawPredict` call to a `publishers/anthropic`
  model: `POST .../publishers/anthropic/models/count-tokens:rawPredict` in the
  call's project and location, on the call's `<region>-aiplatform` (or
  global) host, with the call's `Authorization: Bearer` access token (service
  account, workload identity or the caller's token);
- provider `bedrock`, an `invoke-with-response-stream` or `converse-stream`
  call to an `anthropic.` model: `CountTokens`
  (`POST /model/<foundation model>/count-tokens`) on the call's
  `bedrock-runtime.<region>` host, for the exact InvokeModel body the call
  sent (`input.invokeModel`) or its Converse messages, system, tools and
  additional fields (`input.converse`). It is SigV4-signed for that host and
  region with the credentials the call was signed with (request keys or an
  assumed role), or sent with the call's Bedrock API key. Inference profiles
  are counted on their foundation model; an application inference profile
  only when the gateway resolved its model for the call.

Vertex AI and Bedrock are a separate opt-in:
`PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS` lists the providers counted
(comma-separated `anthropic`, `vertex-ai`, `bedrock`; default `anthropic`
only). Listing a cloud platform means count calls made with the gateway's
identities for that platform: they need IAM permission (`bedrock:CountTokens`,
the Vertex AI predict permission on the `count-tokens` model), appear in the
platform's audit logs and use its request quota.

No count is made for a custom host, a host whose region differs from the
call's location or `aws_region`, a non-AWS host, a call without a usable
credential, or a request body over `PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES`
(default 4 MiB, any provider). The count never follows a redirect. tryPost
records only references to the call; the counting body (and a Bedrock
signature) is built after the stream, only when the input was estimated, and
the record is dropped as soon as the stream summary is known.

Fire-and-forget and fail-open — never affects the response. Only POST traffic is
reported. The original `psTelemetryMiddleware` (`beforeRequest`/`afterResponse`)
is retained for non-Hono callers.

### Routing telemetry fields (gateway → collector)

When the router made a decision, the telemetry event carries:

- `requested_model` — what the caller asked for (e.g. `auto`)
- `served_model` — what actually ran (provider-echoed model, else the decision)
- `route_group` — the resolved group (`cheap` / `frontier` / ...)
- `route_reason` — why (`heuristic:simple`, `quality:critical`, `override`, `...+budget-clamp`)
- `route_est_cost` — the router's pre-flight USD estimate
- `baseline_id` / `counterfactual_cost` — with `PS_BASELINE_FILE` set to a
  frozen `baseline.v1` document (`schemas/baseline/`, written by the SDK's
  `freeze_baseline`), the baseline's id and what the call's tokens would have
  cost on the use case's baseline model at the baseline's frozen prices
  (`router/baseline.ts`, same rules and shared vectors as the SDK). Added at
  send time, so streamed calls are priced on their final usage. An invalid
  file (or one over 1 MiB) stops the gateway at startup.
- `route_sensitivity_level` / `route_sensitivity_source` — the call's
  effective sensitivity level and `declared` / `default` / `pii_escalated`
  (only under a policy with the policy stages; OTel: `ps.route.sensitivity_level`,
  `ps.route.sensitivity_source`)
- `route_mode` — `gateway` (the PRD 0001 §7.12 value for a gateway decision)

### Failover between routed models (#21)

When the router decides a call it also lists the ordered failover
candidates (`routeCandidates`, `psRoute.candidates`): the decided model, then
the other tiers of the served group, cheapest first, that pass the same data
policy and use-case bar and fit `X-PS-Max-Cost`. A fallback is always a model
the router could itself have picked; it never widens the constraint set.

`/v1/chat/completions` and `/v1/messages` run those candidates through the
`psFailover` engine (`router/failover.ts`), with the request's own provider
and credentials and `body.model` set per attempt:

| Upstream answer | What happens |
|---|---|
| 5xx, 408/504 (timeout), connection error | next candidate; counts against the candidate provider's circuit breaker |
| 429 | waits `Retry-After` once when it is at most 10 s, else next candidate |
| content-filter refusal, any other 4xx, guardrail denial, data-policy 403 | returned as is, no fallback |
| every candidate failed | the last upstream answer is returned |
| every candidate's breaker open | 503 `error.code: no_available_candidate`, no upstream call |

- Every attempt still goes through `tryPost`, so the data-policy gate checks
  the model the attempt actually runs, and the engine re-checks each
  candidate against the gate before calling it. A non-compliant model is never
  called. Under a data policy that includes the provider binding (#20): a
  candidate whose tier names another provider than the request's is skipped,
  not attempted, since every attempt goes to the request's provider; with
  no candidate left, the call gets a 403 `policy_violation`.
- The engine returns once the upstream answered with its headers; a streamed
  body is read after that, so nothing is retried once bytes may have reached
  the client.
- Breakers are per process and keyed by the tier's `provider` (else the
  request's gateway provider) plus the caller's scope (a digest of the
  gateway provider, credentials and upstream host), so one caller's failing
  key or custom host never opens another caller's breaker. Transitions are
  counted in `ps_gateway_circuit_breaker_transitions_total{provider,to}` on
  `/metrics` (the label is the provider alone).
- Telemetry: `attempts`, `retry_count` and `fallback_chain` come from the
  recorded attempts; `served_model` is the candidate that answered.

**Precedence with `x-portkey-config`.** A config that sets its own `strategy`
/ `targets` (fallback, load balance, conditional), `retry` attempts, or
`override_params.model` owns retries and fallbacks for that call: the router
sets the decided model as before and does not fail over, so a call is never
retried by both. A single-target config without `retry` is failed over like a
header-only request. Each fallback target in a config is still checked by the
data-policy gate.

When the gateway recorded upstream attempts (retries, fallback targets), the
event also carries `fallback_chain`: the error class of each failed attempt,
in order (`["server_error", "rate_limited"]`), or `[]` when the first attempt
succeeded. Classes only, never error messages. The collector stores all of
these on `ai_usage_events` (#25).

Calls on a text-generation surface (chat, completions, messages, responses)
also carry `outcome_signals` and `outcome_signals_version` (#44), named and
versioned as the SDK's: the sorted outcome classes the gateway can see —
`fallback` (a non-empty `fallback_chain`), `max_tokens` (a `length` /
`max_tokens` / `max_output_tokens` stop reason), `refusal` (a refusal or
content-filter stop reason, or a refusal in the answer), `stream_error` (a
stream that ended without its terminal event) and `abandoned` (the client
disconnected mid-stream) — or `[]` when none applied. Only stop reasons and
the presence of a refusal are read; no text leaves the gateway. The SDK-only
classes (`schema_invalid`, `tool_call_invalid`, `regenerate`, `retry`) need
the caller's intent or session and are not emitted here. A gateway cache hit
(`cost_source: cache`) carries no outcome signals: it is not a model call,
and its answer's outcome was reported by the call that filled the cache.

**Cache lookups (#33).** A call the response cache looked up (exact or
semantic; not `DISABLED`) carries `cache_status` (`HIT`, `MISS`,
`SEMANTIC HIT`, `SEMANTIC MISS`, `SEMANTIC BYPASS`, `REFRESH`) and
`est_tokens_saved` (request JSON characters / 4 on a hit, else 0) on its own
event. A hit is also priced at `cost: 0` with `cost_source: cache` and
`cache_saved_cost`. That is the only event: the gateway used to send a
separate cache-only event per lookup (no attribution, no call id, one per
failover attempt), which joined the wrong asset, counted as an extra request
and counted hits twice. The status is the final response's, so a call that
fell back to another target reports one lookup. A collector computing a hit
rate counts each event with a `cache_status` once: released gateways (up to
sdk v0.4.0) sent the cache-only event per lookup and no `cache_status` on the
call's event, so that count is right for them too.

## psBudget/ (spend budgets, #28, #29)

A `budget.v1` document (`schemas/budget/`, shared with the SDK: same
document, Redis counter keys, TTL rule and decision rules, checked against
`schemas/budget/vectors/`) inline in `PS_BUDGETS` or in a file named by
`PS_BUDGETS_FILE`, or the central policy's `budgets` section
(`../policyPull/`, which then replaces the local budgets; the namespace and
store stay these settings); an invalid document stops the gateway at
startup. Budgets limit USD (`limit_usd`) or tokens (`limit_tokens`, input
plus output, counted under the USD key with `:tokens` appended; mode `warn`
or `block`) per business unit (`X-PS-Business-Unit`), use case
(`X-PS-Use-Case`), owner (`X-PS-Owner`), team (`X-PS-Team`), project
(`X-PS-Project`), calling service (`X-PS-Service`), user (the verified OIDC
subject hash; no user without OIDC), requested model, or the whole
deployment (`global`; with one namespace per tenant, the tenant's budget),
by UTC day, ISO week or month.

| Variable | Default | Meaning |
|---|---|---|
| `PS_BUDGET_REDIS_URL` | `REDIS_CONNECTION_STRING` | The Redis every replica and SDK process shares counters through. Unset: in-memory, per replica |
| `PS_BUDGET_NAMESPACE` | the document's `namespace` | Overrides the counter namespace |
| `PS_BUDGET_RESERVATION_TTL_MS` | `900000` | How long an unsettled reservation holds budget (a replica that dies mid-call) |
| `PS_BUDGET_REDIS_TIMEOUT_MS` | `500` | Per-command Redis timeout |
| `PS_BUDGET_WEBHOOK_URL` | unset | POST each threshold crossing here (below). https only, through the egress check |
| `PS_BUDGET_WEBHOOK_SECRET` | unset | Signs the webhook (`Prompt-Shields-Signature: t=<unix>,v1=<HMAC-SHA256 hex of "<t>." + body>`, as the collector's webhooks) |
| `PS_BUDGET_WEBHOOK_ALLOW_HTTP` | off | `true` allows a plain http webhook URL |

Per billed call (chat, completions, messages, responses, embeddings, rerank,
images, audio, OCR) the middleware, mounted after the router and before
telemetry, reads the matching counters, decides, reserves the call's
estimate (the router's `route_est_cost`, else the pricing table on the
request) and, once the response or stream ends, settles the actual cost,
priced exactly as telemetry prices it (a failed call or a cache hit costs 0;
an unpriced call keeps its estimate).

With a central policy that has a `prices` section (#348), USD budgets use
the tenant's negotiated prices on both sides: the estimate (`./psBudget/prices.ts`,
the same matching and arithmetic as `../policyPull/prices.ts` and the
collector's `collector/prices.py`, over the estimate's own tokens) and the
route policy's tier costs the downgrade compares are repriced, and the
settled cost is the negotiated one telemetry reports. A per-1k override also
gives a model with no list price an estimate. Without a central policy, or
without an override for the model in force at the call's time, nothing
changes. Shared vectors: `budget_estimates` in
`schemas/pricing/negotiated-vectors.v1.json`.

- `warn`: never changes the call.
- `downgrade`: the least remaining amount of the matching downgrade budgets
  is a cost ceiling; a call estimated above it moves to the most capable
  cheaper model under it, else the cheapest, among the models the data policy
  (and a use-case eval set) allows; never a non-compliant one. The route
  reason gets `+budget-downgrade`.
- `block`: an exhausted budget answers HTTP 429 `budget_exceeded` with
  `budget_id`, `resets_at` and `Retry-After`.
- `on_store_error`: `open` serves calls with `budget_state: unknown` while
  Redis is unreachable; `closed` answers 503 `budget_store_unavailable` for
  block budgets and treats downgrade budgets as exhausted.

Gateway extension to the shared format: each call's estimate is reserved in a
sorted set at `{<counter key>}:res` (members `<uuid>|<usd>`, scored by expiry;
the hash tag keeps it in the counter's Redis Cluster slot). Reads add live
reservations to the counter, and a block budget's reservation is an atomic
check in one Lua script, so calls racing on several replicas see each other
and a limit is overrun by at most the estimate error of the calls admitted
before it. The SDK's built-in stores run the same scripts and use the same
set, so SDK calls and gateway calls see each other's in-flight estimates.
Token budgets reserve the estimated tokens (input estimate plus the output
cap) the same way.

**Threshold notifications** (`notify.ts`). The settle script returns the
counter's new value; when a settle moves it across a budget's `warn_at`
share or its limit, the gateway increments
`ps_gateway_budget_threshold_crossings_total{budget,window,threshold}`,
writes one JSON line (`"log.logger":"ps.budget"`, `type:
budget.threshold_crossed`, budget, threshold, scope, subject, window,
period, unit, limit, spend, namespace) and, with `PS_BUDGET_WEBHOOK_URL`,
POSTs that event there (one attempt, 5 s timeout, never failing the call).
The write is atomic, so with a shared Redis exactly one replica (or SDK
process, through its `on_threshold` callback) reports each crossing. The
alert rules `PromptShieldsBudgetNearLimit` and `PromptShieldsBudgetExhausted`
(`deploy/prometheus/alerts.yaml`, also in the Helm chart) fire on the spend
and limit gauges (USD and token budgets) at 80 % and 100 %. Each settle
also writes the settled counter to the spend gauge, so a call that crosses
a threshold shows on the next scrape (#387). Per-value budgets
(`subject: "*"`) have no spend gauge; `PromptShieldsBudgetSubjectNearLimit`
and `PromptShieldsBudgetSubjectExhausted` fire on their threshold crossings.
`psBudget.alerts.test.ts` generates `deploy/prometheus/budget-crossing.test.yaml`
from this middleware's metrics (a promtool test of the 80 % alert) and
fails when it is out of date.

Responses carry `x-ps-budget-state`; telemetry events carry `budget_state`
(`ok`, `warn`, `unknown`, `exceeded`), `budget_id` and `budget_action`
(`none`, `downgraded`). A refused call never reaches `ps-telemetry`, so
psBudget sends its event itself (`emitBudgetBlocked`): one event with
`budget_action: blocked` and `budget_state: exceeded` (429) or `unknown`
(503, `on_store_error: closed`), the budget id, the `X-PS-*` attribution, the
requested model and the call id (also returned as `X-PS-Call-Id`). No
provider was called, so it has no usage, latency, cost or served provider;
the collector counts it in `budget_blocked_requests`. It is still not a
security event. Prometheus (with `PS_METRICS_ENABLED`):
`ps_gateway_budget_decisions_total{budget,state,action}`,
`ps_gateway_budget_spend_usd{budget,window}` and
`ps_gateway_budget_spend_tokens{budget,window}` (budgets with a concrete
subject), `ps_gateway_budget_limit_usd{budget,window}`,
`ps_gateway_budget_limit_tokens{budget,window}`,
`ps_gateway_budget_threshold_crossings_total{budget,window,threshold}` and
`ps_gateway_budget_store_errors_total{store,op}`.

**Trust: the attributes are declared by the caller.** `X-PS-Business-Unit`,
`X-PS-Use-Case`, `X-PS-Team`, `X-PS-Project`, `X-PS-Service`, the requested
model and (without OIDC) `X-PS-Owner` are not authenticated: a
caller can send another value, or none, to move its spend to another budget
or out of one, so a `block` budget on those scopes caps cooperative callers,
not adversarial ones. What callers cannot dodge:

- `global` budgets (no header involved);
- `owner` budgets with OIDC on (`PS_OIDC_*`): the owner is the verified
  identity's subject hash (the 32-hex `x-ps-auth-subject` value, as in
  policy-denied responses) and `X-PS-Owner` is ignored. Use `subject: "*"`
  for one budget per user, or the hash for a single user;
- `user` budgets, which only match a verified OIDC identity (its subject
  hash).

Budget 429s count in `ps_gateway_rate_limited_total{source="budget"}` but
write no `rate_limit.hit` security event: a refusal by a spend budget is a
cost decision, not a security signal (`ps_gateway_budget_decisions_total`
has the detail).
After a downgrade, router failover only tries the picked model and router
candidates that cost no more than it.
