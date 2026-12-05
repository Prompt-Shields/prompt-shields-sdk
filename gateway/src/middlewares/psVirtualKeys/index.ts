/**
 * PS fork (#343): gateway virtual keys (opt-in, PS_VIRTUAL_KEYS_ENABLED;
 * see docs/guides/gateway-virtual-keys.mdx).
 *
 * A call may carry a virtual key (`ps-vk-...`) instead of a provider key:
 * in `X-PS-Virtual-Key`, as `Authorization: Bearer ps-vk-...`, or in
 * `x-api-key` (Anthropic SDKs). With OIDC on (psOidc runs first and needs
 * the IdP token in Authorization), send it in `X-PS-Virtual-Key`. Then:
 *
 * 1. It is resolved with the collector (./resolver.ts; cached 30 s, so a
 *    revocation reaches every replica within 30 s). Unknown, revoked or
 *    expired: 401 `invalid_virtual_key` and an `auth.failure` event (realm
 *    `virtual_key`). Collector unreachable: 503, fail closed.
 * 2. Header mode only: with `x-portkey-config`, `x-portkey-custom-host` or
 *    any other header that can move the upstream host (psOidc
 *    gatewayKeyAllowed), 400, so pooled keys can never be sent to a host of
 *    the caller's choosing. Realtime (WebSocket) is refused (400).
 * 3. `x-portkey-provider` may be left out when the pool holds one provider.
 *    A provider the pool has no credential for: 403.
 * 4. The request is rebuilt: the virtual key is removed; Authorization
 *    carries the first credential to try (so handlers that do not go
 *    through tryPost still work), and X-PS-Team / X-PS-Project are set from
 *    the key's binding, replacing whatever the caller declared (removed
 *    when the key has none), so rate limits, budgets, guardrails and
 *    telemetry attribute the call to the key's team and project. The
 *    resolution is kept on the context (VIRTUAL_KEY_CONTEXT), never in a
 *    header.
 * 5. Per target, in tryPost (handlers/handlerUtils.ts): the model actually
 *    sent must match the key's `allowed_models` (403
 *    `virtual_key_model_not_allowed`; batches and proxy writes, whose model
 *    cannot be read, are refused for such a key), the target's provider must be in the
 *    pool (403), and the target is sent with a pool credential of its
 *    provider (./pool.ts order). On 429 the call is retried with the
 *    provider's next credential before anything else changes (no model
 *    change, no other provider); 401 and 403 also move on and mark the
 *    credential unhealthy. Only the provider's own answers count (not the
 *    gateway's refusals, cache hits or hook results). When the last
 *    credential tried gets 401/403, the caller gets a generic 502
 *    `virtual_key_credentials_rejected`, never the provider's body (it can
 *    quote the key). Marks are shared between replicas through Redis when
 *    the gateway has one (./loader.ts, ./sharedHealth.ts). Streamed and
 *    multipart bodies are not replayed.
 *    Telemetry's `api_key_fingerprint` is the serving credential's
 *    fingerprint (sha256(key)[:16], as the vault and SDK compute it), and
 *    `user_id` is the key's principal (`principal:<id>`) when the call has
 *    no OIDC subject.
 *
 * 6. Limits and a budget set on the key itself (`rate_limits`, `budget`)
 *    are enforced by psRateLimit (rule `virtual-key`, scope `virtual_key`)
 *    and psBudget (budget `virtual-key`, scope `virtual_key`), keyed on the
 *    resolved key id, on top of the policy's rules and budgets.
 *
 * Provider keys exist only in memory: never in logs, telemetry, errors or
 * responses (the redaction in utils/redact.ts already covers Authorization
 * and api keys). Without a virtual key on the request, nothing changes:
 * header mode with the caller's own key keeps working.
 */
import { Context, Next } from 'hono';
import { env } from 'hono/adapter';
import { reportAuthFailure } from '../psSecurityEvents';
import { gatewayKeyAllowed } from '../psOidc/gatewayKey';
import { errorBody } from '../psOidc/identity';
import { CREDENTIAL_FINGERPRINT_KEY } from '../../utils/credentialFingerprint';
import {
  defaultResolver,
  Resolution,
  VirtualKeyInfo,
  virtualKeyOf,
  virtualKeySettings,
  VirtualKeyResolver,
} from './resolver';
import { modelAllowed, PoolCredential, poolState, PoolState } from './pool';

