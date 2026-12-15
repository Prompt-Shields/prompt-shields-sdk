/**
 * Prompt Shields Telemetry Middleware
 * Intercepts LLM requests/responses and sends discovery metadata
 * to the Prompt Shields collector service.
 */

import {
  PSEUDONYMISED_KEY,
  PseudonymisedMark,
} from './psPseudonymise/contextKeys';
import {
  inputTokensOf,
  observeStream,
  StreamSummary,
  UsageDetails,
  usageDetailsOf,
  FAST_SERVICE_TIER,
} from './psStreamObserver';
import { supportsResponsesApiNatively } from '../adapters/responses';
import {
  AttemptRecord,
  attemptCountOf,
  attemptsOf,
  traceIdOf,
} from './psAttempts';
import { PSTelemetrySender } from './psTelemetrySender';
import { isMcpProxyPath } from '../mcp/paths';
import { stripPSInternalHeaders } from '../utils/psInternalHeaders';
import { oidcTelemetryFields } from './psOidc/telemetry';
import { virtualKeyTelemetryFields } from './psVirtualKeys';
import {
  CALL_ID_HEADER,
  callIdOf,
  FEEDBACK_PATH,
  setCallIdHeader,
} from './psFeedback';
import { applyBaseline, getBaseline } from './router/baseline';
import { RESPONSE_HEADER_KEYS } from '../globals';
import { recordCost } from './psMetrics/cost';
import {
  OUTCOME_SIGNALS_VERSION,
  OutcomeInputs,
  hasRefusal,
  outcomeSignals,
  stopReasonsOf,
} from './psOutcomeSignals';
import {
  ROUTE_POLICY_KEY,
  ServedTarget,
  servedJurisdiction,
  servedTargetOf,
} from './psServedTarget';
import { RoutePolicy } from './router/types';
import { centralPolicyVersionFor, centralPriceBook } from './policyPull/state';
import { boundProjectOf, capturePayload } from './psPayloadLogging';
import { PII_EXTENDED_TEXT_KEY, piiExtendedLater } from './psPiiTelemetry';
import { scrubOutput } from './psGuardrails/scrub';
import { COST_SOURCE_NEGOTIATED, negotiatedCost } from './policyPull/prices';
import {
  COST_SOURCE_CACHE,
  COST_SOURCE_PRICING_TABLE,
  COST_SOURCE_PRICING_TABLE_ESTIMATED_TOKENS,
  COST_SOURCE_PROVIDER_REPORTED,
  costFields,
  endpointScopeOf,
  pricingCandidates,
  PricingUsage,
  withBedrockBaseModels,
} from './psPricing';

// Set by psOidc (./psOidc/index.ts OIDC_IDENTITY_KEY).
const OIDC_IDENTITY_KEY = 'psOidcIdentity';
// Set by recordCredentialFingerprint (../utils/credentialFingerprint.ts).
const CREDENTIAL_FINGERPRINT_KEY = 'psCredentialFingerprint';

interface PSConfig {
  collectorUrl: string;
  apiKey: string;
}

