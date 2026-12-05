/**
 * OpenTelemetry GenAI spans from the gateway (#70).
 *
 * Opt-in: nothing is built or sent unless `PS_OTEL_ENDPOINT` (or the standard
 * `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) is set. One CLIENT span per LLM POST,
 * with attributes from the OTel GenAI semantic conventions 1.40
 * (`gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.*`,
 * `gen_ai.response.*`, `gen_ai.usage.*`, `error.type`), exported as
 * OTLP/HTTP JSON. The collector's `/ingest/otel/v1/traces` reads the same
 * names (`packages/collector/collector/otel_mapping.py`).
 *
 * Retries and fallbacks (#390): when the gateway made more than one upstream
 * attempt for the call (psAttempts), the span carries `ps.attempt.count` and
 * `ps.fallback_chain`, and each recorded attempt gets a child CLIENT span
 * (`buildAttemptSpans`: attempt number, provider, model, HTTP status,
 * latency, error class; no content, no error message). The children carry
 * no `gen_ai.*` attributes, so an OTLP consumer that bills GenAI spans still
 * sees one billed call per request.
 *
 * Served provider (#390): `gen_ai.provider.name` names the provider of the
 * request (`x-portkey-provider`, else the config's first target), as the
 * collector event's vendor and price do. When the gateway knows which
 * attempt answered (a successful last attempt), the span also carries
 * `ps.served.provider` / `ps.served.model`, which differ from it after a
 * fallback or with a load-balanced config. `gen_ai.provider.name` is left
 * as is so OTLP-ingested usage keeps the vendor and price of the gateway's
 * own event.
 *
 * Privacy: prompt and completion content (`gen_ai.input.messages`,
 * `gen_ai.output.messages`, `gen_ai.system_instructions`) is only attached
 * when `PS_OTEL_CAPTURE_CONTENT=true` (or the standard
 * `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`), matching the
 * SDK's `send_prompt_text=False` default.
 *
 * No dependencies: spans are plain OTLP JSON and sent with `fetch`, so this
 * runs on Node and Cloudflare Workers alike. Export is batched and fail-open.
 *
 * Egress (as the OTLP logs exporter): the endpoint must pass
 * `isSafeUpstreamURL` (no metadata, private or loopback addresses unless
 * listed in `TRUSTED_CUSTOM_HOSTS`), and sends go through
 * `guardedUpstreamFetch`, which never follows a redirect and (on Node)
 * refuses a name resolving to a link-local or metadata address, pinning the
 * connection to the checked address (#377). Spans for a refused endpoint are dropped
 * and counted (`reason="unsafe_endpoint"`); nothing is sent.
 *
 * Langfuse and other OTLP backends (#386): each span also carries the call's
 * cost from the shared price table (`gen_ai.usage.cost`, `ps.cost.usd`), the
 * caller's `X-PS-Session-Id` (`gen_ai.conversation.id`, `session.id`) and a
 * hash of the user (`ps.user.hash`, `user.id`: the OIDC subject hash, else the
 * hash of the caller-declared, unverified `X-PS-User-Id`, which never
 * replaces a verified subject; the raw id is never sent). The `X-PS-User-Id`
 * hash is HMAC-SHA-256 keyed with `PS_USER_HASH_SALT` (the same key and
 * algorithm as the SDK's OTLP user hash, so both sides agree); unset, it stays
 * plain SHA-256 as before, which can be reversed for guessable ids such as
 * emails, and the gateway warns once. With
 * `PS_OTEL_LANGFUSE=true` the `langfuse.*` attributes Langfuse maps are added,
 * and the endpoint and Basic auth can come from `LANGFUSE_PUBLIC_KEY`,
 * `LANGFUSE_SECRET_KEY` and `LANGFUSE_HOST`. Captured content (opt-in) goes
 * through the `/log/stream` PII redaction (`redactPiiDeep`) first.
 */

import {
  PSEUDONYMISED_KEY,
  PseudonymisedMark,
} from './psPseudonymise/contextKeys';
import {
  apiSurfaceOf,
  extractPSHeaders,
  providerFromHeaders,
  reportsOwnUsage,
  requestBodyForTelemetry,
} from './ps-telemetry';
import {
  inputTokensOf,
  observeStream,
  StreamSummary,
} from './psStreamObserver';
import { telemetryDroppedTotal } from './psMetrics/security';
import { costFields } from './psPricing';
import { detectVendor } from './ps-telemetry';
import { usageDetailsOf } from './psStreamObserver';
import { redactPiiDeep } from './log';
import {
  AttemptRecord,
  attemptCountOf,
  attemptEndTimesOf,
  attemptsOf,
} from './psAttempts';
import { isSafeUpstreamURL } from './requestValidator';
import { guardedUpstreamFetch } from '../utils/egressFetch';
import { traceContextOf } from './psTraceContext';
import { scrubOutput } from './psGuardrails/scrub';

export interface OtelConfig {
  endpoint: string;
  headers: Record<string, string>;
  serviceName: string;
  captureContent: boolean;
  maxBatch: number;
  flushMs: number;
  maxQueue: number;
  /** Add the `langfuse.*` attributes (PS_OTEL_LANGFUSE=true). */
  langfuse?: boolean;
  /** HMAC key for the `X-PS-User-Id` hash (PS_USER_HASH_SALT). */
  userHashSalt?: string;
}