export const VIRTUAL_KEY_CONTEXT = 'psVirtualKey';
export const VIRTUAL_KEY_ID_HEADER = 'x-ps-virtual-key-id';
export const OIDC_IDENTITY_KEY = 'psOidcIdentity';
/** Statuses that move a call to the provider's next pool credential. */
export const FAILOVER_STATUSES = new Set([401, 403, 429]);
/** Statuses that mean the provider refused the credential itself. */
const REJECTED_STATUSES = new Set([401, 403]);
/**
 * The status the provider answered for the attempt in progress
 * (recordUpstreamStatus, called by tryPost after the upstream request);
 * unset when the gateway answered itself (a policy refusal, a cache hit, a
 * hook), which never moves to another credential or marks one.
 */
export const UPSTREAM_STATUS_KEY = 'psVirtualKeyUpstreamStatus';

export function recordUpstreamStatus(
  c: { set: (key: any, value: any) => void },
  status: number | undefined
): void {
  try {
    c.set(UPSTREAM_STATUS_KEY, status);
  } catch {
    /* no context: nothing to record */
  }
}

export interface VirtualKeyContext {
  virtualKey: VirtualKeyInfo;
  credentials: PoolCredential[];
  /** The credential that served (or last tried) the call. */
  servedBy?: PoolCredential;
}

export function virtualKeyOfContext(c: {
  get: (key: string) => unknown;
}): VirtualKeyContext | undefined {
  const v = c.get(VIRTUAL_KEY_CONTEXT) as VirtualKeyContext | undefined;
  return v && typeof v === 'object' && v.virtualKey ? v : undefined;
}

let lastConfigError: string | undefined;

export function psVirtualKeys(resolver: VirtualKeyResolver = defaultResolver) {
  return async (c: Context, next: Next) => {
    if (!c.req.path.startsWith('/v1/') || c.req.path === '/v1/health')
      return next();
    const settings = virtualKeySettings(env(c) as Record<string, any>);
    if (!settings.enabled) return next();
    if (c.req.raw.headers.has(VIRTUAL_KEY_ID_HEADER)) {
      const stripped = new Headers(c.req.raw.headers);
      stripped.delete(VIRTUAL_KEY_ID_HEADER);
      c.req.raw = new Request(c.req.raw, { headers: stripped });
    }
    const found = virtualKeyOf(c.req.raw.headers);
    if (!found) return next();

    if (settings.error !== undefined) {
      if (lastConfigError !== settings.error) {
        lastConfigError = settings.error;
        console.error(
          `[PS virtual keys] invalid configuration: ${settings.error}`
        );
      }
      return c.json(
        errorBody(
          'Virtual keys are misconfigured on this gateway',
          'server_error',
          'virtual_keys_misconfigured'
        ),
        500
      );
    }

    const headers = new Headers(c.req.raw.headers);
    if (c.req.path === '/v1/realtime')
      return c.json(
        errorBody(
          'Virtual keys are not supported on /v1/realtime',
          'invalid_request_error',
          'virtual_key_unsupported_route'
        ),
        400
      );
    if (!gatewayKeyAllowed(headers))
      return c.json(
        errorBody(
          'A virtual key works in header mode only: x-portkey-config, x-portkey-custom-host and URL-valued x-portkey-* headers cannot be combined with it',
          'invalid_request_error',
          'virtual_key_header_mode_only'
        ),
        400
      );

    let resolution: Resolution;
    try {
      resolution = await resolver.resolve(found.key, settings);
    } catch (e: any) {
      console.warn(
        `[PS virtual keys] resolution failed: ${String(e?.message ?? e).slice(0, 200)}`
      );
      c.header('Retry-After', '5');
      return c.json(
        errorBody(
          'Virtual key resolution is unavailable; try again shortly',
          'server_error',
          'virtual_key_resolution_unavailable'
        ),
        503
      );
    }
    if (!resolution.active) {
      reportAuthFailure(c, 'virtual_key', 'invalid_credentials', 401);
      c.header('WWW-Authenticate', 'Bearer realm="prompt-shields-gateway"');
      return c.json(
        errorBody(
          'Invalid virtual key (unknown, revoked or expired)',
          'authentication_error',
          'invalid_virtual_key'
        ),
        401
      );
    }

    let provider = headers.get('x-portkey-provider')?.trim().toLowerCase();
    const providers = [
      ...new Set(resolution.credentials.map((x) => x.provider)),
    ];
    if (!provider) {
      if (providers.length !== 1)
        return c.json(
          errorBody(
            providers.length
              ? `Set x-portkey-provider: this virtual key's pool holds ${providers.join(', ')}`
              : 'This virtual key has no usable credential',
            providers.length ? 'invalid_request_error' : 'server_error',
            providers.length
              ? 'provider_required'
              : 'virtual_key_no_credentials'
          ),
          providers.length ? 400 : 503
        );
      provider = providers[0];
      headers.set('x-portkey-provider', provider);
    }
    // The provider's first credential in pool order (stable, so the cache
    // scope does not change call to call); tryPost picks per strategy.
    const first = resolution.credentials.find((x) => x.provider === provider);
    if (!first)
      return c.json(
        errorBody(
          `This virtual key has no usable credential for provider "${provider}"`,
          'permission_error',
          'virtual_key_provider_not_allowed'
        ),
        403
      );

    const ctx: VirtualKeyContext = {
      virtualKey: resolution.virtualKey,
      credentials: resolution.credentials,
      servedBy: first,
    };
    c.set(VIRTUAL_KEY_CONTEXT as any, ctx);
    c.set(CREDENTIAL_FINGERPRINT_KEY as any, first.key_fingerprint);

    headers.delete('x-ps-virtual-key');
    // For the cache scope (middlewares/cache: a per-key cache), never for
    // trust: rate limits read the context. x-ps-* never goes upstream.
    headers.set(VIRTUAL_KEY_ID_HEADER, resolution.virtualKey.id);
    if (found.header === 'x-api-key') headers.delete('x-api-key');
    headers.set('authorization', `Bearer ${first.api_key}`);
    for (const [name, value] of [
      ['x-ps-team', resolution.virtualKey.team_id],
      ['x-ps-project', resolution.virtualKey.project_id],
    ] as const) {
      if (value) headers.set(name, value);
      else headers.delete(name);
    }
    c.req.raw = new Request(c.req.raw, { headers });
    return next();
  };
}

