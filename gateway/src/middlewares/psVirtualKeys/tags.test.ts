/**
 * #347: cost tags pinned on a virtual key. The key's tags win over the
 * caller's X-PS-Tags (which cannot change or remove them), the caller's
 * other tags are merged in after them or dropped (`allow_caller_tags`
 * false), and `tag:<key>` budgets count the call under the key's tags.
 */
import { Hono } from 'hono';
import { psVirtualKeys } from './index';
import {
  parseResolution,
  ResolutionError,
  VirtualKeyResolver,
} from './resolver';
import { parseVirtualKeyTags, virtualKeyTagsHeader } from './tags';
import { MAX_TAGS, MAX_TAGS_HEADER_LENGTH, parseTags } from '../psBudget/tags';
import { psBudget } from '../psBudget';
import { parseBudgetConfig } from '../psBudget/config';
import { setBudgetRuntime, setBudgetStore } from '../psBudget/runtime';
import { MemoryBudgetStore } from '../psBudget/store';
import { counterKey, periodOf } from '../psBudget/keys';
import { setCentralPolicy } from '../policyPull/state';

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

const credentials = [
  { id: 'c', provider: 'openai', api_key: 'sk-1', key_fingerprint: 'f' },
];

describe('parseVirtualKeyTags', () => {
  test('null, absent or {} is none; valid tags are kept as they are', () => {
    expect(parseVirtualKeyTags(null)).toBeNull();
    expect(parseVirtualKeyTags(undefined)).toBeNull();
    expect(parseVirtualKeyTags({})).toBeNull();
    expect(
      parseVirtualKeyTags({ 'cost-center': 'CC 42', env: 'prod' })
    ).toEqual({ 'cost-center': 'CC 42', env: 'prod' });
  });

  test.each([
    ['a string', 'env=prod'],
    ['a list', ['env=prod']],
    ['a non-string value', { env: 1 }],
    ['an upper-case key', { Env: 'prod' }],
    ['a padded value', { env: ' prod' }],
    ['a reserved key', { 'ps:asset': 'x' }],
    ['a value with a comma', { env: 'a,b' }],
    [
      'too many tags',
      Object.fromEntries(
        [...Array(MAX_TAGS + 1)].map((_, i) => [`k${i}`, 'v'])
      ),
    ],
  ])('%s fails closed', (_, raw) => {
    expect(parseVirtualKeyTags(raw)).toBeUndefined();
  });
});

describe('parseResolution: tags and allow_caller_tags', () => {
  const resolve = (over: Record<string, unknown>) =>
    parseResolution({
      active: true,
      virtual_key: { ...baseKey, ...over },
      credentials,
    }).resolution;

  test('reads them; an older collector without them means none, caller tags allowed', () => {
    const r = resolve({ tags: { env: 'prod' }, allow_caller_tags: false });
    expect(r.active && r.virtualKey.tags).toEqual({ env: 'prod' });
    expect(r.active && r.virtualKey.allow_caller_tags).toBe(false);
    const old = resolve({});
    expect(old.active && old.virtualKey.tags).toBeNull();
    expect(old.active && old.virtualKey.allow_caller_tags).toBe(true);
  });

  test('tags or a flag the gateway cannot read fail the call closed', () => {
    for (const over of [
      { tags: { Env: 'prod' } },
      { tags: ['env=prod'] },
      { tags: 'env=prod' },
      { allow_caller_tags: 'false' },
      { allow_caller_tags: null },
    ])
      expect(() => resolve(over)).toThrow(ResolutionError);
  });
});

