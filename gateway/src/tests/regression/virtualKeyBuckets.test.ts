/**
 * Storage buckets pinned on a virtual key, and security events for object
 * isolation refusals (#343, middlewares/psVirtualKeys/buckets.ts and
 * isolationEvents.ts), through the real gateway app with a fake collector
 * and fake providers, plus the bucket check itself for Bedrock.
 */
jest.mock('jose', () => ({}));

import { createHash } from 'crypto';
import { readFileSync } from 'fs';
import { join } from 'path';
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
import { parseResolution } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import { defaultObjectStore } from '../../middlewares/psVirtualKeys/objectStore';
import {
  bucketOf,
  storageBucketDenied,
} from '../../middlewares/psVirtualKeys/buckets';
import { VIRTUAL_KEY_CONTEXT } from '../../middlewares/psVirtualKeys';
import {
  _resetSecurityEventsForTests,
  flushSecurityEvents,
} from '../../middlewares/psSecurityEvents';

const KEY_A = 'ps-vk-team-a-0123456789abcdefghijklmnopqrstuvwxyz';
const KEY_B = 'ps-vk-team-b-0123456789abcdefghijklmnopqrstuvwxyz';
const KEY_ADMIN = 'ps-vk-admin-0123456789abcdefghijklmnopqrstuvwxyz0';
const A = 'vk-a';
const B = 'vk-b';
const ADMIN = 'vk-admin';
const PINNED = 'team-a-gcs';

const sha16 = (s: string) =>
  createHash('sha256').update(s).digest('hex').slice(0, 16);

let buckets: Record<string, string> | null = { 'vertex-ai': PINNED };

function resolutionFor(key: string) {
  const id = key === KEY_A ? A : key === KEY_B ? B : ADMIN;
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
      storage_buckets: buckets,
    },
    credentials: [
      {
        id: '01900000-0000-7000-8000-0000000000c1',
        provider: 'openai',
        label: 'shared',
        key_fingerprint: sha16('sk-pool'),
        api_key: 'sk-pool',
      },
      {
        id: '01900000-0000-7000-8000-0000000000c3',
        provider: 'vertex-ai',
        label: 'vertex',
        key_fingerprint: sha16('ya29.pool'),
        api_key: 'ya29.pool',
      },
    ],
    unavailable_credentials: [],
  };
}

const VERTEX = {
  'x-portkey-provider': 'vertex-ai',
  'x-portkey-vertex-project-id': 'ps-regression',
  'x-portkey-vertex-region': 'us-central1',
};

async function vertexUpload(
  key: string,
  extra: Record<string, string> = {}
): Promise<Response> {
  const line = JSON.stringify({
    custom_id: 'a',
    method: 'POST',
    url: '/v1/chat/completions',
    body: {
      model: 'gemini-2.5-flash',
      messages: [{ role: 'user', content: 'hi' }],
    },
  });
  const form = new FormData();
  form.append('purpose', 'batch');
  form.append('file', new Blob([`${line}\n`]), 'in.jsonl');
  const req = new Request('http://local/', { method: 'POST', body: form });
  const bytes = await req.arrayBuffer();
  return app.request('/v1/files', {
    method: 'POST',
    headers: {
      authorization: `Bearer ${key}`,
      ...VERTEX,
      'content-type': req.headers.get('content-type') as string,
      'content-length': String(bytes.byteLength),
      'x-portkey-provider-model': 'gemini-2.5-flash',
      ...extra,
    },
    body: bytes,
  });
}

const vertexBatch = (key: string, body: Record<string, unknown>) =>
  post(
    app,
    '/v1/batches',
    {
      model: 'gemini-2.5-flash',
      endpoint: '/v1/chat/completions',
      completion_window: '24h',
      ...body,
    },
    { authorization: `Bearer ${key}`, ...VERTEX }
  );

const batchJob = () =>
  json({
    name: 'projects/1/locations/us-central1/batchPredictionJobs/42',
    displayName: 'job',
    model: 'publishers/google/models/gemini-2.5-flash',
    state: 'JOB_STATE_PENDING',
    createTime: '2026-11-06T00:00:00Z',
    inputConfig: { gcsSource: { uris: [`gs://${PINNED}/in.jsonl`] } },
    outputConfig: { gcsDestination: { outputUriPrefix: `gs://${PINNED}/` } },
  });

const errorCode = async (res: Response) =>
  ((await res.json()) as any).error?.code;

