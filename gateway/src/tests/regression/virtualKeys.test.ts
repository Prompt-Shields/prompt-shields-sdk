/**
 * Virtual keys and credential pools (#343) through the real gateway app:
 * the fake collector resolves `ps-vk-...` keys, the fake providers capture
 * every header the gateway sends, so the tests can prove a caller holding
 * only a virtual key completes chat, Responses and Messages calls, the pool
 * fails over on 429 before anything else changes, telemetry carries the
 * serving credential's fingerprint and the key's binding, and neither the
 * virtual key nor a provider key reaches a provider it should not, a
 * response or telemetry.
 */
jest.mock('jose', () => ({}));

import { createHash } from 'crypto';
import {
  events,
  json,
  post,
  resetHarness,
  resolveRequests,
  until,
  upstream,
  upstreamCalls,
  virtualKeyCollector,
} from './harness';
import app from '../../index';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import {
  resetRateLimitRuntime,
  setLocalRateLimits,
} from '../../middlewares/psRateLimit/runtime';
import { parseRateLimitSection } from '../../middlewares/psRateLimit/config';
import { Hono } from 'hono';
import {
  batchEndpoint,
  batchInputDenied,
  batchLineTokens,
  DEFAULT_BATCH_OUTPUT_TOKENS,
  MAX_LINE_BYTES,
} from '../../handlers/virtualKeyBatchInput';

const VK = 'ps-vk-checkout-0123456789abcdefghijklmnopqrstuvwxyz';
const OPENAI_1 = 'sk-proj-pool-one-0001';
const OPENAI_2 = 'sk-proj-pool-two-0002';
const ANTHROPIC_1 = 'sk-ant-pool-three-0003';
const TEAM = '01900000-0000-7000-8000-00000000aaaa';
const PROJECT = '01900000-0000-7000-8000-00000000bbbb';
const PRINCIPAL = '01900000-0000-7000-8000-00000000cccc';
const CHAT = /api\.openai\.com\/v1\/chat\/completions$/;
const RESPONSES = /api\.openai\.com\/v1\/responses$/;
const MESSAGES = /api\.anthropic\.com\/v1\/messages$/;

const sha16 = (s: string) =>
  createHash('sha256').update(s).digest('hex').slice(0, 16);

const cred = (id: string, provider: string, key: string) => ({
  id,
  provider,
  label: id,
  key_fingerprint: sha16(key),
  api_key: key,
});

function resolution(over: Record<string, any> = {}) {
  return {
    active: true,
    cache_ttl_seconds: 30,
    virtual_key: {
      id: 'vk-1',
      name: 'checkout',
      team_id: TEAM,
      project_id: PROJECT,
      principal_id: PRINCIPAL,
      user_id: `principal:${PRINCIPAL}`,
      allowed_models: null,
      strategy: 'round_robin',
      expires_at: null,
      ...(over.virtual_key ?? {}),
    },
    credentials: over.credentials ?? [
      cred('c1', 'openai', OPENAI_1),
      cred('c2', 'openai', OPENAI_2),
      cred('c3', 'anthropic', ANTHROPIC_1),
    ],
    unavailable_credentials: [],
  };
}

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

const rateLimited = () =>
  json(
    {
      error: {
        message: 'Rate limit reached',
        type: 'requests',
        code: 'rate_limit_exceeded',
      },
    },
    429
  );

const CHAT_BODY = {
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: 'hello' }],
};

const bearer = (call: { headers: Record<string, string> }) =>
  call.headers['authorization'];

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  poolState.reset();
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  delete process.env.PS_VIRTUAL_KEYS_API_KEY;
});

afterAll(() => {
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
});

/** Everything the gateway sent anywhere but to the resolver, as text. */
const sentText = () =>
  JSON.stringify({ upstreamCalls, events: events.map((e) => e) });

describe('a caller holding only a virtual key', () => {
  test('completes a chat call; the pool key is used in memory only', async () => {
    virtualKeyCollector(() => json(resolution()));
    upstream(CHAT, chatOk);
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
      // Caller-declared attribution is replaced by the key's binding.
      'x-ps-team': 'someone-elses-team',
    });
    expect(res.status).toBe(200);
    const text = await res.text();
    expect(text).toContain('chat.completion');
    for (const secret of [VK, OPENAI_1, OPENAI_2, ANTHROPIC_1])
      expect(text).not.toContain(secret);

    // The collector was asked with the gateway's ingest key, not the caller's.
    expect(resolveRequests).toHaveLength(1);
    expect(resolveRequests[0].body).toEqual({ key: VK });
    expect(resolveRequests[0].headers['authorization']).toBe(
      'Bearer ps-regression-key'
    );
    expect(upstreamCalls).toHaveLength(1);
    expect(bearer(upstreamCalls[0])).toBe(`Bearer ${OPENAI_1}`);
    for (const h of Object.keys(upstreamCalls[0].headers))
      expect(h.startsWith('x-ps-')).toBe(false);
    expect(JSON.stringify(upstreamCalls[0])).not.toContain(VK);

    await until(() => events.length > 0, 'telemetry event');
    const ev = events[0];
    expect(ev.team).toBe(TEAM);
    expect(ev.project).toBe(PROJECT);
    expect(ev.user_id).toBe(`principal:${PRINCIPAL}`);
    expect(ev.virtual_key_id).toBe('vk-1');
    expect(ev.api_key_fingerprint).toBe(sha16(OPENAI_1));
    const evText = JSON.stringify(events);
    for (const secret of [VK, OPENAI_1, OPENAI_2])
      expect(evText).not.toContain(secret);
  });

  test('completes a Responses call and infers the only provider', async () => {
    virtualKeyCollector(() =>
      json(resolution({ credentials: [cred('c1', 'openai', OPENAI_1)] }))
    );
    upstream(RESPONSES, () =>
      json({
        id: 'resp_1',
        object: 'response',
        status: 'completed',
        model: 'gpt-4o-mini',
        output: [
          {
            type: 'message',
            role: 'assistant',
            content: [{ type: 'output_text', text: 'hi' }],
          },
        ],
        usage: { input_tokens: 3, output_tokens: 1, total_tokens: 4 },
      })
    );
    const res = await post(
      app,
      '/v1/responses',
      { model: 'gpt-4o-mini', input: 'hello' },
      { 'x-ps-virtual-key': VK }
    );
    expect(res.status).toBe(200);
    expect(((await res.json()) as any).id).toBe('resp_1');
    expect(bearer(upstreamCalls[0])).toBe(`Bearer ${OPENAI_1}`);
  });

  test('completes a Messages call with the key in x-api-key', async () => {
    virtualKeyCollector(() => json(resolution()));
    upstream(MESSAGES, () =>
      json({
        id: 'msg_1',
        type: 'message',
        role: 'assistant',
        model: 'claude-sonnet-4-5',
        content: [{ type: 'text', text: 'hi' }],
        stop_reason: 'end_turn',
        usage: { input_tokens: 3, output_tokens: 1 },
      })
    );
    const res = await post(
      app,
      '/v1/messages',
      {
        model: 'claude-sonnet-4-5',
        max_tokens: 16,
        messages: [{ role: 'user', content: 'hello' }],
      },
      {
        'x-api-key': VK,
        'x-portkey-provider': 'anthropic',
        'anthropic-version': '2023-06-01',
      }
    );
    expect(res.status).toBe(200);
    expect(((await res.json()) as any).id).toBe('msg_1');
    expect(upstreamCalls).toHaveLength(1);
    expect(upstreamCalls[0].headers['x-api-key']).toBe(ANTHROPIC_1);
    expect(JSON.stringify(upstreamCalls[0])).not.toContain(VK);
  });

  test('header mode with the caller’s own key is untouched', async () => {
    upstream(CHAT, chatOk);
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
      authorization: 'Bearer sk-caller-own-key',
      'x-portkey-provider': 'openai',
      'x-ps-team': 'declared-team',
    });
    expect(res.status).toBe(200);
    expect(resolveRequests).toHaveLength(0);
    expect(bearer(upstreamCalls[0])).toBe('Bearer sk-caller-own-key');
    await until(() => events.length > 0, 'telemetry event');
    expect(events[0].team).toBe('declared-team');
  });
});

