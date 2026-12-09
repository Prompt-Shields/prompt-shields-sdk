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
 * Only calls the gateway sent to Anthropic's own API (provider
 * `anthropic`, no custom host) are counted: the counting request goes to
 * `api.anthropic.com` with the same credential and version headers as the
 * call. The SDK does the same (`prompt_shields/count_tokens.py`).
 */

import type { StreamSummary } from './psStreamObserver';

/** Context key: what to count for this call (set by tryPost). */
export const COUNT_TARGET_KEY = 'psClaudeCountTarget';

export const DEFAULT_TIMEOUT_MS = 2000;
const MAX_TIMEOUT_MS = 30000;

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

export interface CountTarget {
  url: string;
  headers: Record<string, string>;
  body: Record<string, unknown>;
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

/**
 * The counting request for an upstream call, or undefined when the call is
 * not a streamed Messages call to Anthropic's own API.
 */
export function countTargetOf(
  provider: string | undefined,
  customHost: string | undefined,
  url: string,
  options: { headers?: unknown; body?: unknown } | undefined
): CountTarget | undefined {
  if (provider !== 'anthropic' || customHost) return undefined;
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return undefined;
  }
  if (parsed.origin !== ANTHROPIC_ORIGIN) return undefined;
  if (!/\/messages\/?$/.test(parsed.pathname)) return undefined;
  if (typeof options?.body !== 'string') return undefined;
  let sent: any;
  try {
    sent = JSON.parse(options.body);
  } catch {
    return undefined;
  }
  if (!sent || typeof sent !== 'object' || sent.stream !== true)
    return undefined;
  if (typeof sent.model !== 'string' || !Array.isArray(sent.messages))
    return undefined;
  const body: Record<string, unknown> = {};
  for (const f of COUNT_FIELDS) if (sent[f] !== undefined) body[f] = sent[f];
  const headers: Record<string, string> = {
    'content-type': 'application/json',
  };
  const from = (options.headers ?? {}) as Record<string, unknown>;
  for (const [k, v] of Object.entries(from)) {
    const key = k.toLowerCase();
    if (COUNT_HEADERS.includes(key) && typeof v === 'string' && v)
      headers[key] = v;
  }
  if (!headers['x-api-key'] && !headers['authorization']) return undefined;
  parsed.pathname = parsed.pathname.replace(
    /\/messages\/?$/,
    '/messages/count_tokens'
  );
  parsed.search = '';
  return { url: parsed.toString(), headers, body };
}

/**
 * Records the counting request for a successful upstream call (tryPost),
 * only when counting is on. Never throws.
 */
export function recordCountTarget(
  c: any,
  env: Env | undefined,
  provider: string | undefined,
  customHost: string | undefined,
  url: string,
  options: { headers?: unknown; body?: unknown } | undefined
): void {
  try {
    if (!countTokensEnabled(env)) return;
    const target = countTargetOf(provider, customHost, url, options);
    // Cleared for a target that is not counted, so a failed-over call is
    // not counted against an earlier target's request.
    c.set(COUNT_TARGET_KEY, target);
  } catch {
    /* fail-open: the estimate stands */
  }
}

/**
 * Anthropic's exact input count for `target`, or undefined on any failure
 * or after `timeoutMs` (the request is then aborted).
 */
export async function countInputTokens(
  target: CountTarget,
  timeoutMs: number,
  fetchImpl: typeof fetch = fetch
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
    const res = await fetchImpl(target.url, {
      method: 'POST',
      headers: target.headers,
      body: JSON.stringify(target.body),
      signal: controller.signal,
    });
    if (!res.ok) {
      await res.body?.cancel().catch(() => undefined);
      return undefined;
    }
    const json: any = await res.json();
    const n = json?.input_tokens;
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
 * Replaces an estimated input count with Anthropic's exact one when
 * counting is on and the call was recorded for it. Returns the summary
 * (mutated); on any failure it is returned as it was.
 */
export async function withExactInputCount(
  c: any,
  env: Env | undefined,
  summary: StreamSummary,
  fetchImpl: typeof fetch = fetch
): Promise<StreamSummary> {
  try {
    if (!summary.inputEstimated || !countTokensEnabled(env)) return summary;
    const target: CountTarget | undefined = c.get(COUNT_TARGET_KEY);
    if (!target) return summary;
    const n = await countInputTokens(target, countTimeoutMs(env), fetchImpl);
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
