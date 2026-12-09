jest.mock('../utils/env', () => ({ Environment: () => ({}) }));
// The plugin registry pulls in ESM-only deps; no guardrails run here.
jest.mock('../../plugins', () => ({ plugins: {} }));

import { Hono } from 'hono';
import { requestValidator } from '../middlewares/requestValidator';
import { hooks } from '../middlewares/hooks';
import { VIRTUAL_KEY_CONTEXT } from '../middlewares/psVirtualKeys';
import {
  CatalogModel,
  CatalogQuery,
  MODEL_CATALOG,
  MODEL_CATALOG_VERSION,
  catalogModels,
  catalogModelsGate,
  catalogProviderId,
  createdFromId,
  modelsSource,
  modelVisible,
  namedProvider,
  restrictsModels,
  normaliseModelsResponse,
  unifiedModelHandler,
  unifiedModelsHandler,
} from './unifiedModelsHandler';

const NOW = new Date('2026-12-01T00:00:00Z');

const catalog: CatalogModel[] = [
  { id: 'gpt-4o', provider: 'openai', mode: 'chat' },
  { id: 'whisper-1', provider: 'openai', mode: 'audio_transcription' },
  {
    id: 'gpt-4-turbo',
    provider: 'openai',
    mode: 'chat',
    deprecationDate: '2026-10-23',
  },
  { id: 'claude-sonnet-4-20250514', provider: 'anthropic', mode: 'chat' },
  { id: 'mistral-large-latest', provider: 'mistral', mode: 'chat' },
  { id: 'gemini-2.5-pro', provider: 'google', mode: 'chat' },
  { id: 'gpt-oss-120b', provider: 'berget', mode: 'chat' },
  { id: 'gpt-oss-120b', provider: 'scaleway', mode: 'chat' },
];

const ids = (models: { id: string }[]) => models.map((m) => m.id);

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

describe('generated catalog', () => {
  test('is loaded, versioned and has ids, providers and modes', () => {
    expect(MODEL_CATALOG_VERSION).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(MODEL_CATALOG.length).toBeGreaterThan(10);
    for (const m of MODEL_CATALOG) {
      expect(typeof m.id).toBe('string');
      expect(m.id).not.toBe('');
      expect(typeof m.provider).toBe('string');
      expect(typeof m.mode).toBe('string');
    }
    expect(
      MODEL_CATALOG.some((m) => m.provider === 'anthropic' && m.mode === 'chat')
    ).toBe(true);
  });
});

describe('catalogModels', () => {
  test('drops deprecated models and keeps catalog order', () => {
    expect(ids(catalogModels({ anthropic: false, now: NOW }, catalog))).toEqual(
      [
        'gpt-4o',
        'whisper-1',
        'claude-sonnet-4-20250514',
        'mistral-large-latest',
        'gemini-2.5-pro',
        'gpt-oss-120b',
      ]
    );
    // Not yet past its deprecation date: still listed.
    expect(
      ids(
        catalogModels(
          { anthropic: false, now: new Date('2026-10-22T12:00:00Z') },
          catalog
        )
      )
    ).toContain('gpt-4-turbo');
  });

  test('one entry per id; the first provider owns a shared id', () => {
    const shared = catalogModels({ anthropic: false, now: NOW }, catalog).find(
      (m) => m.id === 'gpt-oss-120b'
    );
    expect(shared?.ownedBy).toBe('berget');
    const scw = catalogModels(
      { anthropic: false, provider: 'scaleway', now: NOW },
      catalog
    );
    expect(scw).toEqual([
      expect.objectContaining({ id: 'gpt-oss-120b', ownedBy: 'scaleway' }),
    ]);
  });

  test('the Anthropic shape lists chat models only', () => {
    expect(
      ids(catalogModels({ anthropic: true, now: NOW }, catalog))
    ).not.toContain('whisper-1');
  });

  test('a named gateway provider narrows the list (catalog ids mapped)', () => {
    expect(
      ids(
        catalogModels(
          { anthropic: false, provider: 'mistral-ai', now: NOW },
          catalog
        )
      )
    ).toEqual(['mistral-large-latest']);
    expect(
      ids(
        catalogModels(
          { anthropic: false, provider: 'vertex-ai', now: NOW },
          catalog
        )
      )
    ).toEqual(['gemini-2.5-pro']);
    expect(
      catalogModels({ anthropic: false, provider: 'groq', now: NOW }, catalog)
    ).toEqual([]);
  });

  test('allowed_models globs filter the list; null allows all', () => {
    expect(
      ids(
        catalogModels(
          { anthropic: false, allowed: ['gpt-*', 'claude-*'], now: NOW },
          catalog
        )
      )
    ).toEqual(['gpt-4o', 'claude-sonnet-4-20250514', 'gpt-oss-120b']);
    expect(
      catalogModels({ anthropic: false, allowed: [], now: NOW }, catalog)
    ).toEqual([]);
    expect(
      catalogModels({ anthropic: false, allowed: null, now: NOW }, catalog)
    ).toHaveLength(6);
  });

  test('OIDC group models and providers filter too, on top of the key', () => {
    const list = (q: Partial<CatalogQuery>) =>
      ids(catalogModels({ anthropic: false, now: NOW, ...q }, catalog));
    expect(list({ groupModels: ['gpt-4o', 'claude-*'] })).toEqual([
      'gpt-4o',
      'claude-sonnet-4-20250514',
    ]);
    // Gateway provider ids, mapped to catalog ids (mistral-ai -> mistral).
    expect(list({ groupProviders: ['mistral-ai', 'vertex-ai'] })).toEqual([
      'mistral-large-latest',
      'gemini-2.5-pro',
    ]);
    // Key and group: both must allow a model.
    expect(
      list({ allowed: ['gpt-*'], groupModels: ['gpt-oss-*', 'gpt-4o'] })
    ).toEqual(['gpt-4o', 'gpt-oss-120b']);
    // A shared id stays listed when the group may call any provider of it.
    expect(list({ groupProviders: ['scaleway'] })).toEqual(['gpt-oss-120b']);
  });

  test('modelVisible: provider responses are checked on the model alone', () => {
    const a = { groupModels: ['o3'], groupProviders: ['anthropic'] };
    expect(modelVisible(a, 'o3')).toBe(true);
    expect(modelVisible(a, 'o3', 'openai')).toBe(false);
    expect(modelVisible(a, 'gpt-4o')).toBe(false);
    expect(restrictsModels({ groupProviders: ['openai'] })).toBe(false);
    expect(restrictsModels({ groupModels: [] })).toBe(true);
  });
});