describe('virtualKeyTagsHeader', () => {
  const key = (
    tags: Record<string, string> | null,
    allow_caller_tags = true
  ) => ({ tags, allow_caller_tags });

  test('a key without tags that allows caller tags leaves the header alone', () => {
    expect(virtualKeyTagsHeader(key(null), ' Env = prod ')).toBe(
      ' Env = prod '
    );
    expect(virtualKeyTagsHeader(key(null), null)).toBeUndefined();
  });

  test('key tags first and authoritative; caller tags merged after them', () => {
    const header = virtualKeyTagsHeader(
      key({ 'cost-center': 'CC 42', env: 'prod' }),
      'COST-CENTER = someone-else, Env=dev, feature=search,ps:x=1,bad key=1'
    );
    expect(header).toBe('cost-center=CC 42,env=prod,feature=search');
    expect(parseTags(header)).toEqual({
      'cost-center': 'CC 42',
      env: 'prod',
      feature: 'search',
    });
  });

  test('a caller cannot remove a pinned tag', () => {
    for (const caller of [null, '', 'cost-center=', 'x'.repeat(5000)])
      expect(
        virtualKeyTagsHeader(key({ 'cost-center': 'CC 42' }), caller)
      ).toBe('cost-center=CC 42');
  });

  test('allow_caller_tags false drops every caller tag', () => {
    expect(
      virtualKeyTagsHeader(key({ env: 'prod' }, false), 'feature=search')
    ).toBe('env=prod');
    expect(
      virtualKeyTagsHeader(key(null, false), 'feature=search')
    ).toBeUndefined();
  });

  test('caller tags never push key tags out: at most 20, within the header limit', () => {
    const pinned = Object.fromEntries(
      [...Array(15)].map((_, i) => [`k${i}`, 'v'])
    );
    const caller = [...Array(20)].map((_, i) => `c${i}=v`).join(',');
    const merged = parseTags(virtualKeyTagsHeader(key(pinned), caller))!;
    expect(Object.keys(merged)).toHaveLength(MAX_TAGS);
    for (const k of Object.keys(pinned)) expect(merged[k]).toBe('v');

    const wide = Object.fromEntries(
      [...Array(MAX_TAGS - 1)].map((_, i) => [
        `${String(i).padStart(2, '0')}${'k'.repeat(61)}`,
        'v'.repeat(128),
      ])
    );
    // The widest valid tags still fit the header the collector accepts, so
    // it is never dropped as a whole.
    const big = `${'b'.repeat(63)}=${'v'.repeat(128)}`;
    const header = virtualKeyTagsHeader(key(wide), `${big},small=1`)!;
    expect(header.length).toBeLessThanOrEqual(MAX_TAGS_HEADER_LENGTH);
    const parsed = parseTags(header)!;
    expect(Object.keys(parsed)).toHaveLength(MAX_TAGS);
    for (const k of Object.keys(wide)) expect(parsed[k]).toBe(wide[k]);
    expect(parsed['b'.repeat(63)]).toBe('v'.repeat(128));
    expect(parsed.small).toBeUndefined();
  });
});

