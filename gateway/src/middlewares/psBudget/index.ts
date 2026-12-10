/**
 * Spend budgets (#28, #29): budget.v1 (schemas/budget/, shared with the SDK)
 * in USD or tokens per business unit, use case, owner, team, project, user,
 * calling service, requested model or the whole deployment, by UTC day, ISO
 * week or month, from PS_BUDGETS or PS_BUDGETS_FILE, or the central policy's
 * `budgets` section. Spend lives in the shared counters (./keys.ts), in Redis
 * for every replica and the SDK. The central `budgets` sections of the team
 * and project a call names in X-PS-Team / X-PS-Project (#340; set from the
 * key's binding on a virtual-key call) apply on top, with counters of their
 * own (./runtime.ts budgetLayers): a header can add budgets, never remove
 * the tenant's.
 *
 * Per billed call, mounted after psRouter (it sees the routed model and its
 * estimate) and before psTelemetry (served calls carry budget_state; a
 * refused call never reaches psTelemetry and sends its own event with
 * budget_action "blocked", see emitBudgetBlocked):
 *
 * 1. Read every matching budget's counter (plus the gateway's in-flight
 *    reservations) and decide as schemas/budget/README.md says (`decide`,
 *    checked against vectors/decisions.json).
 * 2. block: an exhausted block budget refuses the call: HTTP 429
 *    `budget_exceeded`, Retry-After at the period's end (503
 *    `budget_store_unavailable` when the store is down and on_store_error is
 *    closed).
 * 3. downgrade: the least remaining amount of the matching downgrade budgets
 *    is a cost ceiling. A call estimated above it moves to the most capable
 *    cheaper model that fits, else the cheapest, among the models the data
 *    policy allows (./downgrade.ts); never a non-compliant one.
 * 4. Reserve the call's estimate on each counter. For block budgets the
 *    reservation is an atomic check (spent + reserved must be under the
 *    limit), so calls racing on several replicas see each other.
 * 5. After the call, settle: drop the reservation and add the actual cost
 *    and tokens (priced as telemetry prices it; a cache hit or failed call
 *    costs nothing; an unpriced call keeps its estimate). Streams settle at
 *    the end. A settle that crosses a budget's warn share or limit is
 *    reported (./notify.ts: metric, log line, optional signed webhook).
 *
 * USD estimates (steps 3 and 4) and actual costs (step 5) are at the
 * tenant's negotiated prices when the central policy has a `prices`
 * section (#348; ./prices.ts for estimates, withCost for actual costs),
 * else at list prices.
 *
 * Attributes come from X-PS-Business-Unit, X-PS-Use-Case, X-PS-Owner,
 * X-PS-Team, X-PS-Project, X-PS-Service and X-PS-Tags (for `tag:<key>`
 * budgets, parsed as the collector parses them: ./tags.ts), as the caller
 * declares them for attribution, and `model` from the requested model. They are not
 * authenticated: a caller can send another value, or none, and so move its
 * spend to another budget or out of one. Only `global` budgets (never
 * header-controlled) and, when OIDC is on, `owner` and `user` budgets are
 * enforcement against the caller: with a verified OIDC identity the owner
 * is the identity's subject hash and X-PS-Owner is ignored, and `user` is
 * that subject hash (a `user` budget never matches without OIDC).
 *
 * PS fork (#343): a call made with a Prompt Shields virtual key also meets
 * the budget set on that key (scope `virtual_key`, budget id `virtual-key`,
 * counted on the resolved key id, which the caller cannot change), whether
 * or not any other budget is configured. Its counter lives in the same store
 * (Redis shared by every replica when PS_BUDGET_REDIS_URL or
 * REDIS_CONNECTION_STRING is set).
 */
