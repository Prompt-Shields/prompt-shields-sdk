import type { RateLimitHit } from '../psRateLimit';
import { Context, Next } from 'hono';
import { env } from 'hono/adapter';
import type {
  GuardrailCheckResult,
  HookObject,
  HookResult,
  HookSpanContext,
} from '../hooks/types';
import { providerFromHeaders } from '../ps-telemetry';
import { attemptsOf, traceIdOf } from '../psAttempts';
import { isMetricsEnabled, labelValue, routeOf } from '../psMetrics/labels';
import {
  guardrailVerdictsTotal,
  piiDetectionsTotal,
  pseudonymisationRequestsTotal,
  pseudonymisedEntitiesTotal,
  rateLimitedTotal,
  telemetryDroppedTotal,
} from '../psMetrics/security';
import {
  AuthFailureEvent,
  GuardrailFields,
  GuardrailStage,
  GuardrailVerdict,
  PayloadRejectedEvent,
  PolicyDeniedEvent,
  PseudonymisationRefusal,
  PseudonymisationSource,
  PseudonymisationSurface,
  SECURITY_EVENT_SCHEMA_VERSION,
  SecurityEvent,
  SecurityEventBase,
  SecurityEventName,
  VirtualKeyIsolationReason,
} from './schema';
import {
  _setSecurityLogsExporterForTests,
  securityLogRecord,
  securityLogsExporter,
} from './otlp';

/**
 * PS gateway security events (schema v1, `./schema.ts`).
 *
 * `PS_SECURITY_EVENTS_LOG=true` (or `stdout`) writes one JSON line per event
 * to stdout, `stderr` to stderr; anything else, or unset, writes nothing.
 * Lines carry `"log.logger":"ps.security"` and are written by this module
 * only, never through `console`, so a log forwarder can route them apart from
 * the gateway's own log output.
 *
 * Writing never blocks the request: events are queued and written in one
 * batch on the next event-loop turn. When stdout cannot keep up the queue
 * waits for `drain`; past MAX_QUEUE the oldest events are dropped and
 * counted in `ps_gateway_telemetry_dropped_total{sink="security_events"}`.
 *
 * `PS_SECURITY_EVENTS_OTLP=true` also exports each event as an OTLP log
 * record (`./otlp.ts`), bounded and best-effort in the same way, with drops
 * counted under `sink="otel_logs"`.
 *
 * Guardrail events are recorded centrally by `HooksManager.executeHooks`
 * (every hook run on unified routes, proxied model calls and Responses goes
 * through it); 429s by the `psSecurityEvents()` middleware; auth failures and
 * payload rejections where the gateway refuses the request.
 */

type Target = 'stdout' | 'stderr';
export const MAX_QUEUE = 10_000;

export const securityLogTarget = (c: Context): Target | undefined => {
  const raw = env<Record<string, string | undefined>>(c)
    .PS_SECURITY_EVENTS_LOG?.trim()
    .toLowerCase();
  if (raw === 'true' || raw === 'stdout' || raw === '1') return 'stdout';
  if (raw === 'stderr') return 'stderr';
  return undefined;
};

// ---------------------------------------------------------------------------
// Non-blocking writer

let queue: { target: Target; line: string }[] = [];
let scheduled = false;
let waitingForDrain = false;

const nodeStream = (target: Target): any => {
  if (typeof process === 'undefined') return undefined;
  const s = (process as any)[target];
  return s && typeof s.write === 'function' ? s : undefined;
};

const schedule = () => {
  if (scheduled || waitingForDrain) return;
  scheduled = true;
  const run = () => {
    scheduled = false;
    flushSecurityEvents();
  };
  if (typeof setImmediate === 'function') setImmediate(run);
  else setTimeout(run, 0);
};

/**
 * Write everything queued now. Never throws. Exported for tests and shutdown;
 * `force` writes even while waiting for `drain` (the stream buffers it).
 */
export function flushSecurityEvents(force = false): void {
  if ((waitingForDrain && !force) || !queue.length) return;
  const batch = queue;
  queue = [];
  for (const target of ['stdout', 'stderr'] as Target[]) {
    const lines = batch.filter((e) => e.target === target).map((e) => e.line);
    if (!lines.length) continue;
    try {
      const stream = nodeStream(target);
      if (!stream) {
        // Workers: console output is collected asynchronously by the runtime.
        const log = target === 'stderr' ? console.error : console.log;
        for (const line of lines) log(line);
        continue;
      }
      const ok = stream.write(lines.join('\n') + '\n');
      if (ok === false && typeof stream.once === 'function') {
        waitingForDrain = true;
        stream.once('drain', () => {
          waitingForDrain = false;
          schedule();
        });
      }
    } catch {
      telemetryDroppedTotal.inc(
        { sink: 'security_events', reason: 'write_error' },
        lines.length
      );
    }
  }
}

