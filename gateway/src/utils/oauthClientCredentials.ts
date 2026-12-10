/**
 * PS fork: OAuth 2.0 client credentials (RFC 6749 section 4.4) for
 * OpenAI-compatible upstreams, so tenants need not store static provider keys.
 * Re-implemented from Portkey's enterprise changelog (#76).
 *
 * Security notes:
 * - The token URL comes from the caller, so it must be https and pass
 *   isSafeUpstreamURL (no internal or metadata hosts). When the operator sets
 *   OAUTH_TOKEN_URL_ALLOWED_HOSTS the host must be on that list; otherwise IP
 *   literals, loopback, single-label, `*.svc` and internal-TLD names are
 *   refused too. The host is then resolved and refused when it resolves to a
 *   loopback, link-local or cloud metadata address, and, when
 *   OAUTH_TOKEN_URL_ALLOWED_HOSTS is unset, also a private or shared address
 *   (10/8, 172.16/12, 192.168/16, 100.64/10, fc00::/7, ...: policy
 *   `public`), so `10-0-0-5.nip.io` cannot reach the private network. On
 *   Node the connection is pinned to the checked addresses (#377). Behind an
 *   outbound proxy (not pinned) a host that does not resolve locally is
 *   refused rather than left to the proxy; "refused address" and "does not
 *   resolve" give the caller the same 400. Only a host the operator lists in
 *   both OAUTH_TOKEN_URL_ALLOWED_HOSTS and TRUSTED_CUSTOM_HOSTS skips this.
 *   Redirects are not followed. AWS `awsAuthType: oauth`
 *   (./awsOAuthWebIdentity.ts) fetches its token through here as well.
 * - Tokens are cached per (token URL, client id, client secret, scope,
 *   audience) via a SHA-256 key, so a caller only gets a cached token if it
 *   presented the same secret. Nothing is shared across clients.
 * - The client secret and token never reach error messages or logs; upstream
 *   error bodies are dropped. The upstream status is not reflected to the
 *   caller either (only "rejected" for 4xx vs "failed" otherwise), so the
 *   endpoint cannot be used to probe hosts from the gateway's vantage point;
 *   the exact status is logged with the host.
 */
import { Context } from 'hono';
import { GatewayError } from '../errors/GatewayError';
import {
  isSafeUpstreamURL,
  isTrustedUpstreamHost,
} from '../middlewares/requestValidator';
import {
  EgressPolicy,
  isEgressRefused,
  isLookupFailure,
  withEgressGuard,
} from './egressGuard';
import { Environment } from './env';
import { externalServiceFetch } from './fetch';

export interface OAuthClientCredentialsOptions {
  oauthTokenUrl?: string;
  oauthClientId?: string;
  oauthClientSecret?: string;
  oauthScope?: string;
  oauthAudience?: string;
}

// The internal special-use names isSafePluginEgressURL refuses, plus `.svc`
// (Kubernetes services).
const INTERNAL_SUFFIXES = [
  '.internal',
  '.local',
  '.localdomain',
  '.intranet',
  '.lan',
  '.home',
  '.corp',
  '.test',
  '.invalid',
  '.onion',
  '.svc',
];
const MAX_CACHE_ENTRIES = 1000;
const MAX_REFRESH_SKEW_MS = 60 * 1000;
const DEFAULT_LIFETIME_MS = 5 * 60 * 1000;

const tokenCache = new Map<string, { token: string; expiresAt: number }>();
const inflight = new Map<string, Promise<string>>();

export function hasOAuthClientCredentials(
  options: OAuthClientCredentialsOptions
): boolean {
  return !!(
    options.oauthTokenUrl ||
    options.oauthClientId ||
    options.oauthClientSecret
  );
}

function allowedHosts(c?: Context | Record<string, any>): string[] {
  const raw = Environment(c as any).OAUTH_TOKEN_URL_ALLOWED_HOSTS;
  if (!raw) return [];
  return String(raw)
    .split(',')
    .map((h) => h.trim().toLowerCase())
    .filter(Boolean);
}

