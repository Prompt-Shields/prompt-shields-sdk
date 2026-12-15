import { Hono } from 'hono';
import {
  checkpointRecords,
  customModelRef,
  isCheckpointList,
  pathModelRefs,
  tunedEndpointRecords,
  vertexEndpointRef,
} from './customModels';
import { collectRefs, psVirtualKeyObjects } from './objects';
import { VIRTUAL_KEY_CONTEXT } from './index';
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
    [
      'arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/abc123',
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
  upstream: (c: any) => Response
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
