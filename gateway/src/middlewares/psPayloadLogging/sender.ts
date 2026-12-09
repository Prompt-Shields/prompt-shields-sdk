/**
 * PS fork (#352): delivery of logged payloads to the collector's
 * `POST /ingest/payloads` (one call per request, tenant ingest key with
 * `ingest:write`, the gateway's PS_API_KEY).
 *
 * Best effort and fail-open, so payload logging never slows or breaks a
 * call:
 *   - enqueue() is synchronous and never throws; the request path never
 *     awaits a delivery.
 *   - Bounded: at most `maxPending` payloads waiting or in flight
 *     (PS_PAYLOAD_LOGGING_MAX_PENDING, default 100) and `concurrency`
 *     requests at once (4). A payload past the bound is dropped
 *     (`queue_full`), never waited for.
 *   - A payload over `maxBytes` (PS_PAYLOAD_LOGGING_MAX_BYTES, default
 *     1 MB; the collector takes at most 4 MiB) has its larger side, then
 *     both, replaced by `{"ps_truncated": true, "bytes": n}`.
 *   - One retry after a network error or 5xx; a 429 drops the payload and
 *     pauses sending for its Retry-After (at most 60 s), dropping what
 *     arrives meanwhile (`rate_limited`); other 4xx are not retried.
 *   - Drops are counted in ps_gateway_telemetry_dropped_total{sink=
 *     "ps_payloads"} and logged at most once a minute.
 * The collector answers with the mode it applied (it reads the tenant's
 * setting on every request): `onMode` hands it to the caller, which stops
 * posting at once when logging was turned off since the last policy pull.
 */
import { telemetryDroppedTotal } from '../psMetrics/security';
import { isSafeUpstreamURL } from '../requestValidator';
import { guardedUpstreamFetch } from '../../utils/egressFetch';
import { parseRetryAfterMs } from '../psTelemetrySender';

export const DROP_REASONS = [
  'queue_full',
  'send_failed',
  'rate_limited',
  'shutdown',
  'serialization_failed',
] as const;
export type PayloadDropReason = (typeof DROP_REASONS)[number];

export const DEFAULT_MAX_PENDING = 100;
export const DEFAULT_CONCURRENCY = 4;
export const DEFAULT_MAX_BYTES = 1_000_000;
/** Below the collector's 4 MiB body limit, with room for the envelope. */
export const MAX_MAX_BYTES = 4_000_000;
export const MIN_MAX_BYTES = 1024;
export const MAX_PAUSE_MS = 60_000;
export const RETRY_DELAY_MS = 500;
export const REQUEST_TIMEOUT_MS = 10_000;
export const SINK = 'ps_payloads';

export interface PayloadRecord {
  call_id: string;
  route?: string;
  status_code?: number;
  error: boolean;
  user_id?: string;
  request: unknown;
  response: unknown;
  /** Sizes of the request and response, sent instead of them in `metadata` mode. */
  request_bytes?: number;
  response_bytes?: number;
  /** The call's credential-bound project, whose own setting may apply. */
  project_id?: string;
  /** Set for a call refused before it ran (metadata only, no content). */
  refused_by?: string;
}

export interface PayloadSenderOptions {
  url: string;
  apiKey: string;
  maxPending?: number;
  concurrency?: number;
  maxBytes?: number;
  fetch?: typeof fetch;
  sleep?: (ms: number) => Promise<void>;
  /**
   * The mode the collector applied, from each 2xx answer, and the project
   * whose own setting it applied (null: the tenant's).
   */
  onMode?: (mode: string, projectId?: string | null) => void;
}

export interface PayloadSenderStats {
  enqueued: number;
  sent: number;
  stored: number;
  pending: number;
  dropped: Record<PayloadDropReason, number>;
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const t: any = setTimeout(resolve, ms);
    if (typeof t?.unref === 'function') t.unref();
  });
}

function intEnv(
  raw: string | undefined,
  fallback: number,
  min: number,
  max: number
): number {
  if (raw === undefined || raw.trim() === '') return fallback;
  const n = Number(raw);
  return Number.isInteger(n) && n >= min && n <= max ? n : fallback;
}

