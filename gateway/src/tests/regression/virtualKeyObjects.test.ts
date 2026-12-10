/**
 * Provider objects per virtual key (#343, middlewares/psVirtualKeys/
 * objects.ts) through the real gateway app: two keys on the same pool
 * credential, a fake collector that records owners (harness objectOwners)
 * and fake providers. Covers files, batches (and their input file lines),
 * stored responses (JSON and streamed), fine-tuning, vector stores, lists,
 * the pool-scoped admin key, refused routes, ambiguous paths and the
 * collector being down.
 */
jest.mock('jose', () => ({}));

import { createHash } from 'crypto';
import {
  json,
  objectOwners,
  objectRequests,
  objectsCollector,
  post,
  resetHarness,
  sse,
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
const POOL_KEY = 'sk-proj-shared-pool-0001';
const CRED_ID = '01900000-0000-7000-8000-0000000000c1';
const A = 'vk-a';
const B = 'vk-b';
const ADMIN = 'vk-admin';

const sha16 = (s: string) =>
  createHash('sha256').update(s).digest('hex').slice(0, 16);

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
    },
    credentials: [
      {
        id: CRED_ID,
        provider: 'openai',
        label: 'shared',
        key_fingerprint: sha16(POOL_KEY),
        api_key: POOL_KEY,
      },
    ],
    unavailable_credentials: [],
  };
}

const as = (key: string, extra: Record<string, string> = {}) => ({
  authorization: `Bearer ${key}`,
  ...extra,
});
const get = (path: string, key: string) =>
  app.request(path, { headers: as(key) });
const del = (path: string, key: string) =>
  app.request(path, { method: 'DELETE', headers: as(key) });

const OPENAI = (path: string) =>
  new RegExp(`api\\.openai\\.com/v1/${path.replace(/[?]/g, '\\?')}$`);
const fileObj = (id: string) => ({
  id,
  object: 'file',
  bytes: 5,
  filename: 'x.jsonl',
  purpose: 'batch',
});

async function upload(key: string): Promise<Response> {
  const form = new FormData();
  form.append('purpose', 'batch');
  form.append('file', new Blob(['hello'], { type: 'text/plain' }), 'x.jsonl');
  const req = new Request('http://gateway.test/v1/files', {
    method: 'POST',
    body: form,
  });
  return app.request('/v1/files', {
    method: 'POST',
    headers: as(key, {
      'content-type': req.headers.get('content-type') as string,
    }),
    body: req.body,
    // @ts-expect-error Node's fetch needs this for a streamed body.
    duplex: 'half',
  });
}

const errorCode = async (res: Response) =>
  ((await res.json()) as any).error?.code;

beforeEach(() => {
  resetHarness();
  defaultResolver.clear();
  defaultObjectStore.clear();
  poolState.reset();
  process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
  process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
  virtualKeyCollector((body) => json(resolutionFor(body.key)));
});

afterAll(() => {
  delete process.env.PS_VIRTUAL_KEYS_ENABLED;
  delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
  delete process.env.PS_VIRTUAL_KEYS_OBJECT_ISOLATION;
});

