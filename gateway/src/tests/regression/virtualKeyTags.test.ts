/**
 * Cost tags pinned on a virtual key (#347) through the real gateway app:
 * the telemetry event the collector stores (and rolls up into showback)
 * carries the key's tags over the caller's, and no x-ps-* header reaches
 * the provider.
 */
jest.mock('jose', () => ({}));

import {
  events,
  json,
  post,
  resetHarness,
  until,
  upstream,
  upstreamCalls,
  virtualKeyCollector,
} from './harness';
import app from '../../index';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';

const VK = 'ps-vk-tags-0123456789abcdefghijklmnopqrstuvwxyz0123';
const CHAT = /api\.openai\.com\/v1\/chat\/completions$/;

const resolution = (over: Record<string, unknown>) => ({
  active: true,
  cache_ttl_seconds: 30,
  virtual_key: {
    id: 'vk-tags',
    name: 'tagged',
    team_id: null,
    project_id: null,
    principal_id: null,
    user_id: null,
    allowed_models: null,
    strategy: 'round_robin',
    expires_at: null,
    ...over,
  },
  credentials: [
    {
      id: 'c1',
      provider: 'openai',
      label: 'c1',
      key_fingerprint: '0123456789abcdef',
      api_key: 'sk-proj-tags-0001',
    },
  ],
  unavailable_credentials: [],
});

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

const BODY = {
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: 'hello' }],
};

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  poolState.reset();
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
});

afterAll(() => {
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
});

test('telemetry carries the key tags; the caller cannot override them', async () => {
  virtualKeyCollector(() =>
    json(resolution({ tags: { 'cost-center': 'CC 42', env: 'prod' } }))
  );
  upstream(CHAT, chatOk);
  const res = await post(app, '/v1/chat/completions', BODY, {
    authorization: `Bearer ${VK}`,
    'x-ps-tags': 'cost-center=CC 7,ENV=dev,feature=search',
  });
  expect(res.status).toBe(200);
  await until(() => events.length > 0, 'telemetry event');
  expect(events[0].tags).toBe('cost-center=CC 42,env=prod,feature=search');
  // The key's id (never the key), so the collector can re-stamp its tags.
  expect(events[0].virtual_key_id).toBe('vk-tags');
  expect(JSON.stringify(events)).not.toContain(VK);
  expect(upstreamCalls).toHaveLength(1);
  for (const h of Object.keys(upstreamCalls[0].headers))
    expect(h.startsWith('x-ps-')).toBe(false);
});

test('allow_caller_tags false: only the key tags are reported', async () => {
  virtualKeyCollector(() =>
    json(resolution({ tags: { env: 'prod' }, allow_caller_tags: false }))
  );
  upstream(CHAT, chatOk);
  const res = await post(app, '/v1/chat/completions', BODY, {
    authorization: `Bearer ${VK}`,
    'x-ps-tags': 'feature=search',
  });
  expect(res.status).toBe(200);
  await until(() => events.length > 0, 'telemetry event');
  expect(events[0].tags).toBe('env=prod');
});
