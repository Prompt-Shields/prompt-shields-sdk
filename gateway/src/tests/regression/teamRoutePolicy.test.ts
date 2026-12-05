/**
 * A team's sensitivity and data-policy stages (#349) through the whole
 * gateway app: a virtual key bound to a team runs under that team's
 * central `route` section, so its restricted calls are refused for a model
 * the team's data policy does not allow; a caller who only names the team
 * in X-PS-Team does not get (or escape) it, since a team's `route`
 * replaces the tenant's whole and must not be chosen by a header.
 */
jest.mock('jose', () => ({}));

import * as fs from 'fs';
import * as path from 'path';
import {
  json,
  post,
  resetHarness,
  upstream,
  upstreamCalls,
  virtualKeyCollector,
} from './harness';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import {
  parsePolicyBundle,
  setCentralPolicy,
} from '../../middlewares/policyPull/state';

// The router is mounted for a central `route` section when the policy pull
// is on at load time.
process.env.PS_POLICY_PULL_ENABLED = 'true';
// eslint-disable-next-line @typescript-eslint/no-var-requires
const app = require('../../index').default;

const VK = 'ps-vk-payments-0123456789abcdefghijklmnopqrstuvwxyz';
const TEAM = '01900000-0000-7000-8000-00000000aaaa';
const PROJECT = '01900000-0000-7000-8000-00000000bbbb';
const CHAT = /api\.openai\.com\/v1\/chat\/completions$/;

const nordic = JSON.parse(
  fs.readFileSync(
    path.resolve(
      __dirname,
      '../../../../schemas/route-policy/examples/nordic-sovereign.json'
    ),
    'utf8'
  )
);
// The same policy with an open `restricted` level, for the project.
const lax = {
  ...nordic,
  data_policy: {
    ...nordic.data_policy,
    restricted: { jurisdictions: ['any'] },
  },
};

const resolution = (team: string | null, project: string | null = null) => ({
  active: true,
  cache_ttl_seconds: 30,
  virtual_key: {
    id: 'vk-1',
    name: 'payments',
    team_id: team,
    project_id: project,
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
});

const BUNDLE = {
  schema: 'ps-policy-bundle.v1',
  tenant: { version: 'default@3', sections: {} },
  teams: {
    [TEAM]: {
      name: 'payments',
      version: 'default@3+payments@2',
      sections: { route: { version: 1, policy: nordic } },
    },
  },
  projects: {
    [PROJECT]: {
      name: 'checkout',
      team_id: TEAM,
      version: 'default@3+payments@2+checkout@1',
      sections: { route: { version: 1, policy: lax } },
    },
  },
};

const chatOk = () =>
  json({
    id: 'chatcmpl-1',
    object: 'chat.completion',
    created: 1,
    model: 'gpt-4o',
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content: 'ok' },
        finish_reason: 'stop',
      },
    ],
    usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
  });

const restrictedCall = {
  model: 'gpt-4o',
  messages: [{ role: 'user', content: 'hi' }],
};

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  poolState.reset();
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  setCentralPolicy(parsePolicyBundle(BUNDLE, '"etag"'));
  upstream(CHAT, chatOk);
});

afterAll(() => {
  setCentralPolicy(undefined);
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
  delete process.env.PS_POLICY_PULL_ENABLED;
});

test("a virtual key's team data policy refuses a model it does not allow", async () => {
  virtualKeyCollector(() => json(resolution(TEAM)));
  const res = await post(app, '/v1/chat/completions', restrictedCall, {
    authorization: `Bearer ${VK}`,
    'x-portkey-provider': 'openai',
    'x-ps-data-classification': 'restricted',
  });
  expect(res.status).toBe(403);
  expect(((await res.json()) as any).error.code).toBe('policy_violation');
  expect(upstreamCalls).toHaveLength(0);
});

test("the key's project policy wins over its team's", async () => {
  virtualKeyCollector(() => json(resolution(TEAM, PROJECT)));
  const res = await post(app, '/v1/chat/completions', restrictedCall, {
    authorization: `Bearer ${VK}`,
    'x-portkey-provider': 'openai',
    'x-ps-data-classification': 'restricted',
  });
  expect(res.status).toBe(200);
  expect(upstreamCalls).toHaveLength(1);
});

test('naming the team in a header does not apply its route section', async () => {
  const res = await post(app, '/v1/chat/completions', restrictedCall, {
    'x-portkey-provider': 'openai',
    authorization: 'Bearer sk-caller',
    'x-ps-team': TEAM,
    'x-ps-data-classification': 'restricted',
  });
  // The tenant has no route section: the call is not routed or gated.
  expect(res.status).toBe(200);
  expect(upstreamCalls).toHaveLength(1);
});

test('a key without a team gets the tenant route policy (none here)', async () => {
  virtualKeyCollector(() => json(resolution(null)));
  const res = await post(app, '/v1/chat/completions', restrictedCall, {
    authorization: `Bearer ${VK}`,
    'x-portkey-provider': 'openai',
    'x-ps-data-classification': 'restricted',
  });
  expect(res.status).toBe(200);
});