import { Context, Next } from 'hono';
import { markRefused } from '../psPayloadLogging/refused';
import { env } from 'hono/adapter';
import { isMcpProxyPath } from '../../mcp/paths';
import { errorBody, oidcIdentityOf } from '../psOidc/identity';
import { HEADER_KEYS, RESPONSE_HEADER_KEYS } from '../../globals';
import { ServedTarget, tierServesTarget } from '../psServedTarget';
import { observeStream, StreamSummary } from '../psStreamObserver';
import {
  detectVendor,
  emitBudgetBlocked,
  providerFromHeaders,
  reportsOwnUsage,
  requestBodyForTelemetry,
  TelemetryEvent,
  usageDetailFields,
  usageDetails,
  usageTokens,
  usageUnits,
  usageZeroFilled,
  withCost,
  withStreamSummary,
} from '../ps-telemetry';
import { estimateCost } from '../psPricing';
import { negotiatedEstimate } from './prices';
import { PS_ROUTE_POLICY_KEY } from '../cache/semantic';
import { supportsResponsesApiNatively } from '../../adapters/responses';
import { classifySensitivity, dataPolicyRule } from '../router/constraints';
import { DATA_POLICY_GATE_KEY, DataPolicyGate } from '../router/dataPolicyGate';
import { escalatesOnPii, PSRoute, RouteCandidate } from '../router/middleware';
import { scanRequestBody } from '../router/pii';
import {
  DEFAULT_OUTPUT_TOKENS,
  defaultPolicy,
  estimateInputTokens,
  estimateTierCost,
} from '../router/policy';
import { DataPolicyRule, RoutePolicy } from '../router/types';
import { Budget, BudgetConfig } from './config';
import { DowngradePick, pickDowngrade, TierCost } from './downgrade';
import {
  BudgetScope,
  BudgetUnit,
  counterKey,
  counterTtl,
  GLOBAL_SUBJECT,
  periodEnd,
  periodOf,
} from './keys';
import {
  budgetDecisionsTotal,
  budgetSpendTokens,
  budgetSpendUsd,
  budgetStoreErrorsTotal,
} from './metrics';
import { notifyThresholds, thresholdCrossings } from './notify';
import { parseTags, tagScopeKey } from './tags';
import {
  BudgetRuntime,
  budgetLayers,
  getBudgetRuntime,
  virtualKeyBudgetRuntime,
} from './runtime';
import { virtualKeyOfContext } from '../psVirtualKeys';
import { configModels } from '../psGuardrails/config';
import { isRateLimitedPath } from '../psRateLimit';

export type BudgetState = 'ok' | 'warn' | 'unknown' | 'exceeded';

/** What the budget check decided for one call (c.get('psBudget')). */
export interface BudgetDecision {
  state: BudgetState;
  /** The first budget, in document order, in that state. */
  budgetId: string;
  /** What was done to the call: none or downgraded. */
  action: 'none' | 'downgraded';
}

export const BUDGET_STATE_HEADER = 'x-ps-budget-state';

/**
 * Set on a call psBudget refused with 429, so the security events middleware
 * reports it as a budget refusal, not a rate limit.
 */
export const BUDGET_REFUSED_KEY = 'psBudgetRefused';

declare module 'hono' {
  interface ContextVariableMap {
    psBudget?: BudgetDecision;
    psBudgetRefused?: boolean;
  }
}

/** Endpoints that are billed per call. Files, batches and token counts are not. */
const BILLED_PATHS = new Set([
  '/v1/chat/completions',
  '/v1/completions',
  '/v1/messages',
  '/v1/responses',
  '/v1/embeddings',
  '/v1/rerank',
  '/v1/images/generations',
  '/v1/images/edits',
  '/v1/audio/speech',
  '/v1/audio/transcriptions',
  '/v1/audio/translations',
  '/v1/ocr',
]);

/**
 * POST routes that make a provider spend psBudget does not meter: every
 * model call psRateLimit counts (the proxy catch-alls, /v1/prompts/...)
 * outside BILLED_PATHS, plus batch and fine-tuning job creation.
 */
export function budgetUnmeteredPath(path: string): boolean {
  if (BILLED_PATHS.has(path) || isMcpProxyPath(path)) return false;
  if (/^\/v1\/batches\/?$/.test(path)) return true;
  if (/^\/v1\/fine_tuning\/jobs\/?$/.test(path)) return true;
  return isRateLimitedPath(path);
}

export type BudgetAttributes = Partial<
  Record<Exclude<BudgetScope, 'global' | `tag:${string}`>, string>
> & {
  /** The call's cost tags (X-PS-Tags, parsed by ./tags.ts), for tag:<key>. */
  tags?: Record<string, string>;
};

export interface Matched {
  budget: Budget;
  /** The counter namespace (a team or project layer has its own). */
  namespace: string;
  subject: string;
  period: string;
  key: string;
  ttlSeconds: number;
  periodEndsAt: number;
}

/**
 * The call's attribution attributes from its X-PS-* headers and requested
 * `model`. With a verified OIDC identity (`verifiedOwner`, its subject hash)
 * the owner and the user are that identity, whatever X-PS-Owner says;
 * without one there is no user.
 */