/** Where this request's events go: stdout/stderr lines and/or OTLP logs. */
interface Sinks {
  target?: Target;
  otlp?: ReturnType<typeof securityLogsExporter>;
  waitUntil?: (p: Promise<unknown>) => void;
}

const waitUntilOf = (c: Context) => {
  try {
    const ctx = c.executionCtx;
    if (ctx?.waitUntil) return (p: Promise<unknown>) => ctx.waitUntil(p);
  } catch {
    /* no execution context on Node */
  }
  return undefined;
};

/** The active sinks, or undefined when no event would be written anywhere. */
export const sinksOf = (c: Context): Sinks | undefined => {
  const target = securityLogTarget(c);
  const otlp = securityLogsExporter();
  if (!target && !otlp) return undefined;
  return { target, otlp, waitUntil: otlp ? waitUntilOf(c) : undefined };
};

function enqueue(sinks: Sinks, event: SecurityEvent) {
  if (sinks.otlp) sinks.otlp.enqueue(securityLogRecord(event), sinks.waitUntil);
  const target = sinks.target;
  if (!target) return;
  queue.push({ target, line: JSON.stringify(event) });
  if (queue.length > MAX_QUEUE) {
    const n = queue.length - MAX_QUEUE;
    queue.splice(0, n);
    telemetryDroppedTotal.inc(
      { sink: 'security_events', reason: 'queue_full' },
      n
    );
  }
  schedule();
}

// ---------------------------------------------------------------------------
// Field helpers

const ID_RE = /^[A-Za-z0-9_.:@\/-]{1,128}$/;
const MODEL_RE = /^[A-Za-z0-9_.:@\/ +-]{1,128}$/;
const CATEGORY_RE = /^[A-Za-z0-9_.-]{1,64}$/;
const MCP_SERVER_RE = /^[a-z0-9][a-z0-9_-]{0,62}$/;
const MCP_TOOL_RE = /^[A-Za-z0-9_.-]{1,128}$/;

/** A structured identifier, or "other" when it is not one. */
const safeId = (raw: unknown, re = ID_RE): string =>
  typeof raw === 'string' && re.test(raw) ? raw : 'other';

const headersOf = (c: Context): Record<string, string> =>
  Object.fromEntries(c.req.raw.headers) as Record<string, string>;

const REQUEST_ID_KEY = 'psSecurityRequestId';
const requestIdOf = (c: Context): string => {
  let id = c.get(REQUEST_ID_KEY as any) as string | undefined;
  if (!id) {
    id = traceIdOf(c.req.header('x-portkey-trace-id'));
    c.set(REQUEST_ID_KEY as any, id);
  }
  return id;
};

function base(
  c: Context,
  name: SecurityEventName,
  fields: Pick<
    SecurityEventBase,
    'event.kind' | 'event.category' | 'event.outcome' | 'severity' | 'action'
  > & { signature: string }
): SecurityEventBase {
  const headers = headersOf(c);
  const vars = env<Record<string, string | undefined>>(c);
  const event: SecurityEventBase = {
    '@timestamp': new Date().toISOString(),
    'ps.schema_version': SECURITY_EVENT_SCHEMA_VERSION,
    'event.id': crypto.randomUUID(),
    'event.name': name,
    'log.logger': 'ps.security',
    'service.name': 'prompt-shields-gateway',
    vendor_product: 'Prompt Shields Gateway',
    ...fields,
    'ps.request_id': requestIdOf(c),
    'http.route': routeOf(c),
    'http.request.method': c.req.method,
  };
  const tenant = vars.PS_SECURITY_EVENTS_TENANT;
  if (tenant) event['ps.tenant'] = labelValue(tenant);
  if (headers['x-ps-business-unit'])
    event['ps.business_unit'] = labelValue(headers['x-ps-business-unit']);
  if (headers['x-ps-environment'])
    event['ps.environment'] = labelValue(headers['x-ps-environment']);
  return event;
}

// ---------------------------------------------------------------------------
// Bounded metric labels

/** Distinct hook ids reported as metric labels before the rest become "other". */
export const MAX_HOOK_LABELS = 100;
/** Distinct PII categories reported as metric labels before the rest become "other". */
export const MAX_PII_CATEGORY_LABELS = 200;
const hookLabels = new Set<string>();
const piiLabels = new Set<string>();