export function assertSafeTokenUrl(
  tokenUrl: string,
  c?: Context | Record<string, any>,
  // Fixed vendor token hosts (workload identity, ./vendorWorkloadIdentity.ts)
  // pass the operator allowlist; every other check still applies.
  alsoAllowedHosts: string[] = []
): void {
  let parsed: URL;
  try {
    parsed = new URL(tokenUrl);
  } catch {
    throw new GatewayError('Invalid OAuth token URL', 400);
  }
  if (
    parsed.protocol !== 'https:' ||
    parsed.username ||
    parsed.password ||
    !isSafeUpstreamURL(tokenUrl, c as Context)
  ) {
    throw new GatewayError('Invalid OAuth token URL', 400);
  }
  const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, '');
  const allow = allowedHosts(c);
  if (allow.length) {
    // An explicit operator allowlist may name an internal IdP.
    if (!allow.includes(host) && !alsoAllowedHosts.includes(host)) {
      throw new GatewayError('OAuth token URL host is not allowed', 403);
    }
    return;
  }
  // isSafeUpstreamURL lets TRUSTED_CUSTOM_HOSTS through (localhost and
  // 127.0.0.1 by default, for custom_host dev setups). A caller-chosen token
  // endpoint gets no such exemption: no IP literals, no loopback names, no
  // single-label names (`redis`, `collector`: in-cluster services through
  // the resolver's search domains) and no internal TLDs.
  if (
    !host.includes('.') ||
    /^[\d.]+$/.test(host) ||
    host.includes(':') ||
    host === 'localhost' ||
    host.endsWith('.localhost') ||
    host === 'host.docker.internal' ||
    INTERNAL_SUFFIXES.some((s) => host.endsWith(s))
  ) {
    throw new GatewayError('Invalid OAuth token URL', 400);
  }
}

async function sha256Hex(input: string): Promise<string> {
  const digest = await crypto.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(input)
  );
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

/** Cache key: never contains the secret itself, only its hash. */
export async function oauthCacheKey(
  tokenUrl: string,
  clientId: string,
  clientSecret: string,
  scope = '',
  audience = ''
): Promise<string> {
  const secretHash = await sha256Hex(clientSecret);
  return sha256Hex(
    JSON.stringify([tokenUrl, clientId, secretHash, scope, audience])
  );
}

/**
 * #377: the request init for the token URL, with the host resolved and
 * checked and, on Node, the connection pinned to the checked addresses.
 * Policy `local` (loopback, link-local and metadata refused) when the
 * operator set OAUTH_TOKEN_URL_ALLOWED_HOSTS, since the host is then one
 * they chose and may be an internal IdP; policy `public` (private and shared
 * ranges refused too) when it is unset and the caller chose the host freely.
 * A host that does not resolve locally is refused (it matters only behind an
 * outbound proxy, where the connection is not pinned and the proxy would
 * otherwise resolve it). Only a host the operator names in both
 * OAUTH_TOKEN_URL_ALLOWED_HOSTS and TRUSTED_CUSTOM_HOSTS skips it, keeping
 * what those settings meant before.
 */
/** The egress policy for a token URL (see guardTokenRequest). */
export function tokenEgressPolicy(allow: string[]): EgressPolicy {
  return allow.length ? 'local' : 'public';
}

async function guardTokenRequest(
  tokenUrl: string,
  init: RequestInit,
  c?: Context | Record<string, any>
): Promise<RequestInit> {
  const host = new URL(tokenUrl).hostname.toLowerCase().replace(/^\[|\]$/g, '');
  const allow = allowedHosts(c);
  if (allow.includes(host) && isTrustedUpstreamHost(tokenUrl, c as Context)) {
    return init;
  }
  try {
    return await withEgressGuard(tokenUrl, init, tokenEgressPolicy(allow), {
      refuseUnresolved: true,
    });
  } catch (err) {
    throw tokenEgressError(err, tokenUrl);
  }
}

/**
 * #377: the caller gets one answer for "resolves to a refused address" and
 * "does not resolve" (400 `Invalid OAuth token URL`), so the token URL cannot
 * be used to learn which names resolve, internally, to refused addresses.
 * Only the log tells them apart. Other errors are a 502.
 */
function tokenEgressError(err: unknown, tokenUrl: string): GatewayError {
  const refused = isEgressRefused(err);
  if (refused || isLookupFailure(err)) {
    console.warn(
      `[oauth] token URL host ${new URL(tokenUrl).host} ${
        refused
          ? 'resolves to a refused address'
          : `does not resolve (${lookupCode(err)})`
      }`
    );
    return new GatewayError('Invalid OAuth token URL', 400);
  }
  return new GatewayError('OAuth token request failed', 502);
}