const truncatedMarker = (bytes: number) => ({ ps_truncated: true, bytes });

/**
 * The request body for one payload, within `maxBytes`: the larger side is
 * replaced by a marker first, then the other. Throws when it cannot be
 * serialised.
 */
export function payloadBody(record: PayloadRecord, maxBytes: number): string {
  const enc = new TextEncoder();
  const size = (v: unknown) =>
    v === undefined ? 0 : enc.encode(JSON.stringify(v) ?? '').length;
  let body = JSON.stringify(record);
  if (enc.encode(body).length <= maxBytes) return body;
  const req = size(record.request);
  const res = size(record.response);
  const first: 'request' | 'response' = req >= res ? 'request' : 'response';
  const out: PayloadRecord = { ...record };
  out[first] = truncatedMarker(first === 'request' ? req : res);
  body = JSON.stringify(out);
  if (enc.encode(body).length <= maxBytes) return body;
  const second = first === 'request' ? 'response' : 'request';
  out[second] = truncatedMarker(second === 'request' ? req : res);
  return JSON.stringify(out);
}

export class PayloadSender {
  // Serialised (and size-capped) bodies, so a waiting payload holds at
  // most `maxBytes`, not the whole request and response objects.
  private readonly queue: string[] = [];
  private inFlight = 0;
  private pausedUntil = 0;
  private closed = false;
  private enqueued = 0;
  private sent = 0;
  private stored = 0;
  private lastWarn = 0;
  private warnedUnsafe = false;
  private idleWaiters: Array<() => void> = [];
  private readonly dropped: Record<PayloadDropReason, number> =
    Object.fromEntries(DROP_REASONS.map((r) => [r, 0])) as Record<
      PayloadDropReason,
      number
    >;
  readonly maxPending: number;
  readonly concurrency: number;
  readonly maxBytes: number;
  private readonly sleep: (ms: number) => Promise<void>;

  constructor(private readonly opts: PayloadSenderOptions) {
    this.maxPending = opts.maxPending ?? DEFAULT_MAX_PENDING;
    this.concurrency = Math.max(1, opts.concurrency ?? DEFAULT_CONCURRENCY);
    this.maxBytes = opts.maxBytes ?? DEFAULT_MAX_BYTES;
    this.sleep = opts.sleep ?? defaultSleep;
  }

  static fromEnv(
    env: Record<string, string | undefined>,
    onMode?: (mode: string, projectId?: string | null) => void
  ): PayloadSender {
    const base = (env.PS_COLLECTOR_URL || 'http://localhost:8000').replace(
      /\/+$/,
      ''
    );
    return new PayloadSender({
      url: `${base}/ingest/payloads`,
      apiKey: env.PS_API_KEY || '',
      maxPending: intEnv(
        env.PS_PAYLOAD_LOGGING_MAX_PENDING,
        DEFAULT_MAX_PENDING,
        1,
        10_000
      ),
      maxBytes: intEnv(
        env.PS_PAYLOAD_LOGGING_MAX_BYTES,
        DEFAULT_MAX_BYTES,
        MIN_MAX_BYTES,
        MAX_MAX_BYTES
      ),
      onMode,
    });
  }

  get enabled(): boolean {
    return !!this.opts.apiKey;
  }

  stats(): PayloadSenderStats {
    return {
      enqueued: this.enqueued,
      sent: this.sent,
      stored: this.stored,
      pending: this.queue.length + this.inFlight,
      dropped: { ...this.dropped },
    };
  }

  /** Queue one payload. Synchronous; never throws. */
  enqueue(record: PayloadRecord): void {
    try {
      if (!this.opts.apiKey) return;
      this.enqueued += 1;
      if (this.closed) return this.drop('shutdown');
      if (Date.now() < this.pausedUntil) return this.drop('rate_limited');
      if (this.queue.length + this.inFlight >= this.maxPending)
        return this.drop('queue_full');
      let body: string;
      try {
        body = payloadBody(record, this.maxBytes);
      } catch {
        return this.drop('serialization_failed');
      }
      this.queue.push(body);
      this.pump();
    } catch (err) {
      console.warn('[PS Payloads] enqueue failed:', err);
    }
  }

