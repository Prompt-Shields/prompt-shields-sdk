import { Hono } from 'hono';
import {
  bedrockFoundationMismatch,
  bedrockModelRef,
  bedrockModelRefs,
  checkpointRecords,
  customModelRef,
  modelValueUnverifiable,
  isCheckpointList,
  pathModelRefs,
  tunedEndpointRecords,
  vertexEndpointRef,
} from './customModels';
import {
  classifyObjectRoute,
  collectRefs,
  psVirtualKeyObjects,
  RefsUnverifiable,
  targetRefsDenied,
} from './objects';
import modelsJson from '../../data/models.json';
import catalogJson from '../../handlers/modelCatalog.json';
import pricingJson from '../psPricingTables.json';
import { VIRTUAL_KEY_CONTEXT } from './index';
import { BEDROCK_PROFILE_PREFIX } from '../../providers/bedrock/utils';
import { ObjectOwnerStore, ObjectRecord } from './objectStore';

const PROVISIONED =
  'arn:aws:bedrock:us-east-1:123456789012:provisioned-model/abcd1234efgh';
const CUSTOM =
  'arn:aws:bedrock:us-east-1:123456789012:custom-model/amazon.titan-text-lite-v1:0:4k/abc123def456';

describe('customModelRef', () => {
  test.each([
    // Base models: not references.
    ['gpt-4o', undefined],
    ['anthropic.claude-3-5-sonnet-20240620-v1:0', undefined],
    ['us.anthropic.claude-sonnet-4-20250514-v1:0', undefined],
    [
      'arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0',
      undefined,
    ],
    [
      'arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-3-haiku-20240307-v1:0',
      undefined,
    ],

    ['gemini-2.0-flash', undefined],
    ['google.gemini-2.0-flash', undefined],
    [
      'projects/p/locations/us-central1/publishers/google/models/gemini-2.0-flash',
      undefined,
    ],
    ['learn:thing', undefined],
    // Fine-tunes and checkpoints (the checkpoint belongs to its model).
    ['ft:gpt-4o-mini:org::abc', 'ft:gpt-4o-mini:org::abc'],
    ['ft:gpt-4o-mini:org::abc:ckpt-step-88', 'ft:gpt-4o-mini:org::abc'],
    ['  FT:gpt-4o-mini:org::abc ', 'FT:gpt-4o-mini:org::abc'],
    ['ft%3Agpt-4o-mini%3Aorg%3A%3Aabc', 'ft:gpt-4o-mini:org::abc'],
    ['gpt-35-turbo-0613.ft-b044a9d3', 'gpt-35-turbo-0613.ft-b044a9d3'],
    [
      'gpt-4o-mini-2024-07-18.ft-0e208cf3:ckpt-step-10',
      'gpt-4o-mini-2024-07-18.ft-0e208cf3',
    ],
    // Bedrock custom, provisioned, imported models and deployments.
    [PROVISIONED, PROVISIONED],
    [CUSTOM, CUSTOM],
    [
      'arn:aws:bedrock:us-west-2:123456789012:imported-model/abcdefghijkl',
      'arn:aws:bedrock:us-west-2:123456789012:imported-model/abcdefghijkl',
    ],
    [
      'arn:aws:bedrock:us-east-1:123456789012:custom-model-deployment/x1y2',
      'arn:aws:bedrock:us-east-1:123456789012:custom-model-deployment/x1y2',
    ],
    // Other partitions, regions, accounts, case and encoding: references
    // (compared as sent, so only an owned id passes).
    [
      'arn:aws-us-gov:bedrock:us-gov-west-1:123456789012:provisioned-model/abcd',
      'arn:aws-us-gov:bedrock:us-gov-west-1:123456789012:provisioned-model/abcd',
    ],
    [PROVISIONED.toUpperCase(), PROVISIONED.toUpperCase()],
    [encodeURIComponent(PROVISIONED), encodeURIComponent(PROVISIONED)],
    [
      encodeURIComponent(encodeURIComponent(PROVISIONED)),
      encodeURIComponent(encodeURIComponent(PROVISIONED)),
    ],
    // Base-looking but not a base model: traversal, upper case, other type.
    [
      'arn:aws:bedrock:us-east-1::foundation-model/../provisioned-model/abcd',
      'arn:aws:bedrock:us-east-1::foundation-model/../provisioned-model/abcd',
    ],
    [
      'ARN:AWS:BEDROCK:us-east-1::foundation-model/anthropic.claude',
      'ARN:AWS:BEDROCK:us-east-1::foundation-model/anthropic.claude',
    ],
    [
      'arn:aws:sagemaker:us-east-1:123456789012:endpoint/my-endpoint',
      'arn:aws:sagemaker:us-east-1:123456789012:endpoint/my-endpoint',
    ],
    // Made in the account, routing not looked up: owned references (L1).
    [
      'arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/abc123',
      'arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/abc123',
    ],
    [
      'arn:aws:bedrock:us-east-1:123456789012:prompt-router/my-router',
      'arn:aws:bedrock:us-east-1:123456789012:prompt-router/my-router',
    ],
    [
      'arn:aws:bedrock:us-east-1:123456789012:default-prompt-router/anthropic.claude:1',
      undefined,
    ],
    // An ARN holding `.ft-` or `endpoints.` is classified as an ARN (L3).
    [
      'arn:aws:bedrock:us-east-1:123456789012:custom-model/amazon.ft-x/y',
      'arn:aws:bedrock:us-east-1:123456789012:custom-model/amazon.ft-x/y',
    ],
    // Unanchored fine-tune / endpoint spellings: references as sent.
    ['x/gpt-4o.ft-abc/../y', 'x/gpt-4o.ft-abc/../y'],
    ['foo/endpoints/42', 'foo/endpoints/42'],
    ['endpoints.42/x', 'endpoints.42/x'],
    // Publisher model names with dot segments are not base models (L2).
    [
      'projects/p/locations/l/publishers/google/models/../../endpoints/9',
      'projects/p/locations/l/publishers/google/models/../../endpoints/9',
    ],
    ['publishers/google/models/..', 'publishers/google/models/..'],
    [
      'projects/p/locations/l/publishers/google/models/%2e%2e',
      'projects/p/locations/l/publishers/google/models/%2e%2e',
    ],
    ['publishers/google/models/gemini-2.0-flash', undefined],
    // Vertex AI tuned endpoints and models.
    ['endpoints.1234567890', vertexEndpointRef('1234567890')],
    ['Endpoints.1234567890', vertexEndpointRef('1234567890')],
    [
      'projects/my-proj/locations/us-central1/endpoints/1234567890',
      vertexEndpointRef('1234567890'),
    ],
    ['projects%2Fp%2Flocations%2Fl%2Fendpoints%2F99', vertexEndpointRef('99')],
    [
      'projects/p/locations/us-central1/models/555@1',
      'projects/p/locations/us-central1/models/555@1',
    ],
  ])('%s', (model, ref) => {
    expect(customModelRef(model)).toBe(ref);
  });
});

