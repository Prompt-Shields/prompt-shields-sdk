/**
 * #343 follow-up: limits and a budget set on the virtual key itself,
 * pool credential health shared between replicas, and the generic answer
 * when the provider rejects the last pool credential.
 */
import { Hono } from 'hono';
import { parseResolution, ResolutionError } from './resolver';
import {
  Health,
  PoolCredential,
  PoolState,
  SharedPoolHealth,
  SHARED_RETRY_MS,
  SYNC_MS,
  UNHEALTHY_MS,
} from './pool';
import { healthKey, RedisPoolHealth } from './sharedHealth';
import { loadVirtualKeysFromEnv, sharedHealthRedisUrl } from './loader';
import {
  recordUpstreamStatus,
  VIRTUAL_KEY_CONTEXT,
  VirtualKeyContext,
  withPoolCredentials,
} from './index';
import {
  psRateLimit,
  tpdUnmeteredCall,
  tpdUnmeteredPath,
  VIRTUAL_KEY_RULE_ID,
} from '../psRateLimit';
import {
  resetRateLimitRuntime,
  setLocalRateLimits,
} from '../psRateLimit/runtime';
import { psBudget } from '../psBudget';
import { setBudgetRuntime, setBudgetStore } from '../psBudget/runtime';
import { MemoryBudgetStore } from '../psBudget/store';
import { counterKey, periodOf } from '../psBudget/keys';
import { parsePolicyBundle, setCentralPolicy } from '../policyPull/state';

const cred = (id: string, provider = 'openai'): PoolCredential => ({
  id,
  provider,
  key_fingerprint: id.padEnd(16, '0'),
  api_key: `sk-${id}`,
});

const baseKey = {
  id: 'vk-1',
  name: 'checkout',
  team_id: null,
  project_id: null,
  principal_id: null,
  user_id: null,
  allowed_models: null,
  strategy: 'round_robin',
  expires_at: null,
  rate_limits: null,
  budget: null,
};

const resolved = (virtualKey: Record<string, unknown> = {}) =>
  parseResolution({
    active: true,
    virtual_key: { ...baseKey, ...virtualKey },
    credentials: [
      { id: 'c', provider: 'openai', api_key: 'sk-1', key_fingerprint: 'f' },
    ],
  }).resolution;

describe('parseResolution: rate_limits and budget', () => {
  test('reads them; absent or null is none', () => {
    const r = resolved({
      rate_limits: { rpm: 60, concurrency: 2, future_limit: 'x' },
      budget: { window: 'month', limit_usd: 25, mode: 'block' },
    });
    expect(r.active).toBe(true);
    if (!r.active) return;
    expect(r.virtualKey.rate_limits).toEqual({ rpm: 60, concurrency: 2 });
    expect(r.virtualKey.budget).toMatchObject({
      id: 'virtual-key',
      scope: 'virtual_key',
      subject: 'vk-1',
      window: 'month',
      unit: 'usd',
      limit: 25,
      mode: 'block',
      warnAt: 0.8,
    });
    const none = resolved({ rate_limits: undefined, budget: undefined });
    expect(none.active && none.virtualKey.rate_limits).toBeNull();
    expect(none.active && none.virtualKey.budget).toBeNull();
  });

  test('a limit or budget the gateway cannot read fails closed', () => {
    for (const over of [
      { rate_limits: { rpm: 0 } },
      { rate_limits: { rpm: 1.5 } },
      { rate_limits: {} },
      { rate_limits: [1] },
      { budget: { window: 'year', limit_usd: 1, mode: 'block' } },
      {
        budget: { window: 'day', limit_usd: 1, limit_tokens: 1, mode: 'warn' },
      },
      { budget: { window: 'day', limit_tokens: 10, mode: 'downgrade' } },
      { budget: 'lots' },
    ])
      expect(() =>
        parseResolution({
          active: true,
          virtual_key: { ...baseKey, ...over },
          credentials: [],
        })
      ).toThrow(ResolutionError);
  });
});

/** A Hono app with a virtual key context set as psVirtualKeys would. */
function appWith(
  middleware: any,
  key: () => Record<string, unknown> | undefined,
  usage = { prompt_tokens: 10, completion_tokens: 10 }
) {
  const app = new Hono();
  app.use('*', async (c, next) => {
    const k = key();
    if (k) {
      const r = resolved(k);
      if (r.active)
        c.set(VIRTUAL_KEY_CONTEXT as any, {
          virtualKey: r.virtualKey,
          credentials: r.credentials,
        } satisfies VirtualKeyContext);
    }
    return next();
  });
  app.use('*', middleware);
  app.post('/v1/chat/completions', (c) =>
    c.json({ model: 'gpt-4o-mini', usage })
  );
  return app;
}