// ── security events capture ──────────────────────────────────────────

const SCHEMA = JSON.parse(
  readFileSync(
    join(__dirname, '../../../../docs/security-events.schema.json'),
    'utf8'
  )
);
function expectConforms(event: any) {
  const def = SCHEMA.$defs[String(event['event.name']).replace('.', '_')];
  expect(def).toBeDefined();
  for (const key of def.required) expect(event).toHaveProperty([key]);
  for (const [key, value] of Object.entries(event)) {
    const prop = def.properties[key];
    if (!prop) throw new Error(`field ${key} is not in the schema`);
    if ('const' in prop) expect(value).toBe(prop.const);
    if (prop.enum) expect(prop.enum).toContain(value);
    if (prop.maxLength)
      expect((value as string).length).toBeLessThanOrEqual(prop.maxLength);
    if (prop.pattern) expect(value).toMatch(new RegExp(prop.pattern));
  }
}

let written: string[] = [];
let writeSpy: jest.SpyInstance;

async function securityEvents(): Promise<any[]> {
  // The object hash is computed asynchronously before the event is queued.
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  flushSecurityEvents(true);
  return written
    .join('')
    .split('\n')
    .filter(Boolean)
    .map((l) => {
      try {
        return JSON.parse(l);
      } catch {
        return undefined;
      }
    })
    .filter((e) => e?.['log.logger'] === 'ps.security')
    .map((e) => {
      expectConforms(e);
      return e;
    });
}

const isolationEvents = async () =>
  (await securityEvents()).filter(
    (e) => e['ps.policy.reason'] === 'virtual_key_isolation'
  );

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  defaultObjectStore.clear();
  poolState.reset();
  _resetSecurityEventsForTests();
  buckets = { 'vertex-ai': PINNED };
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  process.env.PS_SECURITY_EVENTS_LOG = 'true';
  virtualKeyCollector((body) => json(resolutionFor(body.key)));
  written = [];
  writeSpy = jest
    .spyOn(process.stdout, 'write')
    .mockImplementation((chunk: any) => {
      written.push(String(chunk));
      return true;
    });
});

afterEach(async () => {
  // Events still hashing an object id land before the spy goes.
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  flushSecurityEvents(true);
  writeSpy.mockRestore();
});

afterAll(() => {
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
  delete process.env.PS_SECURITY_EVENTS_LOG;
});

// ── resolution ───────────────────────────────────────────────────────

describe('resolution', () => {
  const answer = (storage_buckets: unknown) => {
    const r: any = resolutionFor(KEY_A);
    r.virtual_key.storage_buckets = storage_buckets;
    return r;
  };

  test('storage_buckets is read, absent or null meaning none', () => {
    const read = (v: unknown) =>
      (parseResolution(answer(v)).resolution as any).virtualKey.storage_buckets;
    expect(read({ bedrock: 'b-1', 'vertex-ai': 'g-1' })).toEqual({
      bedrock: 'b-1',
      'vertex-ai': 'g-1',
    });
    expect(read(null)).toBeNull();
    expect(read(undefined)).toBeNull();
    expect(read({})).toBeNull();
  });

  test('a pin the gateway cannot read fails the resolution closed', () => {
    for (const bad of [['b'], 'bucket', { bedrock: 1 }, { bedrock: '' }])
      expect(() => parseResolution(answer(bad))).toThrow(
        'malformed resolution'
      );
  });
});

// ── Vertex AI through the app ────────────────────────────────────────