export function attributesOf(
  headers: Record<string, string | undefined>,
  verifiedOwner?: string,
  model?: string
): BudgetAttributes {
  const clean = (v: string | undefined) => (v && v.trim() ? v : undefined);
  return {
    business_unit: clean(headers['x-ps-business-unit']),
    use_case: clean(headers['x-ps-use-case']),
    owner: verifiedOwner || clean(headers['x-ps-owner']),
    team: clean(headers['x-ps-team']),
    project: clean(headers['x-ps-project']),
    service: clean(headers['x-ps-service']),
    user: verifiedOwner || undefined,
    model: clean(model),
    tags: parseTags(headers['x-ps-tags']),
  };
}

/** The budgets that apply to a call, in document order, with their counters. */
export function matchBudgets(
  config: BudgetConfig,
  attributes: BudgetAttributes,
  nowMs: number
): Matched[] {
  const out: Matched[] = [];
  for (const budget of config.budgets) {
    let subject: string;
    if (budget.scope === 'global') subject = GLOBAL_SUBJECT;
    else {
      const tagKey = tagScopeKey(budget.scope);
      const value =
        tagKey !== undefined
          ? attributes.tags?.[tagKey]
          : attributes[budget.scope as keyof Omit<BudgetAttributes, 'tags'>];
      if (typeof value !== 'string' || !value) continue;
      if (budget.subject !== '*' && budget.subject !== value) continue;
      subject = value;
    }
    const period = periodOf(budget.window, nowMs);
    out.push({
      budget,
      namespace: config.namespace,
      subject,
      period,
      key: counterKey(
        config.namespace,
        budget.scope,
        subject,
        budget.window,
        period,
        budget.unit
      ),
      ttlSeconds: counterTtl(budget.window, nowMs),
      periodEndsAt: periodEnd(budget.window, nowMs),
    });
  }
  return out;
}

export interface Status extends Matched {
  /** Counter (plus live reservations) in the budget's unit; null when unreadable. */
  spent: number | null;
  state: BudgetState;
}

export function budgetState(budget: Budget, spent: number | null): BudgetState {
  if (spent === null) return 'unknown';
  if (spent >= budget.limit) return 'exceeded';
  if (spent >= budget.warnAt * budget.limit) return 'warn';
  return 'ok';
}

const SEVERITY: Record<BudgetState, number> = {
  ok: 0,
  warn: 1,
  unknown: 2,
  exceeded: 3,
};

export interface Decision {
  state: BudgetState;
  budgetId: string;
  action: 'none' | 'downgrade' | 'block';
  ceilingUsd: number | null;
  blockedBy?: Status;
}

/** schemas/budget/README.md "Decision", as the SDK's `decide`. */
export function decide(
  statuses: Status[],
  onStoreError: 'open' | 'closed'
): Decision | undefined {
  if (!statuses.length) return undefined;
  let worst = statuses[0];
  for (const s of statuses)
    if (SEVERITY[s.state] > SEVERITY[worst.state]) worst = s;
  let action: Decision['action'] = 'none';
  let ceiling: number | null = null;
  let blockedBy: Status | undefined;
  for (const s of statuses) {
    const b = s.budget;
    const exhausted =
      s.state === 'exceeded' ||
      (s.state === 'unknown' && onStoreError === 'closed');
    if (b.mode === 'block') {
      if (exhausted && !blockedBy) blockedBy = s;
    } else if (b.mode === 'downgrade') {
      let remaining: number;
      if (s.spent === null) {
        if (onStoreError !== 'closed') continue;
        remaining = 0;
      } else remaining = Math.max(b.limit - s.spent, 0);
      ceiling = ceiling === null ? remaining : Math.min(ceiling, remaining);
      if (exhausted && action === 'none') action = 'downgrade';
    }
  }
  if (blockedBy) action = 'block';
  return {
    state: worst.state,
    budgetId: worst.budget.id,
    action,
    ceilingUsd: ceiling,
    ...(blockedBy ? { blockedBy } : {}),
  };
}

/** USD with cents (four decimals for a budget under $1), or whole tokens. */
const fmt = (amount: number, limit: number, unit: BudgetUnit) =>
  unit === 'tokens'
    ? `${Math.round(amount)} tokens`
    : `$${amount.toFixed(limit < 1 ? 4 : 2)}`;

