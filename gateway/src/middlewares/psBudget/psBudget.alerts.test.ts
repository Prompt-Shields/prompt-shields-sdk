/**
 * #387 end to end: a budget crossing 80 % raises the Prometheus alert and the
 * budget webhook within 2 minutes.
 *
 * Drives the psBudget middleware through three calls (30 %, 60 %, 90 % of
 * the limit) on two budgets: a global one (spend gauge) and a per-team one
 * (`subject: "*"`, no spend gauge). It checks the crossing call posts the
 * webhook for both, then turns the gateway's own /metrics output before and
 * after that call into a promtool rule test,
 * deploy/prometheus/budget-crossing.test.yaml, against the shipped
 * deploy/prometheus/alerts.yaml (the Observability workflow runs it). The
 * test fails when the checked-in file differs from what the gateway now
 * exports; UPDATE_BUDGET_ALERT_TEST=1 rewrites it.
 */
import { readFileSync, writeFileSync } from 'fs';
import { join } from 'path';
import { Hono } from 'hono';
import { psBudget } from './index';
import { parseBudgetConfig } from './config';
import { setBudgetRuntime, setBudgetStore } from './runtime';
import { MemoryBudgetStore } from './store';
import { defaultRegistry } from '../psMetrics/registry';
import { setEgressResolverForTests } from '../../utils/egressGuard';

const NOW = Date.parse('2026-11-06T13:45:00.000Z');
// gpt-4o-mini, 1000 in + 1000 out: $0.00075 a call, 30 % of the limit.
const USAGE = { prompt_tokens: 1000, completion_tokens: 1000 };
const LIMIT = 0.0025;
const TEST_FILE = join(
  __dirname,
  '../../../../deploy/prometheus/budget-crossing.test.yaml'
);

// Prometheus scrapes every 30 s (chart default) and evaluates every 1 m.
// Scrapes at 0..4m see the state before the crossing call; the call lands
// between the 4m and 4m30s scrapes; scrapes from 4m30s to 10m see it.
const SCRAPE_S = 30;
const BEFORE_SAMPLES = 9; // 0s .. 240s
const AFTER_SAMPLES = 12; // 270s .. 600s

function makeApp() {
  const app = new Hono();
  app.use('*', psBudget({ now: () => NOW }));
  app.post('/v1/chat/completions', async (c) => {
    const body = await c.req.json();
    return c.json({ model: body.model, usage: USAGE });
  });
  return app;
}

const call = (app: Hono) =>
  app.request('/v1/chat/completions', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-portkey-provider': 'openai',
      'x-ps-team': 'data',
    },
    // max_tokens 1: the check-time estimate is far below the actual cost, so
    // only the settled counter shows the crossing on the spend gauge.
    body: JSON.stringify({
      model: 'gpt-4o-mini',
      messages: [{ role: 'user', content: 'hi' }],
      max_tokens: 1,
    }),
  });

/** This test's budget series in the gateway's /metrics output. */
function scrape(): Map<string, string> {
  const out = new Map<string, string>();
  for (const line of defaultRegistry.render().split('\n')) {
    const m = line.match(/^(ps_gateway_budget_[a-z_]+\{[^}]*\}) (\S+)$/);
    if (m && m[1].includes('budget="e2e-')) out.set(m[1], m[2]);
  }
  return out;
}

const flush = async () => {
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
};

const ANNOTATIONS = {
  global: {
    summary: 'Budget e2e-global is near its limit',
    description: 'Budget e2e-global has used 90% of its day limit.',
    runbook_url:
      'https://github.com/Prompt-Shields/prompt-shields-sdk/blob/main/docs/guides/alert-runbooks.mdx#promptshieldsbudgetnearlimit',
  },
  team: {
    summary: 'A subject of budget e2e-team is near its limit',
    description:
      "In the last hour, a counter of budget e2e-team (one per team, project, user or other value) crossed the budget's warn share of its day limit. The gateway's ps.budget log line or budget webhook names the subject.",
    runbook_url:
      'https://github.com/Prompt-Shields/prompt-shields-sdk/blob/main/docs/guides/alert-runbooks.mdx#promptshieldsbudgetsubjectnearlimit',
  },
};

const q = (s: string) => `'${s.replace(/'/g, "''")}'`;