describe('helpers', () => {
  test('createdFromId reads a YYYYMMDD date, else 0', () => {
    expect(createdFromId('claude-sonnet-4-20250514')).toBe(
      Date.UTC(2025, 4, 14) / 1000
    );
    expect(createdFromId('anthropic.claude-3-haiku-20240307-v1:0')).toBe(
      Date.UTC(2024, 2, 7) / 1000
    );
    expect(createdFromId('gpt-4o')).toBe(0);
    expect(createdFromId('model-20251399')).toBe(0);
    expect(createdFromId('model-20250231')).toBe(0);
    expect(createdFromId('x-120250514')).toBe(0);
  });

  test('modelsSource defaults to auto and ignores junk', () => {
    expect(modelsSource(undefined)).toBe('auto');
    expect(modelsSource({})).toBe('auto');
    expect(modelsSource({ PS_MODELS_SOURCE: ' Catalog ' })).toBe('catalog');
    expect(modelsSource({ PS_MODELS_SOURCE: 'provider' })).toBe('provider');
    const warn = jest.spyOn(console, 'warn').mockImplementation(() => {});
    expect(modelsSource({ PS_MODELS_SOURCE: 'bogus' })).toBe('auto');
    warn.mockRestore();
  });

  test('namedProvider reads the header, then an inline config', () => {
    expect(namedProvider(new Headers({ 'x-portkey-provider': 'OpenAI' }))).toBe(
      'openai'
    );
    expect(
      namedProvider(
        new Headers({ 'x-portkey-config': '{"provider":"anthropic"}' })
      )
    ).toBe('anthropic');
    expect(
      namedProvider(new Headers({ 'x-portkey-config': 'pc-saved-123' }))
    ).toBeUndefined();
    expect(namedProvider(new Headers())).toBeUndefined();
  });

  test('catalogProviderId maps gateway ids to catalog ids', () => {
    expect(catalogProviderId('mistral-ai')).toBe('mistral');
    expect(catalogProviderId('vertex-ai')).toBe('google');
    expect(catalogProviderId('Anthropic')).toBe('anthropic');
  });
});