/** Every Bedrock model id the repo lists (models, catalog, prices). */
function repoBedrockIds(): string[] {
  const ids = new Set<string>();
  for (const m of (modelsJson as any).data ?? []) {
    const p = typeof m.provider === 'object' ? m.provider?.id : m.provider;
    if (p === 'bedrock') ids.add(m.id);
  }
  const cat = (catalogJson as any).models ?? {};
  for (const [k, v] of Object.entries<any>(cat))
    if (v && typeof v === 'object' && v.provider === 'bedrock')
      ids.add(v.id ?? k);
  for (const k of Object.keys((pricingJson as any).tokenPricing?.bedrock ?? {}))
    ids.add(k);
  return [...ids];
}

describe('bedrockModelRef (M1)', () => {
  test('every Bedrock model id in the repo lists is a base model', () => {
    const ids = repoBedrockIds();
    expect(ids.length).toBeGreaterThan(20);
    for (const id of ids)
      expect([id, bedrockModelRef(id)]).toEqual([id, undefined]);
    for (const id of ids.filter((x) => !/^(?:us|eu|apac|global)\./.test(x)))
      expect(bedrockModelRef(`us.${id}`)).toBeUndefined();
  });

  test.each([
    // Bare provisioned / imported ids, custom and provisioned names.
    ['abcd1234efgh', 'abcd1234efgh'],
    ['my-provisioned-throughput', 'my-provisioned-throughput'],
    ['my_custom_model', 'my_custom_model'],
    // An unknown vendor, a vendor-less id, a path or encoding trick.
    ['victim.anthropic-claude', 'victim.anthropic-claude'],
    ['claude-3-haiku', 'claude-3-haiku'],
    ['anthropic.claude%2F..%2Fx', 'anthropic.claude%2F..%2Fx'],
    [
      'ANTHROPIC.CLAUDE-3-HAIKU-20240307-V1:0',
      'ANTHROPIC.CLAUDE-3-HAIKU-20240307-V1:0',
    ],
    [
      'xx.anthropic.claude-3-haiku-20240307-v1:0',
      'xx.anthropic.claude-3-haiku-20240307-v1:0',
    ],
    // Base models and ARNs.
    ['anthropic.claude-3-haiku-20240307-v1:0', undefined],
    ['us-gov.anthropic.claude-3-haiku-20240307-v1:0', undefined],
    ['global.anthropic.claude-sonnet-4-20250514-v1:0', undefined],
    [PROVISIONED, PROVISIONED],
  ])('%s', (model, ref) => {
    expect(bedrockModelRef(model)).toBe(ref);
  });

  test('every cross-region prefix the provider strips is a base prefix', () => {
    const prefixes = BEDROCK_PROFILE_PREFIX.source
      .replace(/^\^\(|\)$/g, '')
      .split('|')
      .map((p) => p.replace(/\\\./g, '.'));
    expect(prefixes).toContain('in.');
    for (const p of prefixes) {
      const id = `${p}anthropic.claude-3-haiku-20240307-v1:0`;
      expect([id, bedrockModelRef(id)]).toEqual([id, undefined]);
      expect(
        bedrockModelRef(
          `arn:aws:bedrock:ap-south-1:123456789012:inference-profile/${id}`
        )
      ).toBeUndefined();
    }
    expect(
      bedrockModelRef('in.anthropic.claude-3-haiku-20240307-v1:0')
    ).toBeUndefined();
    expect(bedrockModelRef('xx.anthropic.claude-3-haiku-20240307-v1:0')).toBe(
      'xx.anthropic.claude-3-haiku-20240307-v1:0'
    );
  });

  test('a body, the target models and a pass-through path', () => {
    expect(
      bedrockModelRefs(
        {
          model: 'anthropic.claude-3-haiku-20240307-v1:0',
          nested: { modelId: 'abcd1234efgh' },
          metadata: { model: 'ignored' },
        },
        ['my-pt'],
        '/v1/proxy/model/abcd1234efgh/invoke'
      ).sort()
    ).toEqual(['abcd1234efgh', 'my-pt'].sort());
    expect(bedrockModelRefs({}, [], '')).toEqual([]);
  });

  test('foundationModel must agree with a foundation-model id', () => {
    const fm = 'anthropic.claude-3-haiku-20240307-v1:0';
    expect(bedrockFoundationMismatch({ model: fm, foundationModel: fm })).toBe(
      false
    );
    expect(
      bedrockFoundationMismatch({ model: `us.${fm}`, foundationModel: fm })
    ).toBe(false);
    expect(
      bedrockFoundationMismatch({
        model: 'amazon.nova-pro-v1:0',
        foundationModel: fm,
      })
    ).toBe(true);
    // An ARN needs it, and is owner-checked itself.
    expect(
      bedrockFoundationMismatch({ model: PROVISIONED, foundationModel: fm })
    ).toBe(false);
    expect(
      bedrockFoundationMismatch({ model: 'abcd1234efgh', foundationModel: fm })
    ).toBe(false);
    expect(bedrockFoundationMismatch({ model: fm })).toBe(false);
  });
});

