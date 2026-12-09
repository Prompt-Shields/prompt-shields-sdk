/**
 * PS fork (#352): payload logging from the gateway.
 *
 * The tenant's setting (off / metadata / redacted / full, sample rate,
 * on_error_only, routes) is set on the collector (`PUT
 * /api/v1/admin/payload-logging`) and reaches the gateway in the central
 * policy bundle's top-level `payload_logging` (../policyPull/state.ts), so
 * this needs PS_POLICY_PULL_ENABLED=true; without the pull (or while the
 * setting is off) nothing here does anything.
 *
 * A project can have a setting of its own (the bundle's
 * `payload_logging_projects`), which replaces the tenant's for calls whose
 * credential binds them to the project: a virtual key's project
 * (../policyPull/credentialScope.ts), never the caller's X-PS-Project
 * header, since a project's setting may log more than the tenant's. That
 * project id is posted with each payload so the collector applies the same
 * setting; other calls get the tenant's. The collector applies a project
 * setting wider than the tenant's only when PS_API_KEY also holds
 * `virtual-keys:resolve` (it cannot tell the gateway from other ingest
 * senders otherwise).
 *
 * While it is on:
 *   - `psPayloadLogging()` (mounted early in src/index.ts) sets
 *     `x-ps-logging: full` on every response while the call's mode is
 *     `full`, and logs calls refused before they ran (below).
 *   - `psPayloadLoggingStream()` (mounted after psVirtualKeys, so the
 *     call's project is known) asks the stream observer, before the call
 *     runs, to keep the final text of a streamed answer on a logged,
 *     sampled route (./assemble.ts).
 *   - ps-telemetry calls `capturePayload()` once per model call (the same
 *     calls it reports): the request body as the gateway parsed it and the
 *     JSON answer, or the assembled text of a stream once it ends, are
 *     posted to the collector's `/ingest/payloads` by a bounded,
 *     fail-open sender (./sender.ts), after the response has been handed
 *     back. Calls outside `routes`, outside the sample (the collector's own
 *     hash, ./config.ts) or, with `on_error_only`, without an error (status
 *     400 or more, or a stream cut short) are not posted. The collector
 *     re-applies the setting it reads at that moment, redacts in `redacted`
 *     mode before anything is written, and encrypts what it stores.
 *   - Each collector answer names the mode it applied; when it differs from
 *     the pulled one (logging turned off or changed since the last pull)
 *     the gateway uses the answer's mode until the next bundle arrives.
 *
 * What is logged is what ps-telemetry sees: with pseudonymisation on, the
 * placeholders the provider got and answered with, not the restored values;
 * with input guardrails, the redacted request. The answer is passed through
 * the call's output guardrails first (../psGuardrails/scrub.ts, as for the
 * cache, OTel and /log/stream): redacted as the client gets it, and replaced
 * by `{"ps_guardrail_denied": true}` when a `deny` rule matched.
 *
 * Calls refused before they reach telemetry (an input guardrail `deny`, a
 * budget refusal, a rate limit; ./refused.ts) are logged as metadata only,
 * whatever the mode: route, status, the refusal (`refused_by`), the
 * request's declared size (Content-Length) and the call id, which is set
 * on the refusal as `X-PS-Call-Id`; never the request or the refusal body,
 * so blocked content never leaves the gateway. The same routes, sampling
 * and `on_error_only` apply (a refusal is an error).
 *
 * In `metadata` mode no content leaves the gateway: `request` and
 * `response` are null and only their sizes (`request_bytes`,
 * `response_bytes`) are posted. `redacted` and `full` post the content (the
 * collector redacts in `redacted` mode before anything is written).
 *
 * PS_PAYLOAD_LOGGING_DISABLED=true stops this gateway posting payloads
 * whatever the setting says (the header still reflects the setting, since
 * other senders may log the tenant's calls).
 */
