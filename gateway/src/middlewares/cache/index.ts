import { Context } from 'hono';
import { InMemoryLruStore } from './store';
import { isSensitiveKey } from '../../utils/redact';
import { canonicalJSON, sha256Hex } from './hash';
import { semanticStore } from './semantic';
import { cacheWritesTotal } from '../psMetrics/cache';
import { scrubOutput } from '../psGuardrails/scrub';

const store = new InMemoryLruStore({
  maxEntries: parseInt(process.env.PS_CACHE_MAX_ENTRIES || '1000', 10),
});

// test-only hook
export const __resetCacheForTests = () => {
  store.clear();
};

const CACHE_STATUS = {
  HIT: 'HIT',
  SEMANTIC_HIT: 'SEMANTIC HIT',
  MISS: 'MISS',
  SEMANTIC_MISS: 'SEMANTIC MISS',
  REFRESH: 'REFRESH',
  DISABLED: 'DISABLED',
};

// Only JSON-shaped bodies are cacheable. FormData (audio transcriptions,
// uploads), Blob, ArrayBuffer/typed arrays and ReadableStream bodies all
// JSON.stringify to `{}` (or a lossy form), so they would share one key and
// serve each other's responses. Hashing their bytes would mean buffering
// arbitrarily large uploads (and a stream is already consumed by the
// upstream call), so we bypass the cache for them instead.
export const isCacheableBody = (body: unknown): boolean => {
  if (Array.isArray(body)) return true;
  if (body === null || typeof body !== 'object') return false;
  const proto = Object.getPrototypeOf(body);
  return proto === Object.prototype || proto === null;
};

// PS fork: the cache key is scoped to the caller. Upstream keyed on body +
// endpoint only, so with caching on, caller B was served caller A's cached
// response for an identical body. The scope covers every provider option and
// incoming header that decides whose upstream account answers: anything
// `isSensitiveKey` treats as a credential (API keys, secrets, tokens,
// Authorization) plus the identity fields below (virtual key, service
// account, role ARN, tenant, org/project, account, auth mode).
const IDENTITY_KEY =
  /(virtual[-_]?key|auth|passphrase|fingerprint|tenan|organi[sz]ation|project|account|role[-_]?arn|external[-_]?id|client[-_]?id|workspace|oracle[-_]?user)/i;

const isIdentityKey = (key: string): boolean =>
  isSensitiveKey(key) || IDENTITY_KEY.test(key);

// With awsAuthType assumedRole/serviceRole the gateway resolves these itself
// and writes them back onto the provider options before the cache lookup.
// They rotate with the STS session, and the caller's identity is already in
// awsAuthType/awsRoleArn/awsExternalId, so leave them out to keep keys stable.
const GATEWAY_DERIVED_AWS_KEYS = [
  'awsAccessKeyId',
  'awsSecretAccessKey',
  'awsSessionToken',
];

const pickIdentity = (
  record: Record<string, unknown> | undefined | null,
  skip: string[] = []
): [string, string][] =>
  Object.entries(record ?? {})
    .filter(
      ([k, v]) =>
        isIdentityKey(k) &&
        !skip.includes(k) &&
        v !== undefined &&
        v !== null &&
        v !== ''
    )
    .map(([k, v]): [string, string] => [k.toLowerCase(), canonicalJSON(v)])
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));

// Incoming headers the gateway sends upstream (all non-x-portkey headers on
// /v1/proxy, plus `forward_headers`) can carry credentials under any name,
// e.g. Azure APIM's `Ocp-Apim-Subscription-Key`. Those are scoped by value
// except for these per-request, non-identity headers, which would otherwise
// make every key unique.
const VOLATILE_FORWARDED_HEADERS = new Set([
  'accept-encoding',
  'baggage',
  'cdn-loop',
  'connection',
  'content-length',
  'date',
  'host',
  'sentry-trace',
  'traceparent',
  'tracestate',
  'x-amzn-trace-id',
  'x-correlation-id',
  'x-forwarded-for',
  'x-forwarded-host',
  'x-forwarded-port',
  'x-forwarded-proto',
  'x-real-ip',
  'x-request-id',
]);