describe('files', () => {
  test('an uploaded file is recorded as its key’s and only that key reaches it', async () => {
    upstream(OPENAI('files'), () => json(fileObj('file-a1')));
    const res = await upload(KEY_A);
    expect(res.status).toBe(200);
    expect(((await res.json()) as any).id).toBe('file-a1');
    expect(objectOwners.get('file-a1')).toBe(A);
    const recorded = objectRequests.find(
      (r) => r.path === '/api/v1/virtual-keys/objects'
    );
    expect(recorded?.body).toEqual({
      virtual_key_id: A,
      objects: [
        {
          object_id: 'file-a1',
          object_type: 'file',
          provider: 'openai',
          credential_id: CRED_ID,
        },
      ],
    });
    // Ids only: never the content or the provider key.
    expect(JSON.stringify(objectRequests)).not.toContain('hello');
    expect(JSON.stringify(objectRequests)).not.toContain(POOL_KEY);

    upstream(OPENAI('files/file-a1'), (call) =>
      call.method === 'DELETE'
        ? json({ id: 'file-a1', object: 'file', deleted: true })
        : json(fileObj('file-a1'))
    );
    upstream(OPENAI('files/file-a1/content'), () => new Response('hello'));
    upstreamCalls.length = 0;

    for (const res of [
      await get('/v1/files/file-a1', KEY_B),
      await get('/v1/files/file-a1/content', KEY_B),
      await del('/v1/files/file-a1', KEY_B),
    ]) {
      expect(res.status).toBe(404);
      expect(await errorCode(res)).toBe('virtual_key_object_not_found');
    }
    expect(upstreamCalls).toHaveLength(0);

    expect((await get('/v1/files/file-a1', KEY_A)).status).toBe(200);
    const content = await get('/v1/files/file-a1/content', KEY_A);
    expect(content.status).toBe(200);
    expect(await content.text()).toContain('hello');
    expect((await del('/v1/files/file-a1', KEY_A)).status).toBe(200);
  });

  test('an object of unknown owner is refused to key-scoped keys, served to the pool key', async () => {
    upstream(OPENAI('files/file-dashboard'), () =>
      json(fileObj('file-dashboard'))
    );
    expect((await get('/v1/files/file-dashboard', KEY_A)).status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
    const admin = await get('/v1/files/file-dashboard', KEY_ADMIN);
    expect(admin.status).toBe(200);
  });

  test('a list keeps only the key’s own files and recomputes first/last ids', async () => {
    objectOwners.set('file-a1', A);
    objectOwners.set('file-a2', A);
    objectOwners.set('file-b1', B);
    upstream(OPENAI('files'), () =>
      json({
        object: 'list',
        data: [
          fileObj('file-b1'),
          fileObj('file-a1'),
          fileObj('file-x'),
          fileObj('file-a2'),
          fileObj('file-b2'),
        ],
        first_id: 'file-b1',
        last_id: 'file-b2',
        has_more: false,
      })
    );
    const res = await get('/v1/files', KEY_A);
    expect(res.status).toBe(200);
    const body = (await res.json()) as any;
    expect(body.data.map((f: any) => f.id)).toEqual(['file-a1', 'file-a2']);
    expect(body.first_id).toBe('file-a1');
    expect(body.last_id).toBe('file-a2');
    expect(res.headers.get('content-length')).not.toBe('0');

    const admin = (await (await get('/v1/files', KEY_ADMIN)).json()) as any;
    expect(admin.data).toHaveLength(5);
  });

  test('a list the gateway cannot read is withheld', async () => {
    upstream(OPENAI('files'), () => new Response('not json', { status: 200 }));
    const res = await get('/v1/files', KEY_A);
    expect(res.status).toBe(502);
    expect(await errorCode(res)).toBe('virtual_key_object_list_unverified');
  });

  test('isolation off: files are shared as before', async () => {
    process.env.PS_VIRTUAL_KEYS_OBJECT_ISOLATION = 'false';
    try {
      upstream(OPENAI('files/file-a1'), () => json(fileObj('file-a1')));
      expect((await get('/v1/files/file-a1', KEY_B)).status).toBe(200);
      expect(objectRequests).toHaveLength(0);
    } finally {
      delete process.env.PS_VIRTUAL_KEYS_OBJECT_ISOLATION;
    }
  });
});

describe('batches', () => {
  const BATCH = {
    input_file_id: 'file-a1',
    endpoint: '/v1/chat/completions',
    completion_window: '24h',
  };
  const lines = (...bodies: object[]) =>
    new Response(
      bodies
        .map((body, i) =>
          JSON.stringify({
            custom_id: `r${i}`,
            method: 'POST',
            url: '/v1/responses',
            body,
          })
        )
        .join('\n') + '\n'
    );
  const batch = (over: Record<string, unknown> = {}) => ({
    id: 'batch_a1',
    object: 'batch',
    input_file_id: 'file-a1',
    status: 'validating',
    output_file_id: null,
    error_file_id: null,
    ...over,
  });

  test('a batch on another key’s file is refused before the provider', async () => {
    objectOwners.set('file-a1', A);
    const res = await post(app, '/v1/batches', BATCH, as(KEY_B));
    expect(res.status).toBe(404);
    expect(((await res.json()) as any).error.message).toContain('file-a1');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('every line of the input file is checked for references', async () => {
    objectOwners.set('file-a1', A);
    objectOwners.set('resp_b1', B);
    upstream(OPENAI('files/file-a1/content'), () =>
      lines(
        { model: 'gpt-4o-mini', input: 'hi' },
        { model: 'gpt-4o-mini', input: 'more', previous_response_id: 'resp_b1' }
      )
    );
    upstream(OPENAI('batches'), () => json(batch()));
    const res = await post(app, '/v1/batches', BATCH, as(KEY_A));
    expect(res.status).toBe(404);
    expect(((await res.json()) as any).error.message).toContain('resp_b1');
    expect(upstreamCalls.map((c) => c.url)).toEqual([
      'https://api.openai.com/v1/files/file-a1/content',
    ]);
  });

  test('a clean batch is created and recorded; its output file follows it', async () => {
    objectOwners.set('file-a1', A);
    upstream(OPENAI('files/file-a1/content'), () =>
      lines({ model: 'gpt-4o-mini', input: 'hi' })
    );
    upstream(OPENAI('batches'), () => json(batch()));
    const res = await post(app, '/v1/batches', BATCH, as(KEY_A));
    expect(res.status).toBe(200);
    expect(objectOwners.get('batch_a1')).toBe(A);

    // B can neither read nor cancel it.
    expect((await get('/v1/batches/batch_a1', KEY_B)).status).toBe(404);
    const cancel = await post(
      app,
      '/v1/batches/batch_a1/cancel',
      {},
      as(KEY_B)
    );
    expect(cancel.status).toBe(404);

    // Reading it as A records the output file the provider made.
    upstream(OPENAI('batches/batch_a1'), () =>
      json(
        batch({
          status: 'completed',
          output_file_id: 'file-out1',
          error_file_id: 'file-err1',
        })
      )
    );
    expect((await get('/v1/batches/batch_a1', KEY_A)).status).toBe(200);
    expect(objectOwners.get('file-out1')).toBe(A);
    expect(objectOwners.get('file-err1')).toBe(A);
    upstream(OPENAI('files/file-out1/content'), () => new Response('{}\n'));
    expect((await get('/v1/files/file-out1/content', KEY_A)).status).toBe(200);
    expect((await get('/v1/files/file-out1/content', KEY_B)).status).toBe(404);
  });

  test('another key’s batch output file cannot be claimed by reading it', async () => {
    objectOwners.set('batch_b1', B);
    upstream(OPENAI('batches/batch_b1'), () =>
      json(batch({ id: 'batch_b1', output_file_id: 'file-outb' }))
    );
    // The pool key reads B's batch: the output file is not made its own.
    expect((await get('/v1/batches/batch_b1', KEY_ADMIN)).status).toBe(200);
    expect(objectOwners.has('file-outb')).toBe(false);
  });

  test('a batch list keeps the key’s batches and records their output files', async () => {
    objectOwners.set('batch_a1', A);
    upstream(OPENAI('batches'), () =>
      json({
        object: 'list',
        data: [
          batch({ output_file_id: 'file-out1' }),
          batch({ id: 'batch_b1', output_file_id: 'file-outb' }),
        ],
        first_id: 'batch_a1',
        last_id: 'batch_b1',
        has_more: true,
      })
    );
    const body = (await (await get('/v1/batches', KEY_A)).json()) as any;
    expect(body.data.map((b: any) => b.id)).toEqual(['batch_a1']);
    // The cursor for the next page stays as the provider sent it.
    expect(body.last_id).toBe('batch_b1');
    expect(objectOwners.get('file-out1')).toBe(A);
    expect(objectOwners.has('file-outb')).toBe(false);
  });
});

describe('responses', () => {
  const created = (id = 'resp_a1') =>
    json({ id, object: 'response', status: 'completed', output: [] });

  test('a stored response is the creating key’s; previous_response_id is checked', async () => {
    upstream(OPENAI('responses'), () => created());
    const res = await post(
      app,
      '/v1/responses',
      { model: 'gpt-4o-mini', input: 'hi' },
      as(KEY_A)
    );
    expect(res.status).toBe(200);
    expect(objectOwners.get('resp_a1')).toBe(A);

    upstreamCalls.length = 0;
    const cont = await post(
      app,
      '/v1/responses',
      { model: 'gpt-4o-mini', input: 'next', previous_response_id: 'resp_a1' },
      as(KEY_B)
    );
    expect(cont.status).toBe(404);
    expect((await get('/v1/responses/resp_a1', KEY_B)).status).toBe(404);
    expect((await get('/v1/responses/resp_a1/input_items', KEY_B)).status).toBe(
      404
    );
    expect((await del('/v1/responses/resp_a1', KEY_B)).status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);

    upstream(OPENAI('responses/resp_a1'), () => created());
    expect((await get('/v1/responses/resp_a1', KEY_A)).status).toBe(200);
  });

  test('a streamed create is recorded before its events pass', async () => {
    upstream(OPENAI('responses'), () =>
      sse(
        'event: response.created\n' +
          'data: {"type":"response.created","sequence_number":0,"response":{"id":"resp_s1","object":"response","status":"in_progress"}}\n\n' +
          'event: response.completed\n' +
          'data: {"type":"response.completed","sequence_number":1,"response":{"id":"resp_s1","object":"response","status":"completed","output":[]}}\n\n'
      )
    );
    const res = await post(
      app,
      '/v1/responses',
      { model: 'gpt-4o-mini', input: 'hi', stream: true },
      as(KEY_A)
    );
    expect(res.status).toBe(200);
    const text = await res.text();
    expect(text).toContain('response.completed');
    expect(objectOwners.get('resp_s1')).toBe(A);
  });

  test('input files referenced in a Responses or chat call are checked', async () => {
    objectOwners.set('file-b1', B);
    const input = [
      {
        role: 'user',
        content: [{ type: 'input_file', file_id: 'file-b1' }],
      },
    ];
    const res = await post(
      app,
      '/v1/responses',
      { model: 'gpt-4o-mini', input },
      as(KEY_A)
    );
    expect(res.status).toBe(404);
    const chat = await post(
      app,
      '/v1/chat/completions',
      {
        model: 'gpt-4o-mini',
        messages: [
          {
            role: 'user',
            content: [{ type: 'file', file: { file_id: 'file-b1' } }],
          },
        ],
      },
      as(KEY_A)
    );
    expect(chat.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('other collections and routes', () => {
  test('fine-tuning on another key’s training file is refused', async () => {
    objectOwners.set('file-b1', B);
    const res = await post(
      app,
      '/v1/fine_tuning/jobs',
      { model: 'gpt-4o-mini', training_file: 'file-b1' },
      as(KEY_A)
    );
    expect(res.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a fine-tuning job records its result files and model for its owner', async () => {
    objectOwners.set('ftjob-a1', A);
    upstream(OPENAI('fine_tuning/jobs/ftjob-a1'), () =>
      json({
        id: 'ftjob-a1',
        object: 'fine_tuning.job',
        status: 'succeeded',
        result_files: ['file-res1'],
        fine_tuned_model: 'ft:gpt-4o-mini:org::abc',
      })
    );
    expect((await get('/v1/fine_tuning/jobs/ftjob-a1', KEY_A)).status).toBe(
      200
    );
    expect(objectOwners.get('file-res1')).toBe(A);
    expect(objectOwners.get('ft:gpt-4o-mini:org::abc')).toBe(A);
    // B cannot delete the fine-tuned model.
    const gone = await del('/v1/models/ft:gpt-4o-mini:org::abc', KEY_B);
    expect(gone.status).toBe(404);
  });

  test('vector stores through the proxy: create recorded, file attach checked', async () => {
    upstream(OPENAI('vector_stores'), () =>
      json({ id: 'vs_a1', object: 'vector_store' })
    );
    const made = await post(
      app,
      '/v1/vector_stores',
      { name: 'docs' },
      as(KEY_A, { 'x-portkey-provider': 'openai' })
    );
    expect(made.status).toBe(200);
    expect(objectOwners.get('vs_a1')).toBe(A);
    objectOwners.set('file-b1', B);
    upstreamCalls.length = 0;
    const attach = await post(
      app,
      '/v1/vector_stores/vs_a1/files',
      { file_id: 'file-b1' },
      as(KEY_A)
    );
    expect(attach.status).toBe(404);
    expect((await get('/v1/vector_stores/vs_a1', KEY_B)).status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('form fields that name objects are checked too', async () => {
    objectOwners.set('cntr_a1', A);
    objectOwners.set('file-b1', B);
    const form = new FormData();
    form.append('file_id', 'file-b1');
    const req = new Request('http://gateway.test/', {
      method: 'POST',
      body: form,
    });
    const res = await app.request('/v1/containers/cntr_a1/files', {
      method: 'POST',
      headers: as(KEY_A, {
        'x-portkey-provider': 'openai',
        'content-type': req.headers.get('content-type') as string,
      }),
      body: await req.arrayBuffer(),
    });
    expect(res.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a thread made by POST /threads/runs and an upload’s file follow their creator', async () => {
    upstream(OPENAI('threads/runs'), () =>
      json({ id: 'run_1', object: 'thread.run', thread_id: 'thread_a1' })
    );
    const run = await post(
      app,
      '/v1/threads/runs',
      { assistant_id: 'asst_a1' },
      as(KEY_A, { 'x-portkey-provider': 'openai' })
    );
    // The assistant is unknown: refused before the provider.
    expect(run.status).toBe(404);
    // Assigned in the collector (an admin): this replica keeps "unknown"
    // for up to UNKNOWN_TTL_MS, so drop its cache.
    objectOwners.set('asst_a1', A);
    defaultObjectStore.clear();
    const ok = await post(
      app,
      '/v1/threads/runs',
      { assistant_id: 'asst_a1' },
      as(KEY_A, { 'x-portkey-provider': 'openai' })
    );
    expect(ok.status).toBe(200);
    expect(objectOwners.get('thread_a1')).toBe(A);

    objectOwners.set('upload_a1', A);
    upstream(OPENAI('uploads/upload_a1/complete'), () =>
      json({
        id: 'upload_a1',
        object: 'upload',
        status: 'completed',
        file: { id: 'file-up1', object: 'file' },
      })
    );
    const done = await post(
      app,
      '/v1/uploads/upload_a1/complete',
      { part_ids: ['part_1'] },
      as(KEY_A, { 'x-portkey-provider': 'openai' })
    );
    expect(done.status).toBe(200);
    expect(objectOwners.get('file-up1')).toBe(A);
  });

  test('what the pool key creates is its own', async () => {
    upstream(OPENAI('files'), () => json(fileObj('file-adm1')));
    expect((await upload(KEY_ADMIN)).status).toBe(200);
    expect(objectOwners.get('file-adm1')).toBe(ADMIN);
    expect((await get('/v1/files/file-adm1', KEY_A)).status).toBe(404);
  });

  test('stored chat completions are not reachable by id', async () => {
    expect((await get('/v1/chat/completions/chatcmpl-x', KEY_A)).status).toBe(
      404
    );
    expect(upstreamCalls).toHaveLength(0);
  });

  test('realtime sessions and organization APIs are refused; the pool key passes', async () => {
    for (const [method, path] of [
      ['POST', '/v1/realtime/sessions'],
      ['POST', '/v1/realtime/client_secrets'],
      ['GET', '/v1/organization/projects'],
    ]) {
      const res = await app.request(path, {
        method,
        headers: as(KEY_A, { 'content-type': 'application/json' }),
        body: method === 'POST' ? '{}' : undefined,
      });
      expect(res.status).toBe(403);
      expect(await errorCode(res)).toBe('virtual_key_object_route_not_allowed');
    }
    upstream(OPENAI('organization/projects'), () =>
      json({ object: 'list', data: [] })
    );
    expect((await get('/v1/organization/projects', KEY_ADMIN)).status).toBe(
      200
    );
  });

  test('alternative spellings of a path are checked or refused', async () => {
    objectOwners.set('file-b1', B);
    for (const path of [
      '/v1/FILES/file-b1',
      '/v1/fil%65s/file-b1',
      '/v1/v1/files/file-b1',
      '/v1/proxy/files/file-b1',
      '/v1//files//file-b1/content',
    ]) {
      const res = await get(path, KEY_A);
      expect([path, res.status]).toEqual([path, 404]);
    }
    for (const path of [
      '/v1/files/file-a1%2F..%2Ffile-b1',
      '/v1/files/file-a1%2e%2e',
      '/v1/files/a%5Cb',
      '/v1/x%2F..%2Ffiles/file-b1',
      '/v1/chat/v1/proxy/files/file-b1',
    ]) {
      const res = await get(path, KEY_A);
      expect([path, res.status]).toEqual([path, 400]);
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a provider id that already belongs to another key is withheld', async () => {
    objectOwners.set('file-b1', B);
    upstream(OPENAI('files'), () => json(fileObj('file-b1')));
    const res = await upload(KEY_A);
    expect(res.status).toBe(409);
    expect(JSON.stringify(await res.json())).not.toContain('x.jsonl');
  });

  test('header mode (the caller’s own key) is untouched', async () => {
    upstream(OPENAI('files/file-b1'), () => json(fileObj('file-b1')));
    const res = await app.request('/v1/files/file-b1', {
      headers: {
        authorization: 'Bearer sk-own-key',
        'x-portkey-provider': 'openai',
      },
    });
    expect(res.status).toBe(200);
    expect(objectRequests).toHaveLength(0);
  });
});

describe('the collector down', () => {
  test('access fails closed with 503', async () => {
    objectsCollector.failWith = 500;
    const res = await get('/v1/files/file-a1', KEY_A);
    expect(res.status).toBe(503);
    expect(res.headers.get('retry-after')).toBe('5');
    expect(await errorCode(res)).toBe('virtual_key_ownership_unavailable');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a create that cannot be recorded is returned, marked unrecorded', async () => {
    objectsCollector.failWith = 503;
    upstream(OPENAI('files'), () => json(fileObj('file-a9')));
    const res = await upload(KEY_A);
    expect(res.status).toBe(200);
    expect(res.headers.get('x-ps-virtual-key-object')).toBe('unrecorded');
    expect(((await res.json()) as any).id).toBe('file-a9');
    // Three attempts, then nobody but the pool key can reach it.
    expect(
      objectRequests.filter((r) => r.path === '/api/v1/virtual-keys/objects')
    ).toHaveLength(3);
    delete objectsCollector.failWith;
    expect((await get('/v1/files/file-a9', KEY_A)).status).toBe(404);
  });
});