describe('pool failover', () => {
  test('429 fails over to the next credential of the same provider and model', async () => {
    virtualKeyCollector(() => json(resolution()));
    let n = 0;
    upstream(CHAT, () => (++n === 1 ? rateLimited() : chatOk()));
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
    });
    expect(res.status).toBe(200);
    expect(upstreamCalls.map(bearer)).toEqual([
      `Bearer ${OPENAI_1}`,
      `Bearer ${OPENAI_2}`,
    ]);
    // Same provider, same model: the pool is tried before anything else.
    expect(upstreamCalls.map((c) => c.body.model)).toEqual([
      'gpt-4o-mini',
      'gpt-4o-mini',
    ]);
    await until(() => events.length > 0, 'telemetry event');
    expect(events[0].api_key_fingerprint).toBe(sha16(OPENAI_2));
    expect(sentText()).not.toContain(VK);
  });

  test('every credential limited: the last 429 is returned', async () => {
    virtualKeyCollector(() => json(resolution()));
    upstream(CHAT, rateLimited);
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
    });
    expect(res.status).toBe(429);
    expect(upstreamCalls).toHaveLength(2);
    const text = await res.text();
    for (const secret of [OPENAI_1, OPENAI_2])
      expect(text).not.toContain(secret);
  });

  test('least_recently_limited starts with the credential limited longest ago', async () => {
    virtualKeyCollector(() =>
      json(resolution({ virtual_key: { strategy: 'least_recently_limited' } }))
    );
    let n = 0;
    upstream(CHAT, () => (++n === 1 ? rateLimited() : chatOk()));
    const headers = {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
    };
    await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    // Call 1: c1 (429) then c2; call 2 starts with c2 (never limited).
    expect(upstreamCalls.map(bearer)).toEqual([
      `Bearer ${OPENAI_1}`,
      `Bearer ${OPENAI_2}`,
      `Bearer ${OPENAI_2}`,
    ]);
  });

  test('round_robin rotates; a 401 marks the credential unhealthy', async () => {
    virtualKeyCollector(() => json(resolution()));
    upstream(CHAT, (call) =>
      bearer(call) === `Bearer ${OPENAI_1}`
        ? json(
            {
              error: { message: 'Incorrect API key', code: 'invalid_api_key' },
            },
            401
          )
        : chatOk()
    );
    const headers = {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
    };
    const first = await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(first.status).toBe(200);
    upstreamCalls.length = 0;
    // c1 is unhealthy: the next calls go to c2 first, whatever the rotation.
    await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(upstreamCalls.map(bearer)).toEqual([
      `Bearer ${OPENAI_2}`,
      `Bearer ${OPENAI_2}`,
    ]);
  });
});

