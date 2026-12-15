/**
 * Vertex AI batch output for key-scoped virtual keys (#343): the pure
 * shapes (./vertexBatchOutput.ts) and the isolation middleware with a
 * fake owner store, around a fake provider.
 */
import { Hono } from 'hono';
import {
  canonicalGcsUri,
  gcsBatch,
  pinnedVertexBatchOutputs,
  pinVertexBatch,
  vertexOutputDirAllowed,
} from './vertexBatchOutput';
import {
  classifyObjectRoute,
  isStorageRef,
  keyScopedIsolation,
  pinBatchOutput,
  psVirtualKeyObjects,
} from './objects';
import { encodedStorageFileId } from './objectShapes';
import { ObjectOwnerStore, ObjectRecord } from './objectStore';
import { VIRTUAL_KEY_CONTEXT } from './index';

const UUID = '0b6a3c1e-5f0d-4a8e-9c47-2d1f3e4a5b6c';
const INPUT = 'gs://shared/in-1.jsonl';
const DIR = `gs://shared/${UUID}/prediction-model-2026-12-15T10:00:00.000Z`;
const OUT = `${DIR}/predictions.jsonl`;
const enc = encodeURIComponent;

describe('canonicalGcsUri', () => {
  test.each([
    'gs://shared/in.jsonl',
    'gs://b-1.example/a/b/c.jsonl',
    `${DIR}/predictions.jsonl`,
  ])('accepts %s', (uri) => expect(canonicalGcsUri(uri)).toBe(true));

  test.each([
    'GS://shared/in.jsonl',
    'gs://Shared/in.jsonl',
    'gs://shared',
    'gs://shared/',
    'gs://shared/gs://victim.jsonl',
    'gs://shared/a/../victim.jsonl',
    'gs://shared/./victim.jsonl',
    'gs://shared//victim.jsonl',
    'gs://shared/victim.jsonl?x',
    'gs://shared/victim.jsonl#x',
    'gs://shared/victim%2Ejsonl',
    'gs://shared/a\\victim.jsonl',
    'gs://shared/*.jsonl',
    'gs://shared/victim.jsonl ',
    'gs://shared/a\nb',
    's3://shared/in.jsonl',
    'https://storage.googleapis.com/shared/in.jsonl',
  ])('refuses %j', (uri) => expect(canonicalGcsUri(uri)).toBe(false));

  test('folders', () => {
    expect(canonicalGcsUri('gs://shared/', true)).toBe(true);
    expect(canonicalGcsUri(`gs://shared/${UUID}/`, true)).toBe(true);
    expect(canonicalGcsUri('gs://shared/x', true)).toBe(false);
    expect(canonicalGcsUri('gs://shared//', true)).toBe(false);
  });
});