  /** Stop accepting payloads and wait up to `timeoutMs` for pending ones. */
  async shutdown(timeoutMs = 5000): Promise<void> {
    try {
      this.closed = true;
      if (this.queue.length + this.inFlight) {
        let timer: ReturnType<typeof setTimeout> | undefined;
        const expired = new Promise<void>((r) => {
          timer = setTimeout(r, Math.max(0, timeoutMs));
        });
        const idle = new Promise<void>((r) => this.idleWaiters.push(r));
        await Promise.race([idle, expired]);
        clearTimeout(timer);
      }
      const left = this.queue.length;
      if (left) {
        this.queue.length = 0;
        this.drop('shutdown', left);
      }
    } catch (err) {
      console.warn('[PS Payloads] shutdown failed:', err);
    }
  }

  private drop(reason: PayloadDropReason, n = 1) {
    this.dropped[reason] += n;
    try {
      telemetryDroppedTotal.inc({ sink: SINK, reason }, n);
    } catch {
      /* metrics are best effort */
    }
    const now = Date.now();
    if (now - this.lastWarn > 60_000) {
      this.lastWarn = now;
      console.warn(`[PS Payloads] dropped ${n} payload(s) (${reason})`);
    }
  }

  private pump() {
    while (this.inFlight < this.concurrency && this.queue.length) {
      const body = this.queue.shift()!;
      this.inFlight += 1;
      void this.deliver(body).finally(() => {
        this.inFlight -= 1;
        if (this.queue.length) this.pump();
        else if (!this.inFlight) {
          const waiters = this.idleWaiters;
          this.idleWaiters = [];
          for (const w of waiters) w();
        }
      });
    }
  }

  private async deliver(body: string): Promise<void> {
    try {
      if (!isSafeUpstreamURL(this.opts.url)) {
        if (!this.warnedUnsafe) {
          this.warnedUnsafe = true;
          console.warn(
            '[PS Payloads] the collector URL is not an allowed egress target ' +
              '(list private or loopback hosts in TRUSTED_CUSTOM_HOSTS); payloads are dropped'
          );
        }
        return this.drop('send_failed');
      }
      for (let attempt = 1; ; attempt++) {
        if (Date.now() < this.pausedUntil) return this.drop('rate_limited');
        const outcome = await this.attempt(body);
        if (outcome === 'ok') return;
        if (outcome === 'rate_limited') return this.drop('rate_limited');
        if (outcome === 'final' || attempt >= 2 || this.closed)
          return this.drop('send_failed');
        await this.sleep(RETRY_DELAY_MS);
      }
    } catch (err) {
      console.warn('[PS Payloads] delivery failed:', err);
      this.drop('send_failed');
    }
  }

  private async attempt(
    body: string
  ): Promise<'ok' | 'retry' | 'final' | 'rate_limited'> {
    const controller = new AbortController();
    const timer: any = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    if (typeof timer?.unref === 'function') timer.unref();
    try {
      const doFetch = this.opts.fetch ?? guardedUpstreamFetch;
      const resp = await doFetch(this.opts.url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${this.opts.apiKey}`,
        },
        body,
        signal: controller.signal,
      });
      if (resp.ok) {
        this.sent += 1;
        try {
          const answer: any = await resp.json();
          if (answer?.stored === true) this.stored += 1;
          if (typeof answer?.mode === 'string')
            this.opts.onMode?.(
              answer.mode,
              typeof answer.project_id === 'string' ? answer.project_id : null
            );
        } catch {
          /* the answer is informational */
        }
        return 'ok';
      }
      await resp.body?.cancel?.().catch(() => undefined);
      if (resp.status === 429) {
        const ms =
          parseRetryAfterMs(resp.headers?.get?.('retry-after')) ?? 1000;
        this.pausedUntil = Date.now() + Math.min(ms, MAX_PAUSE_MS);
        return 'rate_limited';
      }
      return resp.status >= 500 ? 'retry' : 'final';
    } catch {
      return 'retry';
    } finally {
      clearTimeout(timer);
    }
  }
}