describe('Vertex AI OpenAI-compatible endpoint under v1beta1', () => {
  const OPENAPI =
    'projects/p/locations/us-central1/endpoints/openapi/chat/completions';
  test.each([
    ['POST', `/v1/proxy/v1beta1/${OPENAPI}`, 'none'],
    ['POST', `/v1/proxy/v1/${OPENAPI}`, 'none'],
    ['GET', `/v1/proxy/v1beta1/${OPENAPI}`, 'refuse'],
    [
      'POST',
      '/v1/proxy/v1beta1/projects/p/locations/l/endpoints/123:predict',
      'refuse',
    ],
    [
      'POST',
      '/v1/proxy/v1beta1/projects/p/locations/l/endpoints/123/chat/completions',
      'refuse',
    ],
    [
      'POST',
      `/v1/proxy/v1beta1/${OPENAPI.replace('openapi/', 'openapi%2F')}`,
      'invalid',
    ],
    [
      'POST',
      '/v1/proxy/v1beta1/projects/p/locations/l/cachedContents',
      'refuse',
    ],
  ])('%s %s', (method, path, kind) => {
    expect(classifyObjectRoute(method, path).kind).toBe(kind);
  });
});

describe('non-string models (H1)', () => {
  test('arrays, objects and numbers under a model key are refused', () => {
    expect(modelValueUnverifiable([PROVISIONED])).toBe(true);
    expect(modelValueUnverifiable({ id: PROVISIONED })).toBe(true);
    expect(modelValueUnverifiable(1)).toBe(true);
    expect(modelValueUnverifiable(null)).toBe(false);
    expect(modelValueUnverifiable(undefined)).toBe(false);
    expect(modelValueUnverifiable('gpt-4o')).toBe(false);
    // A schema property called `model` is a schema node, not a model.
    expect(modelValueUnverifiable({ type: 'string' })).toBe(false);
    for (const body of [
      { model: [PROVISIONED] },
      { modelId: [PROVISIONED] },
      { foundationModel: ['x'] },
      { requests: [{ body: { model: [PROVISIONED] } }] },
    ])
      expect(() => collectRefs(body)).toThrow(RefsUnverifiable);
    expect([
      ...collectRefs({
        model: 'gpt-4o',
        generationConfig: {
          responseSchema: { properties: { model: { type: 'string' } } },
        },
      }),
    ]).toEqual([]);
  });
});