const truthy = (v?: string) => /^(1|true|yes|on)$/i.test((v || '').trim());

const posInt = (v: string | undefined, dflt: number) => {
  const n = Number(v);
  return Number.isInteger(n) && n > 0 ? n : dflt;
};

/** `k1=v1,k2=v2` as in OTEL_EXPORTER_OTLP_HEADERS. */
export function parseHeaderList(raw?: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const pair of (raw || '').split(',')) {
    const i = pair.indexOf('=');
    if (i <= 0) continue;
    const k = pair.slice(0, i).trim();
    const v = pair.slice(i + 1).trim();
    if (!k) continue;
    try {
      out[k] = decodeURIComponent(v);
    } catch {
      // Malformed %-escape: keep the raw value rather than crash startup.
      out[k] = v;
    }
  }
  return out;
}

/** Exporter settings from the environment, or null when OTel is off. */
export function otelConfig(
  env: Record<string, string | undefined> = process.env
): OtelConfig | null {
  const psEndpoint = (env.PS_OTEL_ENDPOINT || '').trim();
  const langfuse = truthy(env.PS_OTEL_LANGFUSE);
  const langfuseKeys =
    langfuse && env.LANGFUSE_PUBLIC_KEY && env.LANGFUSE_SECRET_KEY;
  let endpoint =
    psEndpoint || (env.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT || '').trim();
  // Langfuse preset (#386): with no endpoint of its own, the project's
  // OTel endpoint, authenticated with its public and secret keys.
  const useLangfuseKeys = !endpoint && langfuseKeys;
  if (useLangfuseKeys) {
    const host = (
      env.LANGFUSE_HOST ||
      env.LANGFUSE_BASE_URL ||
      'https://cloud.langfuse.com'
    )
      .trim()
      .replace(/\/+$/, '');
    endpoint = `${host}/api/public/otel/v1/traces`;
  }
  if (!endpoint) return null;
  const headers = useLangfuseKeys
    ? {
        Authorization: `Basic ${btoa(
          `${env.LANGFUSE_PUBLIC_KEY}:${env.LANGFUSE_SECRET_KEY}`
        )}`,
      }
    : parseHeaderList(
        env.PS_OTEL_HEADERS || env.OTEL_EXPORTER_OTLP_TRACES_HEADERS
      );
  // Sending to the PS collector: reuse the gateway's tenant ingest key. Only
  // for the PS-specific PS_OTEL_ENDPOINT: the generic OTEL_* endpoint is often
  // set platform-wide for a third-party backend, which must never receive it.
  if (
    psEndpoint &&
    env.PS_API_KEY &&
    !Object.keys(headers).some((k) => k.toLowerCase() === 'authorization')
  ) {
    headers.Authorization = `Bearer ${env.PS_API_KEY}`;
  }
  return {
    endpoint,
    headers,
    serviceName: env.OTEL_SERVICE_NAME || 'prompt-shields-gateway',
    captureContent:
      truthy(env.PS_OTEL_CAPTURE_CONTENT) ||
      truthy(env.OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT),
    maxBatch: posInt(env.PS_OTEL_MAX_BATCH, 64),
    flushMs: posInt(env.PS_OTEL_FLUSH_MS, 5000),
    maxQueue: posInt(env.PS_OTEL_MAX_QUEUE, 2048),
    langfuse,
    userHashSalt: (env.PS_USER_HASH_SALT || '').trim() || undefined,
  };
}

// ---------------------------------------------------------------------------
// Semantic-convention mapping
// ---------------------------------------------------------------------------

/**
 * Gateway provider ids to `gen_ai.provider.name` well-known values (semconv
 * 1.40). Anything else is passed through as-is.
 */
const PROVIDER_NAMES: Record<string, string> = {
  openai: 'openai',
  anthropic: 'anthropic',
  bedrock: 'aws.bedrock',
  'azure-openai': 'azure.ai.openai',
  'azure-ai': 'azure.ai.inference',
  google: 'gcp.gemini',
  'vertex-ai': 'gcp.vertex_ai',
  cohere: 'cohere',
  deepseek: 'deepseek',
  groq: 'groq',
  'mistral-ai': 'mistral_ai',
  'perplexity-ai': 'perplexity',
  'x-ai': 'x_ai',
  watsonx: 'ibm.watsonx.ai',
};

export function semconvProviderName(provider?: string): string {
  const p = (provider || '').trim().toLowerCase();
  if (!p) return 'unknown';
  return PROVIDER_NAMES[p] ?? p;
}

/** `gen_ai.operation.name` for a gateway API surface. */
const OPERATION_NAMES: Record<string, string> = {
  chat: 'chat',
  messages: 'chat',
  responses: 'chat',
  completions: 'text_completion',
  embeddings: 'embeddings',
  images: 'generate_content',
};

export function semconvOperationName(surface?: string): string | undefined {
  if (!surface) return undefined;
  return OPERATION_NAMES[surface] ?? surface;
}

/**
 * Provider finish/stop reasons normalised to the semconv output-message
 * values: stop, length, content_filter, tool_call, error.
 */
