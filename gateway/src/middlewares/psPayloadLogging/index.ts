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
 * While it is on:
 *   - `psPayloadLogging()` (mounted early in src/index.ts) sets
 *     `x-ps-logging: full` on every response while the mode is `full`, and,
 *     before the call runs, asks the stream observer to keep the final text
 *     of a streamed answer on a logged, sampled route (./assemble.ts).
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
 * by `{"ps_guardrail_denied": true}` when a `deny` rule matched. Calls
 * refused before they reach telemetry (guardrails, budgets, rate limits)
 * are not logged.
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
import { centralPayloadLogging, centralPolicy } from '../policyPull/state';
import type { StreamSummary } from '../psStreamObserver';
import { callIdOf } from '../psFeedback';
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

// The mode the collector last answered with, while the same bundle is
// active (a new bundle supersedes it).
let override: { policy: unknown; mode: PayloadLoggingMode } | undefined;

/** Records the mode a collector answer applied (./sender.ts onMode). */
export function noteCollectorMode(mode: string): void {
  if (!(MODES as readonly string[]).includes(mode)) return;
  const policy = centralPolicy();
  if (!policy?.payloadLogging) return;
  override =
    mode === policy.payloadLogging.mode
      ? undefined
      : { policy, mode: mode as PayloadLoggingMode };
}

/** Test hook. */
export function resetPayloadLoggingOverride(): void {
  override = undefined;
}

/** The setting in force, or undefined while payload logging is off. */
export function payloadLoggingSetting(): PayloadLoggingSetting | undefined {
  const setting = centralPayloadLogging();
  if (!setting) return undefined;
  if (override && override.policy === centralPolicy()) {
    if (override.mode === 'off') return undefined;
    return { ...setting, mode: override.mode };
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
 * Sets `x-ps-logging: full` while full logging is on, and asks the stream
 * observer for the text of streamed answers on logged routes. Mount before
 * every middleware that may observe a stream.
 */
export function psPayloadLogging() {
  return async (c: any, next: () => Promise<void>) => {
    try {
      const setting = payloadLoggingSetting();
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
    try {
      if (payloadLoggingSetting()?.mode === 'full')
        setHeader(c, LOGGING_HEADER, 'full');
    } catch {
      /* fail-open */
    }
  };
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
    const setting = payloadLoggingSetting();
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
        const now = payloadLoggingSetting();
        if (!now || !routeLogged(args.route, now.routes)) return;
        if (now.onErrorOnly && !error) return;
        if (!(await sampled(now.sampleKey, args.callId, now.sampleRate)))
          return;
        const userId =
          typeof args.userId === 'string' &&
          args.userId.length >= 1 &&
          args.userId.length <= MAX_USER_ID_LENGTH &&
          !args.userId.includes('\u0000')
            ? args.userId
            : undefined;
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