interface TelemetryEvent {
  vendor: string;
  model: string;
  source: string;
  tokens_in?: number;
  tokens_out?: number;
  // Usage detail (#9), as the SDK reports it: cached, cache-write (and its
  // 1-hour subset) and reasoning counts, the provider's service tier, and a
  // cost: the provider-reported one, else the SDK's table price (withCost);
  // cost_source says which.
  tokens_cached?: number;
  tokens_cache_write?: number;
  tokens_cache_write_1h?: number;
  tokens_reasoning?: number;
  // Audio tokens (subsets of tokens_in / tokens_out) and per-request web
  // search fees, priced as the SDK prices them (#71).
  tokens_audio_in?: number;
  tokens_audio_out?: number;
  web_search_requests?: number;
  service_tier?: string;
  cost?: number;
  cost_source?: string;
  // The list price a negotiated `cost` replaced (#348): FOCUS ListCost.
  list_cost?: number;
  latency_ms?: number;
  business_unit?: string;
  use_case_name?: string;
  owner_email?: string;
  data_classification?: string;
  environment?: string;
  // Cost attribution (#347): X-PS-Team / X-PS-Project (a team or project id
  // or name, resolved by the collector against the tenant's teams; unknown
  // ones are dropped there), X-PS-Service and X-PS-Tags (key=value,...;
  // validated and capped at 20 by the collector). Never sent upstream.
  team?: string;
  project?: string;
  calling_service?: string;
  tags?: string;
  // Cost-aware routing (populated when ps-router made a decision)
  requested_model?: string;
  served_model?: string;
  // gateway when ps-router made the decision (PRD 0001 §7.12).
  route_mode?: string;
  route_group?: string;
  route_reason?: string;
  route_est_cost?: number;
  // Sensitivity-aware routing (#18): the call's effective level and whether
  // it was declared, the policy default, or raised by detected PII.
  route_sensitivity_level?: string;
  route_sensitivity_source?: string;
  // The provider that served the call (#20) and the jurisdiction the active
  // route policy states for the served model there (psServedTarget.ts).
  served_provider?: string;
  served_jurisdiction?: string;
  // The cloud region of a Vertex AI or Bedrock call (#388): the collector
  // keeps it on the asset, and a Claude call's price depends on it
  // (endpointScopeOf).
  region?: string;
  // Verified savings (#24): the frozen baseline (PS_BASELINE_FILE) and what
  // the call's tokens would have cost on its baseline model, in USD.
  baseline_id?: string;
  counterfactual_cost?: number;
  // The governance policy in force (#340): the central policy's version
  // (`default@3+team-eu@2`) when the collector's policy is active, else the
  // route policy file's policy_version.
  policy_version?: string;
  // PII categories the central policy's input guardrails found (#349),
  // as the SDK reports them.
  detected_pii_types?: string[];
  // PII categories the central policy's output guardrails found in the
  // response (#349), JSON or streamed; categories only, never values.
  detected_output_pii_types?: string[];
  // Distinct PII values the gateway pseudonymised in the prompt (#350), a
  // count only; absent when it replaced none.
  pseudonymised_entities?: number;
  // Opt-in extended PII detector (#351, PS_TELEMETRY_PII_EXTENDED):
  // {category: number of request text parts it was found in}, on the
  // prompt as the caller sent it. Category names and counts only, never
  // text; a telemetry signal, never used to block (#35). psPiiTelemetry.ts.
  detected_pii_extended?: Record<string, number>;
  // Response cache (#33): the call's lookup, see cacheLookupFields.
  cache_status?: string;
  est_tokens_saved?: number;
  // On a cache hit (#33): the upstream cost the hit avoided, in USD.
  cache_saved_cost?: number;
  // Which API the caller spoke (chat, messages, responses, ...). With the
  // Messages/Responses adapters (#59) this can differ from what the provider
  // served, so it is recorded separately from vendor.
  api_surface?: string;
  // What the asset works on (text, audio, image, document), so assets found
  // on the audio and OCR endpoints are registered with the right modality.
  modality?: string;
  // Non-token usage: audio seconds, OCR pages or speech characters.
  usage_units?: number;
  usage_unit_type?: string;
  // Streamed (SSE) responses (#72): true when the upstream closed without a
  // terminal event ([DONE], message_stop, response.completed, ...), and
  // when the client disconnected before the stream ended.
  stream?: boolean;
  stream_truncated?: boolean;
  stream_cancelled?: boolean;
  // Where a stream's token counts came from (#389): `provider`, or
  // `estimated` when the gateway estimated any of them (psUsageEstimate.ts)
  // because the provider sent no usage or the stream was cut before it.
  usage_source?: string;
  // Stable fingerprint of the upstream credential's identity (#76), only
  // with PS_TELEMETRY_CREDENTIAL_FINGERPRINT=true; see
  // utils/credentialFingerprint.ts. Never a key or token. A call made with a
  // virtual key (#343) always carries its serving pool credential's.
  api_key_fingerprint?: string;
  // OIDC (PS_OIDC_ENABLED): the caller's pseudonymous subject and the name
  // of the gateway policy group that applied. See psOidc/telemetry.ts.
  user_id?: string;
  user_group?: string;
  // The virtual key that served the call (#343), its id only: the
  // collector re-stamps the key's pinned cost tags from it (#347, opt-in
  // per tenant). psVirtualKeys/index.ts virtualKeyTelemetryFields.
  virtual_key_id?: string;
  // Retries and fallbacks (#78): every upstream attempt, in order, linked by
  // trace_id. retry_count is the number of attempts - 1; attempts holds at
  // most MAX_ATTEMPT_RECORDS of them.
  trace_id?: string;
  retry_count?: number;
  attempts?: AttemptRecord[];
  // Per-call id (#43): the caller's X-PS-Call-Id or a new UUID, also
  // returned as the X-PS-Call-Id response header. POST /v1/feedback names
  // the call by it.
  call_id?: string;
  // The error class of each failed attempt, in order (PRD 0001 §7.12):
  // empty when the first attempt succeeded. Classes only, never messages.
  fallback_chain?: string[];
  // Spend budgets (#28, psBudget; schemas/budget/README.md): the call's
  // budget state (ok, warn, unknown, exceeded), the budget that set it, and
  // what the gateway did (none, downgraded, or blocked on the event of a
  // refused call, see budgetBlockedEvent).
  budget_state?: string;
  budget_id?: string;
  budget_action?: string;
  // Implicit outcome signals (#44): the classes the gateway can see
  // (fallback, max_tokens, refusal, stream_error, abandoned), with the
  // SDK's version number. Class names only; see psOutcomeSignals.ts.
  outcome_signals?: string[];
  outcome_signals_version?: number;
}

/**
 * `served_provider` and `served_jurisdiction` (#20): the target tryPost
 * recorded as serving the call, else the request's provider; the
 * jurisdiction only when the active route policy states one for the served
 * model at that target.
 */
export function servedFields(
  c: any,
  vendor: string,
  fallbackModel?: string
): Pick<TelemetryEvent, 'served_provider' | 'served_jurisdiction'> {
  const target: ServedTarget = { ...(servedTargetOf(c) || {}) };
  if (!target.provider && vendor && vendor !== 'unknown')
    target.provider = vendor;
  if (!target.provider) return {};
  const out: Pick<TelemetryEvent, 'served_provider' | 'served_jurisdiction'> = {
    served_provider: target.provider.toLowerCase(),
  };
  let policy: RoutePolicy | undefined;
  try {
    policy = c.get(ROUTE_POLICY_KEY);
  } catch {
    policy = undefined;
  }
  const jurisdiction = servedJurisdiction(
    policy,
    target.model || fallbackModel,
    target
  );
  if (jurisdiction) out.served_jurisdiction = jurisdiction;
  return out;
}