export function normalizeFinishReason(reason: unknown): string | undefined {
  if (typeof reason !== 'string' || !reason) return undefined;
  switch (reason.toLowerCase()) {
    case 'stop':
    case 'end_turn':
    case 'stop_sequence':
    case 'completed':
    case 'finish_reason_stop':
      return 'stop';
    case 'length':
    case 'max_tokens':
    case 'max_output_tokens':
    case 'model_context_window_exceeded':
      return 'length';
    case 'tool_calls':
    case 'tool_use':
    case 'function_call':
      return 'tool_call';
    case 'content_filter':
    case 'refusal':
    case 'safety':
      return 'content_filter';
    case 'error':
    case 'failed':
      return 'error';
    default:
      return reason.toLowerCase();
  }
}

/** Finish reasons from Chat Completions, Messages or Responses bodies. */
export function finishReasonsOf(body: any): string[] {
  const raw: unknown[] = [];
  if (Array.isArray(body?.choices)) {
    for (const ch of body.choices) raw.push(ch?.finish_reason);
  } else if (body?.stop_reason !== undefined) {
    raw.push(body.stop_reason);
  } else if (body?.object === 'response') {
    raw.push(body.incomplete_details?.reason ?? body.status);
  }
  return raw.map(normalizeFinishReason).filter((r): r is string => !!r);
}

/** `error.type` for a failed request: the provider's error type, else status. */
export function errorTypeOf(status: number, body: any): string | undefined {
  if (status < 400) return undefined;
  const t = body?.error?.type ?? body?.error?.code;
  return typeof t === 'string' && t ? t : String(status);
}

// ---- Content (opt-in only) -------------------------------------------------

function textParts(content: any): any[] {
  if (typeof content === 'string') return [{ type: 'text', content }];
  if (!Array.isArray(content)) return [];
  return content.map((p: any) => {
    if (typeof p === 'string') return { type: 'text', content: p };
    if (
      p?.type === 'text' ||
      p?.type === 'input_text' ||
      p?.type === 'output_text'
    )
      return { type: 'text', content: p.text };
    if (p?.type === 'tool_use')
      return { type: 'tool_call', id: p.id, name: p.name, arguments: p.input };
    if (p?.type === 'tool_result')
      return {
        type: 'tool_call_response',
        id: p.tool_use_id,
        response: p.content,
      };
    return { type: p?.type ?? 'unknown' };
  });
}

/** A chat / Messages message in the semconv 1.40 structured shape. */
function toSemconvMessage(m: any): any {
  const parts = textParts(m?.content);
  for (const tc of Array.isArray(m?.tool_calls) ? m.tool_calls : []) {
    let args: any = tc?.function?.arguments;
    try {
      args = typeof args === 'string' ? JSON.parse(args) : args;
    } catch {
      /* keep the raw string */
    }
    parts.push({
      type: 'tool_call',
      id: tc?.id,
      name: tc?.function?.name,
      arguments: args,
    });
  }
  if (m?.role === 'tool') {
    return {
      role: 'tool',
      parts: [
        { type: 'tool_call_response', id: m.tool_call_id, response: m.content },
      ],
    };
  }
  return { role: m?.role ?? 'user', parts };
}

/** Content attributes (only called when content capture is on). */
export function contentAttributes(
  requestBody: any,
  responseBody: any
): Record<string, string> {
  const out: Record<string, string> = {};
  const system: any[] = [];
  const input: any[] = [];
  if (requestBody?.system !== undefined)
    system.push(...textParts(requestBody.system));
  if (typeof requestBody?.instructions === 'string')
    system.push({ type: 'text', content: requestBody.instructions });
  if (Array.isArray(requestBody?.messages)) {
    for (const m of requestBody.messages) {
      if (m?.role === 'system' || m?.role === 'developer')
        system.push(...textParts(m.content));
      else input.push(toSemconvMessage(m));
    }
  } else if (
    requestBody?.input !== undefined ||
    requestBody?.prompt !== undefined
  ) {
    const raw = requestBody.input ?? requestBody.prompt;
    if (Array.isArray(raw) && raw.every((x: any) => x?.role))
      input.push(...raw.map(toSemconvMessage));
    else
      input.push({
        role: 'user',
        parts: textParts(Array.isArray(raw) ? raw : String(raw)),
      });
  }
  const output: any[] = [];
  if (Array.isArray(responseBody?.choices)) {
    for (const ch of responseBody.choices) {
      const msg = ch?.message
        ? toSemconvMessage(ch.message)
        : { role: 'assistant', parts: textParts(ch?.text ?? '') };
      output.push({
        ...msg,
        finish_reason: normalizeFinishReason(ch?.finish_reason),
      });
    }
  } else if (
    responseBody?.type === 'message' &&
    Array.isArray(responseBody.content)
  ) {
    output.push({
      role: 'assistant',
      parts: textParts(responseBody.content),
      finish_reason: normalizeFinishReason(responseBody.stop_reason),
    });
  } else if (
    responseBody?.object === 'response' &&
    Array.isArray(responseBody.output)
  ) {
    for (const item of responseBody.output) {
      if (item?.type === 'message')
        output.push({ role: 'assistant', parts: textParts(item.content) });
      else if (item?.type === 'function_call')
        output.push({
          role: 'assistant',
          parts: [
            {
              type: 'tool_call',
              id: item.call_id,
              name: item.name,
              arguments: item.arguments,
            },
          ],
        });
    }
  }
  if (system.length) out['gen_ai.system_instructions'] = JSON.stringify(system);
  if (input.length) out['gen_ai.input.messages'] = JSON.stringify(input);
  if (output.length) out['gen_ai.output.messages'] = JSON.stringify(output);
  return out;
}

