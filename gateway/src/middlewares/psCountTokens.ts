/**
 * PS fork (#389): exact input counts for Claude streams that ended without
 * usage. Opt-in (`PS_ANTHROPIC_COUNT_TOKENS=true`).
 *
 * A streamed Anthropic response that ends before its `message_start` usage
 * arrives (cut, failed, or a stream that never carried it) gets its input
 * tokens from the `claude` estimate (psUsageEstimate.ts). With this on, the
 * gateway then asks Anthropic's token-counting endpoint
 * (`POST /v1/messages/count_tokens`) for the exact input count of the
 * request it sent, after the client's stream has ended, so the client's
 * bytes and timing are unchanged. The call has a timeout
 * (`PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS`, default 2000) and is never
 * retried; when it fails or times out, the estimate stands.
 *
 * `usage_source` (events and spans) then reads `counted` when the input
 * count came from the endpoint and every other count from the provider; a
 * count that is still an estimate (usually the output of a cut stream)
 * keeps it `estimated`, so a table price of it is still marked as priced
 * on estimated tokens.
 *
 * Counted calls (#388), each with no custom host, the counting request
 * going to the same host (so the same region) as the call, with the call's
 * own credential:
 *
 * - Anthropic's API (provider `anthropic`): `POST /v1/messages/count_tokens`
 *   on `api.anthropic.com`, with the call's key and version headers.
 * - Claude on Vertex AI (provider `vertex-ai`, a `:streamRawPredict` call to
 *   a `publishers/anthropic` model): `POST .../publishers/anthropic/models/
 *   count-tokens:rawPredict` in the same project and location, on the same
 *   `<region>-aiplatform.googleapis.com` (or global) host, with the call's
 *   OAuth access token (`Authorization: Bearer`, from the service account,
 *   workload identity or the caller's token, whichever the call used).
 * - Claude on Amazon Bedrock (provider `bedrock`, an
 *   `invoke-with-response-stream` or `converse-stream` call to an
 *   `anthropic.` model): `CountTokens`
 *   (`POST /model/<foundation model>/count-tokens`) on the same
 *   `bedrock-runtime.<region>` host, with the exact InvokeModel body the
 *   call sent (base64, `input.invokeModel.body`) or its Converse messages,
 *   system and tools (`input.converse`). It is SigV4-signed at count time
 *   for that host and region with the credentials the call was signed
 *   with (the request's keys, an assumed role, ...), or sent with the
 *   call's Bedrock API key. The response field is `inputTokens`.
 *
 * Same flag, timeout and fallback for all three. Which providers are
 * counted is `PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS` (comma-separated
 * `anthropic`, `vertex-ai`, `bedrock`; default `anthropic` only, so Vertex
 * AI and Bedrock counts, which use the gateway's cloud identities, are a
 * separate opt-in). A call whose body is over
 * `PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES` (default 4 MiB) is not
 * counted. The count never follows a redirect. The SDK does the same
 * (`prompt_shields/count_tokens.py`).
 */

import type { StreamSummary } from './psStreamObserver';
import { assertAwsUrl, generateAWSHeaders } from '../utils/awsAuth';

/** Context key: what to count for this call (set by tryPost). */
export const COUNT_TARGET_KEY = 'psClaudeCountTarget';

export const DEFAULT_TIMEOUT_MS = 2000;
const MAX_TIMEOUT_MS = 30000;
export const DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024;
/** Providers counted when PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS is unset. */
export const DEFAULT_COUNT_PROVIDERS = ['anthropic'];
const COUNTABLE_PROVIDERS = ['anthropic', 'vertex-ai', 'bedrock'];

const ANTHROPIC_ORIGIN = 'https://api.anthropic.com';

/** Request fields the token-counting endpoint takes from a Messages body. */
export const COUNT_FIELDS = [
  'model',
  'messages',
  'system',
  'tools',
  'tool_choice',
  'thinking',
];