/** The error classes of the failed attempts, in order. */
export function fallbackChainOf(attempts: AttemptRecord[]): string[] {
  return attempts
    .map((a) => a.error_class)
    .filter((c): c is string => typeof c === 'string');
}

/** The API surface of a gateway request, from its path. */
export function apiSurfaceOf(path: string): string | undefined {
  const m = path.match(
    /^\/v1\/(chat\/completions|completions|messages|responses|embeddings|rerank|images|audio|ocr)/
  );
  if (!m) return undefined;
  return m[1] === 'chat/completions' ? 'chat' : m[1];
}

/** The modality of a gateway request, from its path. */
export function modalityOf(path: string): string | undefined {
  const surface = apiSurfaceOf(path);
  if (!surface) return undefined;
  if (surface === 'audio') return 'audio';
  if (surface === 'images') return 'image';
  if (surface === 'ocr') return 'document';
  return 'text';
}

/**
 * Non-token usage: transcription `usage: {type: 'duration', seconds}`,
 * Mistral OCR `usage_info.pages_processed`, rerank `usage.search_units`
 * (Cohere search units, Voyage/Jina tokens, Pinecone rerank units, as the
 * provider bills them), or text-to-speech characters from the request `input`.
 */
export function usageUnits(
  path: string,
  responseBody: any,
  requestBody: any
): { usage_units?: number; usage_unit_type?: string } {
  const u = responseBody?.usage;
  if (u?.type === 'duration' && typeof u.seconds === 'number') {
    return { usage_units: u.seconds, usage_unit_type: 'seconds' };
  }
  if (path.startsWith('/v1/rerank') && typeof u?.search_units === 'number') {
    return { usage_units: u.search_units, usage_unit_type: 'search_units' };
  }
  const pages = responseBody?.usage_info?.pages_processed;
  if (typeof pages === 'number') {
    return { usage_units: pages, usage_unit_type: 'pages' };
  }
  if (
    path.startsWith('/v1/audio/speech') &&
    typeof requestBody?.input === 'string'
  ) {
    return {
      usage_units: requestBody.input.length,
      usage_unit_type: 'characters',
    };
  }
  return {};
}

/**
 * The request body as telemetry needs it, read after the handler ran. JSON
 * bodies come from Hono's body cache. For a multipart upload (audio
 * transcription or translation, image edit) only the `model` field is taken from the
 * form the handler already parsed; the form is never re-read or serialised,
 * and no other field (file, prompt) is returned.
 */
export async function requestBodyForTelemetry(c: any): Promise<any> {
  const contentType = (c.req.header('content-type') || '').toLowerCase();
  // Any parsed form (multipart or urlencoded): never serialise it back via
  // json(), which would copy the whole upload into a string.
  const cached = c.req.bodyCache?.formData;
  if (cached || contentType.startsWith('multipart/form-data')) {
    if (!cached) return undefined;
    try {
      const form = await cached;
      const model = form?.get?.('model');
      return typeof model === 'string' && model ? { model } : undefined;
    } catch {
      return undefined;
    }
  }
  try {
    return await c.req.json();
  } catch {
    return undefined;
  }
}

/**
 * Cancelling a response (#73) returns the Response object with the usage of
 * the generation it stopped; that usage was already reported by the create
 * call, so it is not counted again.
 */
export function reportsOwnUsage(path: string): boolean {
  return !/^\/v1\/responses\/[^/]+\/cancel\/?$/.test(path);
}

/** Token usage from Chat Completions or Messages/Responses-style usage. */
export function usageTokens(body: any): {
  tokens_in?: number;
  tokens_out?: number;
} {
  const u = body?.usage;
  if (!u || typeof u !== 'object') return {};
  return {
    tokens_in: inputTokensOf(u),
    tokens_out: u.completion_tokens ?? u.output_tokens,
  };
}

export { COST_SOURCE_PROVIDER_REPORTED };

/**
 * Usage details of a non-streamed response body. The tier is top level on
 * Chat Completions and Responses bodies, inside `usage` on Anthropic's.
 * `nativeTier` is false when the body was built by the Responses adapter,
 * which echoes the requested tier (or `default`) rather than a served one.
 */
export function usageDetails(
  body: any,
  nativeTier = true,
  zeroFilled = false
): UsageDetails {
  const details = usageDetailsOf(body?.usage);
  const tier = body?.service_tier;
  // Fast mode (usage.speed) is the tier the call is billed at.
  if (
    typeof tier === 'string' &&
    tier &&
    details.service_tier !== FAST_SERVICE_TIER
  )
    details.service_tier = tier;
  if (!nativeTier) delete details.service_tier;
  return zeroFilled ? withoutFilledZeros(details) : details;
}

/**
 * Providers whose usage the gateway rebuilds in Chat Completions shape and
 * fills a count the provider left out with 0: Gemini and Vertex
 * (`thoughtsTokenCount`, `cachedContentTokenCount`) and Bedrock Converse
 * (`cacheReadInputTokens`). The Responses adapter does the same for any
 * provider. The SDK omits a count the provider did not report.
 */
const ZERO_FILLED_VENDORS = new Set(['google', 'vertex-ai', 'bedrock']);

/** Whether a zero cached or reasoning count may be a filled-in default. */
export function usageZeroFilled(vendor: string, adapted: boolean): boolean {
  return adapted || ZERO_FILLED_VENDORS.has(vendor);
}