// ---------------------------------------------------------------------------
// Span building
// ---------------------------------------------------------------------------

type AttrValue = string | number | boolean | string[];

export function toOtlpAttributes(attrs: Record<string, AttrValue | undefined>) {
  const out: any[] = [];
  for (const [key, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === '') continue;
    let value: any;
    if (Array.isArray(v)) {
      if (!v.length) continue;
      value = { arrayValue: { values: v.map((s) => ({ stringValue: s })) } };
    } else if (typeof v === 'boolean') value = { boolValue: v };
    else if (typeof v === 'number')
      value = Number.isInteger(v)
        ? { intValue: String(v) }
        : { doubleValue: v };
    else value = { stringValue: v };
    out.push({ key, value });
  }
  return out;
}

const hex = (bytes: number) => {
  const b = new Uint8Array(bytes);
  crypto.getRandomValues(b);
  return Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
};

/** W3C `traceparent` → trace id and parent span id, when well-formed. */
export function parseTraceparent(
  header?: string
): { traceId: string; parentSpanId: string } | undefined {
  const m = (header || '')
    .trim()
    .match(/^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$/);
  if (!m || /^0+$/.test(m[1]) || /^0+$/.test(m[2])) return undefined;
  return { traceId: m[1], parentSpanId: m[2] };
}

const nanos = (ms: number) => `${Math.floor(ms)}000000`;

export interface SpanInput {
  path: string;
  headers: Record<string, string | undefined>;
  status: number;
  startMs: number;
  endMs: number;
  requestBody?: any;
  responseBody?: any;
  /**
   * The response body for content capture when it differs from
   * responseBody (PS fork #349: redacted by the output guardrails;
   * undefined when they denied it). Absent: responseBody.
   */
  contentResponseBody?: any;
  stream?: StreamSummary;
  route?: {
    requestedModel?: string;
    group?: string;
    reason?: string;
    sensitivityLevel?: string;
    sensitivitySource?: string;
  };
  captureContent?: boolean;
  /** `X-PS-Session-Id` is read from `headers`; this is the user's hash. */
  userHash?: string;
  /** Add the `langfuse.*` attributes. */
  langfuse?: boolean;
  /** Upstream attempts for the call (psAttempts), oldest first. */
  attempts?: AttemptRecord[];
  /** Epoch ms at which each attempt ended, index-aligned with `attempts`. */
  attemptEndMs?: number[];
  /** Total attempts, including any beyond the recorded ones. */
  attemptCount?: number;
  /** The request's trace context (psTraceContext.ts); else from headers. */
  trace?: { traceId: string; spanId: string; parentSpanId?: string };
  /** Distinct PII values psPseudonymise replaced (#350); a count only. */
  pseudonymisedEntities?: number;
}

/** Attempts made for the call, including any beyond the recorded ones. */
const attemptTotal = (input: SpanInput): number =>
  Math.max(input.attemptCount ?? 0, input.attempts?.length ?? 0);

/**
 * Whether the call was retried or fell back. A call served by its first
 * attempt (nearly all calls) stays exactly one span, as before #390.
 */
const retried = (input: SpanInput): boolean =>
  !!input.attempts?.length && attemptTotal(input) > 1;

/**
 * The attempt that answered the call: the last recorded attempt, when it
 * succeeded, the call succeeded and no attempt went unrecorded. Undefined
 * otherwise (nothing answered, or it is not known which attempt did).
 */
export function servedAttempt(input: SpanInput): AttemptRecord | undefined {
  const attempts = input.attempts;
  if (!attempts?.length || attemptTotal(input) !== attempts.length)
    return undefined;
  if (!(input.status >= 200 && input.status < 400)) return undefined;
  const last = attempts[attempts.length - 1];
  if (last.error_class) return undefined;
  if (typeof last.status === 'number' && last.status >= 400) return undefined;
  return last;
}

/**
 * One child span per upstream attempt of a retried or failed-over call (#390), under its GenAI
 * span: the OTel HTTP convention of one client span per (re)sent request,
 * with `http.request.resend_count` for retries. They carry no `gen_ai.*`
 * attribute on purpose: an OTLP consumer that bills GenAI spans (the
 * collector's usage mapping among them) must still see one billed call, so
 * the attempt's provider and model go in `ps.attempt.provider` /
 * `ps.attempt.model`, which the collector's trace store reads (#399).
 * Metadata only: no content, no error message, no upstream URL.
 */