/** Headers copied from the call to the counting request. */
const COUNT_HEADERS = [
  'x-api-key',
  'authorization',
  'anthropic-version',
  'anthropic-beta',
];

type Env = Record<string, unknown>;

/** Call credentials for a Bedrock count, signed at count time. */
interface AwsSigning {
  region: string;
  accessKeyId: string;
  secretAccessKey: string;
  sessionToken?: string;
}

export interface CountTarget {
  url: string;
  headers: Record<string, string>;
  body: Record<string, unknown>;
  /** Response field holding the count (Bedrock: `inputTokens`). */
  field?: 'input_tokens' | 'inputTokens';
  /** Bedrock with AWS credentials: SigV4-signed for `url` at count time. */
  aws?: AwsSigning;
}

/** The provider options a count may use (tryPost's providerOption). */
export interface CountProviderOptions {
  awsAuthType?: string;
  awsRegion?: string;
  awsAccessKeyId?: string;
  awsSecretAccessKey?: string;
  awsSessionToken?: string;
  foundationModel?: string;
}

export function countTokensEnabled(env: Env | undefined): boolean {
  const v = String(env?.PS_ANTHROPIC_COUNT_TOKENS ?? '')
    .trim()
    .toLowerCase();
  return v === 'true' || v === '1' || v === 'yes';
}

export function countTimeoutMs(env: Env | undefined): number {
  const n = Number(env?.PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS);
  if (!Number.isFinite(n) || n <= 0) return DEFAULT_TIMEOUT_MS;
  return Math.min(Math.floor(n), MAX_TIMEOUT_MS);
}

/** The providers counted (PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS). */
export function countProviders(env: Env | undefined): Set<string> {
  const raw = String(env?.PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS ?? '').trim();
  if (!raw) return new Set(DEFAULT_COUNT_PROVIDERS);
  return new Set(
    raw
      .split(',')
      .map((p) => p.trim().toLowerCase())
      .filter((p) => COUNTABLE_PROVIDERS.includes(p))
  );
}

/** Calls with a larger body are not counted. */
export function countMaxBodyBytes(env: Env | undefined): number {
  const n = Number(env?.PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES);
  if (!Number.isFinite(n) || n <= 0) return DEFAULT_MAX_BODY_BYTES;
  return Math.floor(n);
}

function parseSentBody(options: { body?: unknown } | undefined): any {
  if (typeof options?.body !== 'string') return undefined;
  try {
    const sent = JSON.parse(options.body);
    return sent && typeof sent === 'object' && !Array.isArray(sent)
      ? sent
      : undefined;
  } catch {
    return undefined;
  }
}

function copyHeaders(from: unknown, names: string[]): Record<string, string> {
  const headers: Record<string, string> = {
    'content-type': 'application/json',
  };
  for (const [k, v] of Object.entries(
    (from ?? {}) as Record<string, unknown>
  )) {
    const key = k.toLowerCase();
    if (names.includes(key) && typeof v === 'string' && v) headers[key] = v;
  }
  return headers;
}

function anthropicTarget(
  parsed: URL,
  options: { headers?: unknown; body?: unknown } | undefined
): CountTarget | undefined {
  if (parsed.origin !== ANTHROPIC_ORIGIN) return undefined;
  if (!/\/messages\/?$/.test(parsed.pathname)) return undefined;
  const sent = parseSentBody(options);
  if (!sent || sent.stream !== true) return undefined;
  if (typeof sent.model !== 'string' || !Array.isArray(sent.messages))
    return undefined;
  const body: Record<string, unknown> = {};
  for (const f of COUNT_FIELDS) if (sent[f] !== undefined) body[f] = sent[f];
  const headers = copyHeaders(options?.headers, COUNT_HEADERS);
  if (!headers['x-api-key'] && !headers['authorization']) return undefined;
  parsed.pathname = parsed.pathname.replace(
    /\/messages\/?$/,
    '/messages/count_tokens'
  );
  parsed.search = '';
  return { url: parsed.toString(), headers, body };
}