describe('pinVertexBatch', () => {
  const body = {
    model: 'gemini-2.5-flash',
    input_file_id: enc(INPUT),
    endpoint: '/v1/chat/completions',
  };

  test('the output goes to <input folder><uuid>/', () => {
    const a = pinVertexBatch(body, undefined);
    const b = pinVertexBatch(body, undefined);
    expect(a.ok && b.ok).toBe(true);
    const out = (a as any).body.output_data_config;
    expect(out).toMatch(/^gs:\/\/shared\/[0-9a-f-]{36}\/$/);
    expect(out).not.toBe((b as any).body.output_data_config);
    // The input is read from override_params when a config sets it.
    const o = pinVertexBatch(body, {
      input_file_id: enc('gs://other/x/y.jsonl'),
    });
    expect((o as any).body.output_data_config).toMatch(
      /^gs:\/\/other\/x\/[0-9a-f-]{36}\/$/
    );
  });

  test.each([
    'gs://shared/vk-b/',
    'gs://other-bucket/out',
    '%67s://other-bucket/out',
    'gs:%2F%2Fother-bucket%2Fout',
    enc(enc('gs://other-bucket/out')),
    'bq://project.dataset.table',
    '',
  ])('a caller-chosen output_data_config %j is refused', (output) => {
    for (const r of [
      pinVertexBatch({ ...body, output_data_config: output }, undefined),
      pinVertexBatch(body, { output_data_config: output }),
    ]) {
      expect(r.ok).toBe(false);
      expect((r as any).code).toBe('virtual_key_object_name_not_allowed');
    }
  });

  test.each([
    { outputConfig: { gcsDestination: { outputUriPrefix: 'gs://x/' } } },
    { output_config: {} },
    { OUTPUT_CONFIG: {} },
    { inputConfig: { bigquerySource: { inputUri: 'bq://p.d.t' } } },
    { service_account: 'sa@p.iam.gserviceaccount.com' },
    { model: 'projects/p/locations/l/models/1' },
  ])('provider_options %j are refused', (options) => {
    const r = pinVertexBatch({ ...body, provider_options: options }, undefined);
    expect(r.ok).toBe(false);
  });

  test('allowed provider_options pass; a non-object is refused', () => {
    const r = pinVertexBatch(
      {
        ...body,
        provider_options: { labels: { team: 'a' }, model_parameters: {} },
      },
      undefined
    );
    expect(r.ok).toBe(true);
    for (const options of [null, [], 'x'])
      expect(
        pinVertexBatch({ ...body, provider_options: options }, undefined).ok
      ).toBe(false);
  });

  test.each([
    'gs://shared/gs://victim.jsonl',
    'gs://shared/a/../victim.jsonl',
    'gs://shared/x.jsonl?y',
    'gs://shared/',
  ])('an input that is not a plain object URI (%s) is refused', (input) => {
    const r = pinVertexBatch({ ...body, input_file_id: enc(input) }, undefined);
    expect(r.ok).toBe(false);
    expect((r as any).code).toBe('virtual_key_object_refs_unverified');
  });

  test('no input: left to the provider', () => {
    const r = pinVertexBatch({ model: 'm' }, undefined);
    expect(r).toEqual({ ok: true, body: { model: 'm' } });
  });
});

describe('pinnedVertexBatchOutputs', () => {
  const batch = (output: string, input = INPUT) => ({
    id: '42',
    object: 'batch',
    input_file_id: enc(input),
    output_file_id: enc(output),
    error_file_id: enc(`gs://shared/${UUID}/`),
  });

  test('the prediction file of the pinned folder, and of the input folder (older batches)', () => {
    expect(pinnedVertexBatchOutputs(batch(OUT))).toEqual([enc(OUT)]);
    const emb = `${DIR}/000000000000.jsonl`;
    expect(pinnedVertexBatchOutputs(batch(emb))).toEqual([enc(emb)]);
    const legacy =
      'gs://shared/prediction-model-2026-12-15T10:00:00.000Z/predictions.jsonl';
    expect(pinnedVertexBatchOutputs(batch(legacy))).toEqual([enc(legacy)]);
  });

  test.each([
    // The create answer: the prefix itself, a folder.
    `gs://shared/${UUID}/`,
    // Caller-chosen prefixes and crafted names.
    'gs://shared/gs://victim.jsonl',
    'gs://shared/victim.jsonl',
    `gs://other/${UUID}/prediction-x/predictions.jsonl`,
    `gs://shared/vk-b/prediction-x/predictions.jsonl`,
    `gs://shared/${UUID}/x/prediction-x/predictions.jsonl`,
    `gs://shared/not-a-uuid/prediction-x/predictions.jsonl`,
    `gs://shared/${UUID}/prediction-x/other.jsonl`,
    `gs://shared/${UUID}/prediction-x/../predictions.jsonl`,
    `gs://shared/${UUID}/prediction-x/predictions.jsonl?y`,
    `GS://shared/${UUID}/prediction-x/predictions.jsonl`,
  ])('records nothing for %s', (output) => {
    expect(pinnedVertexBatchOutputs(batch(output))).toEqual([]);
  });

  test('nothing without a canonical input', () => {
    expect(
      pinnedVertexBatchOutputs(batch(OUT, 'gs://shared/gs://in-1.jsonl'))
    ).toEqual([]);
    expect(pinnedVertexBatchOutputs({ output_file_id: enc(OUT) })).toEqual([]);
    expect(pinnedVertexBatchOutputs(null)).toEqual([]);
  });

  test('gcsBatch and vertexOutputDirAllowed', () => {
    expect(gcsBatch(batch(OUT))).toBe(true);
    expect(gcsBatch({ output_file_id: 'GS%3A%2F%2Fb%2Fx' })).toBe(true);
    expect(gcsBatch({ output_file_id: 'file-1' })).toBe(false);
    expect(vertexOutputDirAllowed(INPUT, DIR)).toBe(true);
    expect(vertexOutputDirAllowed(INPUT, `${DIR}/`)).toBe(false);
    expect(vertexOutputDirAllowed(INPUT, 'gs://shared/../x/prediction-y')).toBe(
      false
    );
    expect(vertexOutputDirAllowed(undefined, DIR)).toBe(false);
  });
});