export function buildAttemptSpans(
  input: SpanInput,
  parent: BuiltSpan
): BuiltSpan[] {
  if (!retried(input)) return [];
  const attempts = input.attempts || [];
  const startMs = input.startMs;
  const endMs = Math.max(input.endMs, input.startMs);
  const clamp = (ms: number) => Math.min(Math.max(ms, startMs), endMs);
  return attempts.map((a, i) => {
    const end = input.attemptEndMs?.[i];
    const endAt = clamp(
      typeof end === 'number' && Number.isFinite(end) ? end : endMs
    );
    const latency =
      typeof a.latency_ms === 'number' && Number.isFinite(a.latency_ms)
        ? Math.max(0, a.latency_ms)
        : 0;
    const startAt = clamp(endAt - latency);
    const span: any = {
      traceId: parent.span.traceId,
      spanId: hex(8),
      parentSpanId: parent.span.spanId,
      name: `attempt ${a.attempt}`,
      kind: 3, // SPAN_KIND_CLIENT
      startTimeUnixNano: nanos(startAt),
      endTimeUnixNano: nanos(endAt),
      attributes: toOtlpAttributes({
        'ps.attempt.number': a.attempt,
        'ps.attempt.provider': a.provider
          ? semconvProviderName(a.provider)
          : undefined,
        'ps.attempt.model': a.model,
        'http.request.resend_count': a.attempt > 1 ? a.attempt - 1 : undefined,
        'http.response.status_code': a.status,
        'error.type': a.error_class,
        'ps.attempt.latency_ms': a.latency_ms,
      }),
      status: a.error_class ? { code: 2, message: a.error_class } : { code: 0 },
    };
    return { span, environment: parent.environment };
  });
}

export interface BuiltSpan {
  span: any;
  /** Per-request `deployment.environment.name` (resource attribute). */
  environment?: string;
}

/** One OTLP JSON span for a gateway LLM call, or undefined if not one. */
export function buildGenAISpan(input: SpanInput): BuiltSpan | undefined {
  const surface = apiSurfaceOf(input.path);
  const operation = semconvOperationName(surface);
  if (!operation) return undefined;

  const req = input.requestBody;
  const res = input.responseBody;
  const requestModel =
    input.route?.requestedModel ||
    (typeof req?.model === 'string' ? req.model : undefined);
  const usage = res?.usage;
  const tokensIn = input.stream?.tokens_in ?? inputTokensOf(usage);
  const tokensOut =
    input.stream?.tokens_out ??
    usage?.completion_tokens ??
    usage?.output_tokens;
  const errorType =
    errorTypeOf(input.status, res) ??
    (input.stream?.truncated ? 'stream_truncated' : undefined);
  const ps = extractPSHeaders(input.headers);
  const responseModel =
    input.stream?.model ??
    (typeof res?.model === 'string' ? res.model : undefined);
  const details = input.stream ? input.stream.details : usageDetailsOf(usage);
  // The collector event's cost (#71), from the same price table.
  const { cost } = costFields(
    detectVendor('', providerFromHeaders(input.headers)),
    requestModel,
    responseModel,
    { tokens_in: tokensIn, tokens_out: tokensOut, ...(details || {}) }
  );
  const session = sessionIdOf(input.headers);
  const served = servedAttempt(input);

  const attrs: Record<string, AttrValue | undefined> = {
    'gen_ai.operation.name': operation,
    'gen_ai.provider.name': semconvProviderName(
      providerFromHeaders(input.headers)
    ),
    'gen_ai.request.model': requestModel,
    'gen_ai.request.max_tokens':
      req?.max_tokens ?? req?.max_completion_tokens ?? req?.max_output_tokens,
    'gen_ai.request.temperature': req?.temperature,
    'gen_ai.request.top_p': req?.top_p,
    'gen_ai.request.top_k': req?.top_k,
    'gen_ai.request.frequency_penalty': req?.frequency_penalty,
    'gen_ai.request.presence_penalty': req?.presence_penalty,
    'gen_ai.request.seed': req?.seed,
    'gen_ai.request.choice.count':
      typeof req?.n === 'number' && req.n !== 1 ? req.n : undefined,
    'gen_ai.response.model': responseModel,
    'gen_ai.response.id': typeof res?.id === 'string' ? res.id : undefined,
    'gen_ai.response.finish_reasons': finishReasonsOf(res),
    'gen_ai.usage.input_tokens': tokensIn,
    'gen_ai.usage.output_tokens': tokensOut,
    'gen_ai.usage.cache_read.input_tokens':
      usage?.cache_read_input_tokens ??
      usage?.prompt_tokens_details?.cached_tokens ??
      usage?.input_tokens_details?.cached_tokens,
    'gen_ai.usage.cache_creation.input_tokens':
      usage?.cache_creation_input_tokens,
    'gen_ai.usage.cost': cost,
    'gen_ai.conversation.id': session,
    'session.id': session,
    'ps.user.hash': input.userHash,
    'user.id': input.userHash,
    'ps.cost.usd': cost,
    'http.response.status_code': input.status,
    'error.type': errorType,
    // Prompt Shields business context (X-PS-* headers) and routing.
    'ps.api_surface': surface,
    'ps.business_unit': ps.business_unit,
    'ps.use_case': ps.use_case_name,
    'ps.owner': ps.owner_email,
    'ps.data_classification': ps.data_classification,
    'ps.route.group': input.route?.group,
    'ps.route.reason': input.route?.reason,
    'ps.route.sensitivity_level': input.route?.sensitivityLevel,
    'ps.route.sensitivity_source': input.route?.sensitivitySource,
    'ps.stream': input.stream ? true : undefined,
    'ps.stream.truncated': input.stream?.truncated || undefined,
    'ps.stream.cancelled': input.stream?.cancelled || undefined,
    // #389: whether the token counts are the provider's or estimated.
    'ps.usage_source': input.stream?.usageSource,
    // #350: values the gateway replaced with placeholders (a count only).
    'ps.pseudonymised.entities': input.pseudonymisedEntities,
    // Retries and fallbacks (#390), as the telemetry event's fields.
    // Only set when the call was retried or fell back (attemptTotal > 1).
    'ps.attempt.count': retried(input) ? attemptTotal(input) : undefined,
    'ps.fallback_chain': retried(input)
      ? input
          .attempts!.map((a) => a.error_class)
          .filter((e): e is string => typeof e === 'string')
      : undefined,
    // The provider and model that answered (#390); gen_ai.provider.name
    // stays the request's provider, which the event's vendor and price use.
    'ps.served.provider': served?.provider
      ? semconvProviderName(served.provider)
      : undefined,
    'ps.served.model': served?.model,
  };
  // Numeric attributes only take finite numbers (clients send anything).
  for (const k of Object.keys(attrs)) {
    const numeric =
      (k.startsWith('gen_ai.request.') && k !== 'gen_ai.request.model') ||
      k.startsWith('gen_ai.usage.');
    const v = attrs[k];
    if (numeric && !(typeof v === 'number' && Number.isFinite(v)))
      attrs[k] = undefined;
  }
  let content: Record<string, string> = {};
  if (input.captureContent && !input.stream) {
    // The response as the output guardrails left it (#349), then the
    // /log/stream PII redaction (#337).
    content = contentAttributes(
      redactPiiDeep(req),
      redactPiiDeep(
        'contentResponseBody' in input ? input.contentResponseBody : res
      )
    );
    Object.assign(attrs, content);
  }
  if (input.langfuse) {
    Object.assign(
      attrs,
      langfuseAttributes({
        model: responseModel ?? requestModel,
        name: requestModel ? `${operation} ${requestModel}` : operation,
        tokensIn: attrs['gen_ai.usage.input_tokens'] as number | undefined,
        tokensOut: attrs['gen_ai.usage.output_tokens'] as number | undefined,
        cost,
        session,
        userHash: input.userHash,
        environment: ps.environment,
        input: content['gen_ai.input.messages'],
        output: content['gen_ai.output.messages'],
      })
    );
  }

  const parent = input.trace
    ? input.trace.parentSpanId
      ? { traceId: input.trace.traceId, parentSpanId: input.trace.parentSpanId }
      : undefined
    : parseTraceparent(input.headers['traceparent']);
  const span: any = {
    traceId: input.trace?.traceId ?? parent?.traceId ?? hex(16),
    spanId: input.trace?.spanId ?? hex(8),
    name: requestModel ? `${operation} ${requestModel}` : operation,
    kind: 3, // SPAN_KIND_CLIENT
    startTimeUnixNano: nanos(input.startMs),
    endTimeUnixNano: nanos(Math.max(input.endMs, input.startMs)),
    attributes: toOtlpAttributes(attrs),
    status: errorType ? { code: 2, message: errorType } : { code: 0 },
  };
  if (parent) span.parentSpanId = parent.parentSpanId;
  return { span, environment: ps.environment };
}