const capped = (set: Set<string>, max: number, value: string): string => {
  if (value === 'other' || set.has(value)) return value;
  if (set.size >= max) return 'other';
  set.add(value);
  return value;
};

const has = (o: unknown, k: string) =>
  !!o && Object.prototype.hasOwnProperty.call(o, k);

/** The check id when it names a function in `registry` (the installed plugins), else "other". */
export const checkLabel = (id: unknown, registry: unknown): string => {
  if (typeof id !== 'string') return 'other';
  const [source, fn, ...rest] = id.split('.');
  return !rest.length &&
    has(registry, source) &&
    has((registry as any)[source], fn)
    ? id
    : 'other';
};

// `input_guardrails` / `output_guardrails` shorthand without an `id` gets a
// random suffix per request (convertHooksShorthand); one bucket per stage.
const SHORTHAND_HOOK_RE = /^(input|output)_guardrail_[a-z0-9]{0,5}$/;

/** Hook id as a metric label: shorthand ids bucketed, then capped. */
export const hookLabel = (id: unknown): string => {
  const shorthand = typeof id === 'string' && SHORTHAND_HOOK_RE.exec(id);
  if (shorthand) return `${shorthand[1]}_guardrail`;
  return capped(hookLabels, MAX_HOOK_LABELS, safeId(id));
};

const piiLabel = (category: string): string =>
  capped(piiLabels, MAX_PII_CATEGORY_LABELS, category);

/**
 * Events still waiting on an async step (an object id being hashed,
 * reportVirtualKeyIsolation). Bounded: past MAX_QUEUE pending, an event is
 * queued without its hash rather than held.
 */
const pendingEvents = new Set<Promise<void>>();

/** Resolves once every event waiting on an async step is queued. */
export async function settleSecurityEvents(): Promise<void> {
  while (pendingEvents.size) await Promise.all([...pendingEvents]);
}

/** Test helper: forget the label caps, the queue and pending events. */
export function _resetSecurityEventsForTests() {
  pendingEvents.clear();
  isolationSeen.clear();
  isolationWindows.clear();
  hookLabels.clear();
  piiLabels.clear();
  queue = [];
  scheduled = false;
  waitingForDrain = false;
  _setSecurityLogsExporterForTests(undefined);
}

// ---------------------------------------------------------------------------
// Guardrail results

/** Checks that detect personal data. */
export const PII_CHECKS = new Set([
  'portkey.pii',
  'azure.pii',
  'patronus.pii',
  'patronus.phi',
  'promptfoo.pii',
  'pangea.pii',
  'qualifire.pii',
]);

/** Checks that detect prompt injection or jailbreak attempts. */
export const INJECTION_CHECKS = new Set([
  'qualifire.promptInjections',
  'azure.shieldPrompt',
  'promptfoo.guard',
  'sydelabs.sydeguard',
]);

/**
 * PII categories and counts from a check's result data. Reads only category
 * names from the known result shapes (never the matched text, excerpts or
 * offsets); a category that is not a short identifier becomes "other".
 */
export function piiCategories(data: unknown): Map<string, number> {
  const counts = new Map<string, number>();
  const add = (raw: unknown) => {
    const category = safeId(raw, CATEGORY_RE);
    counts.set(category, (counts.get(category) ?? 0) + 1);
  };
  const fromEntities = (entities: unknown, key: string) => {
    if (!Array.isArray(entities)) return;
    for (const e of entities.slice(0, 1000)) add((e as any)?.[key]);
  };
  const visit = (d: any) => {
    if (!d || typeof d !== 'object') return;
    // portkey.pii: { detectedCategories: string[] }
    if (Array.isArray(d.detectedCategories))
      d.detectedCategories.slice(0, 1000).forEach(add);
    // azure.pii: [{ entities: [{ category }] }]
    fromEntities(d.entities, 'category');
    // promptfoo.pii / patronus.pii: { payload: { pii: [{ entity_type }] } }
    fromEntities(d.payload?.pii, 'entity_type');
  };
  if (Array.isArray(data)) data.slice(0, 100).forEach(visit);
  else visit(data);
  return counts;
}

const verdictOf = (check: GuardrailCheckResult, hook: HookObject) =>
  (check.error
    ? 'error'
    : check.verdict
      ? 'allow'
      : hook.deny
        ? 'deny'
        : 'flag') as GuardrailVerdict;

const VERDICT_SEVERITY: Record<
  GuardrailVerdict,
  SecurityEventBase['severity']
> = { allow: 'informational', deny: 'high', flag: 'medium', error: 'low' };