describe('psVirtualKeys stamps the key tags before budgets read them', () => {
  const NOW = Date.parse('2026-12-10T10:00:00.000Z');
  let store: MemoryBudgetStore;
  let vk: Record<string, unknown>;

  beforeAll(() => {
    process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
    process.env.PS_API_KEY = process.env.PS_API_KEY || 'ps-test-ingest';
  });
  afterAll(() => {
    delete process.env.PS_VIRTUAL_KEYS_ENABLED;
    setBudgetRuntime(undefined);
    setBudgetStore(undefined);
  });
  beforeEach(() => {
    store = new MemoryBudgetStore();
    setCentralPolicy(undefined as any);
    setBudgetRuntime({
      config: parseBudgetConfig({
        schema_version: 'budget.v1',
        budgets: [
          {
            id: 'cc42',
            scope: 'tag:cost-center',
            subject: 'CC 42',
            window: 'month',
            limit_usd: 1e-9,
            mode: 'block',
          },
        ],
      }),
      store,
      reservationTtlMs: 60_000,
    });
  });

  function app() {
    const resolver = new VirtualKeyResolver(
      async () =>
        new Response(
          JSON.stringify({
            active: true,
            cache_ttl_seconds: 0,
            virtual_key: { ...baseKey, ...vk },
            credentials,
          }),
          { status: 200, headers: { 'content-type': 'application/json' } }
        )
    );
    const seen: (string | null)[] = [];
    const a = new Hono();
    a.use('*', psVirtualKeys(resolver));
    a.use('*', psBudget({ now: () => NOW }));
    a.post('/v1/chat/completions', (c) => {
      seen.push(c.req.raw.headers.get('x-ps-tags'));
      return c.json({
        model: 'gpt-4o-mini',
        usage: { prompt_tokens: 1000, completion_tokens: 1000 },
      });
    });
    return { a, seen };
  }

  const call = (a: Hono, tags?: string) =>
    a.request('/v1/chat/completions', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: 'Bearer ps-vk-test-key',
        ...(tags === undefined ? {} : { 'x-ps-tags': tags }),
      },
      body: JSON.stringify({
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hi' }],
        max_tokens: 1000,
      }),
    });

  test('a caller cannot move out of a tag budget the key pins', async () => {
    vk = { tags: { 'cost-center': 'CC 42' } };
    const { a, seen } = app();
    expect((await call(a, 'cost-center=CC 7,feature=search')).status).toBe(200);
    expect(seen[0]).toBe('cost-center=CC 42,feature=search');
    const [counted] = await store.read(
      [
        counterKey(
          'default',
          'tag:cost-center',
          'CC 42',
          'month',
          periodOf('month', NOW),
          'usd'
        ),
      ],
      NOW
    );
    expect(counted.spent).toBeGreaterThan(0);
    // Spoofing another value, or sending no tags, still counts as CC 42.
    for (const spoof of [
      'cost-center=CC 7',
      'Cost-Center = other',
      undefined,
      '',
    ])
      expect((await call(a, spoof)).status).toBe(429);
  });

  test('without pinned tags the caller still decides (no change)', async () => {
    vk = {};
    const { a, seen } = app();
    expect((await call(a, 'cost-center=CC 7')).status).toBe(200);
    expect(seen[0]).toBe('cost-center=CC 7');
  });

  test('allow_caller_tags false: the caller cannot add a tag either', async () => {
    vk = { allow_caller_tags: false };
    const { a, seen } = app();
    expect((await call(a, 'cost-center=CC 42')).status).toBe(200);
    expect(seen[0]).toBeNull();
    expect((await call(a, 'cost-center=CC 42')).status).toBe(200);
  });

  const rawCall = (a: Hono, headers: [string, string][]) =>
    a.request('/v1/chat/completions', {
      method: 'POST',
      headers: [
        ['content-type', 'application/json'],
        ['authorization', 'Bearer ps-vk-test-key'],
        ...headers,
      ],
      body: JSON.stringify({
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hi' }],
        max_tokens: 1000,
      }),
    });

  test('X-PS-Tags sent twice, in mixed case, cannot override a pinned tag', async () => {
    vk = { tags: { 'cost-center': 'CC 42' } };
    const { a, seen } = app();
    const res = await rawCall(a, [
      ['X-PS-Tags', 'COST-CENTER=CC 7,feature=search'],
      ['x-ps-tags', 'Cost-Center=CC 8,env=dev'],
    ]);
    expect(res.status).toBe(200);
    // One header, rewritten: the pinned value, then the caller's other tags.
    expect(seen[0]).toBe('cost-center=CC 42,feature=search,env=dev');
    // Counted under the pinned value: the block budget now refuses, however
    // the caller spells or repeats the header.
    const again = await rawCall(a, [
      ['X-Ps-Tags', 'cost-center=CC 7'],
      ['X-PS-TAGS', 'cost-center=CC 9'],
    ]);
    expect(again.status).toBe(429);
  });

  test('the x-portkey-config path stamps the pinned tags too', async () => {
    vk = { tags: { 'cost-center': 'CC 42' } };
    const { a, seen } = app();
    const res = await rawCall(a, [
      [
        'x-portkey-config',
        JSON.stringify({
          strategy: { mode: 'fallback' },
          targets: [{ provider: 'openai' }],
        }),
      ],
      ['x-ps-tags', 'cost-center=CC 7,feature=search'],
    ]);
    expect(res.status).toBe(200);
    expect(seen[0]).toBe('cost-center=CC 42,feature=search');
  });
});