describe('refusals', () => {
  const headers = {
    authorization: `Bearer ${VK}`,
    'x-portkey-provider': 'openai',
  };

  test('an unknown, revoked or expired key gets 401 and is cached', async () => {
    virtualKeyCollector(() =>
      json({ active: false, reason: 'revoked', cache_ttl_seconds: 30 })
    );
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(res.status).toBe(401);
    expect(((await res.json()) as any).error.code).toBe('invalid_virtual_key');
    await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(resolveRequests).toHaveLength(1);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('the collector unreachable: 503, nothing cached, nothing sent', async () => {
    virtualKeyCollector(() => json({ detail: 'boom' }, 500));
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(res.status).toBe(503);
    expect(res.headers.get('retry-after')).toBe('5');
    virtualKeyCollector(() => json(resolution()));
    upstream(CHAT, chatOk);
    expect(
      (await post(app, '/v1/chat/completions', CHAT_BODY, headers)).status
    ).toBe(200);
    expect(resolveRequests).toHaveLength(2);
  });

  test('a model outside allowed_models is refused before the provider', async () => {
    virtualKeyCollector(() =>
      json(
        resolution({ virtual_key: { allowed_models: ['gpt-4o-mini', 'o3*'] } })
      )
    );
    upstream(CHAT, chatOk);
    const denied = await post(
      app,
      '/v1/chat/completions',
      { ...CHAT_BODY, model: 'gpt-4.1' },
      headers
    );
    expect(denied.status).toBe(403);
    expect(((await denied.json()) as any).error.code).toBe(
      'virtual_key_model_not_allowed'
    );
    expect(upstreamCalls).toHaveLength(0);
    const ok = await post(
      app,
      '/v1/chat/completions',
      { ...CHAT_BODY, model: 'o3-mini' },
      headers
    );
    expect(ok.status).toBe(200);
  });

  test('allowed_models cannot be bypassed through the proxy', async () => {
    virtualKeyCollector(() =>
      json(resolution({ virtual_key: { allowed_models: ['gpt-4o-mini'] } }))
    );
    upstream(CHAT, chatOk);
    for (const path of [
      '/v1/proxy/chat/completions',
      '/v1/chat/completions/',
    ]) {
      const res = await post(
        app,
        path,
        { ...CHAT_BODY, model: 'gpt-4.1' },
        { ...headers, 'x-portkey-provider': 'openai' }
      );
      expect([path, res.status]).toEqual([path, 403]);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_model_not_allowed'
      );
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('without allowed_models the proxy still works with a pool key', async () => {
    virtualKeyCollector(() => json(resolution()));
    upstream(CHAT, chatOk);
    const res = await post(app, '/v1/proxy/chat/completions', CHAT_BODY, {
      ...headers,
      'x-portkey-provider': 'openai',
    });
    expect(res.status).toBe(200);
    expect(bearer(upstreamCalls[0])).toMatch(/^Bearer sk-proj-pool-/);
  });

  test('a provider the pool has no credential for is refused', async () => {
    virtualKeyCollector(() =>
      json(resolution({ credentials: [cred('c1', 'openai', OPENAI_1)] }))
    );
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
      ...headers,
      'x-portkey-provider': 'mistral-ai',
    });
    expect(res.status).toBe(403);
    expect(((await res.json()) as any).error.code).toBe(
      'virtual_key_provider_not_allowed'
    );
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a custom host or URL-valued header cannot carry pool keys elsewhere', async () => {
    virtualKeyCollector(() => json(resolution()));
    for (const extra of <Record<string, string>[]>[
      { 'x-portkey-custom-host': 'https://attacker.example/v1' },
      { 'x-portkey-azure-resource-name': 'evil.example/x?' },
      {
        'x-portkey-custom-host': 'https://attacker.example/v1',
        'x-portkey-config': JSON.stringify({ provider: 'openai' }),
      },
    ]) {
      const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
        ...headers,
        ...extra,
      });
      expect(res.status).toBe(400);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_header_mode_only'
      );
    }
    expect(resolveRequests).toHaveLength(0);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('disabled: a ps-vk bearer is passed through as before', async () => {
    process.env.PS_VIRTUAL_KEYS_ENABLED = 'false';
    upstream(CHAT, chatOk);
    await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(resolveRequests).toHaveLength(0);
    expect(bearer(upstreamCalls[0])).toBe(`Bearer ${VK}`);
  });

  test('misconfigured (https required for a remote collector): 500', async () => {
    delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(res.status).toBe(500);
    expect(((await res.json()) as any).error.code).toBe(
      'virtual_keys_misconfigured'
    );
    expect(resolveRequests).toHaveLength(0);
  });
});

describe('limits on the key and rejected credentials (#343 follow-up)', () => {
  const headers = {
    authorization: `Bearer ${VK}`,
    'x-portkey-provider': 'openai',
  };

  test("the key's own rpm limit holds on its id, without any policy rule", async () => {
    resetRateLimitRuntime();
    setLocalRateLimits(null);
    virtualKeyCollector(() =>
      json(
        resolution({
          virtual_key: { id: 'vk-limited', rate_limits: { rpm: 1 } },
        })
      )
    );
    upstream(CHAT, chatOk);
    const first = await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(first.status).toBe(200);
    // X-PS-Team cannot move the call out of the key's counter.
    const second = await post(app, '/v1/chat/completions', CHAT_BODY, {
      ...headers,
      'x-ps-team': 'someone-else',
    });
    expect(second.status).toBe(429);
    expect(((await second.json()) as any).error.rule_id).toBe('virtual-key');
    expect(upstreamCalls).toHaveLength(1);
    resetRateLimitRuntime();
  });

  test('every pool credential rejected: a generic 502, never the provider body', async () => {
    virtualKeyCollector(() => json(resolution()));
    upstream(CHAT, (call) =>
      json(
        {
          error: {
            message: `Incorrect API key provided: ${bearer(call).slice(7, 14)}****${bearer(call).slice(-4)}`,
            code: 'invalid_api_key',
          },
        },
        401
      )
    );
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, headers);
    expect(res.status).toBe(502);
    const text = await res.text();
    expect(JSON.parse(text).error.code).toBe(
      'virtual_key_credentials_rejected'
    );
    expect(text).not.toContain('Incorrect API key');
    for (const secret of [OPENAI_1, OPENAI_2])
      expect(text).not.toContain(secret.slice(-4));
    expect(upstreamCalls).toHaveLength(2);
  });
});