/**
 * Records one `executeHooks` run: a guardrail.verdict event and metric per
 * check, plus pii.detected / injection.detected events. Never throws.
 */
export function recordHookResults(
  c: Context,
  context: HookSpanContext,
  hooks: HookObject[],
  results: HookResult[],
  pluginRegistry: unknown
): void {
  try {
    const target = sinksOf(c);
    const metrics = isMetricsEnabled(c);
    if (!target && !metrics) return;

    const provider = context.provider ? safeId(context.provider) : undefined;
    const model =
      typeof context.request?.json?.model === 'string'
        ? safeId(context.request.json.model, MODEL_RE)
        : undefined;

    results.forEach((result, i) => {
      const hook = hooks[i];
      if (!hook || !result || result.skipped || !Array.isArray(result.checks))
        return;
      const stage: GuardrailStage =
        hook.eventType === 'afterRequestHook' ? 'output' : 'input';

      for (const check of result.checks) {
        const verdict = verdictOf(check, hook);
        // Whether this check made the hook deny the request (446): as in
        // executeEachHook, a failed check, or an errored one with failOnError.
        const blocked =
          !!hook.deny &&
          !check.verdict &&
          (!check.error || !!check.fail_on_error);
        const checkId = safeId(check.id);

        if (metrics) {
          guardrailVerdictsTotal.inc({
            hook: hookLabel(hook.id),
            check: checkLabel(check.id, pluginRegistry),
            verdict,
            stage,
          });
        }

        // PII: categories from the result; a failed PII check that names
        // none counts as one "unspecified" entity (unless it asserts absence).
        let pii: Map<string, number> | undefined;
        if (PII_CHECKS.has(check.id) && !check.error) {
          pii = piiCategories(check.data);
          const params = hook.checks?.find((x) => x.id === check.id)
            ?.parameters as Record<string, any> | undefined;
          if (!pii.size && !check.verdict && !params?.not)
            pii.set('unspecified', 1);
          if (metrics)
            for (const [category, n] of pii)
              piiDetectionsTotal.inc({ category: piiLabel(category) }, n);
        }
        const injection =
          INJECTION_CHECKS.has(check.id) && !check.error && !check.verdict;

        if (!target) continue;
        const guardrail: GuardrailFields = {
          'ps.guardrail.hook_id': safeId(hook.id),
          'ps.guardrail.hook_type':
            hook.type === 'mutator' ? 'mutator' : 'guardrail',
          'ps.guardrail.check_id': checkId,
          'ps.guardrail.stage': stage,
          'ps.guardrail.verdict': verdict,
        };
        const genAi = {
          ...(provider ? { 'gen_ai.provider.name': provider } : {}),
          ...(model ? { 'gen_ai.request.model': model } : {}),
        };
        const action = blocked ? 'blocked' : 'allowed';
        const outcome =
          verdict === 'allow' ? ('success' as const) : ('failure' as const);

        enqueue(target, {
          ...base(c, 'guardrail.verdict', {
            'event.kind': verdict === 'allow' ? 'event' : 'alert',
            'event.category': ['intrusion_detection'],
            'event.outcome': outcome,
            severity: blocked ? 'high' : VERDICT_SEVERITY[verdict],
            action,
            signature: checkId,
          }),
          ...genAi,
          ...guardrail,
          'event.name': 'guardrail.verdict',
          'ps.guardrail.deny': blocked,
          ...(Number.isFinite(check.execution_time)
            ? { 'ps.guardrail.duration_ms': check.execution_time }
            : {}),
        });

        for (const [category, count] of pii ?? []) {
          enqueue(target, {
            ...base(c, 'pii.detected', {
              'event.kind': 'alert',
              'event.category': ['intrusion_detection'],
              'event.outcome': outcome,
              severity: blocked ? 'high' : 'medium',
              action,
              signature: category,
            }),
            ...genAi,
            ...guardrail,
            'event.name': 'pii.detected',
            'ps.pii.category': category,
            'ps.pii.count': count,
          });
        }

        if (injection) {
          enqueue(target, {
            ...base(c, 'injection.detected', {
              'event.kind': 'alert',
              'event.category': ['intrusion_detection'],
              'event.outcome': outcome,
              severity: 'high',
              action,
              signature: checkId,
            }),
            ...genAi,
            ...guardrail,
            'event.name': 'injection.detected',
          });
        }
      }
    });
  } catch {
    // Security events are best-effort and must never affect the request.
  }
}

// ---------------------------------------------------------------------------
// Central-policy guardrails (#349)