/** `X-PS-Session-Id`, when it is a plausible id (1-256 printable chars). */
export function sessionIdOf(
  headers: Record<string, string | undefined>
): string | undefined {
  const v = (headers['x-ps-session-id'] || '').trim();
  return v && v.length <= 256 && /^[\x21-\x7e]+$/.test(v) ? v : undefined;
}

/** Hex SHA-256 of a user id (never sent itself). */
export async function userIdHash(id: string, salt?: string): Promise<string> {
  const data = new TextEncoder().encode(id);
  const digest = salt
    ? await crypto.subtle.sign(
        'HMAC',
        await crypto.subtle.importKey(
          'raw',
          new TextEncoder().encode(salt),
          { name: 'HMAC', hash: 'SHA-256' },
          false,
          ['sign']
        ),
        data
      )
    : await crypto.subtle.digest('SHA-256', data);
  return Array.from(new Uint8Array(digest), (b) =>
    b.toString(16).padStart(2, '0')
  ).join('');
}

let warnedUnsalted = false;

/** Test helper: warn about an unsalted user hash again. */
export function _resetUserHashWarningForTests() {
  warnedUnsalted = false;
}

/**
 * The span's user hash: the OIDC subject hash (unless
 * PS_OIDC_TELEMETRY_SUBJECT=off), else the hash of `X-PS-User-Id`:
 * HMAC-SHA-256 keyed with `salt` (PS_USER_HASH_SALT), or plain SHA-256 with a
 * one-time warning when no salt is set (backwards compatible).
 */
