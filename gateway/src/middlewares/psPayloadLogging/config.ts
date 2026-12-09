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
 *
 * Projects can have a setting of their own (`payload_logging_projects`,
 * project id -> setting in the same format, `{"mode": "off"}` for none),
 * which replaces the tenant's for calls whose credential binds them to the
 * project (parseProjectPayloadLogging).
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

/** At most this many project entries (a bundle beyond it is refused). */
export const MAX_PROJECT_SETTINGS = 10_000;
const PROJECT_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;

/**
 * The bundle's `payload_logging_projects` (#352): project id -> that
 * project's own setting, `null` for a project whose mode is `off`. Applied
 * only to calls whose project comes from the caller's credential (a
 * virtual key's binding), never from X-PS-Project. Throws on anything
 * malformed (the bundle is then refused as a whole).
 */
export function parseProjectPayloadLogging(
  raw: unknown
): Record<string, PayloadLoggingSetting | null> {
  if (!isObject(raw)) throw new Error('must be an object');
  const entries = Object.entries(raw);
  if (entries.length > MAX_PROJECT_SETTINGS)
    throw new Error(`at most ${MAX_PROJECT_SETTINGS} projects`);
  const out: Record<string, PayloadLoggingSetting | null> = Object.create(null);
  for (const [id, setting] of entries) {
    if (!PROJECT_ID_RE.test(id))
      throw new Error('project ids must be 1-128 characters [A-Za-z0-9_.:-]');
    try {
      out[id] = parsePayloadLoggingSetting(setting) ?? null;
    } catch (err) {
      throw new Error(`${id}: ${(err as Error).message}`);
    }
  }
  return out;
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