const chat = (app: Hono) =>
  app.request('/v1/chat/completions', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-portkey-provider': 'openai',
    },
    body: JSON.stringify({
      model: 'gpt-4o-mini',
      messages: [{ role: 'user', content: 'hi' }],
      max_tokens: 10,
    }),
  });

describe('psRateLimit: the key own rate_limits', () => {
  beforeEach(() => {
    resetRateLimitRuntime();
    setLocalRateLimits(null);
    setCentralPolicy(undefined as any);
  });
  afterAll(() => resetRateLimitRuntime());

  test('enforced on the resolved key id with no policy rules at all', async () => {
    let id = 'vk-1';
    const app = appWith(psRateLimit({ now: () => 1_000_000 }), () => ({
      id,
      rate_limits: { rpm: 1 },
    }));
    expect((await chat(app)).status).toBe(200);
    const refused = await chat(app);
    expect(refused.status).toBe(429);
    const body: any = await refused.json();
    expect(body.error).toMatchObject({
      code: 'rate_limit_exceeded',
      rule_id: VIRTUAL_KEY_RULE_ID,
      scope: 'virtual_key',
      limit: 'rpm',
    });
    // Another key has its own counter.
    id = 'vk-2';
    expect((await chat(app)).status).toBe(200);
  });

  test('a key without rate_limits, or no key, is not limited', async () => {
    let key: Record<string, unknown> | undefined = { id: 'vk-3' };
    const app = appWith(psRateLimit({ now: () => 1_000_000 }), () => key);
    for (let i = 0; i < 3; i++) expect((await chat(app)).status).toBe(200);
    key = undefined;
    for (let i = 0; i < 3; i++) expect((await chat(app)).status).toBe(200);
  });
});

describe('tpd: routes whose tokens no counter sees', () => {
  test('tpdUnmeteredPath: batch and job creates however spelled; counted and routed paths pass', () => {
    for (const path of [
      '/v1/fine_tuning/jobs',
      '/v1/fine_tuning/jobs/',
      '/v1/fine_tuning//jobs',
      '/v1/batches//',
      '/v1/batches/x',
      '/v1/proxy/batches',
      '/v1/messages/batches',
      '/v1/proxy/model-invocation-job',
      '/v1/proxy/projects/p/locations/l/batchPredictionJobs',
      '/v1/proxy/v2/embed-jobs',
    ])
      expect([path, tpdUnmeteredPath(path)]).toEqual([path, true]);
    for (const path of [
      '/v1/batches',
      '/v1/batches/',
      '/v1/batches/batch_1/cancel',
      '/v1/fine_tuning/jobs/ftjob-1/cancel',
      '/v1/chat/completions',
      '/v1/proxy/chat/completions',
      '/v1/files',
      '/v1/feedback',
    ])
      expect([path, tpdUnmeteredPath(path)]).toEqual([path, false]);
  });

  test('tpdUnmeteredCall (tryPost): fine-tuning creates and proxy job writes, for a key with tpd only', async () => {
    let key: Record<string, unknown> | undefined = {
      id: 'vk-tpd-call',
      rate_limits: { tpd: 1000 },
    };
    const app = new Hono();
    app.use('*', async (c, next) => {
      const r = key ? resolved(key) : undefined;
      if (r?.active)
        c.set(VIRTUAL_KEY_CONTEXT as any, {
          virtualKey: r.virtualKey,
          credentials: r.credentials,
        } satisfies VirtualKeyContext);
      return next();
    });
    app.all('*', (c) => {
      const fn = c.req.header('x-fn') ?? 'proxy';
      return tpdUnmeteredCall(c, fn, c.req.method) ?? c.text('ok');
    });
    const call = (path: string, fn: string, method = 'POST') =>
      app.request(path, { method, headers: { 'x-fn': fn } });
    expect((await call('/v1/fine_tuning/jobs', 'createFinetune')).status).toBe(
      403
    );
    expect((await call('/v1/batches//', 'proxy')).status).toBe(403);
    expect((await call('/v1/batches//', 'proxy', 'GET')).status).toBe(200);
    expect((await call('/v1/proxy/chat/completions', 'proxy')).status).toBe(
      200
    );
    expect((await call('/v1/batches', 'createBatch')).status).toBe(200);
    key = { id: 'vk-tpm-call', rate_limits: { tpm: 1000 } };
    expect((await call('/v1/fine_tuning/jobs', 'createFinetune')).status).toBe(
      200
    );
  });
});