// `<region>-aiplatform.googleapis.com`, or the global endpoint.
const VERTEX_HOST = /^(?:([a-z0-9-]{1,63})-)?aiplatform\.googleapis\.com$/;
const VERTEX_STREAM_PATH =
  /^\/(v1|v1beta1)\/projects\/([A-Za-z0-9.:_-]{1,128})\/locations\/([a-z0-9-]{1,63})\/publishers\/anthropic\/models\/([A-Za-z0-9._@-]{1,256}):streamRawPredict$/;

/**
 * Claude on Vertex AI: `count-tokens:rawPredict` in the call's project and
 * location, on the call's host, with the call's access token. The model
 * goes in the body (Vertex takes it there for counting).
 */
function vertexTarget(
  parsed: URL,
  options: { headers?: unknown; body?: unknown } | undefined
): CountTarget | undefined {
  if (parsed.protocol !== 'https:' || parsed.port || parsed.username)
    return undefined;
  const host = VERTEX_HOST.exec(parsed.hostname);
  const path = VERTEX_STREAM_PATH.exec(parsed.pathname);
  if (!host || !path) return undefined;
  const [, version, project, location, model] = path;
  // The host's region is the path's location (the global host serves
  // `locations/global` only): never count in another region.
  if ((host[1] ?? 'global') !== location) return undefined;
  const sent = parseSentBody(options);
  if (!sent || !Array.isArray(sent.messages)) return undefined;
  const body: Record<string, unknown> = { model };
  for (const f of COUNT_FIELDS)
    if (f !== 'model' && sent[f] !== undefined) body[f] = sent[f];
  if (typeof sent.anthropic_version === 'string')
    body.anthropic_version = sent.anthropic_version;
  const headers = copyHeaders(options?.headers, [
    'authorization',
    'anthropic-beta',
  ]);
  if (!/^Bearer \S+$/.test(headers['authorization'] ?? '')) return undefined;
  return {
    url: `${parsed.origin}/${version}/projects/${project}/locations/${location}/publishers/anthropic/models/count-tokens:rawPredict`,
    headers,
    body,
  };
}

// Cross-region inference profile prefixes (bedrock/utils BEDROCK_PROFILE_PREFIX).
const BEDROCK_PROFILE_PREFIX =
  /^(us\.|us-gov\.|eu\.|apac\.|au\.|ca\.|jp\.|in\.|global\.)/;
const BEDROCK_HOST = /^bedrock-runtime\.([a-z0-9-]{1,30})\./;
const BEDROCK_STREAM_PATH =
  /^\/model\/([^/]+)\/(invoke-with-response-stream|converse-stream)$/;
const CLAUDE_FOUNDATION_MODEL = /^anthropic\.[A-Za-z0-9._:-]{1,200}$/;

/**
 * The foundation model CountTokens takes for a Bedrock model id, inference
 * profile id or ARN (counts are per model, not per profile or region), or
 * undefined when it is not a Claude model.
 */