describe('collectRefs with custom models', () => {
  test('model keys anywhere in a body name custom models', () => {
    const refs = collectRefs({
      model: 'endpoints.42',
      modelId: PROVISIONED,
      nested: { baseModelIdentifier: CUSTOM, model_id: 'gpt-4o' },
      messages: [{ role: 'user', content: `what is ${PROVISIONED}?` }],
      metadata: { model: PROVISIONED },
    });
    expect([...refs].sort()).toEqual(
      [vertexEndpointRef('42'), PROVISIONED, CUSTOM].sort()
    );
  });
});

describe('pathModelRefs', () => {
  test('Bedrock pass-through model paths', () => {
    const enc = encodeURIComponent(PROVISIONED);
    expect(pathModelRefs(`/v1/proxy/model/${enc}/invoke`)).toEqual([
      PROVISIONED,
    ]);
    expect(pathModelRefs(`/v1/model/${enc}/converse-stream`)).toEqual([
      PROVISIONED,
    ]);
    expect(
      pathModelRefs(`/v1/model/${encodeURIComponent(enc)}/INVOKE`)
    ).toEqual([PROVISIONED]);
    expect(
      pathModelRefs('/v1/model/anthropic.claude-3-haiku-20240307-v1:0/invoke')
    ).toEqual([]);
    expect(
      pathModelRefs(
        `/v1/model/${encodeURIComponent('arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0')}/converse`
      )
    ).toEqual([]);
    // An ARN elsewhere in a path: never recorded, so refused.
    expect(pathModelRefs(`/v1/async-invoke/${enc}`)).toEqual([
      `async-invoke/${PROVISIONED}`,
    ]);
    expect(pathModelRefs('/v1/chat/completions')).toEqual([]);
    expect(pathModelRefs('/other')).toEqual([]);
  });
});