const pickForwarded = (
  requestHeaders: Record<string, string> | undefined | null,
  endpoint: string | undefined,
  forwardHeaders: string[] | undefined
): [string, string][] => {
  const forwarded = new Set(
    (forwardHeaders ?? []).map((h) => String(h).trim().toLowerCase())
  );
  return Object.entries(requestHeaders ?? {})
    .map(([k, v]): [string, string] => [k.toLowerCase(), String(v)])
    .filter(
      ([k]) =>
        (forwarded.has(k) ||
          (endpoint === 'proxy' && !k.startsWith('x-portkey-'))) &&
        !VOLATILE_FORWARDED_HEADERS.has(k) &&
        !k.startsWith('cf-')
    )
    .sort(([a, av], [b, bv]) =>
      a < b ? -1 : a > b ? 1 : av < bv ? -1 : av > bv ? 1 : 0
    );
};

export interface CacheScopeInput {
  provider?: string;
  providerOption?: Record<string, any> | null;
  requestHeaders?: Record<string, string> | null;
  endpoint?: string;
  requestURL?: string;
  forwardHeaders?: string[];
  /**
   * PS fork (#350): the pseudonymisation in force for the call
   * (PSEUDONYMISATION_CACHE_SCOPE_KEY), so pseudonymised and plain calls
   * never share entries. Absent: the scope is as before.
   */
  pseudonymisation?: string;
  /**
   * PS fork (#73): `extended` when the call has the opt-in citation
   * mappings, which change the answer's shape. Absent: as before.
   */
  citations?: string;
}

/**
 * SHA-256 of who is calling which upstream: provider, the caller's credential
 * and identity fields (provider options and incoming headers), headers the
 * gateway forwards upstream, and the upstream URL (custom host, path and
 * query). Only this digest reaches the cache key; raw credentials never do.
 */
export const computeCacheScope = async ({
  provider,
  providerOption,
  requestHeaders,
  endpoint,
  requestURL,
  forwardHeaders,
  pseudonymisation,
  citations,
}: CacheScopeInput): Promise<string> => {
  const ambientAws = ['assumedRole', 'serviceRole'].includes(
    providerOption?.awsAuthType
  );
  return sha256Hex(
    canonicalJSON({
      v: 1,
      provider: provider || providerOption?.provider || '',
      options: pickIdentity(
        providerOption,
        ambientAws ? GATEWAY_DERIVED_AWS_KEYS : []
      ),
      headers: pickIdentity(requestHeaders),
      forwarded: pickForwarded(requestHeaders, endpoint, forwardHeaders),
      // Always the full upstream URL: with no credentials (e.g. a keyless
      // self-hosted model) two custom hosts must not share entries.
      upstream: requestURL ?? '',
      ...(pseudonymisation ? { pseudonymisation } : {}),
      ...(citations ? { citations } : {}),
    })
  );
};

const getCacheKey = async (requestBody: any, url: string, scope: string) =>
  sha256Hex(`${JSON.stringify(requestBody)}-${url}-${scope}`);

const CACHE_SCOPES_CONTEXT_KEY = 'psCacheScopes';

/** Records the scope a target's cache read used (see memoryCache). */
export const setCacheScopeForTarget = (
  c: Context,
  targetIndex: number | string | undefined,
  scope: string
) => {
  const scopes = c.get(CACHE_SCOPES_CONTEXT_KEY) ?? {};
  c.set(CACHE_SCOPES_CONTEXT_KEY, { ...scopes, [String(targetIndex)]: scope });
};

const getCacheScopeForTarget = (
  c: Context,
  targetIndex: number | string | undefined
): string | undefined => c.get(CACHE_SCOPES_CONTEXT_KEY)?.[String(targetIndex)];