/**
 * Endpoints that can run a model the gateway cannot read before the call:
 * a batch runs the models named inside its uploaded input file, and the
 * pass-through proxy (`/v1/proxy/*`, the `/v1/*` catch-all) can carry the
 * model in the provider's path (`.../models/<model>:generateContent`,
 * `/model/<id>/invoke`) or a body shape `requestModel` does not know. A key
 * with `allowed_models` is refused on them (GET and DELETE on the proxy
 * run nothing and stay allowed).
 */
const UNCHECKABLE_MODEL_ENDPOINTS = new Set(['createBatch']);

function modelUncheckable(fn: string, method: string): boolean {
  if (UNCHECKABLE_MODEL_ENDPOINTS.has(fn)) return true;
  return fn === 'proxy' && !['GET', 'DELETE'].includes(method.toUpperCase());
}

/**
 * tryPost's check for one target (module doc, step 5): a Response to
 * return instead of calling the provider, or undefined. Every endpoint
 * needs a pooled provider. With `allowed_models`, every model the target
 * names must match, a model endpoint must name one, and endpoints whose
 * model cannot be checked (UNCHECKABLE_MODEL_ENDPOINTS, proxy writes) are
 * refused.
 */
export function virtualKeyTargetDenied(
  c: Context,
  provider: string | undefined,
  models: (string | undefined)[],
  isModelEndpoint: boolean,
  fn: string = '',
  method: string = 'POST'
): Response | undefined {
  const ctx = virtualKeyOfContext(c);
  if (!ctx) return undefined;
  const p = (provider ?? '').toLowerCase();
  if (!ctx.credentials.some((x) => x.provider === p))
    return c.json(
      errorBody(
        `This virtual key has no credential for provider "${provider ?? ''}"`,
        'permission_error',
        'virtual_key_provider_not_allowed'
      ),
      403
    );
  if (ctx.virtualKey.allowed_models !== null) {
    if (modelUncheckable(fn, method))
      return c.json(
        errorBody(
          "This endpoint cannot be checked against the virtual key's allowed_models",
          'permission_error',
          'virtual_key_model_not_allowed'
        ),
        403
      );
    const named = models.filter((m): m is string => !!m);
    const denied = named.length
      ? named.find((m) => !modelAllowed(ctx.virtualKey.allowed_models, m))
      : isModelEndpoint
        ? '(none)'
        : undefined;
    if (denied !== undefined)
      return c.json(
        errorBody(
          `Model "${denied}" is not allowed for this virtual key`,
          'permission_error',
          'virtual_key_model_not_allowed'
        ),
        403
      );
  }
  return undefined;
}