describe('normaliseModelsResponse with allowed_models', () => {
  const anthropicPage = {
    data: [
      {
        type: 'model',
        id: 'claude-opus-4-5',
        display_name: 'Claude Opus 4.5',
        created_at: '2025-11-24T00:00:00Z',
      },
      {
        type: 'model',
        id: 'claude-haiku-4-5',
        display_name: 'Claude Haiku 4.5',
        created_at: '2025-10-15T00:00:00Z',
      },
    ],
    has_more: false,
    first_id: 'claude-opus-4-5',
    last_id: 'claude-haiku-4-5',
  };

  test('a native Anthropic list is filtered and re-paged, not passed through', async () => {
    const res = await normaliseModelsResponse(
      jsonResponse(anthropicPage),
      true,
      {},
      ['claude-haiku-*']
    );
    expect(await res.json()).toEqual({
      data: [
        {
          type: 'model',
          id: 'claude-haiku-4-5',
          display_name: 'Claude Haiku 4.5',
          created_at: '2025-10-15T00:00:00.000Z',
        },
      ],
      has_more: false,
      first_id: 'claude-haiku-4-5',
      last_id: 'claude-haiku-4-5',
    });
  });

  test('the OpenAI shape is filtered too', async () => {
    const res = await normaliseModelsResponse(
      jsonResponse(anthropicPage),
      false,
      {},
      ['claude-opus-*']
    );
    const body: any = await res.json();
    expect(ids(body.data)).toEqual(['claude-opus-4-5']);
  });
});