/** `details` without zero cached and reasoning counts. */
export function withoutFilledZeros(details: UsageDetails): UsageDetails {
  const out = { ...details };
  if (out.tokens_cached === 0) delete out.tokens_cached;
  if (out.tokens_reasoning === 0) delete out.tokens_reasoning;
  return out;
}

/**
 * Event fields for usage details. Like the SDK's `add_usage_detail_fields`,
 * `cost_source` accompanies a cost only. A cost the provider reported is
 * sent here (`cost_source: provider_reported`); otherwise `withCost` prices
 * the event from its usage once the served model is known.
 */
export function usageDetailFields(
  details: UsageDetails | undefined
): Partial<TelemetryEvent> {
  if (!details) return {};
  const { provider_cost, ...rest } = details;
  const out: Partial<TelemetryEvent> = { ...rest };
  if (provider_cost !== undefined) {
    Object.assign(out, costFields('', undefined, undefined, { provider_cost }));
  }
  return out;
}

/**
 * `event` with its `cost` and `cost_source: pricing_table` (#71), priced as
 * the SDK prices the same usage (psPricing.ts, checked against the shared
 * cost vectors): at the served model, then the served id without its
 * version date, then the requested model. A provider-reported cost is kept;
 * a call with no price stays without a cost (unmetered, not zero).
 */
export function withCost(
  event: TelemetryEvent,
  servedModel?: string
): TelemetryEvent {
  if (event.cost !== undefined) return event;
  const usage: PricingUsage = {
    tokens_in: event.tokens_in,
    tokens_out: event.tokens_out,
    tokens_cached: event.tokens_cached,
    tokens_cache_write: event.tokens_cache_write,
    tokens_cache_write_1h: event.tokens_cache_write_1h,
    tokens_audio_in: event.tokens_audio_in,
    tokens_audio_out: event.tokens_audio_out,
    web_search_requests: event.web_search_requests,
    service_tier: event.service_tier,
    usage_units: event.usage_units,
    usage_unit_type: event.usage_unit_type,
    endpoint_scope: endpointScopeOf(event.vendor, event.model, event.region),
  };
  const model = event.model === 'unknown' ? undefined : event.model;
  const fields: { cost?: number; cost_source?: string; list_cost?: number } =
    costFields(event.vendor, model, servedModel, usage);
  // As the SDK: a table price of estimated tokens says so (#389).
  if (
    event.usage_source === 'estimated' &&
    fields.cost_source === COST_SOURCE_PRICING_TABLE
  )
    fields.cost_source = COST_SOURCE_PRICING_TABLE_ESTIMATED_TOKENS;
  // Negotiated prices from the central policy (#348).
  const negotiated = negotiatedCost(
    centralPriceBook(),
    event.vendor,
    withBedrockBaseModels(event.vendor, pricingCandidates(model, servedModel)),
    usage,
    fields.cost,
    fields.cost_source
  );
  if (negotiated !== null) {
    // Keep the list price it replaces; an unpriced call has none.
    if (fields.cost !== undefined) fields.list_cost = fields.cost;
    fields.cost = negotiated;
    fields.cost_source = COST_SOURCE_NEGOTIATED;
  }
  return { ...event, ...fields };
}

/**
 * A response served from the gateway cache (#33): `cost` 0 with
 * `cost_source: cache`, the cache status, and `cache_saved_cost`, the price
 * of the cached response's usage (what the hit avoided), when it has one.
 */
export function withCacheHit(
  event: TelemetryEvent,
  cacheStatus: string,
  servedModel?: string
): TelemetryEvent {
  const saved = withCost(event, servedModel).cost;
  const out: TelemetryEvent = {
    ...event,
    cache_status: cacheStatus,
    cost: 0,
    cost_source: COST_SOURCE_CACHE,
  };
  if (saved !== undefined) out.cache_saved_cost = saved;
  return out;
}

/**
 * One sender per process: its client id, batch seq and drop counters are
 * what the collector reconciles in /telemetry/loss (#87).
 */
export const psTelemetrySender = PSTelemetrySender.fromEnv(process.env);

/**
 * Extract vendor from the request URL or provider config
 */
function detectVendor(url: string, provider?: string): string {
  if (provider) return provider.toLowerCase();
  if (url.includes('openai.com')) return 'openai';
  if (url.includes('anthropic.com')) return 'anthropic';
  if (url.includes('googleapis.com') || url.includes('generativelanguage'))
    return 'google';
  if (url.includes('cohere.com')) return 'cohere';
  if (url.includes('mistral.ai')) return 'mistral';
  return 'unknown';
}

/**
 * The provider the gateway will call, from `x-portkey-provider` or the
 * provider of an `x-portkey-config` (top level, else its first target).
 * The gateway's own URL never names the vendor, so without this every
 * gateway event would be reported as `unknown`.
 */
export function providerFromHeaders(
  headers: Record<string, string | undefined>
): string | undefined {
  const direct = headers['x-portkey-provider'];
  if (direct) return direct;
  const rawConfig = headers['x-portkey-config'];
  if (!rawConfig) return undefined;
  try {
    const config = JSON.parse(rawConfig);
    const provider = config?.provider ?? config?.targets?.[0]?.provider;
    return typeof provider === 'string' ? provider : undefined;
  } catch {
    return undefined;
  }
}