export async function userHashOf(
  headers: Record<string, string | undefined>,
  oidcIdentity?: {
    subjectHash?: string;
    config?: { telemetrySubject?: string };
  },
  salt?: string
): Promise<string | undefined> {
  if (oidcIdentity?.subjectHash) {
    return oidcIdentity.config?.telemetrySubject === 'off'
      ? undefined
      : oidcIdentity.subjectHash;
  }
  const raw = (headers['x-ps-user-id'] || '').trim();
  if (!raw) return undefined;
  if (!salt && !warnedUnsalted) {
    warnedUnsalted = true;
    console.warn(
      '[PS OTel] PS_USER_HASH_SALT is not set: X-PS-User-Id is exported as an ' +
        'unsalted SHA-256, which can be reversed for guessable ids such as ' +
        'emails. Set PS_USER_HASH_SALT to a secret to export an HMAC instead.'
    );
  }
  return userIdHash(raw, salt);
}

/** The `langfuse.*` span attributes Langfuse's OTel ingestion maps. */
export function langfuseAttributes(a: {
  model?: string;
  name: string;
  tokensIn?: number;
  tokensOut?: number;
  cost?: number;
  session?: string;
  userHash?: string;
  environment?: string;
  input?: string;
  output?: string;
}): Record<string, AttrValue | undefined> {
  const usage: Record<string, number> = {};
  if (a.tokensIn !== undefined) usage.input = a.tokensIn;
  if (a.tokensOut !== undefined) usage.output = a.tokensOut;
  return {
    'langfuse.observation.type': 'generation',
    'langfuse.observation.model.name': a.model,
    'langfuse.observation.usage_details': Object.keys(usage).length
      ? JSON.stringify(usage)
      : undefined,
    'langfuse.observation.cost_details':
      a.cost !== undefined ? JSON.stringify({ total: a.cost }) : undefined,
    'langfuse.session.id': a.session,
    'langfuse.user.id': a.userHash,
    'langfuse.environment': a.environment,
    'langfuse.trace.name': a.name,
    'langfuse.observation.input': a.input,
    'langfuse.observation.output': a.output,
  };
}

// ---------------------------------------------------------------------------
// Batched OTLP/HTTP JSON exporter
// ---------------------------------------------------------------------------

const SCOPE = { name: 'prompt-shields-gateway', version: '1' };
const SCHEMA_URL = 'https://opentelemetry.io/schemas/1.40.0';

/** ExportTraceServiceRequest JSON, one resource per environment. */
export function buildExportRequest(spans: BuiltSpan[], serviceName: string) {
  const byEnv = new Map<string, any[]>();
  for (const s of spans) {
    const k = s.environment ?? '';
    if (!byEnv.has(k)) byEnv.set(k, []);
    byEnv.get(k)!.push(s.span);
  }
  return {
    resourceSpans: [...byEnv.entries()].map(([environment, list]) => ({
      resource: {
        attributes: toOtlpAttributes({
          'service.name': serviceName,
          'deployment.environment.name': environment || undefined,
        }),
      },
      scopeSpans: [{ scope: SCOPE, schemaUrl: SCHEMA_URL, spans: list }],
      schemaUrl: SCHEMA_URL,
    })),
  };
}

type FetchFn = (url: string, init: RequestInit) => Promise<Response>;

export class OtlpJsonExporter {
  private queue: BuiltSpan[] = [];
  private timer: any;
  private warned = false;

  constructor(
    private config: OtelConfig,
    // #377: resolve-and-check (no link-local / metadata address), pinned.
    private fetchFn: FetchFn = guardedUpstreamFetch
  ) {}

  get pending() {
    return this.queue.length;
  }

  /**
   * Queue a span. When `waitUntil` is given (Workers), the queue is flushed
   * now and the send is kept alive past the response, because an isolate's
   * timers are not guaranteed to run between requests. On Node, spans are
   * flushed when `maxBatch` is reached or after `flushMs`.
   */
  enqueue(span: BuiltSpan, waitUntil?: (p: Promise<unknown>) => void) {
    this.queue.push(span);
    if (this.queue.length > this.config.maxQueue) {
      const dropped = this.queue.length - this.config.maxQueue;
      this.queue.splice(0, dropped);
      telemetryDroppedTotal.inc(
        { sink: 'otel', reason: 'queue_full' },
        dropped
      );
    }
    if (waitUntil) {
      waitUntil(this.flush());
    } else if (this.queue.length >= this.config.maxBatch) {
      this.flush();
    } else if (!this.timer) {
      this.timer = setTimeout(() => {
        this.timer = undefined;
        this.flush();
      }, this.config.flushMs);
      this.timer?.unref?.();
    }
  }

  /**
   * Send everything queued. Never throws; failed batches are dropped and
   * counted in ps_gateway_telemetry_dropped_total{sink="otel"}.
   */
  async flush(): Promise<void> {
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    const sends: Promise<void>[] = [];
    while (this.queue.length) {
      sends.push(this.send(this.queue.splice(0, this.config.maxBatch)));
    }
    await Promise.all(sends);
  }

