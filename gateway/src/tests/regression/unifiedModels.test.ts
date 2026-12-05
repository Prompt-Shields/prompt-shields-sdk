/**
 * Regression tests for the unified `GET /v1/models` (#79) through the whole
 * gateway app, offline. Claude Code lists models with an Anthropic SDK call:
 * `x-api-key` and `anthropic-version`, plus the gateway's provider header
 * (set with `ANTHROPIC_CUSTOM_HEADERS`). It must get Anthropic's list shape
 * whichever provider serves it; every other caller keeps OpenAI's shape.
 * Also checks that the legacy control-plane `modelsHandler`, mounted earlier
 * on the same path, does not shadow the unified handler, that a request
 * naming no provider is answered from the gateway's model catalog, and that
 * a virtual key's allowed_models filters the list.
 */
jest.mock('jose', () => ({}));

import {
  json,
  resetHarness,
  upstream,
  upstreamCalls,
  virtualKeyCollector,
} from './harness';
import app from '../../index';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';

const anthropicList = {
  data: [
    {
      type: 'model',
      id: 'claude-sonnet-4-5',
      display_name: 'Claude Sonnet 4.5',
      created_at: '2025-09-29T00:00:00Z',
    },
  ],
  has_more: true,
  first_id: 'claude-sonnet-4-5',
  last_id: 'claude-sonnet-4-5',
};

const openAIList = {
  object: 'list',
  data: [
    { id: 'gpt-4o', object: 'model', created: 1715367049, owned_by: 'system' },
    { id: 'gpt-4o-mini', object: 'model', created: 1721172741, owned_by: 'x' },
    { id: 'o3', object: 'model', created: 1744225308, owned_by: 'system' },
  ],
};

/** The headers an Anthropic SDK (Claude Code) sends, plus the provider. */
const claudeCode = (provider: string, key: Record<string, string>) => ({
  'anthropic-version': '2023-06-01',
  'x-portkey-provider': provider,
  ...key,
});

const list = (path: string, headers: Record<string, string>) =>
  app.request(path, { headers });

beforeEach(() => resetHarness());