// Gateway providers whose calls carry a cloud region (#388).
const REGION_HEADERS: Record<string, string> = {
  'vertex-ai': 'x-portkey-vertex-region',
  bedrock: 'x-portkey-aws-region',
};
const REGION_CONFIG_KEYS: Record<string, string> = {
  'vertex-ai': 'vertex_region',
  bedrock: 'aws_region',
};

/**
 * The cloud region of a Vertex AI or Bedrock call: its region header, else
 * the region of its `x-portkey-config` (top level, else its first target).
 * Undefined for other providers or when unknown.
 */
export function cloudRegionOf(
  vendor: string,
  headers: Record<string, string | undefined>
): string | undefined {
  const header = REGION_HEADERS[vendor];
  if (!header) return undefined;
  const direct = headers[header];
  if (direct) return direct;
  const rawConfig = headers['x-portkey-config'];
  if (!rawConfig) return undefined;
  try {
    const config = JSON.parse(rawConfig);
    const configKey = REGION_CONFIG_KEYS[vendor];
    const region = config?.[configKey] ?? config?.targets?.[0]?.[configKey];
    return typeof region === 'string' && region ? region : undefined;
  } catch {
    return undefined;
  }
}

/**
 * The model the last upstream attempt was sent: its config's
 * `override_params.model`, else the request's model (#69). A routed call
 * whose provider response names no model (AI21, for one) was served this
 * model, not the router's tier.
 */
export function sentModelOf(c: {
  get: (key: string) => unknown;
}): string | undefined {
  const options = c.get('requestOptions');
  if (!Array.isArray(options) || !options.length) return undefined;
  const last = options[options.length - 1];
  for (const model of [
    last?.providerOptions?.overrideParams?.model,
    last?.finalUntransformedRequest?.body?.model,
  ]) {
    if (typeof model === 'string' && model) return model;
  }
  return undefined;
}

/**
 * Extract PS metadata from request headers (X-PS-* headers)
 */
function extractPSHeaders(
  headers: Record<string, string | undefined>
): Partial<TelemetryEvent> {
  return {
    business_unit: headers['x-ps-business-unit'],
    use_case_name: headers['x-ps-use-case'],
    owner_email: headers['x-ps-owner'],
    data_classification: headers['x-ps-data-classification'],
    environment: headers['x-ps-environment'],
    team: headers['x-ps-team'],
    project: headers['x-ps-project'],
    calling_service: headers['x-ps-service'],
    tags: headers['x-ps-tags'],
  };
}

/**
 * Send telemetry event to PS collector (fire-and-forget, fail-open). Retries
 * and loss accounting are in psTelemetrySender; this never rejects.
 */
async function sendTelemetry(event: TelemetryEvent): Promise<void> {
  const priced = withPolicyVersion(withBaseline(event));
  // ps_gateway_cost_usd_total (#346): the same cost the collector receives.
  recordCost(priced);
  // Fail-open: never block LLM requests due to telemetry issues
  await psTelemetrySender.send(priced);
}

/**
 * The event with `policy_version` (#340) when a policy version is known:
 * the effective version of the project or team the call names when the
 * central policy has one for it, else the tenant's (or the route file's).
 */
export function withPolicyVersion(event: TelemetryEvent): TelemetryEvent {
  if (event.policy_version) return event;
  const version = centralPolicyVersionFor(event.team, event.project);
  return version ? { ...event, policy_version: version } : event;
}

/**
 * A routed event (ps-router made the decision) with `baseline_id` and
 * `counterfactual_cost` from the gateway's baseline, when one is loaded.
 * Applied at send time, so streamed events are priced on their final usage.
 */
export function withBaseline(event: TelemetryEvent): TelemetryEvent {
  const baseline = getBaseline();
  if (!baseline || event.route_mode !== 'gateway') return event;
  try {
    const out = { ...event };
    applyBaseline(baseline, out);
    return out;
  } catch {
    return event; // fail-open
  }
}

/**
 * The cache lookup of a call (#33), for its own event: `cache_status` for
 * every lookup the cache made (not `DISABLED`), and `est_tokens_saved`, a
 * rough estimate of the prompt tokens a hit did not send (request JSON
 * characters / 4; 0 on a miss). The call's event carries it, once per
 * request, so a lookup is reported with the call's attribution and is never
 * a second event: there is no separate cache-only event (it used to be sent
 * per lookup, and per failover attempt). `status` is the final response's
 * cache status header, so a call that tried several targets reports the
 * lookup of the attempt that answered.
 */
export function cacheLookupFields(
  status: string,
  requestBody: any
): Pick<TelemetryEvent, 'cache_status' | 'est_tokens_saved'> {
  if (!status || status === 'DISABLED') return {};
  return {
    cache_status: status,
    est_tokens_saved: status.endsWith('HIT')
      ? Math.ceil(JSON.stringify(requestBody ?? {}).length / 4)
      : 0,
  };
}

/** The final cache status of a response (the last one, if repeated). */
export function cacheStatusOf(res: Response): string {
  const raw = res.headers.get(RESPONSE_HEADER_KEYS.CACHE_STATUS) || '';
  const parts = raw.split(',');
  return parts[parts.length - 1].trim();
}

/** How long an event waits for the output guardrails' scan (#349). */
export const OUTPUT_PII_WAIT_MS = 10_000;

/**
 * Sends `send()` once psGuardrails (mounted above) has scanned the output,
 * with the categories it found as `detected_output_pii_types`
 * (psGuardrails GUARDRAIL_OUTPUT_PII_KEY). Without output guardrails it
 * sends at once. A scan that has not finished after OUTPUT_PII_WAIT_MS
 * sends the event without the field rather than holding it.
 */