describe('configs, realtime, batches and /v1/models (#343 remainder)', () => {
  const PLACEHOLDER = 'ps-virtual-key-pool-credential';
  const messageOk = () =>
    json({
      id: 'msg_1',
      type: 'message',
      role: 'assistant',
      model: 'claude-sonnet-4-5',
      content: [{ type: 'text', text: 'hi' }],
      stop_reason: 'end_turn',
      usage: { input_tokens: 3, output_tokens: 1 },
    });
  const get = (path: string, headers: Record<string, string>) =>
    app.request(path, { headers });
  const BATCH = {
    input_file_id: 'file-in',
    endpoint: '/v1/chat/completions',
    completion_window: '24h',
  };
  const FILE = /api\.openai\.com\/v1\/files\/file-in\/content$/;
  const BATCHES = /api\.openai\.com\/v1\/batches$/;
  const jsonl = (models: (string | undefined)[]) =>
    new Response(
      models
        .map((model, i) =>
          JSON.stringify({
            custom_id: `r${i}`,
            method: 'POST',
            url: '/v1/chat/completions',
            body: { ...(model ? { model } : {}), messages: [] },
          })
        )
        .join('\n') + '\n',
      { status: 200, headers: { 'content-type': 'application/octet-stream' } }
    );
  const batchOk = () =>
    json({
      id: 'batch_1',
      object: 'batch',
      endpoint: '/v1/chat/completions',
      input_file_id: 'file-in',
      completion_window: '24h',
      status: 'validating',
    });

  // These cover configs, limits and allowed_models; object isolation
  // (which reads every batch input file) is covered in virtualKeyObjects.
  beforeEach(() => {
    process.env.PS_VIRTUAL_KEYS_OBJECT_ISOLATION = 'false';
  });
  afterEach(() => {
    delete process.env.PS_VIRTUAL_KEYS_BATCH_INPUT_MAX_BYTES;
    delete process.env.PS_VIRTUAL_KEYS_OBJECT_ISOLATION;
  });

  test('a fallback config sends each target with its own provider’s pool key', async () => {
    virtualKeyCollector(() => json(resolution()));
    upstream(CHAT, () => json({ error: { message: 'down' } }, 500));
    upstream(MESSAGES, messageOk);
    const res = await post(
      app,
      '/v1/chat/completions',
      { ...CHAT_BODY, max_tokens: 16 },
      {
        authorization: `Bearer ${VK}`,
        'x-ps-team': 'someone-elses-team',
        'x-portkey-config': JSON.stringify({
          strategy: { mode: 'fallback' },
          targets: [
            { provider: 'openai' },
            {
              provider: 'anthropic',
              override_params: { model: 'claude-sonnet-4-5' },
            },
          ],
        }),
      }
    );
    expect(res.status).toBe(200);
    const text = await res.text();
    for (const secret of [VK, OPENAI_1, OPENAI_2, ANTHROPIC_1])
      expect(text).not.toContain(secret);
    expect(upstreamCalls.map((u) => u.url)).toEqual([
      'https://api.openai.com/v1/chat/completions',
      'https://api.anthropic.com/v1/messages',
    ]);
    expect(bearer(upstreamCalls[0])).toBe(`Bearer ${OPENAI_1}`);
    expect(upstreamCalls[1].headers['x-api-key']).toBe(ANTHROPIC_1);
    // The OpenAI key never reaches Anthropic, nor the placeholder anyone.
    const sent = JSON.stringify(upstreamCalls);
    expect(sent).not.toContain(PLACEHOLDER);
    expect(sent).not.toContain(VK);
    expect(JSON.stringify(upstreamCalls[1])).not.toContain(OPENAI_1);
    for (const call of upstreamCalls)
      for (const h of Object.keys(call.headers))
        expect(h.startsWith('x-ps-')).toBe(false);
    await until(() => events.length > 0, 'telemetry event');
    const ev = events[events.length - 1];
    expect(ev.team).toBe(TEAM);
    expect(ev.project).toBe(PROJECT);
    expect(ev.api_key_fingerprint).toBe(sha16(ANTHROPIC_1));
    expect(JSON.stringify(events)).not.toContain(ANTHROPIC_1);
  });

  test('a loadbalance config cannot override the model past allowed_models', async () => {
    virtualKeyCollector(() =>
      json(resolution({ virtual_key: { allowed_models: ['gpt-4o-mini'] } }))
    );
    upstream(CHAT, chatOk);
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
      authorization: `Bearer ${VK}`,
      'x-portkey-config': JSON.stringify({
        strategy: { mode: 'loadbalance' },
        targets: [
          { provider: 'openai', override_params: { model: 'gpt-4.1' } },
        ],
      }),
    });
    expect(res.status).toBe(403);
    expect(((await res.json()) as any).error.code).toBe(
      'virtual_key_model_not_allowed'
    );
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a config naming a provider outside the pool is refused', async () => {
    virtualKeyCollector(() => json(resolution()));
    const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
      authorization: `Bearer ${VK}`,
      'x-portkey-config': JSON.stringify({
        strategy: { mode: 'fallback' },
        targets: [{ provider: 'openai' }, { provider: 'mistral-ai' }],
      }),
    });
    expect(res.status).toBe(403);
    expect(((await res.json()) as any).error.code).toBe(
      'virtual_key_provider_not_allowed'
    );
    expect(upstreamCalls).toHaveLength(0);
  });

  test('configs that could move the host or bring credentials or hooks are refused', async () => {
    virtualKeyCollector(() => json(resolution()));
    const nested = (target: Record<string, unknown>) =>
      JSON.stringify({
        strategy: { mode: 'fallback' },
        targets: [
          { provider: 'openai' },
          { strategy: { mode: 'single' }, targets: [target] },
        ],
      });
    for (const config of [
      nested({ provider: 'openai', custom_host: 'https://attacker.example' }),
      nested({ provider: 'openai', customHost: 'attacker.example' }),
      nested({ provider: 'openai', custom__host: 'attacker.example' }),
      nested({ provider: 'openai', api_key: 'sk-mine' }),
      nested({ provider: 'openai', virtual_key: 'vk-upstream' }),
      nested({
        provider: 'openai',
        before_request_hooks: [{ id: 'h', checks: [] }],
      }),
      nested({
        provider: 'openai',
        oauth_token_url: 'https://attacker.example/token',
      }),
      nested({ provider: 'azure-openai', resource_name: 'evil.example/x?' }),
      nested({ provider: 'vertex-ai', vertex_service_account_json: {} }),
      JSON.stringify({ provider: 'openai', url_to_fetch: 'x' }),
      'pc-saved-config-id',
      '[1]',
    ]) {
      const res = await post(app, '/v1/chat/completions', CHAT_BODY, {
        authorization: `Bearer ${VK}`,
        'x-portkey-config': config,
      });
      expect([config, res.status]).toEqual([config, 400]);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_config_not_allowed'
      );
    }
    expect(resolveRequests).toHaveLength(0);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('realtime is refused whatever header carries the key', async () => {
    virtualKeyCollector(() => json(resolution()));
    for (const h of <Record<string, string>[]>[
      { authorization: `Bearer ${VK}` },
      { 'x-ps-virtual-key': VK },
      { 'x-api-key': VK },
    ]) {
      const res = await get('/v1/realtime?model=gpt-4o-realtime-preview', {
        ...h,
        // (No upgrade header: app.request has no socket for the Node
        // runtime's upgrade wrapper, which turns this 400 into an HTTP 400
        // on the socket.)
        'x-portkey-provider': 'openai',
      });
      expect(res.status).toBe(400);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_unsupported_route'
      );
    }
    expect(resolveRequests).toHaveLength(0);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('GET /v1/models with a multi-provider pool picks the first credential’s provider', async () => {
    upstream(/^https:\/\/api\.openai\.com\/v1\/models(\?|$)/, () =>
      json({
        object: 'list',
        data: [
          {
            id: 'gpt-4o-mini',
            object: 'model',
            created: 1,
            owned_by: 'openai',
          },
        ],
      })
    );
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models/, () =>
      json({ data: [], has_more: false, first_id: null, last_id: null })
    );
    virtualKeyCollector(() => json(resolution()));
    for (let i = 0; i < 2; i++) {
      const res = await get('/v1/models', { authorization: `Bearer ${VK}` });
      expect(res.status).toBe(200);
    }
    expect(upstreamCalls.map((u) => new URL(u.url).host)).toEqual([
      'api.openai.com',
      'api.openai.com',
    ]);
    expect(bearer(upstreamCalls[0])).toMatch(/^Bearer sk-proj-pool-/);

    // Pool order decides: anthropic first.
    defaultResolver.clear();
    upstreamCalls.length = 0;
    virtualKeyCollector(() =>
      json(
        resolution({
          credentials: [
            cred('c3', 'anthropic', ANTHROPIC_1),
            cred('c1', 'openai', OPENAI_1),
          ],
        })
      )
    );
    const res = await get('/v1/models', {
      'x-api-key': VK,
      'anthropic-version': '2023-06-01',
    });
    expect(res.status).toBe(200);
    expect(upstreamCalls).toHaveLength(1);
    expect(new URL(upstreamCalls[0].url).host).toBe('api.anthropic.com');
    expect(upstreamCalls[0].headers['x-api-key']).toBe(ANTHROPIC_1);

    // Other routes still need the provider named.
    const chat = await post(app, '/v1/chat/completions', CHAT_BODY, {
      authorization: `Bearer ${VK}`,
    });
    expect(chat.status).toBe(400);
    expect(((await chat.json()) as any).error.code).toBe('provider_required');
  });

  describe('batches with allowed_models', () => {
    const headers = {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
    };
    beforeEach(() => {
      virtualKeyCollector(() =>
        json(resolution({ virtual_key: { allowed_models: ['gpt-4o-mini'] } }))
      );
    });

    test('every line of the input file allowed: the batch is created with the same key', async () => {
      upstream(FILE, () => jsonl(['gpt-4o-mini', 'gpt-4o-mini']));
      upstream(BATCHES, batchOk);
      const res = await post(app, '/v1/batches', BATCH, headers);
      expect(res.status).toBe(200);
      expect(((await res.json()) as any).id).toBe('batch_1');
      expect(upstreamCalls.map((u) => [u.method, u.url])).toEqual([
        ['GET', 'https://api.openai.com/v1/files/file-in/content'],
        ['POST', 'https://api.openai.com/v1/batches'],
      ]);
      expect(bearer(upstreamCalls[0])).toBe(bearer(upstreamCalls[1]));
      expect(bearer(upstreamCalls[0])).toMatch(/^Bearer sk-proj-pool-/);
    });

    test('one disallowed or missing model refuses the batch before it is created', async () => {
      for (const models of [
        ['gpt-4o-mini', 'gpt-4.1'],
        ['gpt-4o-mini', undefined],
      ]) {
        upstreamCalls.length = 0;
        upstream(FILE, () => jsonl(models));
        upstream(BATCHES, batchOk);
        const res = await post(app, '/v1/batches', BATCH, headers);
        expect(res.status).toBe(403);
        const body = (await res.json()) as any;
        expect(body.error.code).toBe('virtual_key_model_not_allowed');
        expect(body.error.message).toMatch(/line 2/i);
        expect(upstreamCalls.map((u) => u.method)).toEqual(['GET']);
      }
    });

    test('an input file that cannot be read refuses the batch, without the provider body', async () => {
      upstream(FILE, () =>
        json({ error: { message: 'No such file: file-in (org-secret)' } }, 404)
      );
      upstream(BATCHES, batchOk);
      let res = await post(app, '/v1/batches', BATCH, headers);
      expect(res.status).toBe(502);
      const text = await res.text();
      expect(JSON.parse(text).error.code).toBe(
        'virtual_key_batch_input_unverified'
      );
      expect(text).not.toContain('org-secret');

      process.env.PS_VIRTUAL_KEYS_BATCH_INPUT_MAX_BYTES = '10';
      upstream(FILE, () => jsonl(['gpt-4o-mini']));
      res = await post(app, '/v1/batches', BATCH, headers);
      expect(res.status).toBe(502);
      expect(upstreamCalls.filter((u) => u.method === 'POST')).toHaveLength(0);

      res = await post(
        app,
        '/v1/batches',
        { ...BATCH, input_file_id: '../../v1/chat/completions' },
        headers
      );
      expect(res.status).toBe(400);
    });

    test('a job-level model (Bedrock) must be named and allowed; other providers stay refused', async () => {
      virtualKeyCollector(() =>
        json(
          resolution({
            virtual_key: { allowed_models: ['gpt-4o-mini'] },
            credentials: [
              cred('c1', 'openai', OPENAI_1),
              cred('c4', 'bedrock', 'bedrock-pool-key'),
              cred('c3', 'anthropic', ANTHROPIC_1),
            ],
          })
        )
      );
      for (const [provider, body] of <[string, any][]>[
        ['bedrock', BATCH],
        ['bedrock', { ...BATCH, model: 'anthropic.claude-3-haiku' }],
        ['anthropic', BATCH],
      ]) {
        const res = await post(app, '/v1/batches', body, {
          ...headers,
          'x-portkey-provider': provider,
          'x-portkey-aws-region': 'us-east-1',
        });
        expect([provider, res.status]).toEqual([provider, 403]);
        expect(((await res.json()) as any).error.code).toBe(
          'virtual_key_model_not_allowed'
        );
      }
      expect(upstreamCalls).toHaveLength(0);
    });
  });

  test("batch creation counts against the key's own rpm", async () => {
    resetRateLimitRuntime();
    setLocalRateLimits(null);
    virtualKeyCollector(() =>
      json(
        resolution({
          virtual_key: { id: 'vk-batch-limited', rate_limits: { rpm: 1 } },
        })
      )
    );
    upstream(BATCHES, batchOk);
    const headers = {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
    };
    expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(200);
    const second = await post(app, '/v1/batches', BATCH, headers);
    expect(second.status).toBe(429);
    expect(((await second.json()) as any).error.rule_id).toBe('virtual-key');
    expect(upstreamCalls).toHaveLength(1);
    // Reading a batch is not counted.
    upstream(/api\.openai\.com\/v1\/batches\/batch_1$/, batchOk);
    expect((await get('/v1/batches/batch_1', headers)).status).toBe(200);
    resetRateLimitRuntime();
  });

  describe("batch tokens count against the key's tpd", () => {
    const headers = {
      authorization: `Bearer ${VK}`,
      'x-portkey-provider': 'openai',
    };
    const LINE = {
      custom_id: 'r',
      method: 'POST',
      url: '/v1/chat/completions',
      body: {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello there, batch' }],
        max_tokens: 100,
      },
    };
    const PER_LINE = batchLineTokens(LINE, '/v1/chat/completions');
    const lines =
      (n: number, line: unknown = LINE) =>
      () =>
        new Response(
          Array.from({ length: n }, () => JSON.stringify(line)).join('\n') +
            '\n',
          { status: 200 }
        );
    const twoLines = lines(2);
    const keyWith = (id: string, rateLimits: Record<string, number>) =>
      virtualKeyCollector(() =>
        json(resolution({ virtual_key: { id, rate_limits: rateLimits } }))
      );
    const tpdRefusal = async (res: Response) => {
      expect(res.status).toBe(429);
      const body = (await res.json()) as any;
      expect(body.error).toMatchObject({
        code: 'rate_limit_exceeded',
        rule_id: 'virtual-key',
        limit: 'tpd',
      });
      // The batch's own estimate is not echoed.
      expect(body.error.message).not.toMatch(/estimated \d/);
    };
    beforeEach(() => {
      resetRateLimitRuntime();
      setLocalRateLimits(null);
      delete process.env.PS_VIRTUAL_KEYS_BATCH_DEFAULT_OUTPUT_TOKENS;
    });
    afterAll(() => resetRateLimitRuntime());

    test('the estimate of every line is charged before the batch is created; one that does not fit is refused', async () => {
      expect(PER_LINE).toBeGreaterThan(100);
      keyWith('vk-batch-tpd', { tpd: PER_LINE * 3 });
      upstream(FILE, twoLines);
      upstream(BATCHES, batchOk);
      expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(200);
      expect(upstreamCalls.map((u) => u.method)).toEqual(['GET', 'POST']);
      upstreamCalls.length = 0;
      await tpdRefusal(await post(app, '/v1/batches', BATCH, headers));
      // The file was read (until the estimate passed what is left), the
      // batch never created.
      expect(upstreamCalls.map((u) => u.method)).toEqual(['GET']);
    });

    test('a counter with nothing left refuses the batch without reading the file', async () => {
      keyWith('vk-batch-full', { tpd: PER_LINE * 2 });
      upstream(FILE, twoLines);
      upstream(BATCHES, batchOk);
      expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(200);
      upstreamCalls.length = 0;
      await tpdRefusal(await post(app, '/v1/batches', BATCH, headers));
      expect(upstreamCalls).toHaveLength(0);
    });

    test('a large file over the allowance is refused, and nothing is charged', async () => {
      keyWith('vk-batch-big', { tpd: PER_LINE * 2 });
      upstream(FILE, lines(5000));
      upstream(BATCHES, batchOk);
      await tpdRefusal(await post(app, '/v1/batches', BATCH, headers));
      expect(upstreamCalls.filter((u) => u.method === 'POST')).toHaveLength(0);
      // Nothing was charged: a two-line batch still fits.
      upstream(FILE, twoLines);
      expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(200);
    });

    test('POST /v1/batches/ (trailing slash) is a batch create, counted the same way', async () => {
      keyWith('vk-batch-slash', { tpd: PER_LINE * 3 });
      upstream(FILE, twoLines);
      upstream(BATCHES, batchOk);
      expect((await post(app, '/v1/batches/', BATCH, headers)).status).toBe(
        200
      );
      expect(upstreamCalls.map((u) => [u.method, u.url])).toEqual([
        ['GET', 'https://api.openai.com/v1/files/file-in/content'],
        ['POST', 'https://api.openai.com/v1/batches'],
      ]);
      upstreamCalls.length = 0;
      await tpdRefusal(await post(app, '/v1/batches/', BATCH, headers));
      expect(upstreamCalls.filter((u) => u.method === 'POST')).toHaveLength(0);
    });

    test('batch and job creates through the proxy, and fine-tuning jobs, are refused for a key with tpd', async () => {
      virtualKeyCollector(() =>
        json(
          resolution({
            virtual_key: { id: 'vk-batch-proxy', rate_limits: { tpd: 1e9 } },
            credentials: [
              cred('c1', 'openai', OPENAI_1),
              cred('c4', 'bedrock', 'bedrock-pool-key'),
              cred('c5', 'vertex-ai', 'vertex-pool-key'),
              cred('c3', 'anthropic', ANTHROPIC_1),
            ],
          })
        )
      );
      upstream(/./, batchOk);
      for (const [path, provider, body] of <[string, string, any][]>[
        ['/v1/proxy/batches', 'openai', BATCH],
        ['/v1/proxy/model-invocation-job', 'bedrock', {}],
        [
          '/v1/proxy/projects/p/locations/us-central1/batchPredictionJobs',
          'vertex-ai',
          {},
        ],
        ['/v1/messages/batches', 'anthropic', { requests: [] }],
        ['/v1/fine_tuning/jobs', 'openai', { training_file: 'file-in' }],
        // Odd spellings fall to the proxy catch-all: refused all the same.
        ['/v1/batches//', 'openai', BATCH],
        ['/v1/batches/x', 'openai', BATCH],
        ['/v1/fine_tuning//jobs', 'openai', { training_file: 'file-in' }],
      ]) {
        const res = await post(app, path, body, {
          authorization: `Bearer ${VK}`,
          'x-portkey-provider': provider,
          'x-portkey-aws-region': 'us-east-1',
        });
        expect([path, res.status]).toEqual([path, 403]);
        expect(((await res.json()) as any).error.code).toBe(
          'virtual_key_tpd_unmetered_route'
        );
      }
      expect(upstreamCalls).toHaveLength(0);
    });

    test('tpm does not count batch tokens, and no file is read for it', async () => {
      keyWith('vk-batch-tpm', { tpm: 1 });
      upstream(BATCHES, batchOk);
      expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(200);
      expect(upstreamCalls.map((u) => u.method)).toEqual(['POST']);
    });

    test('a create the provider refuses gives the tokens back', async () => {
      keyWith('vk-batch-refund', { tpd: PER_LINE * 3 });
      upstream(FILE, twoLines);
      upstream(BATCHES, () => json({ error: { message: 'bad' } }, 400));
      expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(400);
      upstream(BATCHES, batchOk);
      expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(200);
    });

    test("a line that does not call the batch's endpoint refuses the batch", async () => {
      keyWith('vk-batch-url', { tpd: 1e9 });
      upstream(FILE, lines(1, { ...LINE, url: '/v1/embeddings' }));
      upstream(BATCHES, batchOk);
      const res = await post(app, '/v1/batches', BATCH, headers);
      expect(res.status).toBe(400);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_batch_input_invalid'
      );
      const noEndpoint = await post(
        app,
        '/v1/batches',
        { ...BATCH, endpoint: undefined },
        headers
      );
      expect(noEndpoint.status).toBe(400);
      expect(upstreamCalls.filter((u) => u.method === 'POST')).toHaveLength(0);
    });

    test('a provider whose batch input cannot be read is refused for a key with tpd', async () => {
      virtualKeyCollector(() =>
        json(
          resolution({
            virtual_key: { id: 'vk-batch-bedrock', rate_limits: { tpd: 1e6 } },
            credentials: [cred('c4', 'bedrock', 'bedrock-pool-key')],
          })
        )
      );
      const res = await post(
        app,
        '/v1/batches',
        { ...BATCH, model: 'anthropic.claude-3-haiku' },
        {
          authorization: `Bearer ${VK}`,
          'x-portkey-provider': 'bedrock',
          'x-portkey-aws-region': 'us-east-1',
        }
      );
      expect(res.status).toBe(403);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_batch_tokens_uncountable'
      );
      expect(upstreamCalls).toHaveLength(0);
    });

    test('lines: the whole body counts as input, output is max tokens (else the ceiling) times n', () => {
      const body = { model: 'm', input: 'a'.repeat(40) };
      const input = Math.ceil(JSON.stringify(body).length / 4);
      expect(batchLineTokens({ body }, '/v1/embeddings')).toBe(input);
      // Tools, images and the like count: they are in the body.
      const withTools = { ...LINE.body, tools: [{ x: 'y'.repeat(400) }] };
      expect(
        batchLineTokens({ body: withTools }, '/v1/chat/completions')
      ).toBeGreaterThan(PER_LINE + 100);
      const n3 = { ...LINE.body, n: 3 };
      expect(batchLineTokens({ body: n3 }, '/v1/chat/completions')).toBe(
        Math.ceil(JSON.stringify(n3).length / 4) + 300
      );
      const { max_tokens: _, ...noMax } = LINE.body;
      const noMaxInput = Math.ceil(JSON.stringify(noMax).length / 4);
      expect(batchLineTokens({ body: noMax }, '/v1/chat/completions')).toBe(
        noMaxInput + DEFAULT_BATCH_OUTPUT_TOKENS
      );
      expect(
        batchLineTokens({ body: noMax }, '/v1/chat/completions', 1000)
      ).toBe(noMaxInput + 1000);
      // The largest max field set wins.
      const both = { ...noMax, max_tokens: 0, max_completion_tokens: 100000 };
      expect(batchLineTokens({ body: both }, '/v1/chat/completions')).toBe(
        Math.ceil(JSON.stringify(both).length / 4) + 100000
      );
      // Azure OpenAI's paths have no /v1.
      expect(batchEndpoint('/chat/completions')).toBe('/v1/chat/completions');
      expect(batchEndpoint('/v1/../admin')).toBeUndefined();
    });
  });

  describe('review fixes: overrides, fan-out, credentials, limits', () => {
    const chatWith = (config: unknown, extra: Record<string, string> = {}) =>
      post(app, '/v1/chat/completions', CHAT_BODY, {
        authorization: `Bearer ${VK}`,
        'x-portkey-config': JSON.stringify(config),
        ...extra,
      });

    test('override_params cannot swap the batch input file (or anything but the model)', async () => {
      virtualKeyCollector(() =>
        json(resolution({ virtual_key: { allowed_models: ['gpt-4o-mini'] } }))
      );
      upstream(FILE, () => jsonl(['gpt-4o-mini']));
      upstream(BATCHES, batchOk);
      const res = await post(app, '/v1/batches', BATCH, {
        authorization: `Bearer ${VK}`,
        'x-portkey-config': JSON.stringify({
          provider: 'openai',
          override_params: { input_file_id: 'file-other' },
        }),
      });
      expect(res.status).toBe(400);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_config_not_allowed'
      );
      for (const params of [{ max_tokens: 100000 }, { n: 50 }]) {
        const r = await chatWith({
          targets: [{ provider: 'openai', override_params: params }],
          strategy: { mode: 'fallback' },
        });
        expect(r.status).toBe(400);
      }
      expect(upstreamCalls).toHaveLength(0);
    });

    test('a config cannot retry or fall back on success, retry without bound, or fan out', async () => {
      virtualKeyCollector(() => json(resolution()));
      upstream(CHAT, chatOk);
      const many = Array.from({ length: 11 }, () => ({ provider: 'openai' }));
      for (const config of [
        { provider: 'openai', retry: { attempts: 3, on_status_codes: [200] } },
        { provider: 'openai', retry: { attempts: 50 } },
        {
          strategy: { mode: 'fallback', on_status_codes: [200, 429] },
          targets: [{ provider: 'openai' }, { provider: 'openai' }],
        },
        {
          strategy: { mode: 'fallback' },
          targets: [{ provider: 'openai', on_status_codes: [201] }],
        },
        { strategy: { mode: 'loadbalance' }, targets: many },
        {
          strategy: { mode: 'fallback' },
          targets: Array.from({ length: 4 }, () => ({
            strategy: { mode: 'fallback' },
            targets: [{ provider: 'openai' }, { provider: 'openai' }],
          })),
        },
      ]) {
        const res = await chatWith(config);
        expect([JSON.stringify(config).slice(0, 60), res.status]).toEqual([
          JSON.stringify(config).slice(0, 60),
          400,
        ]);
      }
      expect(upstreamCalls).toHaveLength(0);
      const ok = await chatWith({
        provider: 'openai',
        retry: { attempts: 5, on_status_codes: [429, 503] },
      });
      expect(ok.status).toBe(200);
      expect(upstreamCalls).toHaveLength(1);
    });

    test('credential and ambient-auth options are refused', async () => {
      virtualKeyCollector(() => json(resolution()));
      for (const extra of [
        { azure_ad_token: 'eyJabc' },
        { aws_access_key_id: 'AKIAEXAMPLE' },
        { aws_secret_access_key: 'secret' },
        { azure_auth_mode: 'managed' },
        { aws_auth_type: 'serviceRole' },
        { openai_auth_type: 'workload' },
        { azure_entra_client_id: 'abc' },
        { azure_entra_tenant_id: 'abc' },
      ]) {
        const res = await chatWith({ provider: 'openai', ...extra });
        expect([extra, res.status]).toEqual([extra, 400]);
      }
      expect(upstreamCalls).toHaveLength(0);
    });

    test('a model rate rule counts the model a config overrides to', async () => {
      resetRateLimitRuntime();
      setLocalRateLimits(
        parseRateLimitSection({
          version: 1,
          rules: [
            {
              id: 'big-model',
              scope: 'virtual_key',
              match: { model: 'gpt-4.1' },
              rpm: 1,
            },
          ],
        })
      );
      virtualKeyCollector(() => json(resolution()));
      upstream(CHAT, chatOk);
      const config = {
        strategy: { mode: 'fallback' },
        targets: [
          { provider: 'openai', override_params: { model: 'gpt-4.1' } },
        ],
      };
      expect((await chatWith(config)).status).toBe(200);
      const second = await chatWith(config);
      expect(second.status).toBe(429);
      expect(((await second.json()) as any).error.rule_id).toBe('big-model');
      setLocalRateLimits(null);
      resetRateLimitRuntime();
    });

    test("POST /v1/batches/ with a trailing slash counts against the key's rpm", async () => {
      resetRateLimitRuntime();
      setLocalRateLimits(null);
      virtualKeyCollector(() =>
        json(
          resolution({
            virtual_key: { id: 'vk-slash', rate_limits: { rpm: 1 } },
          })
        )
      );
      upstream(/api\.openai\.com\/v1\/batches\/?$/, batchOk);
      const headers = {
        authorization: `Bearer ${VK}`,
        'x-portkey-provider': 'openai',
      };
      expect((await post(app, '/v1/batches', BATCH, headers)).status).toBe(200);
      const second = await post(app, '/v1/batches/', BATCH, headers);
      expect(second.status).toBe(429);
      resetRateLimitRuntime();
    });

    test('the batch input check reads the file the request will really use', async () => {
      upstream(FILE, () => jsonl(['gpt-4o-mini']));
      upstream(/api\.openai\.com\/v1\/files\/file-other\/content$/, () =>
        jsonl(['gpt-4o-mini', 'o3'])
      );
      const mini = new Hono().post('/v1/batches', async (c) => {
        const refused = await batchInputDenied(
          c,
          {
            provider: 'openai',
            apiKey: 'sk-pool',
            overrideParams: { input_file_id: 'file-other' } as any,
          },
          BATCH,
          ['gpt-4o-mini']
        );
        return refused ?? c.text('ok');
      });
      const res = await mini.request('http://gw/v1/batches', {
        method: 'POST',
      });
      expect(res.status).toBe(403);
      expect(upstreamCalls.map((u) => u.url)).toEqual([
        expect.stringContaining('/files/file-other/content'),
      ]);
    });

    test('a batch input line longer than the cap fails closed; long files stream linearly', async () => {
      virtualKeyCollector(() =>
        json(resolution({ virtual_key: { allowed_models: ['gpt-4o-mini'] } }))
      );
      upstream(BATCHES, batchOk);
      const headers = {
        authorization: `Bearer ${VK}`,
        'x-portkey-provider': 'openai',
      };
      const chunked = (parts: string[]) =>
        new Response(
          new ReadableStream({
            start(controller) {
              const enc = new TextEncoder();
              for (const part of parts) controller.enqueue(enc.encode(part));
              controller.close();
            },
          }),
          { status: 200 }
        );
      const piece = 'x'.repeat(1024 * 1024);
      upstream(FILE, () =>
        chunked(
          Array.from({ length: MAX_LINE_BYTES / piece.length + 1 }, () => piece)
        )
      );
      const res = await post(app, '/v1/batches', BATCH, headers);
      expect(res.status).toBe(502);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_batch_input_unverified'
      );

      // 20k lines split across many small chunks, one line spanning chunks.
      const line =
        JSON.stringify({
          url: '/v1/chat/completions',
          body: { model: 'gpt-4o-mini' },
        }) + '\n';
      const all = line.repeat(20000);
      const parts: string[] = [];
      for (let i = 0; i < all.length; i += 7001)
        parts.push(all.slice(i, i + 7001));
      upstreamCalls.length = 0;
      upstream(FILE, () => chunked(parts));
      const started = Date.now();
      const ok = await post(app, '/v1/batches', BATCH, headers);
      expect(ok.status).toBe(200);
      expect(Date.now() - started).toBeLessThan(5000);
    });
  });
});