describe('fine-tuning answers', () => {
  test('Vertex AI tuned endpoint of a job', () => {
    expect(
      tunedEndpointRecords({
        fine_tuned_endpoint: 'projects/1/locations/us-central1/endpoints/77',
      })
    ).toEqual([{ object_id: vertexEndpointRef('77'), object_type: 'model' }]);
    expect(tunedEndpointRecords({})).toEqual([]);
  });

  test('checkpoint lists', () => {
    expect(
      isCheckpointList('GET', '/v1/fine_tuning/jobs/ftjob-1/checkpoints')
    ).toBe(true);
    expect(
      isCheckpointList('GET', '/v1/proxy/fine_tuning/jobs/ftjob-1/checkpoints/')
    ).toBe(true);
    expect(
      isCheckpointList('POST', '/v1/fine_tuning/jobs/ftjob-1/checkpoints')
    ).toBe(false);
    expect(isCheckpointList('GET', '/v1/fine_tuning/jobs/ftjob-1')).toBe(false);
    expect(
      checkpointRecords(
        {
          data: [
            {
              id: 'ftckpt_1',
              fine_tuning_job_id: 'ftjob-1',
              fine_tuned_model_checkpoint:
                'ft:gpt-4o-mini:org::abc:ckpt-step-8',
            },
            // Another job's checkpoint in the answer: not recorded.
            {
              id: 'ftckpt_x',
              fine_tuning_job_id: 'ftjob-2',
              fine_tuned_model_checkpoint:
                'ft:gpt-4o-mini:org::zzz:ckpt-step-8',
            },
          ],
        },
        'ftjob-1'
      )
    ).toEqual([
      { object_id: 'ftckpt_1', object_type: 'fine_tuning.checkpoint' },
      {
        object_id: 'ft:gpt-4o-mini:org::abc:ckpt-step-8',
        object_type: 'model',
      },
      { object_id: 'ft:gpt-4o-mini:org::abc', object_type: 'model' },
    ]);
    expect(checkpointRecords({ object: 'list' }, 'ftjob-1')).toEqual([]);
  });
});

// ── Through the middleware ────────────────────────────────────────────

class FakeStore {
  owners_ = new Map<string, string>();
  recorded: { key: string; objects: ObjectRecord[] }[] = [];
  async owners(_s: unknown, ids: string[]) {
    const out = new Map<string, string>();
    for (const id of ids) {
      const o = this.owners_.get(id);
      if (o) out.set(id, o);
    }
    return out;
  }
  async record(_s: unknown, key: string, objects: ObjectRecord[]) {
    this.recorded.push({ key, objects });
    const out = new Map<string, string>();
    for (const o of objects) {
      if (!this.owners_.has(o.object_id)) this.owners_.set(o.object_id, key);
      out.set(o.object_id, this.owners_.get(o.object_id)!);
    }
    return out;
  }
}

function app(
  store: FakeStore,
  scope: 'key' | 'pool',
  upstream: (c: any) => Response | Promise<Response>
) {
  const a = new Hono();
  a.use('*', async (c, next) => {
    c.set(VIRTUAL_KEY_CONTEXT as any, {
      virtualKey: { id: 'vk-a', object_scope: scope, allowed_models: null },
      credentials: [],
    });
    await next();
  });
  a.use('*', psVirtualKeyObjects(store as unknown as ObjectOwnerStore));
  a.all('*', (c) => upstream(c));
  return a;
}

const ok = (body: unknown) =>
  new Response(JSON.stringify(body), {
    headers: { 'content-type': 'application/json' },
  });