function budgetExceededResponse(
  c: Context,
  s: Matched,
  used: number,
  nowMs: number
): Response {
  const b = s.budget;
  const scope =
    b.scope === 'global' ? 'all calls' : `${b.scope} "${s.subject}"`;
  const resets = new Date(s.periodEndsAt).toISOString();
  c.set(BUDGET_REFUSED_KEY, true);
  const res = c.json(
    {
      error: {
        message:
          `Budget "${b.id}" (${scope}, per ${b.window}) is exhausted: ` +
          `${fmt(used, b.limit, b.unit)} of ${fmt(b.limit, b.limit, b.unit)} used. ` +
          `It resets at ${resets}.`,
        type: 'budget_exceeded',
        param: null,
        code: 'budget_exceeded',
        budget_id: b.id,
        resets_at: resets,
      },
    },
    429
  );
  res.headers.set(
    'retry-after',
    String(Math.max(1, Math.ceil((s.periodEndsAt - nowMs) / 1000)))
  );
  res.headers.set(BUDGET_STATE_HEADER, 'exceeded');
  return res;
}

function storeUnavailableResponse(c: Context, budgetId: string): Response {
  const res = c.json(
    {
      error: {
        message: `Budget "${budgetId}" could not be checked (budget store unavailable) and on_store_error is closed.`,
        type: 'budget_store_unavailable',
        param: null,
        code: 'budget_store_unavailable',
        budget_id: budgetId,
      },
    },
    503
  );
  res.headers.set(BUDGET_STATE_HEADER, 'unknown');
  return res;
}