// Cache Handling
export const getFromCache = async (
  env: any,
  requestHeaders: any,
  requestBody: any,
  url: string,
  organisationId: string,
  cacheMode: string,
  cacheMaxAge: number | null,
  cacheScope?: string
) => {
  // Without a caller scope there is no tenant isolation: never read.
  if (!cacheScope) {
    return [null, CACHE_STATUS.DISABLED, null];
  }
  if ('x-portkey-cache-force-refresh' in requestHeaders) {
    return [null, CACHE_STATUS.REFRESH, null];
  }
  if (!isCacheableBody(requestBody)) {
    return [null, CACHE_STATUS.DISABLED, null];
  }
  try {
    const cacheKey = await getCacheKey(requestBody, url, cacheScope);
    const entry = await store.get(cacheKey);
    if (entry) return [entry.responseBody, CACHE_STATUS.HIT, cacheKey];
    return [null, CACHE_STATUS.MISS, null];
  } catch (error) {
    console.error('getFromCache error: ', error);
    return [null, CACHE_STATUS.MISS, null];
  }
};

export const putInCache = async (
  env: any,
  requestHeaders: any,
  requestBody: any,
  responseBody: any,
  url: string,
  organisationId: string,
  cacheMode: string | null,
  cacheMaxAge: number | null,
  cacheScope?: string
) => {
  // Without a caller scope there is no tenant isolation: never write.
  if (!cacheScope) return;
  if (!isCacheableBody(requestBody) || requestBody.stream === true) {
    // Do not cache multipart/binary bodies (see isCacheableBody) or streamed responses
    return;
  }

  const cacheKey = await getCacheKey(requestBody, url, cacheScope);
  await store.set(cacheKey, {
    responseBody: JSON.stringify(responseBody),
    maxAge: cacheMaxAge,
  });
};

// PS fork (#72): Responses API objects that did not finish. A background
// response is also not final while queued or in progress.
const UNFINISHED_STATUSES = new Set([
  'incomplete',
  'failed',
  'cancelled',
  'queued',
  'in_progress',
]);

/**
 * PS fork (#72): whether an upstream response may be written to the cache,
 * judged before reading its body. Only a complete, successful JSON response
 * is: never an error status (upstream used to cache error bodies, which a
 * later HIT then served as 200), the 246 "hooks failed" status, or a
 * streamed (SSE or other non-JSON) body, which may have been cut off.
 */
export const isCacheableResponse = (
  response: Response | undefined | null
): boolean =>
  !!response &&
  response.status === 200 &&
  (response.headers.get('content-type') ?? '').includes('application/json');

/**
 * PS fork (#72): whether a parsed response body is a finished result. A 200
 * can still carry an `error`, an Anthropic `{type: "error"}`, or a Responses
 * object whose `status` says it did not complete (`incomplete`, `failed`).
 */
export const isCompleteResponseBody = (body: any): boolean => {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return false;
  if (body.error) return false;
  if (body.type === 'error') return false;
  if (typeof body.status === 'string' && UNFINISHED_STATUSES.has(body.status))
    return false;
  return true;
};

/**
 * PS fork (#33): whether a response body is a model refusal, which is never
 * cached in either mode: a refusal can depend on context the key does not
 * see, and serving one again would turn a one-off into a standing denial.
 * Covers Chat Completions (`message.refusal`, `finish_reason:
 * content_filter`), Messages (`stop_reason: refusal`) and Responses (a
 * `refusal` output part).
 */
export const isRefusalResponse = (body: any): boolean => {
  if (!body || typeof body !== 'object') return false;
  if (body.stop_reason === 'refusal') return true;
  if (
    Array.isArray(body.choices) &&
    body.choices.some(
      (ch: any) =>
        (typeof ch?.message?.refusal === 'string' && ch.message.refusal) ||
        ch?.finish_reason === 'content_filter'
    )
  )
    return true;
  if (
    Array.isArray(body.output) &&
    body.output.some(
      (o: any) =>
        o?.type === 'refusal' ||
        (Array.isArray(o?.content) &&
          o.content.some((p: any) => p?.type === 'refusal'))
    )
  )
    return true;
  return (
    Array.isArray(body.content) &&
    body.content.some((p: any) => p?.type === 'refusal')
  );
};