describe('GET /v1/models (#79)', () => {
  test('Claude Code on Anthropic: native list and paging passed through', async () => {
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models/, () =>
      json(anthropicList)
    );
    const res = await list(
      '/v1/models?limit=1&after_id=claude-opus-4-1',
      claudeCode('anthropic', { 'x-api-key': 'sk-ant-regression' })
    );
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual(anthropicList);
    const sent = upstreamCalls[0];
    expect(sent.method).toBe('GET');
    expect(sent.url).toBe(
      'https://api.anthropic.com/v1/models?limit=1&after_id=claude-opus-4-1'
    );
    expect(sent.headers['x-api-key']).toBe('sk-ant-regression');
    expect(sent.headers['anthropic-version']).toBe('2023-06-01');
  });

  test('Claude Code on OpenAI: Anthropic shape, paged by the gateway', async () => {
    // OpenAI ignores the paging parameters and returns the whole list.
    upstream(/^https:\/\/api\.openai\.com\/v1\/models(\?|$)/, () =>
      json(openAIList)
    );
    const res = await list(
      '/v1/models?limit=2',
      claudeCode('openai', { authorization: 'Bearer sk-regression' })
    );
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      data: [
        {
          type: 'model',
          id: 'gpt-4o',
          display_name: 'gpt-4o',
          created_at: new Date(1715367049 * 1000).toISOString(),
        },
        {
          type: 'model',
          id: 'gpt-4o-mini',
          display_name: 'gpt-4o-mini',
          created_at: new Date(1721172741 * 1000).toISOString(),
        },
      ],
      has_more: true,
      first_id: 'gpt-4o',
      last_id: 'gpt-4o-mini',
    });
    expect(upstreamCalls).toHaveLength(1);
  });

  test('OpenAI shape stays the default, also for an Anthropic provider', async () => {
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models/, () =>
      json(anthropicList)
    );
    const res = await list('/v1/models', {
      'x-portkey-provider': 'anthropic',
      'x-api-key': 'sk-ant-regression',
    });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      object: 'list',
      data: [
        {
          id: 'claude-sonnet-4-5',
          object: 'model',
          created: Date.parse('2025-09-29T00:00:00Z') / 1000,
          owned_by: 'system',
        },
      ],
    });
  });

  test('provider errors keep their status and body', async () => {
    const error = {
      type: 'error',
      error: { type: 'authentication_error', message: 'invalid x-api-key' },
    };
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models/, () =>
      json(error, 401)
    );
    const res = await list(
      '/v1/models',
      claudeCode('anthropic', { 'x-api-key': 'bad' })
    );
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual(error);
  });

  test('retrieve on Anthropic: native object passed through', async () => {
    const model = {
      type: 'model',
      id: 'model-a',
      display_name: 'Model A',
      created_at: '2025-01-01T00:00:00Z',
    };
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models\/model-a$/, () =>
      json(model)
    );
    const res = await list(
      '/v1/models/model-a',
      claudeCode('anthropic', { 'x-api-key': 'sk-ant-regression' })
    );
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual(model);
    expect(upstreamCalls[0].method).toBe('GET');
    expect(upstreamCalls[0].headers['x-api-key']).toBe('sk-ant-regression');
  });

  test('retrieve on OpenAI: Anthropic shape for Claude Code, OpenAI otherwise', async () => {
    const model = {
      id: 'model-b',
      object: 'model',
      created: 1700000000,
      owned_by: 'org',
    };
    upstream(/^https:\/\/api\.openai\.com\/v1\/models\/model-b$/, () =>
      json(model)
    );
    const res = await list(
      '/v1/models/model-b',
      claudeCode('openai', { authorization: 'Bearer sk-regression' })
    );
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      type: 'model',
      id: 'model-b',
      display_name: 'model-b',
      created_at: new Date(1700000000 * 1000).toISOString(),
    });
    const plain = await list('/v1/models/model-b', {
      'x-portkey-provider': 'openai',
      authorization: 'Bearer sk-regression',
    });
    expect(await plain.json()).toEqual(model);
  });

  test('retrieve: provider errors keep their status and body', async () => {
    const error = {
      type: 'error',
      error: { type: 'not_found_error', message: 'model: nope' },
    };
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models\/nope$/, () =>
      json(error, 404)
    );
    const res = await list(
      '/v1/models/nope',
      claudeCode('anthropic', { 'x-api-key': 'sk-ant-regression' })
    );
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual(error);
  });

  test('retrieve keeps the proxy guardrail gate for ids with slashes', async () => {
    // With guardrails configured, the /v1 catch-all refuses a GET it cannot
    // classify as model lookup; the models route must not widen that.
    upstream(/^https:\/\/api\.openai\.com\/v1\/models\//, () =>
      json({ id: 'x', object: 'model', created: 0, owned_by: 'system' })
    );
    const guarded = {
      'x-portkey-config': JSON.stringify({
        provider: 'openai',
        api_key: 'sk-regression',
        input_guardrails: [
          {
            'default.contains': { words: ['X'], operator: 'none' },
            deny: true,
          },
        ],
      }),
    };
    // Refused before any target, also when an unguarded target comes first.
    const fallback = {
      'x-portkey-config': JSON.stringify({
        strategy: { mode: 'fallback' },
        targets: [
          { provider: 'openai', api_key: 'sk-regression' },
          JSON.parse(guarded['x-portkey-config']),
        ],
      }),
    };
    const first = await list('/v1/models/org/x', fallback);
    expect(first.status).toBe(400);
    expect(upstreamCalls).toHaveLength(0);
    const nested = await list('/v1/models/org/x', guarded);
    expect(nested.status).toBe(400);
    expect(((await nested.json()) as any).error.code).toBe(
      'unsupported_guardrail'
    );
    expect(upstreamCalls).toHaveLength(0);
    // A plain model id is a lookup with no content and still proxies.
    const plain = await list('/v1/models/gpt-4o', guarded);
    expect(plain.status).toBe(200);
    expect(upstreamCalls).toHaveLength(1);
  });

  test('without a provider or config: the model catalog, nothing called', async () => {
    const res = await list('/v1/models?limit=3', {
      'anthropic-version': '2023-06-01',
      'x-api-key': 'sk-ant-regression',
    });
    expect(res.status).toBe(200);
    expect(res.headers.get('x-ps-models-source')).toBe('catalog');
    const body: any = await res.json();
    expect(body.data).toHaveLength(3);
    expect(body.data[0]).toEqual({
      type: 'model',
      id: expect.any(String),
      display_name: expect.any(String),
      created_at: expect.any(String),
    });
    expect(body.has_more).toBe(true);
    expect(upstreamCalls).toHaveLength(0);

    const one = await list('/v1/models/claude-haiku-4-5', {
      'anthropic-version': '2023-06-01',
    });
    expect(one.status).toBe(200);
    expect(((await one.json()) as any).id).toBe('claude-haiku-4-5');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('PS_MODELS_SOURCE=provider: without a provider it is a 400', async () => {
    process.env.PS_MODELS_SOURCE = 'provider';
    try {
      const res = await list('/v1/models', {
        'anthropic-version': '2023-06-01',
        'x-api-key': 'sk-ant-regression',
      });
      expect(res.status).toBe(400);
      expect(upstreamCalls).toHaveLength(0);
    } finally {
      delete process.env.PS_MODELS_SOURCE;
    }
  });
});