/**
 * Calls `run` with the target's pool credentials in order until the
 * provider answers something other than 401/403/429, or none is left (the
 * last answer is returned, except a 401/403: the provider's body can quote
 * the key, masked or not, so the caller gets a generic 502
 * `virtual_key_credentials_rejected` instead). An answer the gateway made
 * itself (no upstream status recorded) is returned as it is. `replayable`
 * false (a streamed or multipart body) makes a single attempt. Shared pool
 * health is read first (PoolState.sync). Without a virtual key, `run` is
 * called once with undefined.
 */
export async function withPoolCredentials(
  c: Context,
  provider: string | undefined,
  replayable: boolean,
  run: (credential: PoolCredential | undefined) => Promise<Response>,
  state: PoolState = poolState
): Promise<Response> {
  const ctx = virtualKeyOfContext(c);
  if (!ctx) return run(undefined);
  const p = (provider ?? '').toLowerCase();
  await state.sync(
    ctx.credentials.filter((x) => x.provider === p).map((x) => x.id)
  );
  const order = state.order(
    ctx.virtualKey.id,
    ctx.virtualKey.strategy,
    p,
    ctx.credentials
  );
  const candidates = replayable ? order : order.slice(0, 1);
  // virtualKeyTargetDenied refuses a provider without credentials first;
  // never send the request with whatever key it carries.
  if (!candidates.length)
    return c.json(
      errorBody(
        `This virtual key has no credential for provider "${provider ?? ''}"`,
        'permission_error',
        'virtual_key_provider_not_allowed'
      ),
      403
    );
  let response: Response | undefined;
  for (let i = 0; i < candidates.length; i++) {
    const cred = candidates[i];
    ctx.servedBy = cred;
    c.set(CREDENTIAL_FINGERPRINT_KEY as any, cred.key_fingerprint);
    c.set(UPSTREAM_STATUS_KEY as any, undefined);
    response = await run(cred);
    const status = c.get(UPSTREAM_STATUS_KEY as any) as number | undefined;
    if (status === undefined) return response;
    if (status === 429) await state.markLimited(cred.id);
    else if (REJECTED_STATUSES.has(status)) await state.markUnhealthy(cred.id);
    else if (status >= 200 && status < 300) await state.markHealthy(cred.id);
    if (!FAILOVER_STATUSES.has(status)) return response;
    // Moving on, or replacing it: drop this answer's body. Not awaited: the
    // mapped body can be a transform whose cancel settles only when its
    // source does.
    const last = i === candidates.length - 1;
    if (last && !REJECTED_STATUSES.has(status)) return response;
    void response.body?.cancel().catch(() => undefined);
    if (last) return credentialsRejected(c);
  }
  return response as Response;
}

/**
 * Every credential tried was refused (401/403) by the provider. Its body is
 * not passed on: it can quote the key (masked or not) or describe the
 * account. The caller's virtual key is fine, so this is not a 401.
 */
function credentialsRejected(c: Context): Response {
  console.warn(
    `[PS virtual keys] the provider rejected every pool credential tried for virtual key ${
      virtualKeyOfContext(c)?.virtualKey.id ?? '?'
    }`
  );
  return c.json(
    errorBody(
      "The provider rejected this virtual key's pool credentials; ask the gateway operator to check them",
      'server_error',
      'virtual_key_credentials_rejected'
    ),
    502
  );
}

/**
 * Telemetry fields for a call made with a virtual key: `user_id` (the
 * key's principal) when the call has no OIDC identity, whose subject wins.
 */
export function virtualKeyTelemetryFields(c: {
  get: (key: string) => unknown;
}): { user_id?: string } {
  const ctx = virtualKeyOfContext(c);
  if (!ctx?.virtualKey.user_id || c.get(OIDC_IDENTITY_KEY)) return {};
  return { user_id: ctx.virtualKey.user_id };
}