  private async send(batch: BuiltSpan[]): Promise<void> {
    // Checked per send: TRUSTED_CUSTOM_HOSTS is read from the environment.
    if (!isSafeUpstreamURL(this.config.endpoint)) {
      telemetryDroppedTotal.inc(
        { sink: 'otel', reason: 'unsafe_endpoint' },
        batch.length
      );
      this.warn(
        'endpoint is not an allowed egress target (list private or ' +
          'loopback hosts in TRUSTED_CUSTOM_HOSTS)'
      );
      return;
    }
    try {
      const timeout = (AbortSignal as any).timeout?.(10_000);
      const res = await this.fetchFn(this.config.endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...this.config.headers },
        body: JSON.stringify(
          buildExportRequest(batch, this.config.serviceName)
        ),
        ...(timeout ? { signal: timeout } : {}),
      });
      try {
        await res.body?.cancel();
      } catch {
        /* nothing to discard */
      }
      // A 3xx is never followed: upstreamFetch turns it into an error.
      if (!res.ok) {
        telemetryDroppedTotal.inc(
          { sink: 'otel', reason: 'http_error' },
          batch.length
        );
        this.warn(`HTTP ${res.status}`);
      }
    } catch (err) {
      telemetryDroppedTotal.inc(
        { sink: 'otel', reason: 'send_failed' },
        batch.length
      );
      this.warn(err);
    }
  }

  private warn(detail: unknown) {
    if (this.warned) return;
    this.warned = true;
    console.warn(
      '[PS OTel] span export failed (further failures muted):',
      detail
    );
  }
}

let shared: { config: OtelConfig; exporter: OtlpJsonExporter } | undefined;

/**
 * One exporter per process for a given config, so the LLM spans and the MCP
 * proxy spans (`../mcp/otel.ts`) share a queue and batches.
 */
export function sharedOtlpExporter(config: OtelConfig): OtlpJsonExporter {
  if (
    !shared ||
    shared.config.endpoint !== config.endpoint ||
    shared.config.serviceName !== config.serviceName
  )
    shared = { config, exporter: new OtlpJsonExporter(config) };
  return shared.exporter;
}

// ---------------------------------------------------------------------------
// Hono middleware
// ---------------------------------------------------------------------------

/**
 * Emits one GenAI span per LLM POST. Mount only when `otelConfig()` is
 * non-null (see src/index.ts). Fail-open: never affects the response.
 */
export function psOtel(
  config: OtelConfig,
  exporter = sharedOtlpExporter(config)
) {
  return async (c: any, next: any) => {
    const startMs = Date.now();
    await next();
    if (c.req.method !== 'POST') return;
    try {
      const url = new URL(c.req.url);
      if (!semconvOperationName(apiSurfaceOf(url.pathname))) return;
      // A cancel (#73) is not a model call; its create call has the span.
      if (!reportsOwnUsage(url.pathname)) return;
      const headers = Object.fromEntries(c.req.raw.headers) as Record<
        string,
        string
      >;

      let responseBody: any;
      if (
        (c.res.headers.get('content-type') || '').includes('application/json')
      ) {
        try {
          responseBody = await c.res.clone().json();
        } catch {
          responseBody = undefined;
        }
      }
      // PS fork (#349): captured content follows the output guardrails (the
      // client gets the response redacted after this point); a denied
      // response's output is not captured at all.
      let contentResponse = responseBody;
      if (
        config.captureContent &&
        responseBody &&
        typeof responseBody === 'object'
      ) {
        contentResponse = structuredClone(responseBody);
        if (scrubOutput(c, contentResponse) === 'denied')
          contentResponse = undefined;
      }
      // Multipart uploads yield only their `model`; the form is not re-read.
      const requestBody = await requestBodyForTelemetry(c);
      let waitUntil: ((p: Promise<unknown>) => void) | undefined;
      try {
        const ctx = c.executionCtx;
        if (ctx?.waitUntil) waitUntil = (p) => ctx.waitUntil(p);
      } catch {
        /* no execution context on Node */
      }

      let userHash: string | undefined;
      try {
        userHash = await userHashOf(
          headers,
          c.get('psOidcIdentity'),
          config.userHashSalt
        );
      } catch {
        userHash = undefined;
      }
      const base: SpanInput = {
        path: url.pathname,
        headers,
        status: c.res.status,
        startMs,
        endMs: Date.now(),
        requestBody,
        responseBody,
        contentResponseBody: contentResponse,
        route: c.get('psRoute'),
        captureContent: config.captureContent,
        userHash,
        langfuse: config.langfuse,
        attempts: attemptsOf(c).map((a) => ({ ...a })),
        attemptEndMs: [...attemptEndTimesOf(c)],
        attemptCount: attemptCountOf(c),
        trace: traceContextOf(c),
        pseudonymisedEntities: (
          c.get(PSEUDONYMISED_KEY as any) as PseudonymisedMark | undefined
        )?.entities,
      };
      const emit = (input: SpanInput) => {
        const built = buildGenAISpan(input);
        if (!built) return;
        exporter.enqueue(built, waitUntil);
        for (const child of buildAttemptSpans(input, built))
          exporter.enqueue(child, waitUntil);
      };

      const stream = observeStream(c);
      if (!stream) return emit(base);
      stream
        .then((summary) =>
          emit({ ...base, stream: summary, endMs: Date.now() })
        )
        .catch(() => {});
    } catch (err) {
      console.warn('[PS OTel] span skipped:', err);
    }
  };
}
