/**
 * Budget pre-checks at negotiated prices (#348): the estimate psBudget
 * reserves and compares with a downgrade ceiling, and the actual cost it
 * settles, follow the central policy's `prices` section; without one they
 * stay at list prices.
 */
import { Hono } from 'hono';
import { readFileSync } from 'fs';
import { join } from 'path';
import { psBudget } from './index';
import { parseBudgetConfig } from './config';
import { counterKey, periodOf } from './keys';
import { setBudgetRuntime } from './runtime';
import { BudgetStore, MemoryBudgetStore } from './store';
import { negotiatedEstimate } from './prices';
import { estimateCost } from '../psPricing';
import { estimateInputTokens } from '../router/policy';
import { RoutePolicy } from '../router/types';
import { parsePolicyBundle, setCentralPolicy } from '../policyPull/state';

const shared = JSON.parse(
  readFileSync(
    join(__dirname, '../../../../schemas/pricing/negotiated-vectors.v1.json'),
    'utf8'
  )
);

const NOW = Date.parse('2026-11-15T12:00:00Z');

function usePrices(prices: unknown) {
  setCentralPolicy(
    parsePolicyBundle({
      schema: 'ps-policy-bundle.v1',
      tenant: { version: 'default@1', sections: { prices } },
      teams: {},
      projects: {},
    })
  );
}

afterEach(() => {
  setCentralPolicy(undefined);
  setBudgetRuntime(undefined);
  jest.restoreAllMocks();
});

describe('shared vectors (negotiated-vectors.v1.json budget_estimates)', () => {
  const cases: Array<[string, any]> = shared.budget_estimates.map((c: any) => [
    c.name,
    c,
  ]);
  test.each(cases)('%s', (_name, c) => {
    usePrices(shared.section);
    const usage = { tokens_in: c.tokens_in, tokens_out: c.tokens_out };
    const list = estimateCost(c.vendor, c.model, usage) ?? undefined;
    if (c.list_estimate !== null) expect(list).toBe(c.list_estimate);
    expect(
      negotiatedEstimate(
        c.vendor,
        c.model,
        undefined,
        c.tokens_in,
        c.tokens_out,
        c.list_estimate ?? undefined,
        Date.parse(c.at)
      )
    ).toBe(c.estimate);
  });

  test('without a central policy the list estimate is kept', () => {
    expect(
      negotiatedEstimate('openai', 'gpt-4o', undefined, 1000, 500, 0.0075, NOW)
    ).toBe(0.0075);
    expect(
      negotiatedEstimate(
        'openai',
        'my-finetune',
        undefined,
        1000,
        500,
        undefined,
        NOW
      )
    ).toBe(0);
  });

  test('the served model is matched first, then the requested one', () => {
    usePrices(shared.section);
    // gpt-4o rates (EUR 0.002 / 0.008 at 1.08) for a routed call.
    expect(
      negotiatedEstimate('openai', 'auto', 'gpt-4o', 1000, 1000, 1, NOW)
    ).toBe(0.0108);
  });
});

// ── middleware ────────────────────────────────────────────────────────────

const USD_RATES = (model: string, input: number, output: number) => ({
  provider: 'openai',
  model,
  valid_from: '2026-11-01',
  input_per_1k: input,
  output_per_1k: output,
});

function install(budgets: any[]): BudgetStore {
  const store = new MemoryBudgetStore();
  setBudgetRuntime({
    config: parseBudgetConfig({ schema_version: 'budget.v1', budgets }),
    store,
    reservationTtlMs: 60_000,
  });
  return store;
}

const key = (scope: string, subject: string) =>
  counterKey('default', scope as any, subject, 'month', periodOf('month', NOW));

function makeApp(policy?: RoutePolicy) {
  const app = new Hono();
  const seen: any[] = [];
  app.use('*', psBudget({ policy, now: () => NOW }));
  app.post('/v1/chat/completions', async (c) => {
    const body = await c.req.json();
    seen.push({ model: body.model, budget: c.get('psBudget') });
    return c.json({
      model: body.model,
      usage: { prompt_tokens: 1000, completion_tokens: 1000 },
    });
  });
  return { app, seen };
}

const MESSAGES = [{ role: 'user', content: 'hi' }];
const post = (app: Hono, model: string, headers: Record<string, string> = {}) =>
  app.request('/v1/chat/completions', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-portkey-provider': 'openai',
      ...headers,
    },
    body: JSON.stringify({ model, messages: MESSAGES, max_tokens: 1000 }),
  });

const GLOBAL = {
  id: 'all',
  scope: 'global',
  window: 'month',
  limit_usd: 100,
  mode: 'block',
};