import { centralPayloadLoggingFor, centralPolicy } from '../policyPull/state';
import { credentialScope } from '../policyPull/credentialScope';
import type { StreamSummary } from '../psStreamObserver';
import { callIdOf, setCallIdHeader } from '../psFeedback';
import { OIDC_IDENTITY_KEY } from '../psOidc/identity';
import { oidcTelemetryFields } from '../psOidc/telemetry';
import { virtualKeyTelemetryFields } from '../psVirtualKeys';
import { Refusal, refusalOf } from './refused';
import { PAYLOAD_STREAM_TEXT_KEY } from './assemble';
import {
  MODES,
  PayloadLoggingMode,
  PayloadLoggingSetting,
  ROUTE_RE,
  routeLogged,
  sampled,
} from './config';
import { PayloadSender } from './sender';
import type { ScrubOutcome } from '../psGuardrails/scrub';

export const LOGGING_HEADER = 'x-ps-logging';
/** collector/payload_logging.py MAX_USER_ID_LENGTH. */
const MAX_USER_ID_LENGTH = 512;
const CALL_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;

const procEnv = (): Record<string, string | undefined> =>
  typeof process !== 'undefined' && process.env ? process.env : {};

const isTrue = (v?: string) =>
  ['true', '1', 'yes'].includes((v ?? '').trim().toLowerCase());

const PROJECT_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;

// The mode the collector last answered with, per setting scope ('' for the
// tenant's, else the project id), while the same bundle is active (a new
// bundle supersedes them).
let overrides: { policy: unknown; modes: Map<string, PayloadLoggingMode> } = {
  policy: undefined,
  modes: new Map(),
};

/**
 * Records the mode a collector answer applied (./sender.ts onMode), for
 * the project whose own setting it applied (`projectId`), else the
 * tenant's.
 */
export function noteCollectorMode(
  mode: string,
  projectId?: string | null
): void {
  if (!(MODES as readonly string[]).includes(mode)) return;
  const policy = centralPolicy();
  if (!policy) return;
  if (overrides.policy !== policy) overrides = { policy, modes: new Map() };
  const scope =
    typeof projectId === 'string' && PROJECT_ID_RE.test(projectId)
      ? projectId
      : '';
  const { setting } = centralPayloadLoggingFor(scope || undefined);
  const pulled = scope && !hasOwnProjectSetting(scope) ? undefined : setting;
  // Nothing pulled for that scope: nothing to correct (the gateway posts
  // only under a pulled setting).
  if (!pulled) {
    overrides.modes.delete(scope);
    return;
  }
  if (mode === pulled.mode) overrides.modes.delete(scope);
  else overrides.modes.set(scope, mode as PayloadLoggingMode);
}

function hasOwnProjectSetting(project: string): boolean {
  const own = centralPolicy()?.projectPayloadLogging;
  return !!own && Object.prototype.hasOwnProperty.call(own, project);
}

/** Test hook. */
export function resetPayloadLoggingOverride(): void {
  overrides = { policy: undefined, modes: new Map() };
}

/**
 * The credential-bound project of a call (a virtual key's binding), or
 * undefined. Never X-PS-Project.
 */
export function boundProjectOf(c: any): string | undefined {
  try {
    const project = credentialScope(c)?.project;
    return typeof project === 'string' && PROJECT_ID_RE.test(project)
      ? project
      : undefined;
  } catch {
    return undefined;
  }
}

/**
 * The setting in force for a call of `project` (credential-bound only),
 * or undefined while payload logging is off for it.
 */
export function payloadLoggingSetting(
  project?: string
): PayloadLoggingSetting | undefined {
  const { scope, setting } = centralPayloadLoggingFor(project);
  if (!setting) return undefined;
  if (overrides.policy === centralPolicy()) {
    const mode = overrides.modes.get(scope);
    if (mode === 'off') return undefined;
    if (mode) return { ...setting, mode };
  }
  return setting;
}

export const payloadSender = PayloadSender.fromEnv(
  procEnv(),
  noteCollectorMode
);

function postingEnabled(env = procEnv()): boolean {
  return payloadSender.enabled && !isTrue(env.PS_PAYLOAD_LOGGING_DISABLED);
}

function setHeader(c: any, name: string, value: string): void {
  try {
    c.res.headers.set(name, value);
  } catch {
    try {
      const res = new Response(c.res.body, c.res);
      res.headers.set(name, value);
      c.res = res;
    } catch {
      /* fail-open */
    }
  }
}

/**
 * Sets `x-ps-logging: full` while the call's full logging is on, and logs
 * a call refused before it ran (./refused.ts) as metadata only. Mount
 * early, around every middleware that may refuse a call.
 */