describe('storage URIs in other encodings', () => {
  test.each([
    'gs://b/x',
    ' gs://b/x',
    'GS://b/x',
    enc('gs://b/x'),
    '%67s://b/x',
    'gs:%2F%2Fb%2Fx',
    enc(enc('gs://b/x')),
    enc(enc(enc('gs://b/x'))),
  ])('%j is a reference', (v) => expect(isStorageRef(v)).toBe(true));

  test.each(['gs', 'file-1', '%zz', 'https://example.com/gs://b/x'])(
    '%j is not',
    (v) => expect(isStorageRef(v)).toBe(false)
  );

  test('file ids naming more than one object, however read, are not storage ids', () => {
    for (const uri of [
      'gs://shared/gs://victim.jsonl',
      'gs://shared/x?y',
      'gs://shared/x#y',
      'gs://shared//x',
      `gs://shared/${enc('x')}%2541`,
    ])
      expect(encodedStorageFileId(enc(uri))).toBe(false);
    expect(encodedStorageFileId(enc(OUT))).toBe(true);
    expect(encodedStorageFileId(enc('gs://shared/folder/'))).toBe(true);
    expect(
      classifyObjectRoute(
        'GET',
        `/v1/files/${enc('gs://shared/gs://v')}/content`
      )
    ).toEqual({ kind: 'invalid' });
  });
});

// ── The middleware, with a fake owner store ──────────────────────────

class FakeStore extends ObjectOwnerStore {
  owned = new Map<string, string>();
  failing = false;
  async owners(_s: unknown, ids: string[]) {
    if (this.failing) throw new Error('collector down');
    const out = new Map<string, string>();
    for (const id of ids) {
      const o = this.owned.get(id);
      if (o) out.set(id, o);
    }
    return out;
  }
  async record(_s: unknown, keyId: string, objects: ObjectRecord[]) {
    if (this.failing) throw new Error('collector down');
    const out = new Map<string, string>();
    for (const o of objects) {
      if (!this.owned.has(o.object_id)) this.owned.set(o.object_id, keyId);
      out.set(o.object_id, this.owned.get(o.object_id) as string);
    }
    return out;
  }
}

const vertexJob = (id: string, output: string, input = INPUT) => ({
  id,
  object: 'batch',
  status: 'completed',
  input_file_id: enc(input),
  output_file_id: enc(output),
  error_file_id: enc(`gs://shared/${UUID}/`),
});

function appFor(
  store: FakeStore,
  keyId: string,
  scope: 'key' | 'pool',
  answers: Record<string, unknown>
) {
  const app = new Hono();
  app.use('*', async (c, next) => {
    c.set(
      VIRTUAL_KEY_CONTEXT as never,
      {
        virtualKey: { id: keyId, object_scope: scope },
        credentials: [],
        servedBy: { id: 'cred-1', provider: 'vertex-ai' },
      } as never
    );
    await next();
  });
  app.use('*', psVirtualKeyObjects(store));
  app.all('*', (c) => {
    const answer = answers[`${c.req.method} ${new URL(c.req.url).pathname}`];
    return answer === undefined
      ? c.json({ error: 'unexpected' }, 418)
      : c.json(answer as object);
  });
  return app;
}