/** One rule's findings of one category, as psGuardrails tallies them. */
export interface PolicyGuardrailFinding {
  stage: GuardrailStage;
  ruleId: string;
  check: 'pii' | 'secrets' | 'injection';
  category: string;
  action: 'deny' | 'redact' | 'pseudonymise' | 'log';
  count: number;
  policyVersion?: string;
}

export const POLICY_GUARDRAIL_HOOK_ID = 'ps.policy';

/**
 * Records the findings of the central policy's guardrails on one request:
 * a guardrail.verdict event per rule and category (plus pii.detected or
 * injection.detected) and the guardrail metrics. Rule ids, categories and
 * counts only, never content. Never throws.
 */
export function recordPolicyGuardrailFindings(
  c: Context,
  findings: PolicyGuardrailFinding[],
  fields: { provider?: string; model?: string } = {}
): void {
  try {
    if (!findings.length) return;
    const target = sinksOf(c);
    const metrics = isMetricsEnabled(c);
    if (!target && !metrics) return;
    const genAi = {
      ...(fields.provider
        ? { 'gen_ai.provider.name': safeId(fields.provider) }
        : {}),
      ...(fields.model
        ? { 'gen_ai.request.model': safeId(fields.model, MODEL_RE) }
        : {}),
    };
    for (const f of findings) {
      const checkId = `ps.${f.check}`;
      const blocked = f.action === 'deny';
      const verdict: GuardrailVerdict = blocked ? 'deny' : 'flag';
      const category = safeId(f.category, CATEGORY_RE);
      const count = Math.max(1, Math.floor(f.count));
      if (metrics) {
        guardrailVerdictsTotal.inc({
          hook: POLICY_GUARDRAIL_HOOK_ID,
          check: checkId,
          verdict,
          stage: f.stage,
        });
        if (f.check === 'pii')
          piiDetectionsTotal.inc({ category: piiLabel(category) }, count);
      }
      if (!target) continue;
      const guardrail: GuardrailFields = {
        'ps.guardrail.hook_id': POLICY_GUARDRAIL_HOOK_ID,
        'ps.guardrail.hook_type': 'guardrail',
        'ps.guardrail.check_id': checkId,
        'ps.guardrail.stage': f.stage,
        'ps.guardrail.verdict': verdict,
        'ps.guardrail.rule_id': safeId(f.ruleId),
        'ps.guardrail.action': f.action,
        'ps.guardrail.category': category,
        'ps.guardrail.count': count,
        ...(f.policyVersion
          ? { 'ps.policy_version': f.policyVersion.slice(0, 256) }
          : {}),
      };
      const action = blocked ? 'blocked' : 'allowed';
      const outcome = blocked ? ('failure' as const) : ('success' as const);
      const signature = safeId(f.ruleId);
      enqueue(target, {
        ...base(c, 'guardrail.verdict', {
          'event.kind': 'alert',
          'event.category': ['intrusion_detection'],
          'event.outcome': outcome,
          severity: blocked ? 'high' : 'medium',
          action,
          signature,
        }),
        ...genAi,
        ...guardrail,
        'event.name': 'guardrail.verdict',
        'ps.guardrail.deny': blocked,
      });
      if (f.check === 'pii') {
        enqueue(target, {
          ...base(c, 'pii.detected', {
            'event.kind': 'alert',
            'event.category': ['intrusion_detection'],
            'event.outcome': outcome,
            severity: blocked ? 'high' : 'medium',
            action,
            signature: category,
          }),
          ...genAi,
          ...guardrail,
          'event.name': 'pii.detected',
          'ps.pii.category': category,
          'ps.pii.count': count,
        });
      } else if (f.check === 'injection') {
        enqueue(target, {
          ...base(c, 'injection.detected', {
            'event.kind': 'alert',
            'event.category': ['intrusion_detection'],
            'event.outcome': outcome,
            severity: 'high',
            action,
            signature,
          }),
          ...genAi,
          ...guardrail,
          'event.name': 'injection.detected',
        });
      }
    }
  } catch {
    /* best-effort */
  }
}

// ---------------------------------------------------------------------------
// Gateway refusals

/** A gateway credential check failed (admin console/log stream, /metrics, the MCP proxy or OIDC). */
export function reportAuthFailure(
  c: Context,
  realm: AuthFailureEvent['ps.auth.realm'],
  reason: AuthFailureEvent['ps.auth.reason'],
  status = 401,
  detail?: AuthFailureEvent['ps.auth.detail']
): void {
  try {
    const target = sinksOf(c);
    if (!target) return;
    enqueue(target, {
      ...base(c, 'auth.failure', {
        'event.kind': 'event',
        'event.category': ['authentication'],
        'event.outcome': 'failure',
        severity: 'medium',
        action: 'failure',
        signature: reason,
      }),
      'event.name': 'auth.failure',
      'ps.auth.realm': realm,
      'ps.auth.reason': reason,
      ...(detail ? { 'ps.auth.detail': detail } : {}),
      'http.response.status_code': status,
    });
  } catch {
    /* best-effort */
  }
}