function lookupCode(err: unknown): string {
  let e: any = err;
  for (let i = 0; e && i < 5; i++) {
    if (typeof e?.code === 'string') return e.code;
    e = e.cause;
  }
  return 'unknown';
}

async function requestToken(
  tokenUrl: string,
  clientId: string,
  clientSecret: string,
  scope: string | undefined,
  audience: string | undefined,
  c?: Context | Record<string, any>
): Promise<{ token: string; lifetimeMs: number }> {
  const body = new URLSearchParams({
    grant_type: 'client_credentials',
    client_id: clientId,
    client_secret: clientSecret,
  });
  if (scope) body.set('scope', scope);
  if (audience) body.set('audience', audience);

  const init = await guardTokenRequest(
    tokenUrl,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded',
        Accept: 'application/json',
      },
      body,
      redirect: 'manual',
    },
    c
  );
  let response: Response;
  try {
    response = await externalServiceFetch(tokenUrl, init);
  } catch (err) {
    // With a pinning dispatcher a refusal or failed lookup surfaces as a
    // network error.
    throw tokenEgressError(err, tokenUrl);
  }
  if (!response.ok) {
    // Deliberately drop the body (some servers echo request parameters) and
    // the exact status (#377): a caller-chosen URL must not turn the gateway
    // into a probe that reports what a host answers. 4xx still reads as
    // "rejected" so a caller can tell bad credentials from an outage.
    console.warn(
      `[oauth] token request to ${new URL(tokenUrl).host} failed with status ${response.status}`
    );
    throw new GatewayError(
      response.status >= 400 && response.status < 500
        ? 'OAuth token request was rejected'
        : 'OAuth token request failed',
      502
    );
  }
  let json: Record<string, any>;
  try {
    json = await response.json();
  } catch {
    throw new GatewayError('OAuth token response was invalid', 502);
  }
  const token = json?.access_token;
  if (typeof token !== 'string' || !token) {
    throw new GatewayError('OAuth token response was invalid', 502);
  }
  const expiresIn = Number(json.expires_in);
  const lifetimeMs =
    Number.isFinite(expiresIn) && expiresIn > 0
      ? expiresIn * 1000
      : DEFAULT_LIFETIME_MS;
  return { token, lifetimeMs };
}

/**
 * Exchanges caller-supplied client credentials for an access token, cached
 * until shortly before it expires. Validates the token URL before any
 * network call.
 */
export async function getOAuthClientCredentialsToken(
  options: OAuthClientCredentialsOptions,
  c?: Context | Record<string, any>
): Promise<string> {
  const { oauthTokenUrl, oauthClientId, oauthClientSecret } = options;
  if (!oauthTokenUrl || !oauthClientId || !oauthClientSecret) {
    throw new GatewayError(
      'OAuth client credentials require a token URL, client id and client secret',
      400
    );
  }
  assertSafeTokenUrl(oauthTokenUrl, c);

  const key = await oauthCacheKey(
    oauthTokenUrl,
    oauthClientId,
    oauthClientSecret,
    options.oauthScope,
    options.oauthAudience
  );
  const cached = tokenCache.get(key);
  if (cached && cached.expiresAt > Date.now()) return cached.token;
  if (cached) tokenCache.delete(key);

  let pending = inflight.get(key);
  if (!pending) {
    pending = requestToken(
      oauthTokenUrl,
      oauthClientId,
      oauthClientSecret,
      options.oauthScope,
      options.oauthAudience,
      c
    )
      .then(({ token, lifetimeMs }) => {
        const skew = Math.min(MAX_REFRESH_SKEW_MS, lifetimeMs / 2);
        if (tokenCache.size >= MAX_CACHE_ENTRIES) {
          const oldest = tokenCache.keys().next().value;
          if (oldest !== undefined) tokenCache.delete(oldest);
        }
        tokenCache.set(key, {
          token,
          expiresAt: Date.now() + lifetimeMs - skew,
        });
        return token;
      })
      .finally(() => inflight.delete(key));
    inflight.set(key, pending);
  }
  return pending;
}

/** Test hook. */
export function _resetOAuthTokenCache() {
  tokenCache.clear();
  inflight.clear();
}