export function bedrockFoundationModel(
  model: string,
  foundationModel?: string
): string | undefined {
  let id = model;
  if (id.startsWith('arn:')) {
    if (/:(foundation-model|inference-profile)\//.test(id))
      id = id.split('/').pop() ?? '';
    // An application inference profile: the model it resolved to.
    else if (foundationModel) id = foundationModel;
    else return undefined;
  }
  if (id.startsWith('arn:')) id = id.split('/').pop() ?? '';
  id = id.replace(BEDROCK_PROFILE_PREFIX, '');
  return CLAUDE_FOUNDATION_MODEL.test(id) ? id : undefined;
}

/**
 * Claude on Bedrock: CountTokens on the call's host and region, for the
 * InvokeModel body or Converse input the call sent, with the call's
 * credentials (SigV4 at count time, or its Bedrock API key).
 */
function bedrockTarget(
  parsed: URL,
  options: { headers?: unknown; body?: unknown } | undefined,
  providerOption: CountProviderOptions | undefined,
  env: Env | undefined
): CountTarget | undefined {
  if (!providerOption) return undefined;
  try {
    assertAwsUrl(parsed.toString(), env);
  } catch {
    return undefined;
  }
  const host = BEDROCK_HOST.exec(parsed.hostname);
  const path = BEDROCK_STREAM_PATH.exec(parsed.pathname);
  if (!host || !path) return undefined;
  const region = host[1];
  // Signed for the region the call was sent to, and only that one.
  if ((providerOption.awsRegion || 'us-east-1') !== region) return undefined;
  let model: string;
  try {
    model = decodeURIComponent(path[1]);
  } catch {
    return undefined;
  }
  const foundation = bedrockFoundationModel(
    model,
    providerOption.foundationModel
  );
  if (!foundation) return undefined;
  if (typeof options?.body !== 'string') return undefined;
  const sent = parseSentBody(options);
  if (!sent || !Array.isArray(sent.messages)) return undefined;
  let input: Record<string, unknown>;
  if (path[2] === 'invoke-with-response-stream') {
    // The exact InvokeModel body the call sent.
    input = {
      invokeModel: { body: Buffer.from(options.body).toString('base64') },
    };
  } else {
    const converse: Record<string, unknown> = {};
    for (const f of [
      'messages',
      'system',
      'toolConfig',
      'additionalModelRequestFields',
    ])
      if (sent[f] !== undefined) converse[f] = sent[f];
    input = { converse };
  }
  const target: CountTarget = {
    url: `${parsed.origin}/model/${encodeURIComponent(foundation)}/count-tokens`,
    headers: { 'content-type': 'application/json' },
    body: { input },
    field: 'inputTokens',
  };
  if (providerOption.awsAuthType === 'apiKey') {
    const auth = copyHeaders(options.headers, ['authorization'])[
      'authorization'
    ];
    if (!auth || !/^Bearer \S+$/.test(auth)) return undefined;
    target.headers['authorization'] = auth;
    return target;
  }
  if (!providerOption.awsAccessKeyId || !providerOption.awsSecretAccessKey)
    return undefined;
  target.aws = {
    region,
    accessKeyId: providerOption.awsAccessKeyId,
    secretAccessKey: providerOption.awsSecretAccessKey,
    ...(providerOption.awsSessionToken && {
      sessionToken: providerOption.awsSessionToken,
    }),
  };
  return target;
}

/**
 * The counting request for an upstream call, or undefined when the call is
 * not a streamed Claude call this counts (see the module doc).
 */
export function countTargetOf(
  provider: string | undefined,
  customHost: string | undefined,
  url: string,
  options: { headers?: unknown; body?: unknown } | undefined,
  providerOption?: CountProviderOptions,
  env?: Env
): CountTarget | undefined {
  if (customHost) return undefined;
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return undefined;
  }
  if (provider === 'anthropic') return anthropicTarget(parsed, options);
  if (provider === 'vertex-ai') return vertexTarget(parsed, options);
  if (provider === 'bedrock')
    return bedrockTarget(parsed, options, providerOption, env);
  return undefined;
}

/**
 * What tryPost records for a call: references to what the call already
 * holds (its URL, headers object and body string) and the few provider
 * fields a count needs. The counting body is built, and a Bedrock count
 * signed, only in withExactInputCount, and only when the input count was
 * estimated; the record is cleared as soon as the stream summary is known.
 */
interface PendingCount {
  provider: string;
  url: string;
  headers: unknown;
  body: string;
  providerOption?: CountProviderOptions;
}

/**
 * Records the counting request for a successful upstream call (tryPost),
 * only when counting is on for its provider and its body is not over the
 * size cap. Never throws.
 */