describe('psVirtualKeyObjects with custom models', () => {
  const saved = { ...process.env };
  beforeAll(() => {
    process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
    process.env.PS_VIRTUAL_KEYS_API_KEY = 'k';
    process.env.PS_COLLECTOR_URL = 'http://localhost:8000';
  });
  afterAll(() => {
    process.env = saved;
  });

  const chat = (a: Hono, model: string) =>
    a.request('/v1/chat/completions', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ model, messages: [] }),
    });

  test('an unowned provisioned ARN or tuned endpoint answers 404; an owned one passes', async () => {
    const store = new FakeStore();
    store.owners_.set(PROVISIONED, 'vk-b');
    store.owners_.set(vertexEndpointRef('42'), 'vk-a');
    const a = app(store, 'key', () => ok({ ok: true }));
    expect((await chat(a, PROVISIONED)).status).toBe(404);
    // Region / account / case / encoding variants of an owned id are not it.
    store.owners_.set(CUSTOM, 'vk-a');
    expect((await chat(a, CUSTOM)).status).toBe(200);
    expect((await chat(a, encodeURIComponent(CUSTOM))).status).toBe(200);
    for (const v of [
      CUSTOM.replace('us-east-1', 'us-west-2'),
      CUSTOM.replace('123456789012', '210987654321'),
      CUSTOM.toUpperCase(),
      encodeURIComponent(encodeURIComponent(CUSTOM)),
    ])
      expect((await chat(a, v)).status).toBe(404);
    expect((await chat(a, 'endpoints.42')).status).toBe(200);
    expect((await chat(a, 'projects/x/locations/y/endpoints/42')).status).toBe(
      200
    );
    expect((await chat(a, 'endpoints.43')).status).toBe(404);
    expect((await chat(a, 'gpt-4o')).status).toBe(200);
  });

  test('a pass-through Bedrock path with an unowned ARN answers 404', async () => {
    const store = new FakeStore();
    const a = app(store, 'key', () => ok({}));
    const res = await a.request(
      `/v1/proxy/model/${encodeURIComponent(PROVISIONED)}/invoke`,
      {
        method: 'POST',
        body: '{}',
        headers: { 'content-type': 'application/json' },
      }
    );
    expect(res.status).toBe(404);
    store.owners_.set(PROVISIONED, 'vk-a');
    const owned = await a.request(
      `/v1/proxy/model/${encodeURIComponent(PROVISIONED)}/invoke`,
      {
        method: 'POST',
        body: '{}',
        headers: { 'content-type': 'application/json' },
      }
    );
    expect(owned.status).toBe(200);
  });

  test('tryPost refuses a non-string override model and bare Bedrock ids', async () => {
    const store = new FakeStore();
    store.owners_.set('mine12345678', 'vk-a');
    const a = app(store, 'key', async (c: any) => {
      const q = new URL(c.req.url).searchParams;
      const denied = await targetRefsDenied(
        c,
        { model: q.get('model') ?? 'anthropic.claude-3-haiku-20240307-v1:0' },
        q.get('override') ? { model: [PROVISIONED] } : undefined,
        [],
        store as unknown as ObjectOwnerStore,
        {
          provider: q.get('provider') ?? undefined,
          foundationModel: q.get('fm') ?? undefined,
        }
      );
      return denied ?? ok({});
    });
    const status = async (q: string) =>
      (await a.request(`/v1/chat/completions?${q}`, { method: 'POST' })).status;
    expect(await status('override=1')).toBe(400);
    expect(await status('provider=bedrock')).toBe(200);
    expect(await status('provider=bedrock&model=victim12345a')).toBe(404);
    expect(await status('provider=bedrock&model=mine12345678')).toBe(200);
    // A config target's foundation_model must agree too (it wins).
    expect(await status('provider=bedrock&fm=amazon.nova-pro-v1:0')).toBe(400);
    expect(
      await status(
        'provider=bedrock&fm=us.anthropic.claude-3-haiku-20240307-v1:0'
      )
    ).toBe(200);
    // ...also when it is a bare id (it disagrees with the model).
    expect(await status('provider=bedrock&fm=victim12345a')).toBe(400);
    // Bare ids are only references on Bedrock.
    expect(await status('provider=openai&model=victim12345a')).toBe(200);
  });

  test('v1beta1 OpenAI-compatible calls run publisher models only', async () => {
    const store = new FakeStore();
    const a = app(store, 'key', () => ok({}));
    const call = (model: string) =>
      a.request(
        '/v1/proxy/v1beta1/projects/p/locations/us-central1/endpoints/openapi/chat/completions',
        {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ model, messages: [] }),
        }
      );
    expect((await call('meta/llama-3.3-70b-instruct-maas')).status).toBe(200);
    expect((await call('endpoints.42')).status).toBe(403);
  });

  test('a pool key is not checked', async () => {
    const store = new FakeStore();
    const a = app(store, 'pool', () => ok({}));
    expect((await chat(a, PROVISIONED)).status).toBe(200);
  });

  test('a Bedrock batch id holding an ARN is still an object id, not a model', async () => {
    const store = new FakeStore();
    const id = encodeURIComponent(
      'arn:aws:bedrock:us-east-1:123456789012:model-invocation-job/abc'
    );
    store.owners_.set(id, 'vk-a');
    const a = app(store, 'key', () => ok({ id }));
    expect((await a.request(`/v1/batches/${id}`)).status).toBe(200);
  });

  test("a job's checkpoint list records its checkpoints for the job's owner", async () => {
    const store = new FakeStore();
    store.owners_.set('ftjob-1', 'vk-a');
    const list = {
      object: 'list',
      data: [
        {
          id: 'ftckpt_1',
          fine_tuning_job_id: 'ftjob-1',
          fine_tuned_model_checkpoint: 'ft:gpt-4o-mini:org::abc:ckpt-step-8',
        },
      ],
    };
    const a = app(store, 'key', () => ok(list));
    const res = await a.request(
      '/v1/proxy/fine_tuning/jobs/ftjob-1/checkpoints'
    );
    expect(res.status).toBe(200);
    expect(store.owners_.get('ftckpt_1')).toBe('vk-a');
    expect(store.owners_.get('ft:gpt-4o-mini:org::abc:ckpt-step-8')).toBe(
      'vk-a'
    );
    // Now the checkpoint runs, and its permissions route answers.
    expect((await chat(a, 'ft:gpt-4o-mini:org::abc:ckpt-step-8')).status).toBe(
      200
    );
    expect(
      (
        await a.request(
          '/v1/fine_tuning/checkpoints/ft:gpt-4o-mini:org::abc:ckpt-step-8/permissions'
        )
      ).status
    ).toBe(200);
    // Another key's job: its checkpoint list is refused before any record.
    store.owners_.set('ftjob-2', 'vk-b');
    expect(
      (await a.request('/v1/proxy/fine_tuning/jobs/ftjob-2/checkpoints')).status
    ).toBe(404);
  });

  test('a Vertex AI tuning job records its endpoint', async () => {
    const store = new FakeStore();
    const a = app(store, 'key', () =>
      ok({
        id: '987',
        object: 'finetune',
        fine_tuned_model: 'projects/1/locations/us-central1/models/5@1',
        fine_tuned_endpoint: 'projects/1/locations/us-central1/endpoints/55',
      })
    );
    const res = await a.request('/v1/fine_tuning/jobs', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'gemini-2.0-flash', training_file: 'x' }),
    });
    // training_file 'x' is not owned: refused before the call.
    expect(res.status).toBe(404);
    store.owners_.set('x', 'vk-a');
    const created = await a.request('/v1/fine_tuning/jobs', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'gemini-2.0-flash', training_file: 'x' }),
    });
    expect(created.status).toBe(200);
    expect(store.owners_.get(vertexEndpointRef('55'))).toBe('vk-a');
    expect(
      store.owners_.get('projects/1/locations/us-central1/models/5@1')
    ).toBe('vk-a');
    // Both recorded forms now run for the owner, on the unified route...
    const run = (model: string) =>
      a.request('/v1/chat/completions', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ model, messages: [] }),
      });
    expect((await run('endpoints.55')).status).toBe(200);
    expect(
      (await run('projects/1/locations/us-central1/models/5@1')).status
    ).toBe(200);
    // ...and not for another key's tuned model or endpoint.
    store.owners_.set('projects/1/locations/us-central1/models/6@1', 'vk-b');
    store.owners_.set(vertexEndpointRef('66'), 'vk-b');
    expect(
      (await run('projects/1/locations/us-central1/models/6@1')).status
    ).toBe(404);
    expect((await run('endpoints.66')).status).toBe(404);
  });
});