describe('psBudget: the key own budget', () => {
  const NOW = Date.parse('2026-12-05T10:00:00.000Z');
  let store: MemoryBudgetStore;
  beforeEach(() => {
    store = new MemoryBudgetStore();
    setBudgetRuntime(null);
    setBudgetStore({ store, reservationTtlMs: 60_000 });
    setCentralPolicy(undefined as any);
  });
  afterAll(() => {
    setBudgetRuntime(undefined);
    setBudgetStore(undefined);
  });

  test('a token budget blocks once used up, with no other budget configured', async () => {
    const app = appWith(psBudget({ now: () => NOW }), () => ({
      id: 'vk-9',
      budget: { window: 'day', limit_tokens: 30, mode: 'block' },
    }));
    expect((await chat(app)).status).toBe(200);
    const key = counterKey(
      'default',
      'virtual_key',
      'vk-9',
      'day',
      periodOf('day', NOW),
      'tokens'
    );
    expect((await store.read([key], NOW))[0].spent).toBe(20);
    expect((await chat(app)).status).toBe(200);
    const refused = await chat(app);
    expect(refused.status).toBe(429);
    const body: any = await refused.json();
    expect(body.error).toMatchObject({
      code: 'budget_exceeded',
      budget_id: 'virtual-key',
    });
    expect(body.error.message).toContain('virtual_key "vk-9"');
  });

  test('a warn budget never blocks and reports its state', async () => {
    const app = appWith(psBudget({ now: () => NOW }), () => ({
      id: 'vk-10',
      budget: { window: 'month', limit_tokens: 25, mode: 'warn', warn_at: 0.5 },
    }));
    expect((await chat(app)).headers.get('x-ps-budget-state')).toBe('ok');
    expect((await chat(app)).headers.get('x-ps-budget-state')).toBe('warn');
    const third = await chat(app);
    expect(third.status).toBe(200);
    expect(third.headers.get('x-ps-budget-state')).toBe('exceeded');
  });

  test("composes with the key's team budget: both apply, each with its own counter", async () => {
    const TEAM = '01900000-0000-7000-8000-00000000aaaa';
    setCentralPolicy(
      parsePolicyBundle({
        schema: 'ps-policy-bundle.v1',
        tenant: { version: 'default@1', sections: {} },
        teams: {
          [TEAM]: {
            name: 'payments',
            version: 'default@1+payments@1',
            sections: {
              budgets: {
                version: 1,
                budgets: [
                  {
                    id: 'team-cap',
                    scope: 'global',
                    window: 'day',
                    limit_tokens: 50,
                    mode: 'block',
                  },
                ],
              },
            },
          },
        },
        projects: {},
      })
    );
    let keyId = 'vk-a';
    const app = new Hono();
    app.use('*', async (c, next) => {
      const r = resolved({
        id: keyId,
        team_id: TEAM,
        budget: { window: 'day', limit_tokens: 30, mode: 'block' },
      });
      if (r.active)
        c.set(VIRTUAL_KEY_CONTEXT as any, {
          virtualKey: r.virtualKey,
          credentials: r.credentials,
        });
      return next();
    });
    app.use('*', psBudget({ now: () => NOW }));
    app.post('/v1/chat/completions', (c) =>
      c.json({ usage: { prompt_tokens: 10, completion_tokens: 10 } })
    );
    // psVirtualKeys sets X-PS-Team from the key's binding.
    const call = () =>
      app.request('/v1/chat/completions', {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-portkey-provider': 'openai',
          'x-ps-team': TEAM,
        },
        body: JSON.stringify({
          model: 'gpt-4o-mini',
          messages: [{ role: 'user', content: 'hi' }],
          max_tokens: 10,
        }),
      });
    expect((await call()).status).toBe(200); // key 20/30, team 20/50
    expect((await call()).status).toBe(200); // key 40/30, team 40/50
    let refused = await call();
    expect(refused.status).toBe(429);
    expect(((await refused.json()) as any).error.budget_id).toBe('virtual-key');
    // Another key of the same team: its own key budget is fresh, but the
    // team's cap (40/50 spent) now refuses after one more call.
    keyId = 'vk-b';
    expect((await call()).status).toBe(200); // key 20/30, team 60/50
    refused = await call();
    expect(refused.status).toBe(429);
    expect(((await refused.json()) as any).error.budget_id).toBe('team-cap');
    const period = periodOf('day', NOW);
    const [team] = await store.read(
      [
        counterKey(
          `default/team:${TEAM}`,
          'global',
          '_',
          'day',
          period,
          'tokens'
        ),
      ],
      NOW
    );
    expect(team.spent).toBe(60);
    setCentralPolicy(undefined as any);
  });

  test('without a key budget or other budgets, nothing is read', async () => {
    const read = jest.spyOn(store, 'read');
    const app = appWith(psBudget({ now: () => NOW }), () => ({ id: 'vk-11' }));
    expect((await chat(app)).status).toBe(200);
    expect(read).not.toHaveBeenCalled();
  });

  test('a key with a blocking budget is refused on routes the budget cannot meter', async () => {
    let key: Record<string, unknown> | undefined = {
      id: 'vk-12',
      budget: { window: 'day', limit_usd: 5, mode: 'block' },
    };
    const app = appWith(psBudget({ now: () => NOW }), () => key);
    for (const path of [
      '/v1/proxy/chat/completions',
      '/v1/some/provider/path',
      '/v1/prompts/p-1/completions',
      '/v1/batches',
      '/v1/fine_tuning/jobs',
    ])
      app.post(path, (c) => c.json({ ok: true }));
    app.post('/v1/files', (c) => c.json({ ok: true }));
    app.post('/v1/messages/count_tokens', (c) => c.json({ ok: true }));
    const post = (path: string) =>
      app.request(path, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: '{}',
      });
    for (const path of [
      '/v1/proxy/chat/completions',
      '/v1/some/provider/path',
      '/v1/prompts/p-1/completions',
      '/v1/batches',
      '/v1/fine_tuning/jobs',
    ]) {
      const res = await post(path);
      expect(res.status).toBe(403);
      expect(((await res.json()) as any).error.code).toBe(
        'virtual_key_budget_unmetered_route'
      );
    }
    // Calls that spend nothing, and metered model calls, still pass.
    expect((await post('/v1/files')).status).toBe(200);
    expect((await post('/v1/messages/count_tokens')).status).toBe(200);
    expect((await chat(app)).status).toBe(200);
    // A warn budget never blocks, so it does not refuse either; nor does a
    // key without a budget, or no key.
    for (key of [
      { id: 'vk-13', budget: { window: 'day', limit_usd: 5, mode: 'warn' } },
      { id: 'vk-14' },
      undefined,
    ])
      expect((await post('/v1/proxy/chat/completions')).status).toBe(200);
  });
});