function afterOutputScan(
  c: any,
  event: TelemetryEvent,
  send: () => Promise<unknown>
): Promise<unknown> {
  const pending = c.get('psGuardrailOutputPii') as
    | { done?: Promise<string[]> }
    | undefined;
  if (!pending?.done) return send();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<undefined>((resolve) => {
    timer = setTimeout(() => resolve(undefined), OUTPUT_PII_WAIT_MS);
    (timer as any)?.unref?.();
  });
  return Promise.race([pending.done, timeout])
    .then((pii) => {
      if (Array.isArray(pii) && pii.length)
        event.detected_output_pii_types = pii;
    })
    .catch(() => {})
    .finally(() => clearTimeout(timer))
    .then(send);
}

/**
 * Sends `event` with `detected_pii_extended` (#351) when psPiiTelemetry kept
 * the call's request text (PS_TELEMETRY_PII_EXTENDED); the detector runs on
 * a later macrotask (piiExtendedLater), after the response. Without kept
 * text it sends at once, as before.
 */
function withPiiExtended(
  c: any,
  event: TelemetryEvent,
  send: (event: TelemetryEvent) => Promise<unknown>
): Promise<unknown> {
  if (!c.get(PII_EXTENDED_TEXT_KEY)) return send(event);
  return piiExtendedLater(c).then((counts) => {
    if (counts) event.detected_pii_extended = counts;
    return send(event);
  });
}

/** `waitUntil` of the Workers execution context; a no-op on Node. */
function waitUntilOf(c: any): (p: Promise<unknown>) => void {
  try {
    const ctx = c.executionCtx;
    if (ctx?.waitUntil) return (p) => ctx.waitUntil(p);
  } catch {
    /* no execution context */
  }
  return () => {};
}

/**
 * The event of a call psBudget refused (#28): HTTP 429 `budget_exceeded`
 * (`budget_state: exceeded`) or 503 `budget_store_unavailable` with
 * `on_store_error: closed` (`budget_state: unknown`), both with
 * `budget_action: blocked`. No provider was called, so it has no usage,
 * latency, cost, served provider or outcome signals; it carries the call's
 * attribution, the requested model and the call id (also set on the
 * response), so the collector can count blocked calls per asset. It is not
 * a security event (psSecurityEvents counts budget 429s in a metric only).
 */
export function budgetBlockedEvent(
  c: any,
  opts: {
    vendor: string;
    model?: string;
    state: 'exceeded' | 'unknown';
    budgetId: string;
  }
): TelemetryEvent {
  const headers = Object.fromEntries(c.req.raw.headers) as Record<
    string,
    string
  >;
  const path = new URL(c.req.url).pathname;
  const event: TelemetryEvent = {
    vendor: opts.vendor,
    model: opts.model || 'unknown',
    source: 'gateway',
    api_surface: apiSurfaceOf(path),
    modality: modalityOf(path),
    ...extractPSHeaders(headers),
    ...virtualKeyTelemetryFields(c),
    ...oidcTelemetryFields(c.get(OIDC_IDENTITY_KEY)),
    call_id: callIdOf(c),
    budget_state: opts.state,
    budget_id: opts.budgetId,
    budget_action: 'blocked',
  };
  const fingerprint = c.get(CREDENTIAL_FINGERPRINT_KEY);
  if (typeof fingerprint === 'string' && fingerprint) {
    event.api_key_fingerprint = fingerprint;
  }
  return event;
}

/**
 * Sends the event of a refused call (budgetBlockedEvent) and sets its
 * X-PS-Call-Id on `res`. Fire-and-forget and fail-open: returns `res`.
 */
export function emitBudgetBlocked(
  c: any,
  res: Response,
  opts: Parameters<typeof budgetBlockedEvent>[1]
): Response {
  try {
    const event = budgetBlockedEvent(c, opts);
    try {
      res.headers.set(CALL_ID_HEADER, event.call_id!);
    } catch {
      /* immutable headers: the event still names the call */
    }
    waitUntilOf(c)(sendTelemetry(event).catch(() => {}));
  } catch (err) {
    console.warn('[PS Telemetry] budget refusal event skipped:', err);
  }
  return res;
}

/**
 * Middleware that wraps request/response to capture telemetry
 */