function setHeader(c: Context, name: string, value: string): void {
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

/** The data policy rule for this call, as the router (or tryPost) applies it. */
function ruleFor(
  c: Context,
  policy: RoutePolicy,
  headers: Record<string, string | undefined>,
  body: unknown
): DataPolicyRule | undefined {
  const gate = c.get(DATA_POLICY_GATE_KEY as any) as DataPolicyGate | undefined;
  if (gate) return gate.rule;
  if (!policy.dataPolicy) return undefined;
  const pii = escalatesOnPii(policy) ? scanRequestBody(body) : [];
  const { level } = classifySensitivity(
    policy,
    headers['x-ps-data-classification'],
    pii
  );
  return dataPolicyRule(policy, level);
}

/**
 * The provider and custom host the call goes to, from its headers (as the
 * data policy gate in tryPost sees them): the downgrade rewrites only the
 * model, so it must pick a tier that applies to this target.
 */
function requestTarget(
  headers: Record<string, string | undefined>
): ServedTarget {
  let customHost = headers[HEADER_KEYS.CUSTOM_HOST];
  if (!customHost && headers['x-portkey-config']) {
    try {
      const config = JSON.parse(headers['x-portkey-config']);
      const host = config?.custom_host ?? config?.targets?.[0]?.custom_host;
      if (typeof host === 'string') customHost = host;
    } catch {
      /* the handler rejects it */
    }
  }
  return {
    provider: providerFromHeaders(headers),
    ...(customHost ? { customHost } : {}),
  };
}

/**
 * Estimated cost of the call as it stands (the router's estimate if it
 * routed), at the tenant's negotiated prices when the central policy has
 * them (./prices.ts, #348).
 */
function estimateOf(
  policy: RoutePolicy,
  vendor: string,
  body: any,
  route: PSRoute | undefined,
  at: number
): number {
  const model = typeof body?.model === 'string' ? body.model : undefined;
  if (!model && !(route && Number.isFinite(route.estCost))) return 0;
  const chat = Array.isArray(body?.messages);
  const tokensIn = chat
    ? estimateInputTokens(body.messages)
    : Math.ceil(JSON.stringify(body?.input ?? body?.prompt ?? '').length / 4);
  const tokensOut =
    body?.max_tokens ??
    body?.max_completion_tokens ??
    body?.max_output_tokens ??
    DEFAULT_OUTPUT_TOKENS;
  const outTokens = chat ? Number(tokensOut) || 0 : 0;
  const negotiated = (
    list: number | undefined,
    requested = model,
    served?: string
  ) =>
    negotiatedEstimate(
      vendor,
      requested,
      served,
      tokensIn,
      outTokens,
      list,
      at
    );
  if (route && Number.isFinite(route.estCost))
    return negotiated(route.estCost, route.requestedModel, route.servedModel);
  const priced = estimateCost(vendor, model, {
    tokens_in: tokensIn,
    tokens_out: chat ? tokensOut : 0,
  });
  if (priced !== null && Number.isFinite(priced)) return negotiated(priced);
  for (const group of Object.keys(policy.groups)) {
    const tier = policy.groups[group].find((t) => t.model === model);
    if (tier) return negotiated(estimateTierCost(tier, tokensIn, tokensOut));
  }
  return negotiated(undefined);
}

/**
 * The call's actual cost, priced as psTelemetry prices it, and its tokens
 * (input + output); each undefined when unknown.
 */
function actualUsage(
  vendor: string,
  path: string,
  route: PSRoute | undefined,
  requestBody: any,
  responseBody: any,
  summary?: StreamSummary
): { cost?: number; tokens?: number } {
  const adapted =
    path.startsWith('/v1/responses') && !supportsResponsesApiNatively(vendor);
  const zeroFilled = usageZeroFilled(vendor, adapted);
  let event: TelemetryEvent = {
    vendor,
    model: route?.requestedModel || requestBody?.model || 'unknown',
    source: 'gateway',
    ...(reportsOwnUsage(path)
      ? {
          ...usageTokens(responseBody),
          ...usageDetailFields(
            usageDetails(responseBody, !adapted, zeroFilled)
          ),
        }
      : {}),
    ...usageUnits(path, responseBody, requestBody),
  };
  let served = responseBody?.model || route?.servedModel;
  if (summary) {
    event = withStreamSummary(event, summary, !!route, !adapted, zeroFilled);
    served = summary.model || served;
  }
  const cost = withCost(event, served).cost;
  const tin = Number(event.tokens_in);
  const tout = Number(event.tokens_out);
  const known = (n: number) => Number.isFinite(n) && n >= 0;
  return {
    ...(typeof cost === 'number' && known(cost) ? { cost } : {}),
    ...(known(tin) || known(tout)
      ? { tokens: (known(tin) ? tin : 0) + (known(tout) ? tout : 0) }
      : {}),
  };
}

function recordSpend(s: Status, estimate: Record<BudgetUnit, number>) {
  if (s.spent === null) return;
  // One gauge per budget id: not for per-subject counters.
  if (s.budget.subject === '*' || s.budget.scope === 'virtual_key') return;
  const gauge = s.budget.unit === 'tokens' ? budgetSpendTokens : budgetSpendUsd;
  gauge.set(
    { budget: s.budget.id, window: s.budget.window },
    s.spent + estimate[s.budget.unit]
  );
}

/** Estimated tokens of the call (input estimate plus its output cap). */
function estimateTokensOf(body: any): number {
  if (!body || typeof body !== 'object') return 0;
  const chat = Array.isArray(body.messages);
  const tokensIn = chat
    ? estimateInputTokens(body.messages)
    : Math.ceil(JSON.stringify(body.input ?? body.prompt ?? '').length / 4);
  const tokensOut = chat
    ? body.max_tokens ??
      body.max_completion_tokens ??
      body.max_output_tokens ??
      DEFAULT_OUTPUT_TOKENS
    : 0;
  const n = tokensIn + (Number(tokensOut) || 0);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

/**
 * The failover candidates after a downgrade: the picked tier first, then the
 * router's other candidates whose tier costs no more than the pick.
 */
function downgradeCandidates(
  policy: RoutePolicy,
  candidates: RouteCandidate[] | undefined,
  pick: DowngradePick,
  tokensIn: number,
  maxOutput: number | undefined,
  tierCost: TierCost = estimateTierCost
): RouteCandidate[] {
  const out: RouteCandidate[] = [
    {
      model: pick.tier.model,
      ...(pick.tier.provider ? { provider: pick.tier.provider } : {}),
    },
  ];
  const tierOf = (model: string) => {
    for (const g of Object.keys(policy.groups)) {
      const t = policy.groups[g].find((x) => x.model === model);
      if (t) return t;
    }
    return undefined;
  };
  for (const cand of candidates ?? []) {
    if (cand.model === pick.tier.model) continue;
    const tier = tierOf(cand.model);
    if (!tier) continue;
    const cost = tierCost(tier, tokensIn, maxOutput ?? DEFAULT_OUTPUT_TOKENS);
    if (cost <= pick.estCost) out.push(cand);
  }
  return out;
}

export interface PsBudgetOptions {
  /** The routing policy downgrades choose from (the router's). */
  policy?: RoutePolicy;
  now?: () => number;
}

export function psBudget(options: PsBudgetOptions = {}) {
  const now = options.now ?? Date.now;

  return async (c: Context, next: Next) => {
    if (c.req.method !== 'POST') return next();
    // The router's active policy (PS_ROUTE_POLICY_FILE, #336) when it ran.
    const policy: RoutePolicy =
      options.policy ??
      (c.get(PS_ROUTE_POLICY_KEY as any) as RoutePolicy | undefined) ??
      defaultPolicy;
    const path = c.req.path;
    // PS fork (#343): the budget set on the call's virtual key, if any.
    const keyCtx = virtualKeyOfContext(c);
    const keyBudget = keyCtx?.virtualKey.budget ?? null;
    // A key whose budget can block or downgrade is refused on the routes
    // that spend through its pool credentials without being metered here
    // (the pass-through proxy, prompt completions, batches, fine-tuning):
    // otherwise its holder could step around the key's budget there.
    if (keyBudget && keyBudget.mode !== 'warn' && budgetUnmeteredPath(path)) {
      markRefused(c, 'budget');
      return c.json(
        errorBody(
          "This route is not metered against the virtual key's budget; use a model endpoint (/v1/chat/completions, /v1/messages, /v1/responses, ...)",
          'permission_error',
          'virtual_key_budget_unmetered_route'
        ),
        403
      );
    }
    if (isMcpProxyPath(path) || !BILLED_PATHS.has(path)) return next();
    const vars = env<Record<string, string | undefined>>(c);
    const base: BudgetRuntime | null = getBudgetRuntime(vars);
    const headers = Object.fromEntries(c.req.raw.headers) as Record<
      string,
      string
    >;
    // The central budgets of the team and project the call names (#340),
    // on top of the tenant's or the local document's.
    const named = (h: string) => headers[h]?.trim() || undefined;
    const runtimes: BudgetRuntime[] = [
      ...(base ? [base] : []),
      ...budgetLayers(vars, named('x-ps-team'), named('x-ps-project')),
    ];
    // The key's budget is one more layer (scope virtual_key, keyed on the
    // key id): it adds to the tenant's and the key's team/project budgets
    // (psVirtualKeys set X-PS-Team / X-PS-Project from the key's binding).
    if (keyBudget) {
      const keyRuntime = virtualKeyBudgetRuntime(vars);
      runtimes.push({
        ...keyRuntime,
        config: { ...keyRuntime.config, budgets: [keyBudget] },
      });
    }
    if (!runtimes.length) return next();
    // Every layer shares the base store (./runtime.ts).
    const rt = runtimes[0];

    const nowMs = now();
    let verifiedOwner: string | undefined;
    try {
      verifiedOwner = oidcIdentityOf(c)?.subjectHash;
    } catch {
      verifiedOwner = undefined;
    }
    let body: any;
    if ((headers['content-type'] || '').includes('application/json')) {
      try {
        body = await c.req.json();
      } catch {
        body = undefined; // the handler rejects it
      }
    }
    let route = c.get('psRoute');
    const requested =
      route?.requestedModel ??
      (typeof body?.model === 'string' ? body.model : undefined);
    // A config's override_params.model (or Azure deployment) runs instead
    // of the body's model: model budgets, the estimate and the downgrade
    // must see every model the call may run.
    const overrideModels = [
      ...new Set(configModels(headers['x-portkey-config'])),
    ].filter((m) => m !== requested);
    const seen = new Set<string>();
    const matched = runtimes
      .flatMap((r) =>
        [requested, ...overrideModels].flatMap((model) =>
          matchBudgets(
            r.config,
            {
              ...attributesOf(headers, verifiedOwner, model),
              virtual_key: keyCtx?.virtualKey.id,
            },
            nowMs
          )
        )
      )
      .filter((m) => !seen.has(m.key) && !!seen.add(m.key));
    if (!matched.length) return next();
    // Closed when any layer with a budget on this call says closed.
    const onStoreError: 'open' | 'closed' = runtimes.some(
      (r) =>
        r.config.onStoreError === 'closed' &&
        matched.some((m) => m.namespace === r.config.namespace)
    )
      ? 'closed'
      : 'open';
    const storeError = (op: string, err: unknown) => {
      budgetStoreErrorsTotal.inc({ store: rt.store.kind, op });
      console.warn(`[PS Budget] store ${op} failed:`, (err as Error)?.message);
    };

    const vendor = detectVendor(c.req.url, providerFromHeaders(headers));
    let estimate = Math.max(
      estimateOf(policy, vendor, body, route, nowMs),
      ...overrideModels.map((model) =>
        estimateOf(policy, vendor, { ...(body ?? {}), model }, undefined, nowMs)
      )
    );
    const estimateTokens = estimateTokensOf(body);
    const unitOf = (key: string) =>
      matched.find((m) => m.key === key)!.budget.unit;
    const amountOf = (key: string) =>
      unitOf(key) === 'tokens' ? estimateTokens : estimate;

    // 1. Read and decide.
    const keys = [...new Set(matched.map((m) => m.key))];
    const used = new Map<string, number>();
    let readable = true;
    try {
      const usage = await rt.store.read(keys, nowMs);
      keys.forEach((k, i) => used.set(k, usage[i].spent + usage[i].reserved));
    } catch (err) {
      storeError('read', err);
      readable = false;
    }
    const statuses: Status[] = matched.map((m) => {
      const spent = readable ? used.get(m.key) ?? 0 : null;
      return { ...m, spent, state: budgetState(m.budget, spent) };
    });
    const decision = decide(statuses, onStoreError)!;
    const record = (action: string) => {
      for (const s of statuses)
        budgetDecisionsTotal.inc({
          budget: s.budget.id,
          state: s.state,
          action,
        });
    };

    // A refused call sends its own event (budget_action: blocked):
    // psTelemetry, mounted after this middleware, never sees it.
    const blocked = (
      res: Response,
      state: 'exceeded' | 'unknown',
      id: string
    ) => {
      markRefused(c, 'budget');
      return emitBudgetBlocked(c, res, {
        vendor,
        model: route?.requestedModel ?? body?.model,
        state,
        budgetId: id,
      });
    };
    const exceeded = (s: Matched, used: number) =>
      blocked(
        budgetExceededResponse(c, s, used, nowMs),
        'exceeded',
        s.budget.id
      );
    const unavailable = (id: string) =>
      blocked(storeUnavailableResponse(c, id), 'unknown', id);

    // 2. Block.
    if (decision.blockedBy) {
      record('block');
      const s = decision.blockedBy;
      return s.spent === null ? unavailable(s.budget.id) : exceeded(s, s.spent);
    }

    // 3. Downgrade: clamp the estimate to the ceiling. A config that
    // overrides the model would undo the downgrade: refuse instead.
    let action: BudgetDecision['action'] = 'none';
    if (
      decision.ceilingUsd !== null &&
      estimate > decision.ceilingUsd &&
      overrideModels.length
    ) {
      record('block');
      c.set(BUDGET_REFUSED_KEY, true);
      return c.json(
        errorBody(
          'A budget requires a cheaper model for this call, and its x-portkey-config overrides the model; send the call without override_params.model',
          'budget_exceeded',
          'budget_downgrade_unavailable'
        ),
        429
      );
    }
    if (
      decision.ceilingUsd !== null &&
      estimate > decision.ceilingUsd &&
      body &&
      Array.isArray(body.messages)
    ) {
      // Tiers priced as the estimate is: negotiated when the policy says.
      const tierCost: TierCost = (tier, tokensIn, tokensOut) =>
        negotiatedEstimate(
          vendor,
          tier.model,
          undefined,
          tokensIn,
          tokensOut,
          estimateTierCost(tier, tokensIn, tokensOut),
          nowMs
        );
      const pick = pickDowngrade(
        policy,
        {
          approxInputTokens: estimateInputTokens(body.messages),
          maxOutputTokens: body.max_tokens ?? body.max_completion_tokens,
          useCase: headers['x-ps-use-case'],
        },
        ruleFor(c, policy, headers, body),
        estimate,
        decision.ceilingUsd,
        (tier) => tierServesTarget(tier, requestTarget(headers)),
        tierCost
      );
      if (pick) {
        const requestedModel = route?.requestedModel ?? body.model ?? 'auto';
        body.model = pick.tier.model;
        route = {
          ...(route ?? {}),
          requestedModel,
          servedModel: pick.tier.model,
          group: pick.tier.group,
          reason: `${route?.reason ?? 'budget'}+budget-downgrade`,
          estCost: pick.estCost,
          // Failover (router/failover.ts) runs the candidates in order: keep
          // only the picked model and the router's candidates that cost no
          // more than it, so a failover never undoes the downgrade.
          candidates: downgradeCandidates(
            policy,
            route?.candidates,
            pick,
            estimateInputTokens(body.messages),
            body.max_tokens ?? body.max_completion_tokens,
            tierCost
          ),
        } as PSRoute;
        c.set('psRoute', route);
        (c.req as any).bodyCache = { json: Promise.resolve(body) };
        estimate = pick.estCost;
        action = 'downgraded';
      }
    }

    // 4. Reserve (an atomic check for block budgets).
    const reservationId = crypto.randomUUID();
    const reserved: Matched[] = [];
    const release = () =>
      Promise.all(
        reserved.map((m) =>
          rt.store
            .settle(m.key, reservationId, amountOf(m.key), 0, m.ttlSeconds)
            .catch(() => undefined)
        )
      );
    if (readable) {
      for (const key of keys) {
        const onKey = statuses.filter((s) => s.key === key);
        const blocking = onKey.filter((s) => s.budget.mode === 'block');
        const tightest = blocking.length
          ? blocking.reduce((x, y) => (y.budget.limit < x.budget.limit ? y : x))
          : undefined;
        try {
          const r = await rt.store.reserve({
            key,
            id: reservationId,
            amount: amountOf(key),
            nowMs,
            reservationTtlMs: rt.reservationTtlMs,
            limit: tightest?.budget.limit,
          });
          if (!r.ok) {
            // Another call (on any replica) used up the budget meanwhile.
            await release();
            record('block');
            return exceeded(tightest!, r.spent + r.reserved);
          }
          reserved.push(onKey[0]);
        } catch (err) {
          storeError('reserve', err);
          if (onStoreError === 'closed' && tightest) {
            await release();
            record('block');
            return unavailable(tightest.budget.id);
          }
        }
      }
    }

    c.set('psBudget', {
      state: decision.state,
      budgetId: decision.budgetId,
      action,
    });
    record(action);
    for (const s of statuses)
      recordSpend(s, { usd: estimate, tokens: estimateTokens });

    // 5. The call, then settle with its actual cost on every counter.
    try {
      await next();
    } catch (err) {
      await release(); // reservations also lapse after reservationTtlMs
      throw err;
    }
    setHeader(c, BUDGET_STATE_HEADER, decision.state);

    const runtimeEnv = env<Record<string, string | undefined>>(c);
    const settle = (actual: { cost?: number; tokens?: number } | undefined) =>
      Promise.all(
        keys.map(async (key) => {
          const m = matched.find((x) => x.key === key)!;
          const held = amountOf(key);
          const value =
            (m.budget.unit === 'tokens' ? actual?.tokens : actual?.cost) ??
            held;
          try {
            const after = await rt.store.settle(
              key,
              reservationId,
              held,
              value,
              m.ttlSeconds
            );
            // Refresh the spend gauges with the settled counter (#387), so
            // a call that crosses 80 % shows on the next scrape, not only
            // after the next checked call.
            for (const x of matched)
              if (x.key === key)
                recordSpend(
                  { ...x, spent: after, state: 'ok' },
                  { usd: 0, tokens: 0 }
                );
            return thresholdCrossings(
              matched.filter((x) => x.key === key),
              m.namespace,
              after - Math.max(value, 0),
              after,
              now()
            );
          } catch (err) {
            storeError('settle', err);
            return [];
          }
        })
      ).then((crossed) => {
        const events = crossed.flat();
        if (!events.length) return;
        const sent = notifyThresholds(events, runtimeEnv);
        try {
          c.executionCtx?.waitUntil?.(sent);
        } catch {
          /* no execution context on Node: the promise runs on its own */
        }
      });

    try {
      const cacheHit = (
        c.res.headers.get(RESPONSE_HEADER_KEYS.CACHE_STATUS) || ''
      ).endsWith('HIT');
      if (c.res.status >= 400 || cacheHit) {
        await settle({ cost: 0, tokens: 0 });
        return;
      }
      const requestBody = await requestBodyForTelemetry(c);
      const stream = observeStream(c);
      if (stream) {
        const done = stream
          .then((summary) =>
            settle(
              actualUsage(vendor, path, route, requestBody, undefined, summary)
            )
          )
          .catch(() => settle(undefined));
        try {
          c.executionCtx?.waitUntil?.(done);
        } catch {
          /* no execution context on Node */
        }
        return;
      }
      let responseBody: any;
      if (
        (c.res.headers.get('content-type') || '').includes('application/json')
      ) {
        try {
          responseBody = await c.res.clone().json();
        } catch {
          responseBody = undefined;
        }
      }
      await settle(actualUsage(vendor, path, route, requestBody, responseBody));
    } catch (err) {
      console.warn('[PS Budget] settle skipped:', (err as Error)?.message);
      await settle(undefined);
    }
  };
}