/** The OIDC group policy refused an authenticated caller (403). */
export function reportPolicyDenied(
  c: Context,
  reason: PolicyDeniedEvent['ps.policy.reason'],
  fields: {
    group?: string;
    userHash?: string;
    provider?: string;
    model?: string;
    mcpServer?: string;
    mcpTool?: string;
    status?: 403 | 200;
  } = {}
): void {
  try {
    const target = sinksOf(c);
    if (!target) return;
    enqueue(target, {
      ...base(c, 'policy.denied', {
        'event.kind': 'alert',
        'event.category': ['iam'],
        'event.outcome': 'failure',
        severity: 'medium',
        action: 'blocked',
        signature: reason,
      }),
      ...(fields.provider
        ? { 'gen_ai.provider.name': safeId(fields.provider) }
        : {}),
      ...(fields.model
        ? { 'gen_ai.request.model': safeId(fields.model, MODEL_RE) }
        : {}),
      'event.name': 'policy.denied',
      'ps.policy.reason': reason,
      ...(fields.group ? { 'ps.policy.group': safeId(fields.group) } : {}),
      ...(fields.userHash ? { 'user.hash': fields.userHash } : {}),
      ...(fields.mcpServer !== undefined
        ? { 'ps.mcp.server': safeId(fields.mcpServer, MCP_SERVER_RE) }
        : {}),
      ...(fields.mcpTool !== undefined
        ? { 'ps.mcp.tool': safeId(fields.mcpTool, MCP_TOOL_RE) }
        : {}),
      'http.response.status_code': fields.status ?? 403,
    });
  } catch {
    /* best-effort */
  }
}

/** Isolation refusals that suggest probing another key's objects. */
const ISOLATION_MEDIUM = new Set<VirtualKeyIsolationReason>([
  'object_not_found',
  'prefix_not_allowed',
  'route_not_allowed',
  'bucket_not_allowed',
]);

/** How long one (key, reason, object) isolation event suppresses repeats. */
export const ISOLATION_DEDUPE_MS = 60_000;
/** Isolation events one virtual key may emit per ISOLATION_WINDOW_MS. */
export const ISOLATION_EVENTS_PER_WINDOW = 20;
export const ISOLATION_WINDOW_MS = 10_000;
/** Entries kept in each of the two maps above (oldest evicted). */
export const ISOLATION_STATE_MAX = 10_000;

const isolationSeen = new Map<string, number>();
const isolationWindows = new Map<string, { start: number; count: number }>();

function remember<V>(map: Map<string, V>, key: string, value: V) {
  map.delete(key);
  map.set(key, value);
  if (map.size > ISOLATION_STATE_MAX) {
    const oldest = map.keys().next().value;
    if (oldest !== undefined) map.delete(oldest);
  }
}

/** Per key: at most ISOLATION_EVENTS_PER_WINDOW per window. */
function isolationAllowed(keyId: string, now: number): boolean {
  const w = isolationWindows.get(keyId);
  if (!w || now - w.start >= ISOLATION_WINDOW_MS) {
    remember(isolationWindows, keyId, { start: now, count: 1 });
    return true;
  }
  if (w.count >= ISOLATION_EVENTS_PER_WINDOW) return false;
  w.count++;
  return true;
}

/** Per (key, reason, status, object hash): once per ISOLATION_DEDUPE_MS. */
function isolationFresh(dedupeKey: string, now: number): boolean {
  const last = isolationSeen.get(dedupeKey);
  if (last !== undefined && now - last < ISOLATION_DEDUPE_MS) return false;
  remember(isolationSeen, dedupeKey, now);
  return true;
}

/** HMAC-SHA-256 of an object id keyed with `key`, first 32 hex. */
async function objectHash(objectId: string, key: string): Promise<string> {
  const mac = await crypto.subtle.sign(
    'HMAC',
    await crypto.subtle.importKey(
      'raw',
      new TextEncoder().encode(key),
      { name: 'HMAC', hash: 'SHA-256' },
      false,
      ['sign']
    ),
    new TextEncoder().encode(objectId)
  );
  return Array.from(new Uint8Array(mac), (b) => b.toString(16).padStart(2, '0'))
    .join('')
    .slice(0, 32);
}