describe('Vertex AI uploads', () => {
  test('an omitted bucket becomes the pinned one', async () => {
    upstream(/^https:\/\/storage\.googleapis\.com\//, () =>
      json({ name: 'x.jsonl', bucket: PINNED })
    );
    const res = await vertexUpload(KEY_A);
    expect(res.status).toBe(200);
    expect(upstreamCalls).toHaveLength(1);
    expect(upstreamCalls[0].url).toMatch(
      new RegExp(
        `^https://storage\\.googleapis\\.com/${PINNED}/[0-9a-f-]{36}\\.jsonl$`
      )
    );
    const out: any = await res.json();
    expect(decodeURIComponent(out.id)).toMatch(new RegExp(`^gs://${PINNED}/`));
    expect(objectOwners.get(out.id)).toBe(A);
  });

  test('the pinned bucket named explicitly is accepted', async () => {
    upstream(/^https:\/\/storage\.googleapis\.com\//, () => json({}));
    const res = await vertexUpload(KEY_A, {
      'x-portkey-vertex-storage-bucket-name': PINNED,
    });
    expect(res.status).toBe(200);
    expect(upstreamCalls[0].url).toContain(`/${PINNED}/`);
  });

  test('another bucket is refused, with a security event', async () => {
    const res = await vertexUpload(KEY_A, {
      'x-portkey-vertex-storage-bucket-name': 'someone-elses',
    });
    expect(res.status).toBe(400);
    const body: any = await res.json();
    expect(body.error.code).toBe('virtual_key_storage_bucket_not_allowed');
    // Neither bucket is named in the answer.
    expect(JSON.stringify(body)).not.toContain('someone-elses');
    expect(upstreamCalls).toHaveLength(0);
    const events = await isolationEvents();
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({
      'event.name': 'policy.denied',
      'ps.virtual_key.isolation_reason': 'bucket_not_allowed',
      'ps.virtual_key.id': A,
      'http.response.status_code': 400,
      signature: 'virtual_key_isolation.bucket_not_allowed',
    });
    expect(JSON.stringify(events)).not.toContain('someone-elses');
    expect(JSON.stringify(events)).not.toContain(PINNED);
  });

  test('a config cannot name another bucket either', async () => {
    const res = await vertexUpload(KEY_A, {
      'x-portkey-config': JSON.stringify({
        provider: 'vertex-ai',
        vertex_project_id: 'ps-regression',
        vertex_region: 'us-central1',
        vertex_storage_bucket_name: 'someone-elses',
      }),
    });
    expect(res.status).toBe(400);
    expect(await errorCode(res)).toBe('virtual_key_storage_bucket_not_allowed');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('without a pin, or with a pool key, the caller’s bucket is used as before', async () => {
    upstream(/^https:\/\/storage\.googleapis\.com\//, () => json({}));
    const admin = await vertexUpload(KEY_ADMIN, {
      'x-portkey-vertex-storage-bucket-name': 'anything',
    });
    expect(admin.status).toBe(200);
    expect(upstreamCalls[0].url).toContain('/anything/');
    buckets = null;
    defaultResolver.clear();
    const plain = await vertexUpload(KEY_B, {
      'x-portkey-vertex-storage-bucket-name': 'anything-else',
    });
    expect(plain.status).toBe(200);
    expect(upstreamCalls[1].url).toContain('/anything-else/');
  });
});

describe('Vertex AI batches', () => {
  const inPinned = encodeURIComponent(`gs://${PINNED}/in.jsonl`);
  const elsewhere = encodeURIComponent('gs://someone-elses/in.jsonl');

  test('a batch reading the pinned bucket goes ahead, writing next to its input', async () => {
    objectOwners.set(inPinned, A);
    upstream(/batchPredictionJobs$/, batchJob);
    const res = await vertexBatch(KEY_A, { input_file_id: inPinned });
    expect(res.status).toBe(200);
    expect(upstreamCalls[0].body.outputConfig.gcsDestination).toEqual({
      outputUriPrefix: `gs://${PINNED}/`,
    });
  });

  test('an input file in another bucket is refused', async () => {
    // Even one the key owns (uploaded before the pin was set).
    objectOwners.set(elsewhere, A);
    const res = await vertexBatch(KEY_A, { input_file_id: elsewhere });
    expect(res.status).toBe(400);
    expect(await errorCode(res)).toBe('virtual_key_storage_bucket_not_allowed');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('an output location in another bucket is refused', async () => {
    objectOwners.set(inPinned, A);
    // A folder is already refused as a reference (./objects.ts); an object
    // URI the key owns in another bucket by the pin.
    const owned = `gs://someone-elses/out/x.jsonl`;
    objectOwners.set(owned, A);
    for (const [output_data_config, status, code] of [
      ['gs://someone-elses/out/', 400, 'virtual_key_object_prefix_not_allowed'],
      [owned, 400, 'virtual_key_storage_bucket_not_allowed'],
      [`gs://${PINNED}`, 404, 'virtual_key_object_not_found'],
    ] as const) {
      const res = await vertexBatch(KEY_A, {
        input_file_id: inPinned,
        output_data_config,
      });
      expect(res.status).toBe(status);
      expect(await errorCode(res)).toBe(code);
    }
    expect(upstreamCalls).toHaveLength(0);
  });
});

// ── Bedrock: the check itself ────────────────────────────────────────

describe('Bedrock', () => {
  const ctxFor = (
    scope: 'key' | 'pool',
    storage_buckets: Record<string, string> | null = { bedrock: 'team-a-s3' }
  ) =>
    ({
      get: (k: string) =>
        k === VIRTUAL_KEY_CONTEXT
          ? {
              virtualKey: {
                ...resolutionFor(KEY_A).virtual_key,
                object_scope: scope,
                storage_buckets,
              },
              credentials: [],
            }
          : undefined,
      set: () => undefined,
      env: process.env,
      req: {
        header: () => undefined,
        raw: { headers: new Headers() },
        method: 'POST',
        url: 'http://gw/v1/files',
      },
      json: (b: unknown, status: number) =>
        new Response(JSON.stringify(b), { status }),
    }) as any;

  test('uploads: pinned bucket filled in, another one refused', () => {
    const option = { provider: 'bedrock', awsRegion: 'us-east-1' };
    expect(
      storageBucketDenied(ctxFor('key'), 'uploadFile', option, {})
    ).toEqual({ ...option, awsS3Bucket: 'team-a-s3' });
    const same = { ...option, awsS3Bucket: 'team-a-s3' };
    expect(storageBucketDenied(ctxFor('key'), 'uploadFile', same, {})).toBe(
      same
    );
    for (const awsS3Bucket of ['other', 'TEAM-A-S3', 'team-a-s3.evil']) {
      const out = storageBucketDenied(
        ctxFor('key'),
        'uploadFile',
        { ...option, awsS3Bucket },
        {}
      );
      expect(out).toBeInstanceOf(Response);
      expect((out as Response).status).toBe(400);
    }
  });

  test('batches: the input file (body or override_params) must be in the pinned bucket', () => {
    const ok = { input_file_id: encodeURIComponent('s3://team-a-s3/in.jsonl') };
    const option = { provider: 'bedrock' };
    expect(storageBucketDenied(ctxFor('key'), 'createBatch', option, ok)).toBe(
      option
    );
    for (const [body, overrideParams] of [
      [{ input_file_id: encodeURIComponent('s3://other/in.jsonl') }, undefined],
      [{ input_file_id: 's3://other/in.jsonl' }, undefined],
      [{ input_file_id: 's3://team-a-s3' }, undefined],
      [{ input_file_id: 'gs://team-a-s3/in.jsonl' }, undefined],
      [{}, undefined],
      [ok, { input_file_id: 's3://other/in.jsonl' }],
      [ok, { input_file_id: undefined }],
    ] as const) {
      const out = storageBucketDenied(
        ctxFor('key'),
        'createBatch',
        { ...option, overrideParams },
        body
      );
      expect(out).toBeInstanceOf(Response);
    }
  });

  test('no pin, another provider, a pool key or another endpoint: unchanged', () => {
    const option = { provider: 'bedrock', awsS3Bucket: 'anything' };
    expect(
      storageBucketDenied(ctxFor('key', null), 'uploadFile', option, {})
    ).toBe(option);
    expect(
      storageBucketDenied(
        ctxFor('key', { 'vertex-ai': 'g' }),
        'uploadFile',
        option,
        {}
      )
    ).toBe(option);
    expect(storageBucketDenied(ctxFor('pool'), 'uploadFile', option, {})).toBe(
      option
    );
    expect(storageBucketDenied(ctxFor('key'), 'retrieveFile', option, {})).toBe(
      option
    );
  });

  test('bucketOf reads the bucket as the provider does', () => {
    expect(bucketOf(encodeURIComponent('s3://b-1/k/x'), 's3')).toBe('b-1');
    expect(bucketOf('S3://b-1/x', 's3')).toBe('b-1');
    expect(bucketOf('s3://b-1', 's3')).toBeUndefined();
    expect(bucketOf(' s3://b-1/x', 's3')).toBeUndefined();
    expect(bucketOf('%E0%A4%A', 's3')).toBeUndefined();
    expect(bucketOf({ s3Uri: 's3://b-1/x' }, 's3')).toBeUndefined();
  });
});

// ── security events for the other refusals ───────────────────────────

describe('isolation refusal events', () => {
  test('another key’s object: 404 and an event with the hashed id', async () => {
    objectOwners.set('file-secret-a1', A);
    const res = await app.request('/v1/files/file-secret-a1', {
      headers: {
        authorization: `Bearer ${KEY_B}`,
        'x-portkey-provider': 'openai',
      },
    });
    expect(res.status).toBe(404);
    const events = await isolationEvents();
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({
      'ps.virtual_key.isolation_reason': 'object_not_found',
      'ps.virtual_key.id': B,
      'http.response.status_code': 404,
      'ps.virtual_key.object_hash': createHash('sha256')
        .update('file-secret-a1')
        .digest('hex')
        .slice(0, 32),
    });
    expect(written.join('')).not.toContain('file-secret-a1');
  });

  test('a referenced object of another key, and a folder reference', async () => {
    objectOwners.set('file-a2', A);
    const ref = await post(
      app,
      '/v1/batches',
      {
        input_file_id: 'file-a2',
        endpoint: '/v1/chat/completions',
        completion_window: '24h',
      },
      { authorization: `Bearer ${KEY_B}`, 'x-portkey-provider': 'openai' }
    );
    expect(ref.status).toBe(404);
    const folder = encodeURIComponent('s3://shared/');
    const pre = await post(
      app,
      '/v1/batches',
      {
        input_file_id: folder,
        endpoint: '/v1/chat/completions',
        completion_window: '24h',
      },
      { authorization: `Bearer ${KEY_B}`, 'x-portkey-provider': 'openai' }
    );
    expect(pre.status).toBe(400);
    const events = await isolationEvents();
    expect(events.map((e) => e['ps.virtual_key.isolation_reason'])).toEqual([
      'object_not_found',
      'prefix_not_allowed',
    ]);
    expect(events.every((e) => e['ps.virtual_key.object_hash'])).toBe(true);
    // Never the storage URI, encoded or not.
    expect(written.join('')).not.toContain('s3://shared');
    expect(written.join('')).not.toContain(folder);
  });

  test('a refused route (403) and an ambiguous path (400)', async () => {
    const route = await post(
      app,
      '/v1/organization/projects',
      {},
      { authorization: `Bearer ${KEY_B}`, 'x-portkey-provider': 'openai' }
    );
    expect(route.status).toBe(403);
    const path = await app.request('/v1/files/a%2e%2e', {
      headers: {
        authorization: `Bearer ${KEY_B}`,
        'x-portkey-provider': 'openai',
      },
    });
    expect(path.status).toBe(400);
    const events = await isolationEvents();
    expect(
      events.map((e) => [
        e['ps.virtual_key.isolation_reason'],
        e['http.response.status_code'],
      ])
    ).toEqual([
      ['route_not_allowed', 403],
      ['path_invalid', 400],
    ]);
    expect(events.some((e) => 'ps.virtual_key.object_hash' in e)).toBe(false);
  });

  test('a caller-chosen upload name', async () => {
    const res = await vertexUpload(KEY_A, {
      'x-portkey-vertex-storage-bucket-name': PINNED,
      'x-portkey-provider-file-name': 'victim.jsonl',
    });
    expect(res.status).toBe(400);
    const events = await isolationEvents();
    expect(events.map((e) => e['ps.virtual_key.isolation_reason'])).toEqual([
      'name_not_allowed',
    ]);
    expect(written.join('')).not.toContain('victim.jsonl');
  });

  test('no event for allowed calls, a pool key, or with events off', async () => {
    objectOwners.set('file-a3', A);
    upstream(/api\.openai\.com\/v1\/files\/file-a3$/, () =>
      json({ id: 'file-a3', object: 'file' })
    );
    expect(
      (
        await app.request('/v1/files/file-a3', {
          headers: {
            authorization: `Bearer ${KEY_A}`,
            'x-portkey-provider': 'openai',
          },
        })
      ).status
    ).toBe(200);
    expect(
      (
        await app.request('/v1/files/file-a3', {
          headers: {
            authorization: `Bearer ${KEY_ADMIN}`,
            'x-portkey-provider': 'openai',
          },
        })
      ).status
    ).toBe(200);
    expect(await isolationEvents()).toHaveLength(0);
    delete process.env.PS_SECURITY_EVENTS_LOG;
    const res = await app.request('/v1/files/file-a3', {
      headers: {
        authorization: `Bearer ${KEY_B}`,
        'x-portkey-provider': 'openai',
      },
    });
    expect(res.status).toBe(404);
    expect(await isolationEvents()).toHaveLength(0);
  });
});