describe('the middleware on Vertex AI batches', () => {
  const saved = { ...process.env };
  beforeAll(() => {
    process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
    process.env.PS_VIRTUAL_KEYS_API_KEY = 'ps-ingest-test';
  });
  afterAll(() => {
    process.env = saved;
  });

  test('a retrieve by the owner records the pinned prediction file only', async () => {
    const store = new FakeStore();
    store.owned.set('42', 'vk-a');
    const app = appFor(store, 'vk-a', 'key', {
      'GET /v1/batches/42': vertexJob('42', OUT),
    });
    expect((await app.request('/v1/batches/42')).status).toBe(200);
    expect(store.owned.get(enc(OUT))).toBe('vk-a');
    expect(store.owned.has(enc(`gs://shared/${UUID}/`))).toBe(false);
  });

  test('a crafted or caller-chosen output records nothing', async () => {
    for (const output of [
      'gs://shared/gs://victim.jsonl',
      'gs://shared/victim.jsonl',
      `gs://other/${UUID}/prediction-x/predictions.jsonl`,
    ]) {
      const store = new FakeStore();
      store.owned.set('42', 'vk-a');
      const app = appFor(store, 'vk-a', 'key', {
        'GET /v1/batches/42': vertexJob('42', output),
        'POST /v1/batches': vertexJob('43', output),
        'GET /v1/batches': { object: 'list', data: [vertexJob('42', output)] },
      });
      expect((await app.request('/v1/batches/42')).status).toBe(200);
      expect((await app.request('/v1/batches')).status).toBe(200);
      const created = await app.request('/v1/batches', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ model: 'gemini-2.5-flash' }),
      });
      expect(created.status).toBe(200);
      expect([...store.owned.keys()].sort()).toEqual(['42', '43']);
    }
  });

  test('another key’s batch: 404, and its files are not recorded, even by the pool key', async () => {
    const store = new FakeStore();
    store.owned.set('42', 'vk-b');
    const answers = {
      'GET /v1/batches/42': vertexJob('42', OUT),
      'GET /v1/batches/42/output': { ok: true },
      'GET /v1/batches': { object: 'list', data: [vertexJob('42', OUT)] },
    };
    const a = appFor(store, 'vk-a', 'key', answers);
    expect((await a.request('/v1/batches/42')).status).toBe(404);
    expect((await a.request('/v1/batches/42/output')).status).toBe(404);
    const list: any = await (await a.request('/v1/batches')).json();
    expect(list.data).toEqual([]);
    const admin = appFor(store, 'vk-admin', 'pool', answers);
    expect((await admin.request('/v1/batches/42')).status).toBe(200);
    expect((await admin.request('/v1/batches')).status).toBe(200);
    expect(store.owned.has(enc(OUT))).toBe(false);
  });

  test('a list records the output of the key’s own batches only', async () => {
    const store = new FakeStore();
    store.owned.set('42', 'vk-a');
    store.owned.set('7', 'vk-b');
    const other = OUT.replace(UUID, '11111111-2222-4333-8444-555555555555');
    const app = appFor(store, 'vk-a', 'key', {
      'GET /v1/batches': {
        object: 'list',
        data: [vertexJob('7', other), vertexJob('42', OUT)],
      },
    });
    const list: any = await (await app.request('/v1/batches')).json();
    expect(list.data.map((b: any) => b.id)).toEqual(['42']);
    expect(store.owned.get(enc(OUT))).toBe('vk-a');
    expect(store.owned.has(enc(other))).toBe(false);
  });

  test('output files by id: owner only, exact id; other forms 404 or 400', async () => {
    const store = new FakeStore();
    store.owned.set(enc(OUT), 'vk-a');
    const answers = {
      [`GET /v1/files/${enc(OUT)}/content`]: { ok: true },
    };
    const a = appFor(store, 'vk-a', 'key', answers);
    const b = appFor(store, 'vk-b', 'key', answers);
    expect((await a.request(`/v1/files/${enc(OUT)}/content`)).status).toBe(200);
    expect((await b.request(`/v1/files/${enc(OUT)}/content`)).status).toBe(404);
    for (const id of [
      enc(OUT).replace('gs%3A', 'GS%3A'),
      enc(OUT).replace(/%2F/g, '%2f'),
      enc(OUT.replace('gs://shared', 'gs://SHARED')),
      enc(enc(OUT)),
    ])
      expect((await a.request(`/v1/files/${id}/content`)).status).toBe(404);
    for (const id of [
      enc('gs://shared/gs://victim.jsonl'),
      enc(`${DIR}/../predictions.jsonl`),
      enc(`${OUT}?alt=media`),
    ])
      expect((await a.request(`/v1/files/${id}/content`)).status).toBe(400);
    expect(
      (await a.request(`/v1/files/${enc(OUT)}/content?x=/${enc(OUT)}/y`)).status
    ).toBe(400);
  });

  test('an output_data_config in another encoding is still a reference', async () => {
    const store = new FakeStore();
    const app = appFor(store, 'vk-a', 'key', {});
    for (const [output, status] of <[string, number][]>[
      ['%67s://other-bucket/out', 404],
      ['gs:%2F%2Fother-bucket%2Fout', 404],
      ['%67s://shared/vk-b/', 400],
    ]) {
      const res = await app.request('/v1/batches', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          model: 'gemini-2.5-flash',
          output_data_config: output,
        }),
      });
      expect(res.status).toBe(status);
    }
  });

  test('the store down: retrieve fails closed (503)', async () => {
    const store = new FakeStore();
    store.failing = true;
    const app = appFor(store, 'vk-a', 'key', {
      'GET /v1/batches/42/output': { ok: true },
    });
    expect((await app.request('/v1/batches/42/output')).status).toBe(503);
  });
});