class FakeShared implements SharedPoolHealth {
  readonly kind = 'fake';
  data = new Map<string, Health>();
  reads = 0;
  fail = false;
  async read(ids: string[]) {
    this.reads++;
    if (this.fail) throw new Error('down');
    return new Map(ids.map((id) => [id, { ...(this.data.get(id) ?? {}) }]));
  }
  async markLimited(id: string, at: number) {
    if (this.fail) throw new Error('down');
    this.data.set(id, { ...(this.data.get(id) ?? {}), limitedAt: at });
  }
  async markUnhealthy(id: string, at: number) {
    if (this.fail) throw new Error('down');
    this.data.set(id, { ...(this.data.get(id) ?? {}), unhealthyAt: at });
  }
  async clearUnhealthy(id: string) {
    if (this.fail) throw new Error('down');
    const h = { ...(this.data.get(id) ?? {}) };
    delete h.unhealthyAt;
    this.data.set(id, h);
  }
}

describe('PoolState: health shared between replicas', () => {
  const pool = [cred('a'), cred('b')];
  const ids = (s: PoolState) =>
    s.order('vk', 'round_robin', 'openai', pool, false).map((c) => c.id);

  test('a 401 seen on one replica moves the credential down on another', async () => {
    let now = 10_000;
    const shared = new FakeShared();
    const one = new PoolState(() => now);
    const two = new PoolState(() => now);
    one.setShared(shared);
    two.setShared(shared);
    await one.markUnhealthy('a');
    await two.sync(['a', 'b']);
    expect(ids(two)).toEqual(['b', 'a']);
    // A success on replica one clears it everywhere (after SYNC_MS).
    await one.markHealthy('a');
    await two.sync(['a', 'b']);
    expect(ids(two)).toEqual(['b', 'a']);
    now += SYNC_MS;
    await two.sync(['a', 'b']);
    expect(ids(two)).toEqual(['a', 'b']);
  });

  test('429 times are shared for least_recently_limited', async () => {
    let now = 10_000;
    const shared = new FakeShared();
    const one = new PoolState(() => now);
    const two = new PoolState(() => now);
    one.setShared(shared);
    two.setShared(shared);
    await one.markLimited('a');
    await two.sync(['a', 'b']);
    expect(
      two.order('vk', 'least_recently_limited', 'openai', pool).map((c) => c.id)
    ).toEqual(['b', 'a']);
  });

  test('reads at most once per SYNC_MS; marks expire after UNHEALTHY_MS', async () => {
    let now = 10_000;
    const shared = new FakeShared();
    const s = new PoolState(() => now);
    s.setShared(shared);
    shared.data.set('a', { unhealthyAt: now });
    await s.sync(['a', 'b']);
    await s.sync(['a', 'b']);
    expect(shared.reads).toBe(1);
    expect(s.isUnhealthy('a')).toBe(true);
    now += UNHEALTHY_MS;
    expect(s.isUnhealthy('a')).toBe(false);
  });

  test('a store error falls back to local marks and is retried later', async () => {
    let now = 10_000;
    const shared = new FakeShared();
    const s = new PoolState(() => now);
    s.setShared(shared);
    const warn = jest.spyOn(console, 'warn').mockImplementation(() => {});
    shared.fail = true;
    await s.markUnhealthy('a'); // local mark kept, store skipped
    expect(ids(s)).toEqual(['b', 'a']);
    shared.fail = false;
    await s.sync(['a', 'b']);
    expect(shared.reads).toBe(0);
    expect(ids(s)).toEqual(['b', 'a']);
    now += SHARED_RETRY_MS;
    await s.sync(['a', 'b']);
    expect(shared.reads).toBe(1);
    warn.mockRestore();
  });
});