export function psPayloadLogging() {
  return async (c: any, next: () => Promise<void>) => {
    await next();
    try {
      const project = boundProjectOf(c);
      const refusal = refusalOf(c);
      if (refusal) {
        const pending = captureRefusal(c, refusal, project);
        if (pending) waitUntilOf(c)(pending);
      }
      if (payloadLoggingSetting(project)?.mode === 'full')
        setHeader(c, LOGGING_HEADER, 'full');
    } catch {
      /* fail-open */
    }
  };
}

/**
 * Asks the stream observer for the text of streamed answers on logged,
 * sampled routes. Mount after psVirtualKeys (the call's project) and
 * before every middleware that may observe a stream.
 */
export function psPayloadLoggingStream() {
  return async (c: any, next: () => Promise<void>) => {
    try {
      const setting = payloadLoggingSetting(boundProjectOf(c));
      if (
        setting &&
        c.req.method === 'POST' &&
        postingEnabled() &&
        routeLogged(c.req.path, setting.routes) &&
        (await sampled(setting.sampleKey, callIdOf(c), setting.sampleRate))
      )
        // Characters, a cheap bound under the byte cap.
        c.set(PAYLOAD_STREAM_TEXT_KEY, payloadSender.maxBytes);
    } catch {
      /* fail-open */
    }
    await next();
  };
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

/** The end user's id as telemetry reports it (OIDC subject, else the key's principal). */
function userIdOf(c: any): string | undefined {
  try {
    return (
      oidcTelemetryFields(c.get(OIDC_IDENTITY_KEY)).user_id ??
      virtualKeyTelemetryFields(c).user_id
    );
  } catch {
    return undefined;
  }
}

function validUserId(userId: unknown): string | undefined {
  return typeof userId === 'string' &&
    userId.length >= 1 &&
    userId.length <= MAX_USER_ID_LENGTH &&
    !userId.includes('\u0000')
    ? userId
    : undefined;
}

/** The request's declared size, from Content-Length (the body is never read). */
function declaredRequestBytes(c: any): number | undefined {
  try {
    const raw = c.req.header('content-length');
    const n =
      typeof raw === 'string' && /^\d{1,15}$/.test(raw) ? Number(raw) : NaN;
    return Number.isSafeInteger(n) ? n : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Posts a metadata-only row for a call refused before it ran, when the
 * call's setting logs it. Never the request or the refusal body: content
 * is null whatever the mode. Returns the promise for `waitUntil`, or
 * undefined when nothing will be posted. Never throws.
 */
export function captureRefusal(
  c: any,
  refusal: Refusal,
  project?: string
): Promise<void> | undefined {
  try {
    if (c.req.method !== 'POST') return undefined;
    const setting = payloadLoggingSetting(project);
    if (!setting || !postingEnabled()) return undefined;
    const route = c.req.path;
    if (!ROUTE_RE.test(route) || !routeLogged(route, setting.routes))
      return undefined;
    const callId = callIdOf(c);
    if (!CALL_ID_RE.test(callId)) return undefined;
    const status = c.res?.status;
    // The id the row is stored under, so the caller can look it up.
    setCallIdHeader(c, callId);
    const userId = validUserId(userIdOf(c));
    const requestBytes = declaredRequestBytes(c);
    return (async () => {
      try {
        await nextTick();
        const now = payloadLoggingSetting(project);
        if (!now || !routeLogged(route, now.routes)) return;
        // A refusal is an error, so on_error_only keeps it.
        if (!(await sampled(now.sampleKey, callId, now.sampleRate))) return;
        payloadSender.enqueue({
          call_id: callId,
          route,
          ...(typeof status === 'number' && status >= 100 && status <= 599
            ? { status_code: status }
            : {}),
          error: true,
          ...(userId ? { user_id: userId } : {}),
          request: null,
          response: null,
          ...(requestBytes !== undefined
            ? { request_bytes: requestBytes }
            : {}),
          refused_by: refusal,
          ...(project ? { project_id: project } : {}),
        });
      } catch (err) {
        console.warn('[PS Payloads] refusal capture skipped:', err);
      }
    })();
  } catch (err) {
    console.warn('[PS Payloads] refusal capture skipped:', err);
    return undefined;
  }
}

export interface CaptureArgs {
  callId: string;
  route: string;
  status: number;
  userId?: string;
  request: unknown;
  /** The parsed JSON answer (undefined for a non-JSON or streamed one). */
  response: unknown;
  /** The stream's summary, for a streamed answer. */
  stream?: Promise<StreamSummary>;
  /** The call's credential-bound project (boundProjectOf), if any. */
  project?: string;
  /**
   * The call's output guardrails (../psGuardrails/scrub.ts scrubOutput):
   * redacts the object in place; 'denied' when it must not be exported.
   */
  scrub?: (obj: unknown) => ScrubOutcome;
}

/** What replaces an answer the output guardrails denied. */
export const GUARDRAIL_DENIED_MARKER = { ps_guardrail_denied: true } as const;

const encoder = new TextEncoder();
const jsonBytes = (v: unknown): number =>
  v === undefined || v === null
    ? 0
    : encoder.encode(JSON.stringify(v) ?? '').length;

/** The answer as it may leave the gateway: through the output guardrails. */
function scrubbedResponse(
  response: unknown,
  scrub: CaptureArgs['scrub']
): unknown {
  if (!scrub || !response || typeof response !== 'object') return response;
  const copy = structuredClone(response);
  return scrub(copy) === 'denied' ? { ...GUARDRAIL_DENIED_MARKER } : copy;
}

/** The logged form of a streamed answer. */
export function streamedResponse(summary: StreamSummary): unknown {
  const text = summary.payloadText;
  return {
    ...(text ?? { stream: true }),
    ...(summary.truncated ? { stream_truncated: true } : {}),
    ...(summary.cancelled ? { stream_cancelled: true } : {}),
  };
}

const nextTick = () => new Promise<void>((r) => setTimeout(r, 0));

/**
 * Posts one call's payload when the setting says so. Returns the promise
 * to hand to `waitUntil` (it never rejects), or undefined when nothing
 * will be posted. Never throws; does its work after the response is out.
 */
export function capturePayload(args: CaptureArgs): Promise<void> | undefined {
  try {
    const project =
      args.project && PROJECT_ID_RE.test(args.project)
        ? args.project
        : undefined;
    const setting = payloadLoggingSetting(project);
    if (!setting || !postingEnabled()) return undefined;
    if (!ROUTE_RE.test(args.route) || !routeLogged(args.route, setting.routes))
      return undefined;
    if (!CALL_ID_RE.test(args.callId)) return undefined;
    // Without a stream the error flag is known now: skip the work early.
    if (setting.onErrorOnly && !args.stream && args.status < 400)
      return undefined;
    return (async () => {
      try {
        // Off the request path: the response is handed back first.
        await nextTick();
        let response = args.response;
        let error = args.status >= 400;
        if (args.stream) {
          const summary = await args.stream;
          response = streamedResponse(summary);
          error = error || summary.truncated;
        }
        // The setting as it is now: turning logging off stops this call too.
        const now = payloadLoggingSetting(project);
        if (!now || !routeLogged(args.route, now.routes)) return;
        if (now.onErrorOnly && !error) return;
        if (!(await sampled(now.sampleKey, args.callId, now.sampleRate)))
          return;
        const userId = validUserId(args.userId);
        // Metadata mode: sizes only, no content leaves the gateway.
        const content =
          now.mode === 'metadata'
            ? {
                request: null,
                response: null,
                request_bytes: jsonBytes(args.request),
                response_bytes: jsonBytes(response),
              }
            : {
                request: args.request ?? null,
                response: scrubbedResponse(response, args.scrub) ?? null,
              };
        payloadSender.enqueue({
          call_id: args.callId,
          route: args.route,
          ...(args.status >= 100 && args.status <= 599
            ? { status_code: args.status }
            : {}),
          error,
          ...(userId ? { user_id: userId } : {}),
          ...content,
          ...(project ? { project_id: project } : {}),
        });
      } catch (err) {
        console.warn('[PS Payloads] capture skipped:', err);
      }
    })();
  } catch (err) {
    console.warn('[PS Payloads] capture skipped:', err);
    return undefined;
  }
}

export { PAYLOAD_STREAM_TEXT_KEY };