describe('pinBatchOutput on Vertex AI', () => {
  const ctxFor = (scope: 'key' | 'pool') =>
    ({
      get: (k: string) =>
        k === VIRTUAL_KEY_CONTEXT
          ? { virtualKey: { id: 'vk-a', object_scope: scope }, credentials: [] }
          : undefined,
      env: {
        PS_VIRTUAL_KEYS_ENABLED: 'true',
        PS_VIRTUAL_KEYS_API_KEY: 'ps-ingest-test',
      },
      json: (b: unknown, status: number) =>
        new Response(JSON.stringify(b), { status }),
    }) as any;
  const body = { model: 'gemini-2.5-flash', input_file_id: enc(INPUT) };

  test('key-scoped keys are pinned; pool keys and other calls are not', () => {
    const saved = process.env.PS_VIRTUAL_KEYS_ENABLED;
    process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
    process.env.PS_VIRTUAL_KEYS_API_KEY = 'ps-ingest-test';
    try {
      const out: any = pinBatchOutput(
        ctxFor('key'),
        'createBatch',
        { provider: 'vertex-ai' },
        body
      );
      expect(out.output_data_config).toMatch(
        /^gs:\/\/shared\/[0-9a-f-]{36}\/$/
      );
      const refused = pinBatchOutput(
        ctxFor('key'),
        'createBatch',
        { provider: 'vertex-ai' },
        { ...body, output_data_config: 'gs://shared/' }
      );
      expect((refused as Response).status).toBe(400);
      const mine = { ...body, output_data_config: 'gs://admin/out/' };
      expect(
        pinBatchOutput(
          ctxFor('pool'),
          'createBatch',
          { provider: 'vertex-ai' },
          mine
        )
      ).toBe(mine);
      expect(
        pinBatchOutput(
          ctxFor('key'),
          'retrieveBatch',
          { provider: 'vertex-ai' },
          body
        )
      ).toBe(body);
      expect(keyScopedIsolation(ctxFor('key'))).toBe(true);
      expect(keyScopedIsolation(ctxFor('pool'))).toBe(false);
      expect(keyScopedIsolation({} as any)).toBe(false);
    } finally {
      process.env.PS_VIRTUAL_KEYS_ENABLED = saved;
      delete process.env.PS_VIRTUAL_KEYS_API_KEY;
    }
  });
});
