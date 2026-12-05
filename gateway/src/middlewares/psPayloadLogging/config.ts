/**
 * PS fork (#352): the tenant's payload logging setting, as the collector's
 * central policy bundle carries it (top-level `payload_logging`, only while
 * it is not off; packages/collector/collector/policy_doc.py):
 *
 *   {"mode": "metadata"|"redacted"|"full", "sample_rate": 0.1,
 *    "on_error_only": false, "routes": ["/v1/chat/completions", "/v1/*"],
 *    "sample_key": "<tenant id>"}
 *
 * Route matching and sampling mirror the collector's
 * (collector/payload_policy.py route_logged / sampled), so the gateway does
 * not post calls the collector would drop: sampling is the first 8 bytes of
 * SHA-256(`${sample_key}:${call_id}`), big-endian, over 2^64, below the rate.
 */

export const MODES = ['off', 'metadata', 'redacted', 'full'] as const;
export type PayloadLoggingMode = (typeof MODES)[number];

/** collector/payload_policy.py MAX_ROUTES and ROUTE_RE. */
export const MAX_ROUTES = 50;
export const ROUTE_RE = /^[\x21-\x7e]{1,256}$/;
const SAMPLE_KEY_RE = /^[A-Za-z0-9_.:-]{1,128}$/;

export interface PayloadLoggingSetting {
  mode: Exclude<PayloadLoggingMode, 'off'>;
  sampleRate: number;
  onErrorOnly: boolean;
  routes: string[];
  sampleKey: string;
}

const isObject = (v: unknown): v is Record<string, any> =>
  !!v && typeof v === 'object' && !Array.isArray(v);

/**
 * The setting from the bundle's `payload_logging`, undefined for `off`.
 * Throws on anything malformed (the bundle is then refused as a whole and
 * the last good policy stays, as for a bad section).
 */
export function parsePayloadLoggingSetting(
  raw: unknown
): PayloadLoggingSetting | undefined {
  if (!isObject(raw)) throw new Error('must be an object');
  const mode = raw.mode;
  if (!MODES.includes(mode))
    throw new Error(`mode must be one of ${MODES.join(', ')}`);
  if (mode === 'off') return undefined;
  const rate = raw.sample_rate ?? 1;
  if (typeof rate !== 'number' || !(rate >= 0 && rate <= 1))
    throw new Error('sample_rate must be a number from 0 to 1');
  const onErrorOnly = raw.on_error_only ?? false;
  if (typeof onErrorOnly !== 'boolean')
    throw new Error('on_error_only must be a boolean');
  const routes = raw.routes ?? [];
  if (
    !Array.isArray(routes) ||
    routes.length > MAX_ROUTES ||
    routes.some((r) => typeof r !== 'string' || !ROUTE_RE.test(r))
  )
    throw new Error(
      `routes must be at most ${MAX_ROUTES} routes of 1-256 printable ASCII characters`
    );
  const sampleKey = raw.sample_key;
  if (typeof sampleKey !== 'string' || !SAMPLE_KEY_RE.test(sampleKey))
    throw new Error('sample_key must be 1-128 characters [A-Za-z0-9_.:-]');
  return {
    mode,
    sampleRate: rate,
    onErrorOnly,
    routes: [...routes],
    sampleKey,
  };
}

/** collector/payload_policy.py route_logged: exact, or a prefix ending in `*`. */
export function routeLogged(
  route: string | undefined,
  patterns: readonly string[]
): boolean {
  if (!patterns.length) return true;
  if (route === undefined) return false;
  for (const p of patterns) {
    if (p.endsWith('*')) {
      if (route.startsWith(p.slice(0, -1))) return true;
    } else if (route === p) return true;
  }
  return false;
}

/** collector/payload_policy.py sampled, from the same hash. */
export async function sampled(
  sampleKey: string,
  callId: string,
  rate: number
): Promise<boolean> {
  if (rate >= 1) return true;
  if (rate <= 0) return false;
  const digest = new Uint8Array(
    await crypto.subtle.digest(
      'SHA-256',
      new TextEncoder().encode(`${sampleKey}:${callId}`)
    )
  );
  let n = 0n;
  for (let i = 0; i < 8; i++) n = (n << 8n) | BigInt(digest[i]);
  return Number(n) / 2 ** 64 < rate;
}
