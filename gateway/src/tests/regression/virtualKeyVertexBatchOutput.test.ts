/**
 * Vertex AI batch output for key-scoped virtual keys (#343,
 * middlewares/psVirtualKeys/vertexBatchOutput.ts) through the real gateway
 * app with the `vertex-ai` provider: two keys and a pool key on one Vertex
 * AI credential, the fake collector of the harness, fake Vertex AI and GCS.
 */
jest.mock('jose', () => ({}));

import { createHash } from 'crypto';
import {
  json,
  objectOwners,
  post,
  resetHarness,
  upstream,
  upstreamCalls,
  virtualKeyCollector,
} from './harness';
import app from '../../index';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import { defaultObjectStore } from '../../middlewares/psVirtualKeys/objectStore';

const KEY_A = 'ps-vk-team-a-0123456789abcdefghijklmnopqrstuvwxyz';
const KEY_B = 'ps-vk-team-b-0123456789abcdefghijklmnopqrstuvwxyz';
const KEY_ADMIN = 'ps-vk-admin-0123456789abcdefghijklmnopqrstuvwxyz0';
const A = 'vk-a';
const B = 'vk-b';
const enc = encodeURIComponent;
const sha16 = (s: string) =>
  createHash('sha256').update(s).digest('hex').slice(0, 16);

const INPUT = 'gs://shared/in-1.jsonl';
const UUID = '0b6a3c1e-5f0d-4a8e-9c47-2d1f3e4a5b6c';
const DIR = `gs://shared/${UUID}/prediction-model-2026-12-15T10:00:00.000Z`;
const OUT = `${DIR}/predictions.jsonl`;
const JOBS =
  'https://us-central1-aiplatform.googleapis.com/v1/projects/ps-p/locations/us-central1/batchPredictionJobs';

function resolutionFor(key: string) {
  const id = key === KEY_A ? A : key === KEY_B ? B : 'vk-admin';
  return {
    active: true,
    cache_ttl_seconds: 30,
    virtual_key: {
      id,
      name: id,
      team_id: null,
      project_id: null,
      principal_id: null,
      user_id: null,
      allowed_models: null,
      strategy: 'round_robin',
      expires_at: null,
      object_scope: key === KEY_ADMIN ? 'pool' : 'key',
    },
    credentials: [
      {
        id: '01900000-0000-7000-8000-0000000000c3',
        provider: 'vertex-ai',
        label: 'vertex',
        key_fingerprint: sha16('ya29.example'),
        api_key: 'ya29.example',
      },
    ],
    unavailable_credentials: [],
  };
}

const headers = (key: string) => ({
  authorization: `Bearer ${key}`,
  'x-portkey-provider': 'vertex-ai',
  'x-portkey-vertex-project-id': 'ps-p',
  'x-portkey-vertex-region': 'us-central1',
});
const get = (path: string, key: string) =>
  app.request(path, { headers: headers(key) });
const createBatch = (key: string, extra: Record<string, unknown> = {}) =>
  post(
    app,
    '/v1/batches',
    {
      model: 'gemini-2.5-flash',
      input_file_id: enc(INPUT),
      endpoint: '/v1/chat/completions',
      completion_window: '24h',
      ...extra,
    },
    headers(key)
  );
const errorCode = async (res: Response) =>
  ((await res.json()) as any).error?.code;

/** A Vertex AI batchPredictionJob as the API answers it. */
const job = (prefix: string, outputDir?: string, input = INPUT) => ({
  name: 'projects/1/locations/us-central1/batchPredictionJobs/42',
  displayName: 'job',
  model: 'publishers/google/models/gemini-2.5-flash',
  state: outputDir ? 'JOB_STATE_SUCCEEDED' : 'JOB_STATE_PENDING',
  createTime: '2026-12-15T10:00:00Z',
  inputConfig: { instancesFormat: 'jsonl', gcsSource: { uris: [input] } },
  outputConfig: {
    predictionsFormat: 'jsonl',
    gcsDestination: { outputUriPrefix: prefix },
  },
  ...(outputDir && { outputInfo: { gcsOutputDirectory: outputDir } }),
});

