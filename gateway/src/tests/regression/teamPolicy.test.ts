/**
 * Team policy through the whole gateway app (#340): a call made with a
 * virtual key bound to a team is allowed, then refused, by that team's
 * central `budgets` section, and the refused call's telemetry event names
 * the decision and the team's effective policy version. A call that names
 * no team is held to the tenant's policy only.
 */
jest.mock('jose', () => ({}));

import {
  events,
  json,
  post,
  resetHarness,
  until,
  upstream,
  virtualKeyCollector,
} from './harness';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import {
  parsePolicyBundle,
  setCentralPolicy,
} from '../../middlewares/policyPull/state';
import {
  setBudgetRuntime,
  setBudgetStore,
} from '../../middlewares/psBudget/runtime';
import { MemoryBudgetStore } from '../../middlewares/psBudget/store';

// psBudget is mounted when budgets are requested at load time: the central
// policy pull counts (its `budgets` section may carry them).
process.env.PS_POLICY_PULL_ENABLED = 'true';
// eslint-disable-next-line @typescript-eslint/no-var-requires
const app = require('../../index').default;

const VK = 'ps-vk-payments-0123456789abcdefghijklmnopqrstuvwxyz';
const TEAM = '01900000-0000-7000-8000-00000000aaaa';
const CHAT = /api\.openai\.com\/v1\/chat\/completions$/;

const resolution = {
  active: true,
  cache_ttl_seconds: 30,
  virtual_key: {
    id: 'vk-1',
    name: 'payments',
    team_id: TEAM,
    project_id: null,
    principal_id: null,
    user_id: null,
    allowed_models: null,
    strategy: 'round_robin',
    expires_at: null,
  },
  credentials: [
    {
      id: 'c1',
      provider: 'openai',
      label: 'c1',
      key_fingerprint: '0123456789abcdef',
      api_key: 'sk-proj-pool-0001',
    },
  ],
  unavailable_credentials: [],
};

const budget = (id: string, extra: Record<string, unknown>) => ({
  id,
  scope: 'global',
  window: 'month',
  mode: 'warn',
  limit_usd: 100,
  ...extra,
});

const BUNDLE = {
  schema: 'ps-policy-bundle.v1',
  tenant: {
    version: 'default@3',
    sections: { budgets: { version: 1, budgets: [budget('tenant', {})] } },
  },
  teams: {
    [TEAM]: {
      name: 'payments',
      version: 'default@3+payments@2',
      sections: {
        budgets: {
          version: 1,
          budgets: [budget('payments-cap', { mode: 'block', limit_usd: 1e-9 })],
        },
      },
    },
  },
  projects: {},
};

const CHAT_BODY = {
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: 'hello' }],
};

const chatOk = () =>
  json({
    id: 'chatcmpl-1',
    object: 'chat.completion',
    created: 1,
    model: 'gpt-4o-mini',
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content: 'hi' },
        finish_reason: 'stop',
      },
    ],
    usage: { prompt_tokens: 3, completion_tokens: 1, total_tokens: 4 },
  });

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  poolState.reset();
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  setBudgetRuntime(null);
  setBudgetStore({ store: new MemoryBudgetStore(), reservationTtlMs: 60_000 });
  setCentralPolicy(parsePolicyBundle(BUNDLE, '"etag"'));
});

afterAll(() => {
  setCentralPolicy(undefined);
  setBudgetRuntime(undefined);
  setBudgetStore(undefined);
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
  delete process.env.PS_POLICY_PULL_ENABLED;
});

test("a virtual-key call is allowed, then refused, by its team's budget", async () => {
  virtualKeyCollector(() => json(resolution));
  upstream(CHAT, chatOk);
  const vk = { authorization: `Bearer ${VK}`, 'x-portkey-provider': 'openai' };

  const first = await post(app, '/v1/chat/completions', CHAT_BODY, vk);
  expect(first.status).toBe(200);
  await until(() => events.length === 1, 'served event');
  expect(events[0].team).toBe(TEAM);
  expect(events[0].policy_version).toBe('default@3+payments@2');

  // The caller cannot leave the team: the key's binding sets X-PS-Team.
  const refused = await post(app, '/v1/chat/completions', CHAT_BODY, {
    ...vk,
    'x-ps-team': 'someone-else',
  });
  expect(refused.status).toBe(429);
  expect(((await refused.json()) as any).error.budget_id).toBe('payments-cap');
  await until(() => events.length === 2, 'refusal event');
  expect(events[1]).toMatchObject({
    team: TEAM,
    budget_action: 'blocked',
    budget_id: 'payments-cap',
    policy_version: 'default@3+payments@2',
  });
});

test('a call naming no team is held to the tenant policy only', async () => {
  upstream(CHAT, chatOk);
  const own = {
    authorization: 'Bearer sk-caller-own-key',
    'x-portkey-provider': 'openai',
  };
  for (let i = 0; i < 2; i++)
    expect(
      (await post(app, '/v1/chat/completions', CHAT_BODY, own)).status
    ).toBe(200);
  await until(() => events.length === 2, 'events');
  expect(events.map((e) => e.policy_version)).toEqual([
    'default@3',
    'default@3',
  ]);
});