export function recordCountTarget(
  c: any,
  env: Env | undefined,
  provider: string | undefined,
  customHost: string | undefined,
  url: string,
  options: { headers?: unknown; body?: unknown } | undefined,
  providerOption?: CountProviderOptions
): void {
  try {
    // Cleared first, so a failed-over call is never counted against an
    // earlier target's request.
    c.set(COUNT_TARGET_KEY, undefined);
    if (!countTokensEnabled(env)) return;
    if (!provider || !countProviders(env).has(provider) || customHost) return;
    const body = options?.body;
    if (typeof body !== 'string') return;
    if (Buffer.byteLength(body, 'utf8') > countMaxBodyBytes(env)) return;
    const pending: PendingCount = {
      provider,
      url,
      headers: options?.headers,
      body,
    };
    if (provider === 'bedrock' && providerOption) {
      const {
        awsAuthType,
        awsRegion,
        awsAccessKeyId,
        awsSecretAccessKey,
        awsSessionToken,
        foundationModel,
      } = providerOption;
      pending.providerOption = {
        awsAuthType,
        awsRegion,
        awsAccessKeyId,
        awsSecretAccessKey,
        awsSessionToken,
        foundationModel,
      };
    }
    c.set(COUNT_TARGET_KEY, pending);
  } catch {
    /* fail-open: the estimate stands */
  }
}

/**
 * The provider's exact input count for `target`, or undefined on any
 * failure or after `timeoutMs` (the request is then aborted). Redirects
 * are refused: the count goes to the target's host or nowhere.
 */
export async function countInputTokens(
  target: CountTarget,
  timeoutMs: number,
  fetchImpl: typeof fetch = fetch,
  env?: Env
): Promise<number | undefined> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<undefined>((resolve) => {
    timer = setTimeout(() => {
      controller.abort();
      resolve(undefined);
    }, timeoutMs);
  });
  const count = (async () => {
    const body = JSON.stringify(target.body);
    let headers = target.headers;
    if (target.aws) {
      // Signed for the call's own host and region (assertAwsUrl inside).
      headers = await generateAWSHeaders(
        body,
        { ...target.headers },
        target.url,
        'POST',
        'bedrock',
        target.aws.region,
        target.aws.accessKeyId,
        target.aws.secretAccessKey,
        target.aws.sessionToken,
        env as Record<string, any> | undefined
      );
    }
    const res = await fetchImpl(target.url, {
      method: 'POST',
      headers,
      body,
      redirect: 'error',
      signal: controller.signal,
    });
    if (!res.ok) {
      await res.body?.cancel().catch(() => undefined);
      return undefined;
    }
    const json: any = await res.json();
    const n = json?.[target.field ?? 'input_tokens'];
    return typeof n === 'number' && Number.isInteger(n) && n >= 0
      ? n
      : undefined;
  })().catch(() => undefined);
  try {
    return await Promise.race([count, timeout]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Replaces an estimated input count with the provider's exact one when
 * counting is on and the call was recorded for it. Returns the summary
 * (mutated); on any failure it is returned as it was. The record is
 * cleared either way.
 */
export async function withExactInputCount(
  c: any,
  env: Env | undefined,
  summary: StreamSummary,
  fetchImpl: typeof fetch = fetch
): Promise<StreamSummary> {
  let pending: PendingCount | undefined;
  try {
    pending = c.get(COUNT_TARGET_KEY);
    c.set(COUNT_TARGET_KEY, undefined);
  } catch {
    return summary;
  }
  try {
    if (!pending || !summary.inputEstimated || !countTokensEnabled(env))
      return summary;
    const target = countTargetOf(
      pending.provider,
      undefined,
      pending.url,
      { headers: pending.headers, body: pending.body },
      pending.providerOption,
      env
    );
    pending = undefined;
    if (!target) return summary;
    const n = await countInputTokens(
      target,
      countTimeoutMs(env),
      fetchImpl,
      env
    );
    if (n === undefined) return summary;
    summary.tokens_in = n;
    summary.inputEstimated = false;
    summary.inputCounted = true;
    if (!summary.outputEstimated) summary.usageSource = 'counted';
  } catch {
    /* fail-open */
  }
  return summary;
}