/**
 * A virtual key's object isolation refused a call (#343,
 * psVirtualKeys/objects.ts, psVirtualKeys/buckets.ts): a `policy.denied`
 * event with reason `virtual_key_isolation`. Carries the key id and, when
 * one object was refused and PS_USER_HASH_SALT is set, an HMAC of its id
 * keyed with it (truncated); never the id, a storage URI, a bucket name or
 * any body. Without the salt the hash is left out (an unkeyed hash of a
 * guessable id or URI could be confirmed).
 *
 * The refusals run before the rate limiter, so a key could flood them:
 * each key emits at most ISOLATION_EVENTS_PER_WINDOW events per
 * ISOLATION_WINDOW_MS, and a repeat of the same (key, reason, status,
 * object) within ISOLATION_DEDUPE_MS is dropped; both are counted in
 * `ps_gateway_telemetry_dropped_total{sink="security_events",
 * reason="rate_limited"}`. The event is built at once and queued when the
 * hash is ready (kept alive with waitUntil on edge runtimes; see
 * settleSecurityEvents). Never throws or rejects.
 */
export async function reportVirtualKeyIsolation(
  c: Context,
  reason: VirtualKeyIsolationReason,
  status: 400 | 403 | 404,
  fields: { virtualKeyId?: string; objectId?: string } = {}
): Promise<void> {
  try {
    const target = sinksOf(c);
    if (!target) return;
    const keyId = fields.virtualKeyId ? safeId(fields.virtualKeyId) : '';
    const dropped = () =>
      telemetryDroppedTotal.inc({
        sink: 'security_events',
        reason: 'rate_limited',
      });
    const event: PolicyDeniedEvent = {
      ...base(c, 'policy.denied', {
        'event.kind': 'alert',
        'event.category': ['iam'],
        'event.outcome': 'failure',
        severity: ISOLATION_MEDIUM.has(reason) ? 'medium' : 'low',
        action: 'blocked',
        signature: `virtual_key_isolation.${reason}`,
      }),
      'event.name': 'policy.denied',
      'ps.policy.reason': 'virtual_key_isolation',
      'ps.virtual_key.isolation_reason': reason,
      ...(keyId ? { 'ps.virtual_key.id': keyId } : {}),
      'http.response.status_code': status,
    };
    const finish = () => {
      const dedupe = `${keyId}\n${reason}\n${status}\n${event['ps.virtual_key.object_hash'] ?? ''}`;
      // A repeat does not use up the key's budget for other refusals.
      const now = Date.now();
      if (!isolationFresh(dedupe, now) || !isolationAllowed(keyId, now))
        return dropped();
      enqueue(target, event);
    };
    const salt = String(
      env<Record<string, string | undefined>>(c).PS_USER_HASH_SALT ?? ''
    ).trim();
    const objectId = fields.objectId;
    if (!objectId || !salt || pendingEvents.size >= MAX_QUEUE) {
      finish();
      return;
    }
    const p: Promise<void> = objectHash(objectId, salt)
      .then((h) => {
        event['ps.virtual_key.object_hash'] = h;
      })
      .catch(() => undefined)
      .then(finish)
      .catch(() => undefined)
      .finally(() => pendingEvents.delete(p));
    pendingEvents.add(p);
    waitUntilOf(c)?.(p);
    await p;
  } catch {
    /* best-effort */
  }
}

/** The gateway refused a request body before any upstream call. */
export function reportPayloadRejected(
  c: Context,
  reason: PayloadRejectedEvent['ps.payload.reason'],
  status: number,
  extra: Pick<
    PayloadRejectedEvent,
    'ps.pseudonymisation.reason' | 'ps.pseudonymisation.source'
  > = {}
): void {
  try {
    const target = sinksOf(c);
    if (!target) return;
    const declared = Number(c.req.header('content-length'));
    enqueue(target, {
      ...base(c, 'payload.rejected', {
        'event.kind': 'event',
        'event.category': ['network'],
        'event.outcome': 'failure',
        severity: 'low',
        action: 'blocked',
        signature: reason,
      }),
      'event.name': 'payload.rejected',
      'ps.payload.reason': reason,
      ...extra,
      'http.response.status_code': status,
      ...(c.req.header('content-length') !== undefined &&
      Number.isFinite(declared) &&
      declared >= 0
        ? { 'http.request.body.size': declared }
        : {}),
    });
  } catch {
    /* best-effort */
  }
}

// ---------------------------------------------------------------------------
// Pseudonymisation (#350)