describe('RedisPoolHealth', () => {
  function fakeRedis() {
    const kv = new Map<string, { v: string; px: number }>();
    return {
      kv,
      mget: jest.fn(async (...keys: string[]) =>
        keys.map((k) => kv.get(k)?.v ?? null)
      ),
      set: jest.fn(async (k: string, v: string, _m: 'PX', px: number) => {
        kv.set(k, { v, px });
        return 'OK';
      }),
      del: jest.fn(async (...keys: string[]) => {
        keys.forEach((k) => kv.delete(k));
        return keys.length;
      }),
    };
  }

  test('writes ids and times only, with TTLs, under one hash tag', async () => {
    const redis = fakeRedis();
    const store = new RedisPoolHealth(redis);
    await store.markUnhealthy('cred-1', 123);
    await store.markLimited('cred-1', 456);
    expect(redis.kv.get(healthKey('cred-1', 'u'))).toEqual({
      v: '123',
      px: UNHEALTHY_MS,
    });
    expect(healthKey('cred-1', 'l')).toContain('{ps-vk-health}');
    expect((await store.read(['cred-1', 'cred-2'])).get('cred-1')).toEqual({
      unhealthyAt: 123,
      limitedAt: 456,
    });
    expect(redis.mget).toHaveBeenCalledTimes(1);
    await store.clearUnhealthy('cred-1');
    expect((await store.read(['cred-1'])).get('cred-1')).toEqual({
      limitedAt: 456,
    });
  });

  test('ignores ids that are not credential ids', async () => {
    const redis = fakeRedis();
    const store = new RedisPoolHealth(redis);
    await store.markUnhealthy('a b\nc', 1);
    expect(redis.set).not.toHaveBeenCalled();
    expect((await store.read(['a b'])).size).toBe(0);
  });
});