function promtoolTest(
  before: Map<string, string>,
  after: Map<string, string>
): string {
  const names = [...new Set([...before.keys(), ...after.keys()])].sort();
  const series = names.map((name) => {
    const b = before.get(name);
    const a = after.get(name);
    // `vxN` is N+1 samples of v; `_` is a missing sample.
    const values = `${b ?? '_'}x${BEFORE_SAMPLES - 1} ${a ?? '_'}x${AFTER_SAMPLES - 1}`;
    const labelled = name.replace(/\}$/, ',instance="gw-1",job="gateway"}');
    return `      - series: ${q(labelled)}\n        values: ${q(values)}`;
  });
  const firing = (
    alertname: string,
    budget: string,
    severity: string,
    ann: (typeof ANNOTATIONS)['global']
  ) =>
    [
      `      - eval_time: 5m`,
      `        alertname: ${alertname}`,
      `        exp_alerts:`,
      `          - exp_labels:`,
      `              severity: ${severity}`,
      `              service: prompt-shields-gateway`,
      `              budget: ${budget}`,
      `              window: day`,
      `            exp_annotations:`,
      `              summary: ${q(ann.summary)}`,
      `              description: ${q(ann.description)}`,
      `              runbook_url: ${ann.runbook_url}`,
    ].join('\n');
  const quiet = (alertname: string, at: string) =>
    `      - eval_time: ${at}\n        alertname: ${alertname}\n        exp_alerts: []`;
  return [
    '# GENERATED by gateway/src/middlewares/psBudget/psBudget.alerts.test.ts',
    '# (UPDATE_BUDGET_ALERT_TEST=1 npx jest psBudget.alerts to rewrite); do not edit.',
    '#',
    '# #387 end to end: the gateway series before and after a call that moves',
    '# two budgets from 60 % to 90 % of their limit (a global budget with a',
    '# spend gauge, a per-team budget with only the crossings counter). The',
    '# call lands between the 4m and 4m30s scrapes (30 s scrape interval);',
    '# with a 1 m evaluation interval both alerts fire at 5m, under 1 minute',
    '# after the crossing (worst case: one scrape plus one evaluation, 1m30s).',
    '# The same jest test checks the crossing call posts the budget webhook.',
    'rule_files:',
    '  - alerts.yaml',
    '',
    'evaluation_interval: 1m',
    '',
    'tests:',
    '  - name: gateway budget crossing 80 % (scraped from psBudget)',
    `    interval: ${SCRAPE_S}s`,
    '    input_series:',
    ...series,
    '    alert_rule_test:',
    quiet('PromptShieldsBudgetNearLimit', '4m'),
    quiet('PromptShieldsBudgetSubjectNearLimit', '4m'),
    firing(
      'PromptShieldsBudgetNearLimit',
      'e2e-global',
      'warning',
      ANNOTATIONS.global
    ),
    firing(
      'PromptShieldsBudgetSubjectNearLimit',
      'e2e-team',
      'warning',
      ANNOTATIONS.team
    ),
    quiet('PromptShieldsBudgetExhausted', '5m'),
    quiet('PromptShieldsBudgetSubjectExhausted', '5m'),
    '',
  ].join('\n');
}

beforeEach(() => {
  jest.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  setBudgetRuntime(undefined);
  setBudgetStore(undefined);
  setEgressResolverForTests(null);
  delete process.env.PS_BUDGET_WEBHOOK_URL;
  jest.restoreAllMocks();
});

test('a call crossing 80 % posts the webhook and fires the alerts (promtool test is current)', async () => {
  const store = new MemoryBudgetStore();
  setBudgetRuntime({
    config: parseBudgetConfig({
      schema_version: 'budget.v1',
      budgets: [
        {
          id: 'e2e-global',
          scope: 'global',
          window: 'day',
          limit_usd: LIMIT,
          mode: 'warn',
        },
        {
          id: 'e2e-team',
          scope: 'team',
          subject: '*',
          window: 'day',
          limit_usd: LIMIT,
          mode: 'warn',
        },
      ],
    }),
    store,
    reservationTtlMs: 60_000,
  });
  process.env.PS_BUDGET_WEBHOOK_URL = 'https://hooks.example.com/budget';
  setEgressResolverForTests(async () => [
    { address: '93.184.216.34', family: 4 },
  ]);
  const posted: any[] = [];
  jest.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    expect(String(url)).toBe('https://hooks.example.com/budget');
    posted.push(JSON.parse(String((init as RequestInit).body)));
    return new Response(null, { status: 204 });
  });

  const app = makeApp();
  for (let i = 0; i < 2; i++) {
    expect((await call(app)).status).toBe(200);
    await flush();
  }
  expect(posted).toEqual([]);
  const before = scrape();

  expect((await call(app)).status).toBe(200);
  await flush();
  const after = scrape();

  // The webhook: one warn event per budget, posted by the crossing call.
  expect(
    posted.map((e) => [e.budget_id, e.threshold, e.subject]).sort()
  ).toEqual([
    ['e2e-global', 'warn', '_'],
    ['e2e-team', 'warn', 'data'],
  ]);
  expect(posted[0]).toMatchObject({ type: 'budget.threshold_crossed' });

  // The spend gauge is the settled counter (90 %), not the check-time
  // estimate (60 % plus a 1-token estimate).
  const gauge = 'ps_gateway_budget_spend_usd{budget="e2e-global",window="day"}';
  expect(Number(after.get(gauge)) / LIMIT).toBeCloseTo(0.9, 6);
  expect(Number(before.get(gauge)) / LIMIT).toBeCloseTo(0.6, 6);
  // Per-value budgets export no spend gauge; the crossing counter moves.
  expect(
    [...after.keys()].some((k) =>
      k.startsWith('ps_gateway_budget_spend_usd{budget="e2e-team"')
    )
  ).toBe(false);
  expect(
    after.get(
      'ps_gateway_budget_threshold_crossings_total{budget="e2e-team",window="day",threshold="warn"}'
    )
  ).toBe('1');

  const generated = promtoolTest(before, after);
  if (process.env.UPDATE_BUDGET_ALERT_TEST === '1')
    writeFileSync(TEST_FILE, generated);
  expect(readFileSync(TEST_FILE, 'utf8')).toBe(generated);
});