describe('GET /v1/models with a virtual key (#79, #343)', () => {
  const VK = 'ps-vk-models-0123456789abcdefghijklmnopqrstuvwxyz0';
  const resolution = (allowed: string[] | null) => ({
    active: true,
    cache_ttl_seconds: 30,
    virtual_key: {
      id: 'vk-models',
      name: 'claude-code',
      team_id: null,
      project_id: null,
      principal_id: null,
      user_id: null,
      allowed_models: allowed,
      strategy: 'round_robin',
      expires_at: null,
    },
    credentials: [
      {
        id: 'c1',
        provider: 'anthropic',
        label: 'c1',
        key_fingerprint: '0123456789abcdef',
        api_key: 'sk-ant-pool-key',
      },
    ],
    unavailable_credentials: [],
  });
  const nativeList = {
    data: ['claude-opus-4-5', 'claude-sonnet-4-5', 'claude-haiku-4-5'].map(
      (id) => ({
        type: 'model',
        id,
        display_name: id,
        created_at: '2025-10-01T00:00:00Z',
      })
    ),
    has_more: false,
    first_id: 'claude-opus-4-5',
    last_id: 'claude-haiku-4-5',
  };

  beforeEach(() => {
    defaultResolver.clear();
    poolState.reset();
    process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
    process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  });
  afterAll(() => {
    delete process.env.PS_VIRTUAL_KEYS_ENABLED;
    delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
  });

  test('Claude Code with only a virtual key sees only its allowed models', async () => {
    virtualKeyCollector(() =>
      json(resolution(['claude-sonnet-*', 'claude-haiku-*']))
    );
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models/, () =>
      json(nativeList)
    );
    // Claude Code: anthropic-version and the key in x-api-key, no provider
    // header (the pool holds one provider).
    const res = await list('/v1/models?limit=1', {
      'anthropic-version': '2023-06-01',
      'x-api-key': VK,
    });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      data: [
        {
          type: 'model',
          id: 'claude-sonnet-4-5',
          display_name: 'claude-sonnet-4-5',
          created_at: '2025-10-01T00:00:00.000Z',
        },
      ],
      has_more: true,
      first_id: 'claude-sonnet-4-5',
      last_id: 'claude-sonnet-4-5',
    });
    const sent = upstreamCalls[0];
    expect(sent.headers['x-api-key']).toBe('sk-ant-pool-key');
    expect(sent.url).toBe('https://api.anthropic.com/v1/models?limit=1000');
    expect(JSON.stringify(upstreamCalls)).not.toContain(VK);

    const denied = await list('/v1/models/claude-opus-4-5', {
      'anthropic-version': '2023-06-01',
      'x-api-key': VK,
    });
    expect(denied.status).toBe(404);
    expect(((await denied.json()) as any).error.type).toBe('not_found_error');
    expect(upstreamCalls).toHaveLength(1);
  });

  test('a key without allowed_models gets the provider list unchanged', async () => {
    virtualKeyCollector(() => json(resolution(null)));
    upstream(/^https:\/\/api\.anthropic\.com\/v1\/models/, () =>
      json(nativeList)
    );
    const res = await list('/v1/models', {
      'anthropic-version': '2023-06-01',
      'x-api-key': VK,
    });
    expect(await res.json()).toEqual(nativeList);
  });
});