describe('loadVirtualKeysFromEnv', () => {
  test('the Redis URL: own, else rate limits, budgets, then the shared one', () => {
    expect(sharedHealthRedisUrl({})).toBeUndefined();
    expect(
      sharedHealthRedisUrl({
        REDIS_CONNECTION_STRING: 'redis://d',
        PS_BUDGET_REDIS_URL: 'redis://c',
        PS_RATELIMIT_REDIS_URL: 'redis://b',
      })
    ).toBe('redis://b');
    expect(
      sharedHealthRedisUrl({
        PS_VIRTUAL_KEYS_REDIS_URL: 'redis://a',
        PS_RATELIMIT_REDIS_URL: 'redis://b',
      })
    ).toBe('redis://a');
  });

  test('off, or without Redis, health stays per replica', async () => {
    const s = new PoolState();
    expect(await loadVirtualKeysFromEnv({}, s)).toBeUndefined();
    expect(
      await loadVirtualKeysFromEnv({ PS_VIRTUAL_KEYS_ENABLED: 'true' }, s)
    ).toEqual({ poolHealth: 'memory' });
    expect(s.sharedKind).toBe('memory');
  });
});

describe('withPoolCredentials', () => {
  const ctxFor = () => {
    const vars = new Map<string, unknown>();
    vars.set(VIRTUAL_KEY_CONTEXT, {
      virtualKey: { ...baseKey },
      credentials: [cred('a'), cred('b')],
    });
    return {
      get: (k: string) => vars.get(k),
      set: (k: string, v: unknown) => vars.set(k, v),
      json: (body: unknown, status: number) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { 'content-type': 'application/json' },
        }),
    } as any;
  };
  const providerSays = (c: any, status: number, body: string) => {
    recordUpstreamStatus(c, status);
    return new Response(body, { status });
  };

  test('the provider rejects every credential: a generic 502, never its body', async () => {
    const c = ctxFor();
    const state = new PoolState();
    const warn = jest.spyOn(console, 'warn').mockImplementation(() => {});
    const tried: string[] = [];
    const res = await withPoolCredentials(
      c,
      'openai',
      true,
      async (credential) => {
        tried.push(credential!.id);
        return providerSays(
          c,
          401,
          `{"error":{"message":"Incorrect API key provided: ${credential!.api_key.slice(0, 4)}****${credential!.api_key.slice(-2)}"}}`
        );
      },
      state
    );
    warn.mockRestore();
    expect(tried).toEqual(['a', 'b']);
    expect(res.status).toBe(502);
    const text = await res.text();
    expect(JSON.parse(text).error.code).toBe(
      'virtual_key_credentials_rejected'
    );
    expect(text).not.toContain('sk-');
    expect(text).not.toContain('Incorrect API key');
    expect(state.isUnhealthy('a') && state.isUnhealthy('b')).toBe(true);
  });

  test('a 403 on a single (streamed) attempt is replaced too', async () => {
    const c = ctxFor();
    const warn = jest.spyOn(console, 'warn').mockImplementation(() => {});
    const res = await withPoolCredentials(
      c,
      'openai',
      false,
      async () => providerSays(c, 403, '{"error":"key sk-a is disabled"}'),
      new PoolState()
    );
    warn.mockRestore();
    expect(res.status).toBe(502);
    expect(await res.text()).not.toContain('sk-a');
  });

  test('the last 429 is passed on as it is', async () => {
    const c = ctxFor();
    const res = await withPoolCredentials(
      c,
      'openai',
      true,
      async () => providerSays(c, 429, '{"error":"slow down"}'),
      new PoolState()
    );
    expect(res.status).toBe(429);
    expect(await res.text()).toBe('{"error":"slow down"}');
  });

  test("the gateway's own 403 neither fails over nor marks the credential", async () => {
    const c = ctxFor();
    const state = new PoolState();
    const run = jest.fn(
      async () => new Response('{"error":"policy_violation"}', { status: 403 })
    );
    const res = await withPoolCredentials(c, 'openai', true, run, state);
    expect(res.status).toBe(403);
    expect(run).toHaveBeenCalledTimes(1);
    expect(state.isUnhealthy('a')).toBe(false);
  });

  test('marks are written to the shared store', async () => {
    const c = ctxFor();
    const shared = new FakeShared();
    const state = new PoolState();
    state.setShared(shared);
    let n = 0;
    const res = await withPoolCredentials(
      c,
      'openai',
      true,
      async () =>
        ++n === 1
          ? providerSays(c, 429, 'limited')
          : providerSays(c, 200, 'ok'),
      state
    );
    expect(res.status).toBe(200);
    expect(shared.data.get('a')?.limitedAt).toBeDefined();
    expect(shared.reads).toBe(1);
  });
});