export function psTelemetryMiddleware() {
  return {
    beforeRequest: (
      request: { url: string; headers: Record<string, string>; body: any },
      provider?: string
    ) => {
      // Attach start time for latency tracking
      (request as any)._psStartTime = Date.now();
      (request as any)._psHeaders = extractPSHeaders(request.headers);
      (request as any)._psProvider = provider;

      // Strip PS headers from this request object. Note: this does not reach
      // the real upstream call; the gateway strips X-PS-* centrally where
      // upstream headers are finalised (utils/psInternalHeaders.ts).
      request.headers = stripPSInternalHeaders(request.headers);

      return request;
    },

    afterResponse: (request: any, response: { body: any; status: number }) => {
      const latencyMs = Date.now() - (request._psStartTime || Date.now());
      const vendor = detectVendor(request.url, request._psProvider);
      const model = request.body?.model || response.body?.model || 'unknown';
      const psHeaders = request._psHeaders || {};
      const route = request._psRoute; // set by ps-router when it made a decision

      const event: TelemetryEvent = {
        vendor,
        model,
        source: 'gateway',
        ...usageTokens(response.body),
        ...usageDetailFields(
          usageDetails(response.body, true, usageZeroFilled(vendor, false))
        ),
        latency_ms: latencyMs,
        ...psHeaders,
      };

      // Cost-aware routing telemetry — proves requested-vs-served savings.
      if (route) {
        event.requested_model = route.requestedModel;
        // The provider echoes the concrete model it ran; prefer that as served.
        event.served_model = response.body?.model || route.servedModel;
        event.route_group = route.group;
        event.route_mode = 'gateway';
        event.route_reason = route.reason;
        event.route_est_cost = route.estCost;
        if (route.sensitivityLevel)
          event.route_sensitivity_level = route.sensitivityLevel;
        if (route.sensitivitySource)
          event.route_sensitivity_source = route.sensitivitySource;
      }

      // Fire-and-forget
      sendTelemetry(
        withCost(event, response.body?.model || route?.servedModel)
      ).catch(() => {});

      return response;
    },
  };
}

/** Folds a stream's usage and completion state into its telemetry event. */
export function withStreamSummary(
  event: TelemetryEvent,
  summary: StreamSummary,
  routed = false,
  nativeTier = true,
  zeroFilled = false
): TelemetryEvent {
  const out: TelemetryEvent = { ...event, stream: true };
  if (summary.tokens_in !== undefined) out.tokens_in = summary.tokens_in;
  if (summary.tokens_out !== undefined) out.tokens_out = summary.tokens_out;
  let details = summary.details && { ...summary.details };
  if (details && !nativeTier) delete details.service_tier;
  if (details && zeroFilled) details = withoutFilledZeros(details);
  Object.assign(out, usageDetailFields(details));
  if (routed && summary.model) out.served_model = summary.model;
  if (summary.truncated) out.stream_truncated = true;
  if (summary.cancelled) out.stream_cancelled = true;
  if (summary.usageSource) out.usage_source = summary.usageSource;
  return out;
}

// API surfaces that generate text, where outcome signals mean something.
const GENERATION_SURFACES = new Set([
  'chat',
  'completions',
  'messages',
  'responses',
]);

/** A streamed call's event with its outcome signals, on generation surfaces. */
export function streamOutcome(
  event: TelemetryEvent,
  summary: StreamSummary,
  generation: boolean
): TelemetryEvent {
  if (!generation) return event;
  return withOutcomeSignals(event, {
    stopReasons: summary.stopReasons,
    refusal: summary.refusal,
    fallbackChain: event.fallback_chain,
    streamTruncated: summary.truncated,
    streamCancelled: summary.cancelled,
  });
}

/** Sets `outcome_signals` (and its version) on an LLM call's event. */
export function withOutcomeSignals(
  event: TelemetryEvent,
  inputs: OutcomeInputs
): TelemetryEvent {
  return {
    ...event,
    outcome_signals: outcomeSignals(inputs),
    outcome_signals_version: OUTCOME_SIGNALS_VERSION,
  };
}

/**
 * Hono adapter — emits one telemetry event per request after the response is
 * produced. Reads token usage + served model from a JSON body or, for a
 * streamed (SSE) response, from the stream as it passes to the client (the
 * event is then sent when the stream ends, marked if it was truncated). It
 * merges business `X-PS-*` headers, and folds in the routing decision from
 * `c.get('psRoute')` (set by ps-router). Fire-and-forget and fail-open.
 *
 * Mount in src/index.ts AFTER psRouter so `psRoute` is available:
 *   app.use('*', psTelemetry());
 */