const ROW =
  JSON.stringify({
    requestId: 'a',
    status: '',
    response: {
      responseId: 'r1',
      candidates: [
        {
          content: { role: 'model', parts: [{ text: 'Hi' }] },
          finishReason: 'STOP',
        },
      ],
    },
  }) + '\n';
const gcs = () =>
  upstream(/^https:\/\/storage\.googleapis\.com\//, (c) =>
    c.method === 'HEAD'
      ? new Response(null, { status: 200, headers: { 'content-length': '1' } })
      : new Response(ROW, { status: 200 })
  );

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  defaultObjectStore.clear();
  poolState.reset();
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  virtualKeyCollector((body) => json(resolutionFor(body.key)));
  objectOwners.set(enc(INPUT), A);
});

afterAll(() => {
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
});

describe('Vertex AI batch output for key-scoped keys (#343)', () => {
  test('create: the output prefix is pinned to a folder of the batch’s own', async () => {
    let prefix = '';
    upstream(/batchPredictionJobs$/, (c) => {
      prefix = c.body.outputConfig.gcsDestination.outputUriPrefix;
      return json(job(prefix));
    });
    const res = await createBatch(KEY_A);
    expect(res.status).toBe(200);
    expect(upstreamCalls[0].url).toBe(JOBS);
    expect(prefix).toMatch(/^gs:\/\/shared\/[0-9a-f-]{36}\/$/);
    const body: any = await res.json();
    expect(body.id).toBe('42');
    expect(body.output_file_id).toBe(enc(prefix));
    // The batch is A's; the folder is never an object id.
    expect(objectOwners.get('42')).toBe(A);
    expect(objectOwners.has(enc(prefix))).toBe(false);
  });

  test('create: a caller-chosen destination is refused before anything is sent', async () => {
    objectOwners.set(enc('gs://shared/mine.jsonl'), A);
    for (const [extra, status, code] of <
      [Record<string, unknown>, number, string][]
    >[
      // Another key's prefix, the bucket, a folder: a prefix reference.
      [
        { output_data_config: 'gs://shared/vk-b/' },
        400,
        'virtual_key_object_prefix_not_allowed',
      ],
      [
        { output_data_config: enc('gs://shared/') },
        400,
        'virtual_key_object_prefix_not_allowed',
      ],
      // A bucket outside the pool, an object nobody gave the key.
      [
        { output_data_config: 'gs://other-bucket/out' },
        404,
        'virtual_key_object_not_found',
      ],
      // Encodings the provider would decode.
      [
        { output_data_config: '%67s://other-bucket/out' },
        404,
        'virtual_key_object_not_found',
      ],
      [
        { output_data_config: 'gs:%2F%2Fshared%2Fgs:%2F%2Fvictim.jsonl' },
        404,
        'virtual_key_object_not_found',
      ],
      [
        { output_data_config: enc(enc('gs://shared/vk-b/')) },
        404,
        'virtual_key_object_not_found',
      ],
      // An object the key owns is still not an output destination.
      [
        { output_data_config: enc('gs://shared/mine.jsonl') },
        400,
        'virtual_key_object_name_not_allowed',
      ],
      [
        { output_data_config: 'bq://ps-p.dataset.table' },
        400,
        'virtual_key_object_name_not_allowed',
      ],
      // provider_options naming another output, input or identity.
      [
        {
          provider_options: {
            output_config: {
              bigqueryDestination: { outputUri: 'bq://ps-p.d' },
            },
          },
        },
        400,
        'virtual_key_object_name_not_allowed',
      ],
      [
        {
          provider_options: {
            serviceAccount: 'x@ps-p.iam.gserviceaccount.com',
          },
        },
        400,
        'virtual_key_object_name_not_allowed',
      ],
      // An input that is not one plain object.
      [
        { input_file_id: enc('gs://shared/gs://in-1.jsonl') },
        404,
        'virtual_key_object_not_found',
      ],
    ]) {
      const res = await createBatch(KEY_A, extra);
      expect([res.status, await errorCode(res)]).toEqual([status, code]);
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('create: the pool key keeps its own destination', async () => {
    let prefix = '';
    upstream(/batchPredictionJobs$/, (c) => {
      prefix = c.body.outputConfig.gcsDestination.outputUriPrefix;
      return json(job(prefix));
    });
    const res = await createBatch(KEY_ADMIN, {
      output_data_config: 'gs://admin-bucket/out/',
    });
    expect(res.status).toBe(200);
    expect(prefix).toBe('gs://admin-bucket/out/');
  });

  test('retrieve records the prediction file for the owner, who reads it by id and through /output', async () => {
    objectOwners.set('42', A);
    upstream(/batchPredictionJobs\/42$/, () =>
      json(job(`gs://shared/${UUID}/`, DIR))
    );
    const res = await get('/v1/batches/42', KEY_A);
    expect(res.status).toBe(200);
    expect(((await res.json()) as any).output_file_id).toBe(enc(OUT));
    expect(objectOwners.get(enc(OUT))).toBe(A);
    expect(objectOwners.has(enc(`gs://shared/${UUID}/`))).toBe(false);

    gcs();
    upstreamCalls.length = 0;
    const content = await get(`/v1/files/${enc(OUT)}/content`, KEY_A);
    expect(content.status).toBe(200);
    expect(upstreamCalls.map((c) => c.url)).toEqual([
      `https://storage.googleapis.com/shared/${UUID}/prediction-model-2026-12-15T10:00:00.000Z/predictions.jsonl`,
    ]);
    const output = await get('/v1/batches/42/output', KEY_A);
    expect(output.status).toBe(200);
    expect(await output.text()).toContain('batch-42-r1');

    // Another key: 404 on the batch, its output and the file, nothing sent.
    upstreamCalls.length = 0;
    for (const path of [
      '/v1/batches/42',
      '/v1/batches/42/output',
      `/v1/files/${enc(OUT)}`,
      `/v1/files/${enc(OUT)}/content`,
    ]) {
      const r = await get(path, KEY_B);
      expect([path, r.status]).toEqual([path, 404]);
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('/output reads only the directory Vertex AI made under the batch’s folder', async () => {
    objectOwners.set('42', A);
    gcs();
    for (const dir of [
      'gs://other-bucket/prediction-x',
      'gs://shared/vk-b/prediction-x',
      'gs://shared/../other/prediction-x',
      'gs://shared/gs://victim',
      `gs://shared/${UUID}/prediction-x?alt=json`,
    ]) {
      upstream(/batchPredictionJobs\/42$/, () =>
        json(job(`gs://shared/${UUID}/`, dir))
      );
      upstreamCalls.length = 0;
      const res = await get('/v1/batches/42/output', KEY_A);
      expect([dir, res.status]).toEqual([dir, 404]);
      // Only the job was read, never storage.
      expect(upstreamCalls.map((c) => c.url)).toEqual([`${JOBS}/42`]);
    }
    // The pool key is not limited.
    upstream(/batchPredictionJobs\/42$/, () =>
      json(job('gs://admin-bucket/out/', 'gs://admin-bucket/out/prediction-x'))
    );
    expect((await get('/v1/batches/42/output', KEY_ADMIN)).status).toBe(200);
  });

  test('older batches (default prefix: the input folder) still record their output', async () => {
    objectOwners.set('42', A);
    const legacy = 'gs://shared/prediction-model-2026-12-01T10:00:00.000Z';
    upstream(/batchPredictionJobs\/42$/, () =>
      json(job('gs://shared/', legacy))
    );
    expect((await get('/v1/batches/42', KEY_A)).status).toBe(200);
    expect(objectOwners.get(enc(`${legacy}/predictions.jsonl`))).toBe(A);
  });

  test('a batch with a caller-chosen output records nothing', async () => {
    objectOwners.set('42', A);
    for (const [prefix, dir] of <[string, string | undefined][]>[
      // What an encoded output_data_config used to reach.
      ['gs://shared/gs://victim.jsonl', undefined],
      ['gs://other-bucket/out', 'gs://other-bucket/out/prediction-x'],
      ['gs://shared/vk-b/', 'gs://shared/vk-b/prediction-x'],
    ]) {
      upstream(/batchPredictionJobs\/42$/, () => json(job(prefix, dir)));
      expect((await get('/v1/batches/42', KEY_A)).status).toBe(200);
    }
    expect([...objectOwners.keys()].sort()).toEqual(['42', enc(INPUT)].sort());
  });

  test('another key’s batch records nothing, even read by the pool key', async () => {
    objectOwners.set('42', B);
    upstream(/batchPredictionJobs\/42$/, () =>
      json(job(`gs://shared/${UUID}/`, DIR))
    );
    expect((await get('/v1/batches/42', KEY_A)).status).toBe(404);
    expect((await get('/v1/batches/42', KEY_ADMIN)).status).toBe(200);
    expect(objectOwners.has(enc(OUT))).toBe(false);
  });

  test('file ids: other spellings of an owned id answer 404, ids naming another object 400', async () => {
    objectOwners.set(enc(OUT), A);
    gcs();
    upstreamCalls.length = 0;
    for (const id of [
      enc(OUT).replace('gs%3A', 'GS%3A'),
      enc(OUT).replace(/%2F/g, '%2f'),
      enc(OUT.replace('gs://shared', 'gs://SHARED')),
      enc(enc(OUT)),
    ]) {
      const r = await get(`/v1/files/${id}/content`, KEY_A);
      expect([id, r.status]).toEqual([id, 404]);
    }
    for (const path of [
      `/v1/files/${enc('gs://shared/gs://victim.jsonl')}/content`,
      `/v1/files/${enc(`${DIR}/../predictions.jsonl`)}/content`,
      `/v1/files/${enc(`${OUT}?alt=media`)}`,
      `/v1/files/${enc(`${OUT}#x`)}/content`,
      // Query forms stay 400.
      `/v1/files/${enc(OUT)}/content?x=/${enc('gs://shared/victim')}/y`,
      `/v1/batches/42/output?x=%2F43`,
    ]) {
      const r = await get(path, KEY_A);
      expect([path, r.status, await errorCode(r)]).toEqual([
        path,
        400,
        'virtual_key_object_path_invalid',
      ]);
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('objects cannot be listed: Vertex AI has no file list, batch lists are filtered', async () => {
    const files = await get('/v1/files', KEY_A);
    expect(files.status).toBe(500);
    expect(JSON.stringify(await files.json())).not.toContain('gs://');

    objectOwners.set('42', A);
    const other = OUT.replace(UUID, '11111111-2222-4333-8444-555555555555');
    upstream(/batchPredictionJobs\?/, () =>
      json({
        batchPredictionJobs: [
          {
            ...job(`gs://shared/${UUID}/`, DIR),
          },
          {
            ...job('gs://shared/x/', other.replace('/predictions.jsonl', '')),
            name: 'projects/1/locations/us-central1/batchPredictionJobs/7',
          },
        ],
      })
    );
    const list = await get('/v1/batches', KEY_A);
    expect(list.status).toBe(200);
    const body: any = await list.json();
    expect(body.data.map((b: any) => b.id)).toEqual(['42']);
    expect(objectOwners.get(enc(OUT))).toBe(A);
    expect(objectOwners.has(enc(other))).toBe(false);
  });
});