describe('psBudget at negotiated prices', () => {
  test('reserves the negotiated estimate and settles the negotiated cost', async () => {
    usePrices(shared.section);
    const store = install([GLOBAL]);
    const reserve = jest.spyOn(store, 'reserve');
    const { app } = makeApp();
    expect((await post(app, 'gpt-4o')).status).toBe(200);
    const tokensIn = estimateInputTokens(MESSAGES);
    // EUR 0.002 / 0.008 per 1k at 1.08 USD.
    const expected = Number(
      ((tokensIn * 0.00216 + 1000 * 0.00864) / 1000).toFixed(6)
    );
    expect(reserve.mock.calls[0][0].amount).toBe(expected);
    // Settled at the negotiated price of the reported usage.
    const [usage] = await store.read([key('global', '_')], NOW);
    expect(usage.spent).toBeCloseTo(0.0108, 9);
  });

  test('without a central policy the estimate and the cost stay at list', async () => {
    const store = install([GLOBAL]);
    const reserve = jest.spyOn(store, 'reserve');
    const { app } = makeApp();
    expect((await post(app, 'gpt-4o')).status).toBe(200);
    const tokensIn = estimateInputTokens(MESSAGES);
    expect(reserve.mock.calls[0][0].amount).toBe(
      estimateCost('openai', 'gpt-4o', {
        tokens_in: tokensIn,
        tokens_out: 1000,
      })
    );
    const [usage] = await store.read([key('global', '_')], NOW);
    expect(usage.spent).toBe(
      estimateCost('openai', 'gpt-4o', { tokens_in: 1000, tokens_out: 1000 })
    );
  });

  test('an override not yet in force leaves the list estimate', async () => {
    usePrices({
      version: 1,
      overrides: [{ ...USD_RATES('gpt-4o', 0, 0), valid_from: '2026-12-01' }],
    });
    const store = install([GLOBAL]);
    const reserve = jest.spyOn(store, 'reserve');
    const { app } = makeApp();
    await post(app, 'gpt-4o');
    expect(reserve.mock.calls[0][0].amount).toBe(
      estimateCost('openai', 'gpt-4o', {
        tokens_in: estimateInputTokens(MESSAGES),
        tokens_out: 1000,
      })
    );
  });

  // Tier estimates for ~1k output tokens: big 0.01, mid 0.003, small 0.001.
  const TIERS: RoutePolicy = {
    defaultGroup: 'all',
    groupOrder: ['all'],
    qualityToGroup: { draft: 'all', balanced: 'all', critical: 'all' },
    sensitivity: { unclassifiedDefault: 'internal' },
    dataPolicy: { internal: { jurisdictions: ['any'] } },
    groups: {
      all: [
        {
          model: 'small',
          group: 'all',
          inputCostPer1k: 0.001,
          outputCostPer1k: 0.001,
          jurisdiction: 'US',
        },
        {
          model: 'mid',
          group: 'all',
          inputCostPer1k: 0.003,
          outputCostPer1k: 0.003,
          jurisdiction: 'US',
        },
        {
          model: 'big',
          group: 'all',
          inputCostPer1k: 0.01,
          outputCostPer1k: 0.01,
          jurisdiction: 'US',
        },
      ],
    },
  };
  const DOWNGRADE = {
    id: 'team',
    scope: 'use_case',
    subject: 'rag',
    window: 'month',
    limit_usd: 1,
    mode: 'downgrade',
  };
  // 0.005 left: under the ceiling at list, only `mid` and `small` fit.
  async function nearlySpent() {
    const store = install([DOWNGRADE]);
    await store.settle(key('use_case', 'rag'), 'seed', 0, 0.995, 86_400);
    return store;
  }

  test('at list prices the call is downgraded', async () => {
    await nearlySpent();
    const { app, seen } = makeApp(TIERS);
    await post(app, 'big', { 'x-ps-use-case': 'rag' });
    expect(seen[0].model).toBe('mid');
    expect(seen[0].budget.action).toBe('downgraded');
  });

  test('a negotiated price under the ceiling keeps the model', async () => {
    usePrices({ version: 1, overrides: [USD_RATES('big', 0, 0.004)] });
    await nearlySpent();
    const { app, seen } = makeApp(TIERS);
    await post(app, 'big', { 'x-ps-use-case': 'rag' });
    expect(seen[0].model).toBe('big');
    expect(seen[0].budget.action).toBe('none');
  });

  test('the downgrade compares tiers at negotiated prices', async () => {
    // `mid` now costs more than the ceiling: the most capable that fits is
    // `small`.
    usePrices({ version: 1, overrides: [USD_RATES('mid', 0.006, 0.006)] });
    await nearlySpent();
    const { app, seen } = makeApp(TIERS);
    await post(app, 'big', { 'x-ps-use-case': 'rag' });
    expect(seen[0].model).toBe('small');
    expect(seen[0].budget.action).toBe('downgraded');
  });
});