export function psTelemetry() {
  return async (c: any, next: any) => {
    const startTime = Date.now();
    await next();

    // Only LLM POST traffic is telemetry-worthy; skip health checks / GETs.
    if (c.req.method !== 'POST') return;
    // MCP proxy calls are reported to /ingest/mcp by the MCP handler.
    if (isMcpProxyPath(c.req.path)) return;
    // Feedback is not an LLM call (psFeedback.ts forwards it).
    if (c.req.path === FEEDBACK_PATH) return;

    try {
      const callId = callIdOf(c);
      setCallIdHeader(c, callId);

      const url = c.req.url as string;
      const headers = Object.fromEntries(c.req.raw.headers) as Record<
        string,
        string
      >;
      const vendor = detectVendor(url, providerFromHeaders(headers));
      const psHeaders = extractPSHeaders(headers);
      const route = c.get('psRoute');

      // Parse the response body only when it is non-streaming JSON.
      let responseBody: any = undefined;
      const resType = c.res.headers.get('content-type') || '';
      if (resType.includes('application/json')) {
        try {
          responseBody = await c.res.clone().json();
        } catch {
          responseBody = undefined;
        }
      }

      // The requested model comes from the (possibly rewritten) request body.
      const requestBody = await requestBodyForTelemetry(c);

      const model =
        route?.requestedModel ||
        requestBody?.model ||
        responseBody?.model ||
        'unknown';

      const path = new URL(url).pathname;
      const surface = apiSurfaceOf(path);
      // The Responses adapter (#59) reports no served tier of its own.
      const adapted =
        surface === 'responses' && !supportsResponsesApiNatively(vendor);
      const zeroFilled = usageZeroFilled(vendor, adapted);
      const event: TelemetryEvent = {
        vendor,
        model,
        source: 'gateway',
        ...(reportsOwnUsage(path)
          ? {
              ...usageTokens(responseBody),
              ...usageDetailFields(
                usageDetails(responseBody, !adapted, zeroFilled)
              ),
            }
          : {}),
        api_surface: surface,
        modality: modalityOf(path),
        ...usageUnits(path, responseBody, requestBody),
        latency_ms: Date.now() - startTime,
        ...psHeaders,
        ...virtualKeyTelemetryFields(c),
        ...oidcTelemetryFields(c.get(OIDC_IDENTITY_KEY)),
        call_id: callId,
      };

      const fingerprint = c.get(CREDENTIAL_FINGERPRINT_KEY);
      if (typeof fingerprint === 'string' && fingerprint) {
        event.api_key_fingerprint = fingerprint;
      }
      const region = cloudRegionOf(vendor, headers);
      if (region) event.region = region;

      if (route) {
        event.requested_model = route.requestedModel;
        event.served_model =
          responseBody?.model || sentModelOf(c) || route.servedModel;
        event.route_group = route.group;
        event.route_mode = 'gateway';
        event.route_reason = route.reason;
        event.route_est_cost = route.estCost;
        if (route.sensitivityLevel)
          event.route_sensitivity_level = route.sensitivityLevel;
        if (route.sensitivitySource)
          event.route_sensitivity_source = route.sensitivitySource;
      }

      const guardrailPii = c.get('psGuardrailPii');
      if (Array.isArray(guardrailPii) && guardrailPii.length)
        event.detected_pii_types = guardrailPii;

      const pseudonymised = c.get(PSEUDONYMISED_KEY as any) as
        | PseudonymisedMark
        | undefined;
      if (pseudonymised?.entities)
        event.pseudonymised_entities = pseudonymised.entities;

      const budget = c.get('psBudget');
      if (budget) {
        event.budget_state = budget.state;
        event.budget_action = budget.action;
        if (budget.budgetId) event.budget_id = budget.budgetId;
      }

      Object.assign(
        event,
        servedFields(
          c,
          vendor,
          route?.servedModel || requestBody?.model || responseBody?.model
        )
      );

      const attempts = attemptsOf(c);
      if (attempts.length) {
        // The caller's trace id links the event to the gateway logs.
        event.trace_id = traceIdOf(headers['x-portkey-trace-id']);
        event.retry_count = Math.max(attemptCountOf(c), attempts.length) - 1;
        event.attempts = attempts.map((a) => ({ ...a }));
        event.fallback_chain = fallbackChainOf(attempts);
      }

      // A streamed response carries its usage at the end of the stream, so
      // the event is sent once the client has received the whole stream.
      // On Workers, keep the isolate alive until the send settles (Node has
      // no execution context: the sender is flushed at shutdown instead).
      const waitUntil = waitUntilOf(c);
      // The model that ran prices the call (SDK: served, then requested).
      // A response served from the gateway cache cost nothing upstream: it
      // is recorded at cost 0 with `cost_source: cache` and what it saved.
      const served =
        responseBody?.model || (route && sentModelOf(c)) || route?.servedModel;
      const cacheStatus = cacheStatusOf(c.res);
      const cacheHit = cacheStatus.endsWith('HIT');
      Object.assign(event, cacheLookupFields(cacheStatus, requestBody));
      const priced = (e: TelemetryEvent, m?: string) =>
        cacheHit ? withCacheHit(e, cacheStatus, m) : withCost(e, m);
      const stream = observeStream(c);
      // Payload logging (#352): posts the request and answer (a stream's
      // assembled text once it ends) when the tenant's setting says so;
      // after the response, bounded and fail-open (psPayloadLogging).
      const payload = capturePayload({
        callId,
        route: path,
        status: c.res.status,
        userId: event.user_id,
        request: requestBody,
        response: stream ? undefined : responseBody,
        stream,
        project: boundProjectOf(c),
        scrub: (obj) => scrubOutput(c, obj),
      });
      if (payload) waitUntil(payload);
      // A cache hit is not a model call: its stop reasons and refusals
      // belong to the call that filled the cache (which reported them), so
      // it carries no outcome signals rather than counting them twice.
      const generation =
        !!surface && GENERATION_SURFACES.has(surface) && !cacheHit;
      if (!stream) {
        const outcome = generation
          ? withOutcomeSignals(event, {
              stopReasons: stopReasonsOf(responseBody),
              refusal: hasRefusal(responseBody),
              fallbackChain: event.fallback_chain,
            })
          : event;
        waitUntil(
          afterOutputScan(c, outcome, () =>
            withPiiExtended(c, outcome, (e) => sendTelemetry(priced(e, served)))
          ).catch(() => {})
        );
        return;
      }
      waitUntil(
        stream
          .then((summary) => {
            const summarised = withStreamSummary(
              event,
              summary,
              !!route,
              !adapted,
              zeroFilled
            );
            return afterOutputScan(c, summarised, () =>
              withPiiExtended(c, summarised, (e) =>
                sendTelemetry(
                  priced(
                    streamOutcome(e, summary, generation),
                    summary.model || served
                  )
                )
              )
            );
          })
          .catch(() => {})
      );
    } catch (err) {
      // Fail-open: telemetry must never affect the response.
      console.warn('[PS Telemetry] hono adapter skipped:', err);
    }
  };
}

export {
  TelemetryEvent,
  PSConfig,
  detectVendor,
  extractPSHeaders,
  sendTelemetry,
};