describe('routes', () => {
  /** allowed_models of the virtual key the next request carries. */
  let vkAllowed: string[] | null | undefined;
  const app = new Hono();
  app.use('*', async (c, next) => {
    if (vkAllowed !== undefined)
      c.set(VIRTUAL_KEY_CONTEXT as any, {
        virtualKey: {
          id: 'vk-1',
          allowed_models: vkAllowed,
          strategy: 'round_robin',
        },
        credentials: [
          {
            id: 'c1',
            provider: 'openai',
            key_fingerprint: 'f',
            api_key: 'sk-pool',
          },
          {
            id: 'c2',
            provider: 'anthropic',
            key_fingerprint: 'g',
            api_key: 'sk-ant-pool',
          },
        ],
      });
    return next();
  });
  app.use('*', hooks);
  app.get(
    '/v1/models',
    catalogModelsGate,
    requestValidator,
    unifiedModelsHandler
  );
  app.get(
    '/v1/models/:id{.+}',
    catalogModelsGate,
    requestValidator,
    unifiedModelHandler
  );

  const fetchMock = jest.fn();
  const realFetch = global.fetch;
  beforeEach(() => {
    vkAllowed = undefined;
    delete process.env.PS_MODELS_SOURCE;
    fetchMock.mockReset();
    global.fetch = fetchMock as any;
  });
  afterAll(() => {
    global.fetch = realFetch;
    delete process.env.PS_MODELS_SOURCE;
  });

  test('no provider: the catalog, OpenAI shape, nothing proxied', async () => {
    const res = await app.request('/v1/models');
    expect(res.status).toBe(200);
    expect(res.headers.get('x-ps-models-source')).toBe('catalog');
    const body: any = await res.json();
    expect(body.object).toBe('list');
    expect(body.data.length).toBeGreaterThan(10);
    expect(body.data[0]).toEqual({
      id: expect.any(String),
      object: 'model',
      created: expect.any(Number),
      owned_by: expect.any(String),
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  test('no provider, anthropic-version: Anthropic shape, chat only, paged', async () => {
    const all: any = await (
      await app.request('/v1/models?limit=1000', {
        headers: { 'anthropic-version': '2023-06-01' },
      })
    ).json();
    const chat = MODEL_CATALOG.filter(
      (m) =>
        m.mode === 'chat' &&
        !(m.deprecationDate && m.deprecationDate <= new Date().toISOString())
    );
    expect(all.data.length).toBe(new Set(chat.map((m) => m.id)).size);
    expect(all.data.every((m: any) => m.type === 'model')).toBe(true);

    const page: any = await (
      await app.request('/v1/models?limit=2', {
        headers: { 'anthropic-version': '2023-06-01' },
      })
    ).json();
    expect(page.data).toHaveLength(2);
    expect(page.has_more).toBe(true);
    const next: any = await (
      await app.request(`/v1/models?limit=2&after_id=${page.last_id}`, {
        headers: { 'anthropic-version': '2023-06-01' },
      })
    ).json();
    expect(next.data[0].id).toBe(all.data[2].id);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  test('no provider: retrieve from the catalog, 404 in the caller shape', async () => {
    const ok = await app.request('/v1/models/claude-sonnet-4-20250514', {
      headers: { 'anthropic-version': '2023-06-01' },
    });
    expect(ok.status).toBe(200);
    expect(await ok.json()).toEqual({
      type: 'model',
      id: 'claude-sonnet-4-20250514',
      display_name: 'claude-sonnet-4-20250514',
      created_at: '2025-05-14T00:00:00.000Z',
    });
    const slash = await app.request(
      '/v1/models/meta-llama/Llama-3.3-70B-Instruct'
    );
    expect(((await slash.json()) as any).id).toBe(
      'meta-llama/Llama-3.3-70B-Instruct'
    );

    const missingA = await app.request('/v1/models/nope', {
      headers: { 'anthropic-version': '2023-06-01' },
    });
    expect(missingA.status).toBe(404);
    expect(await missingA.json()).toEqual({
      type: 'error',
      error: { type: 'not_found_error', message: 'model: nope' },
    });
    const missingO = await app.request('/v1/models/nope');
    expect(missingO.status).toBe(404);
    expect(((await missingO.json()) as any).error.code).toBe('model_not_found');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  test('PS_MODELS_SOURCE=provider keeps the old 400 without a provider', async () => {
    process.env.PS_MODELS_SOURCE = 'provider';
    const res = await app.request('/v1/models', {
      headers: { 'anthropic-version': '2023-06-01' },
    });
    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  test('PS_MODELS_SOURCE=catalog: a named provider narrows the catalog, no proxy', async () => {
    process.env.PS_MODELS_SOURCE = 'catalog';
    const res = await app.request('/v1/models', {
      headers: { 'x-portkey-provider': 'anthropic', 'x-api-key': 'sk-ant' },
    });
    expect(res.status).toBe(200);
    const body: any = await res.json();
    expect(body.data.length).toBeGreaterThan(0);
    expect(body.data.every((m: any) => m.owned_by === 'anthropic')).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();
    // Validation still runs for a named provider.
    const bad = await app.request('/v1/models', {
      headers: { 'x-portkey-provider': 'not-a-provider' },
    });
    expect(bad.status).toBe(400);
  });

  test('virtual key + catalog: only allowed models', async () => {
    process.env.PS_MODELS_SOURCE = 'catalog';
    vkAllowed = ['claude-haiku-*'];
    const res = await app.request('/v1/models', {
      headers: { 'x-portkey-provider': 'anthropic' },
    });
    const body: any = await res.json();
    expect(ids(body.data)).toEqual(['claude-haiku-4-5']);
    const denied = await app.request('/v1/models/claude-opus-4-5', {
      headers: { 'x-portkey-provider': 'anthropic' },
    });
    expect(denied.status).toBe(404);
  });

  test('virtual key + provider: list filtered, cursor applied after filtering', async () => {
    vkAllowed = ['gpt-4o*', 'o3'];
    fetchMock.mockImplementation(async () =>
      jsonResponse({
        object: 'list',
        data: [
          { id: 'gpt-4o', object: 'model', created: 3, owned_by: 'system' },
          { id: 'gpt-5', object: 'model', created: 2, owned_by: 'system' },
          { id: 'gpt-4o-mini', object: 'model', created: 1, owned_by: 's' },
          { id: 'o3', object: 'model', created: 0, owned_by: 'system' },
        ],
      })
    );
    const res = await app.request('/v1/models?limit=1&after_id=gpt-4o', {
      headers: {
        'x-portkey-provider': 'openai',
        authorization: 'Bearer sk-pool',
        'anthropic-version': '2023-06-01',
      },
    });
    expect(res.status).toBe(200);
    // The provider is asked for its whole list, not the caller's page.
    const sent = new URL(String(fetchMock.mock.calls[0][0]));
    expect(sent.searchParams.get('after_id')).toBeNull();
    expect(sent.searchParams.get('limit')).toBe('1000');
    const body: any = await res.json();
    expect(ids(body.data)).toEqual(['gpt-4o-mini']);
    expect(body.has_more).toBe(true);

    fetchMock.mockClear();
    const openai: any = await (
      await app.request('/v1/models', {
        headers: {
          'x-portkey-provider': 'openai',
          authorization: 'Bearer sk-pool',
        },
      })
    ).json();
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/models$/);
    expect(ids(openai.data)).toEqual(['gpt-4o', 'gpt-4o-mini', 'o3']);
  });

  test('virtual key + provider: a disallowed model is a 404, provider not asked', async () => {
    vkAllowed = ['gpt-4o*'];
    const res = await app.request('/v1/models/gpt-5', {
      headers: {
        'x-portkey-provider': 'openai',
        authorization: 'Bearer sk-pool',
      },
    });
    expect(res.status).toBe(404);
    expect(((await res.json()) as any).error.code).toBe('model_not_found');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  test('virtual key without allowed_models: provider list unchanged', async () => {
    vkAllowed = null;
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: 'list',
        data: [{ id: 'gpt-5', object: 'model', created: 2, owned_by: 's' }],
      })
    );
    const res = await app.request('/v1/models?limit=5', {
      headers: {
        'x-portkey-provider': 'openai',
        authorization: 'Bearer sk-pool',
      },
    });
    expect(new URL(String(fetchMock.mock.calls[0][0])).search).toBe('?limit=5');
    expect(ids(((await res.json()) as any).data)).toEqual(['gpt-5']);
  });
});