export type PseudonymisationOutcome =
  | 'pseudonymised'
  | 'nothing_found'
  | 'passthrough'
  | 'refused';

/**
 * Records what psPseudonymise did with one model call: the
 * `ps_gateway_pseudonymisation_requests_total` metric always (when metrics
 * are on); `ps_gateway_pseudonymised_entities_total` and a
 * `pii.pseudonymised` event when values were replaced; a `payload.rejected`
 * event (reason `pseudonymisation_unsupported`) when the call was refused.
 * Counts and category names only, never values. Never throws.
 */
export function recordPseudonymisation(
  c: Context,
  outcome: PseudonymisationOutcome,
  fields: {
    surface?: PseudonymisationSurface;
    source: PseudonymisationSource;
    /** Distinct values replaced, per category (pseudonymised). */
    entities?: Record<string, number>;
    /** Why the call was refused (refused). */
    reason?: PseudonymisationRefusal;
    status?: number;
  }
): void {
  try {
    if (isMetricsEnabled(c)) {
      pseudonymisationRequestsTotal.inc({
        surface: fields.surface ?? 'other',
        outcome,
        source: fields.source,
      });
      for (const [category, n] of Object.entries(fields.entities ?? {}))
        pseudonymisedEntitiesTotal.inc(
          { category: safeId(category, CATEGORY_RE) },
          n
        );
    }
    if (outcome === 'refused') {
      reportPayloadRejected(
        c,
        'pseudonymisation_unsupported',
        fields.status ?? 400,
        {
          ...(fields.reason
            ? { 'ps.pseudonymisation.reason': fields.reason }
            : {}),
          'ps.pseudonymisation.source': fields.source,
        }
      );
      return;
    }
    if (outcome !== 'pseudonymised' || !fields.surface) return;
    const target = sinksOf(c);
    if (!target) return;
    const entities = fields.entities ?? {};
    const categories = Object.keys(entities)
      .map((k) => safeId(k, CATEGORY_RE))
      .sort();
    const count = Object.values(entities).reduce((a, b) => a + b, 0);
    enqueue(target, {
      ...base(c, 'pii.pseudonymised', {
        'event.kind': 'event',
        'event.category': ['intrusion_detection'],
        'event.outcome': 'success',
        severity: 'informational',
        action: 'allowed',
        signature: 'pseudonymisation',
      }),
      'event.name': 'pii.pseudonymised',
      'ps.pseudonymisation.surface': fields.surface,
      'ps.pseudonymisation.source': fields.source,
      'ps.pii.count': count,
      'ps.pseudonymisation.categories': categories.join(',').slice(0, 256),
    });
  } catch {
    /* best-effort */
  }
}

/**
 * Middleware: records responses with status 429 (metric and rate_limit.hit
 * event). `upstream` when a provider attempt was made, else `gateway`
 * (with the rule id, scope and limit when a rate-limit policy rule refused
 * the call, #344). A
 * spend budget refusal (psBudget, #28) only counts in the metric, as
 * `budget`: it is a cost decision, not a security signal, so it writes no
 * security event.
 */
export function psSecurityEvents() {
  return async (c: Context, next: Next) => {
    await next();
    try {
      if (c.res.status !== 429) return;
      const target = sinksOf(c);
      const metrics = isMetricsEnabled(c);
      if (!target && !metrics) return;
      const source = c.get('psBudgetRefused' as any)
        ? 'budget'
        : attemptsOf(c).length
          ? 'upstream'
          : 'gateway';
      if (metrics) rateLimitedTotal.inc({ source });
      if (!target || source === 'budget') return;
      const provider = providerFromHeaders(headersOf(c));
      // A rate-limit policy rule (psRateLimit, #344) names itself.
      const hit = c.get('psRateLimitHit' as any) as RateLimitHit | undefined;
      enqueue(target, {
        ...base(c, 'rate_limit.hit', {
          'event.kind': 'event',
          'event.category': ['network'],
          'event.outcome': 'failure',
          severity: 'low',
          action: 'blocked',
          signature: `rate_limit.${source}`,
        }),
        ...(provider ? { 'gen_ai.provider.name': safeId(provider) } : {}),
        'event.name': 'rate_limit.hit',
        'ps.rate_limit.source': source,
        ...(hit && source === 'gateway'
          ? {
              'ps.rate_limit.rule': hit.rule,
              'ps.rate_limit.scope': hit.scope,
              'ps.rate_limit.limit': hit.limit,
            }
          : {}),
        'http.response.status_code': 429,
      });
    } catch {
      /* best-effort */
    }
  };
}