const DEFAULT_CACHE_TTL_MS = 24 * 60 * 60 * 1000;

/**
 * PS fork (#208): absolute expiry for a simple-cache write-back. The config's
 * `cache.max_age` is in seconds (Portkey's documented unit, and the unit the
 * semantic cache already uses), but the fork base added it to `Date.now()` as
 * milliseconds, so `max_age: 3600` expired after 3.6 s. Related to the Portkey
 * enterprise changelog 2.30 fix "simple cache entries now expire at the
 * configured max_age" (closed source; their bug was a fallback to the default
 * TTL). A missing, zero, negative or non-numeric max_age keeps the default.
 */
export const cacheExpiresAt = (
  maxAgeSeconds: unknown,
  now: number = Date.now()
): number => {
  const seconds = Number(maxAgeSeconds);
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return now + DEFAULT_CACHE_TTL_MS;
  }
  return now + seconds * 1000;
};

export const memoryCache = () => {
  return async (c: Context, next: any) => {
    c.set('getFromCache', getFromCache);

    await next();

    const requestLogs = c.get('requestOptions');
    // PS fork (#72): the last attempt is the response the client got.
    // Upstream wrote back the first one, which after a retry or fallback is
    // a failed attempt.
    const requestOptions =
      Array.isArray(requestLogs) && requestLogs.length > 0
        ? requestLogs[requestLogs.length - 1]
        : undefined;

    const mode = requestOptions?.cacheMode;
    if (
      !requestOptions ||
      requestOptions.requestParams?.stream === true ||
      (mode !== 'simple' && mode !== 'semantic') ||
      !isCacheableResponse(requestOptions.response)
    ) {
      return;
    }
    // A simple HIT is written back as before (it renews the entry), but
    // not counted as a new write.
    const isHit = String(requestOptions.cacheStatus ?? '').endsWith('HIT');

    // Reuse the scope the read computed for this target: the logged
    // provider options are a snapshot taken before credentials resolve.
    const cacheScope = getCacheScopeForTarget(
      c,
      requestOptions.lastUsedOptionIndex
    );
    if (!cacheScope) return;
    try {
      const parsed = await requestOptions.response.clone().json();
      if (!isCompleteResponseBody(parsed)) {
        cacheWritesTotal.inc({ mode, outcome: 'incomplete' });
        return;
      }
      if (isRefusalResponse(parsed)) {
        cacheWritesTotal.inc({ mode, outcome: 'refusal' });
        return;
      }
      // PS fork (#349): the cache keeps the response as the client gets it,
      // with the central policy's output guardrails applied; one they
      // denied is not kept.
      if (scrubOutput(c, parsed) === 'denied') {
        cacheWritesTotal.inc({ mode, outcome: 'guardrail_denied' });
        return;
      }
      if (mode === 'semantic') {
        const outcome = semanticStore(
          c,
          requestOptions.lastUsedOptionIndex,
          parsed
        );
        if (outcome !== 'no_lookup') cacheWritesTotal.inc({ mode, outcome });
        return;
      }
      await putInCache(
        null,
        null,
        requestOptions.transformedRequest.body,
        parsed,
        requestOptions.providerOptions.rubeusURL,
        '',
        null,
        cacheExpiresAt(requestOptions.cacheMaxAge),
        cacheScope
      );
      if (!isHit) cacheWritesTotal.inc({ mode, outcome: 'stored' });
    } catch (error) {
      cacheWritesTotal.inc({ mode, outcome: 'error' });
      console.error('memoryCache write-back error (fail-open):', error);
    }
  };
};
