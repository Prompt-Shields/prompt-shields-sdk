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
import { pinBatchOutput } from '../../middlewares/psVirtualKeys/objects';
import { VIRTUAL_KEY_CONTEXT } from '../../middlewares/psVirtualKeys';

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
    endpoint: '/v1/responses',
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
    // Never another key's id, even as the next page's cursor.
    expect(body.last_id).toBe('batch_a1');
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

describe('references the middleware must not miss', () => {
  const raw = (
    path: string,
    body: unknown,
    key: string,
    contentType?: string
  ) =>
    app.request(path, {
      method: 'POST',
      headers: as(key, contentType ? { 'content-type': contentType } : {}),
      // Bytes, so no Content-Type is added for us.
      body: new TextEncoder().encode(
        typeof body === 'string' ? body : JSON.stringify(body)
      ),
    });

  const CASES: [string, Record<string, unknown>, string][] = [
    [
      '/v1/responses',
      { model: 'gpt-4o-mini', input: 'x', previous_response_id: 'resp_a9' },
      'resp_a9',
    ],
    [
      '/v1/fine_tuning/jobs',
      { model: 'gpt-4o-mini', training_file: 'file-a9' },
      'file-a9',
    ],
    [
      '/v1/batches',
      {
        input_file_id: 'file-a9',
        endpoint: '/v1/chat/completions',
        completion_window: '24h',
      },
      'file-a9',
    ],
    [
      '/v1/messages',
      {
        model: 'claude-sonnet-4-5',
        max_tokens: 10,
        messages: [
          {
            role: 'user',
            content: [
              {
                type: 'document',
                source: { type: 'file', file_id: 'file-a9' },
              },
            ],
          },
        ],
      },
      'file-a9',
    ],
    [
      '/v1/chat/completions',
      {
        model: 'gpt-4o-mini',
        messages: [
          {
            role: 'user',
            content: [{ type: 'file', file: { file_id: 'file-a9' } }],
          },
        ],
      },
      'file-a9',
    ],
  ];

  for (const contentType of [
    'text/plain',
    'application/octet-stream',
    undefined,
  ]) {
    for (const [path, body, ref] of CASES) {
      test(`${path} with ${contentType ?? 'no'} Content-Type is checked`, async () => {
        objectOwners.set('resp_a9', A);
        objectOwners.set('file-a9', A);
        const res = await raw(path, body, KEY_B, contentType);
        expect(res.status).toBe(404);
        expect(((await res.json()) as any).error.message).toContain(ref);
        expect(upstreamCalls).toHaveLength(0);
      });
    }
  }

  test('a body that looks like JSON but does not parse is refused', async () => {
    const res = await raw(
      '/v1/responses',
      '{"previous_response_id": "resp_a9",',
      KEY_B
    );
    expect(res.status).toBe(400);
    expect(await errorCode(res)).toBe('virtual_key_object_refs_unverified');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('an audio body is refused outside /v1/audio routes', async () => {
    for (const [path] of CASES) {
      objectOwners.set('file-a9', A);
      const res = await raw(path, CASES[0][1], KEY_B, 'audio/wav');
      expect(res.status).toBe(400);
      expect(await errorCode(res)).toBe(
        'virtual_key_object_content_type_not_allowed'
      );
    }
    const proxied = await raw(
      '/v1/proxy/responses',
      CASES[0][1],
      KEY_B,
      'audio/wav'
    );
    expect(proxied.status).toBe(400);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('multipart forms are checked on every route', async () => {
    objectOwners.set('file-a9', A);
    const form = new FormData();
    form.append('model', 'gpt-4o-mini');
    form.append('file_id', 'file-a9');
    const req = new Request('http://gateway.test/x', {
      method: 'POST',
      body: form,
    });
    const res = await app.request('/v1/proxy/chat/completions', {
      method: 'POST',
      headers: as(KEY_B, {
        'content-type': req.headers.get('content-type') as string,
        'x-portkey-provider': 'openai',
      }),
      body: await req.arrayBuffer(),
    });
    expect(res.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('an eval run on another key’s file (type file_id) is refused', async () => {
    objectOwners.set('eval_b1', B);
    objectOwners.set('file-a9', A);
    const res = await post(
      app,
      '/v1/evals/eval_b1/runs',
      {
        data_source: {
          type: 'jsonl',
          source: { type: 'file_id', id: 'file-a9' },
        },
      },
      as(KEY_B)
    );
    expect(res.status).toBe(404);
    expect(((await res.json()) as any).error.message).toContain('file-a9');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a custom skill of another key is refused; a prebuilt one is not a reference', async () => {
    objectOwners.set('skill_a9', A);
    const body = (skills: object[]) => ({
      model: 'claude-sonnet-4-5',
      max_tokens: 10,
      container: { skills },
      messages: [{ role: 'user', content: 'hi' }],
    });
    const res = await post(
      app,
      '/v1/messages',
      body([{ type: 'custom', skill_id: 'skill_a9', version: 'latest' }]),
      as(KEY_B)
    );
    expect(res.status).toBe(404);
    expect(((await res.json()) as any).error.message).toContain('skill_a9');
    const prebuilt = await post(
      app,
      '/v1/messages',
      body([{ type: 'anthropic', skill_id: 'pptx', version: 'latest' }]),
      as(KEY_B)
    );
    expect(await errorCode(prebuilt)).not.toBe('virtual_key_object_not_found');
  });
});

describe('fine-tuned models', () => {
  const FT = 'ft:gpt-4o-mini-2024-07-18:org::abc123';
  const chat = (model: string) => ({
    model,
    messages: [{ role: 'user', content: 'hi' }],
  });

  test('only the key that trained a model runs it, checkpoints included', async () => {
    objectOwners.set(FT, A);
    for (const model of [FT, `${FT}:ckpt-step-10`]) {
      const res = await post(
        app,
        '/v1/chat/completions',
        chat(model),
        as(KEY_B)
      );
      expect(res.status).toBe(404);
    }
    const asBase = await post(
      app,
      '/v1/fine_tuning/jobs',
      { model: FT, training_file: 'file-b9' },
      as(KEY_B)
    );
    expect(asBase.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);

    upstream(OPENAI('chat/completions'), () =>
      json({
        id: 'chatcmpl-1',
        object: 'chat.completion',
        model: FT,
        choices: [
          {
            index: 0,
            message: { role: 'assistant', content: 'ok' },
            finish_reason: 'stop',
          },
        ],
      })
    );
    const mine = await post(app, '/v1/chat/completions', chat(FT), as(KEY_A));
    expect(mine.status).toBe(200);
  });

  test('a config cannot override the model to another key’s fine-tune', async () => {
    objectOwners.set(FT, A);
    const res = await post(app, '/v1/chat/completions', chat('gpt-4o-mini'), {
      ...as(KEY_B),
      'x-portkey-config': JSON.stringify({
        provider: 'openai',
        override_params: { model: FT },
      }),
    });
    expect(res.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a batch line running another key’s fine-tune is refused', async () => {
    objectOwners.set(FT, A);
    objectOwners.set('file-b9', B);
    upstream(
      OPENAI('files/file-b9/content'),
      () =>
        new Response(
          JSON.stringify({
            custom_id: 'r0',
            method: 'POST',
            url: '/v1/chat/completions',
            body: chat(FT),
          }) + '\n'
        )
    );
    const res = await post(
      app,
      '/v1/batches',
      {
        input_file_id: 'file-b9',
        endpoint: '/v1/chat/completions',
        completion_window: '24h',
      },
      as(KEY_B)
    );
    expect(res.status).toBe(404);
    expect(((await res.json()) as any).error.message).toContain(FT);
    expect(upstreamCalls.map((c) => c.url)).toEqual([
      'https://api.openai.com/v1/files/file-b9/content',
    ]);
  });
});

describe('Gemini native files', () => {
  test('file routes under another API version are refused to key-scoped keys', async () => {
    for (const [method, path] of [
      ['GET', '/v1/proxy/v1beta/files'],
      ['GET', '/v1/proxy/v1beta/files/abc'],
      ['DELETE', '/v1/proxy/v1beta/files/abc'],
      ['POST', '/v1/proxy/upload/v1beta/files'],
    ]) {
      const res = await app.request(path, {
        method,
        headers: as(KEY_A, {
          'content-type': 'application/json',
          'x-portkey-provider': 'openai',
        }),
        body: method === 'POST' ? '{}' : undefined,
      });
      expect(res.status).toBe(403);
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a fileUri naming a Files API file is a reference', async () => {
    const res = await post(
      app,
      '/v1/proxy/v1beta/models/gemini-2.5-flash:generateContent',
      {
        contents: [
          {
            parts: [
              {
                fileData: {
                  fileUri:
                    'https://generativelanguage.googleapis.com/v1beta/files/abc',
                  mimeType: 'application/pdf',
                },
              },
            ],
          },
        ],
      },
      as(KEY_A, { 'x-portkey-provider': 'openai' })
    );
    expect(res.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('upload names', () => {
  const uploadWith = (headers: Record<string, string>) => {
    const form = new FormData();
    form.append('purpose', 'batch');
    form.append('file', new Blob(['{}'], { type: 'text/plain' }), 'x.jsonl');
    const req = new Request('http://gateway.test/v1/files', {
      method: 'POST',
      body: form,
    });
    return req.arrayBuffer().then((body) =>
      app.request('/v1/files', {
        method: 'POST',
        headers: as(KEY_B, {
          'content-type': req.headers.get('content-type') as string,
          ...headers,
        }),
        body,
      })
    );
  };

  test('a caller-chosen storage name (Bedrock S3 key, Vertex AI file name) is refused', async () => {
    // KEY_B's pool also holds Bedrock and Vertex AI credentials here.
    virtualKeyCollector((body) => {
      const r: any = resolutionFor(body.key);
      r.credentials.push(
        {
          id: '01900000-0000-7000-8000-0000000000c2',
          provider: 'bedrock',
          label: 'bedrock',
          key_fingerprint: sha16('aws'),
          api_key: 'AKIAEXAMPLE:secret',
        },
        {
          id: '01900000-0000-7000-8000-0000000000c3',
          provider: 'vertex-ai',
          label: 'vertex',
          key_fingerprint: sha16('gcp'),
          api_key: 'ya29.example',
        }
      );
      return json(r);
    });
    const variants: Record<string, string>[] = [
      {
        'x-portkey-provider': 'bedrock',
        'x-portkey-aws-s3-bucket': 'shared',
        'x-portkey-aws-s3-object-key': 'victim.jsonl',
      },
      {
        'x-portkey-provider': 'bedrock',
        'x-portkey-aws-s3-bucket': 'shared',
        'x-portkey-provider-file-name': 'victim.jsonl',
      },
      {
        'x-portkey-provider': 'vertex-ai',
        'x-portkey-vertex-storage-bucket-name': 'shared',
        'x-portkey-provider-file-name': 'victim.jsonl',
      },
    ];
    for (const headers of variants) {
      const res = await uploadWith(headers);
      expect(res.status).toBe(400);
      expect(await errorCode(res)).toBe('virtual_key_object_name_not_allowed');
    }
    expect(upstreamCalls).toHaveLength(0);
    expect(objectOwners.size).toBe(0);
  });

  test('a config cannot name the upload either', async () => {
    const res = await uploadWith({
      'x-portkey-config': JSON.stringify({
        provider: 'openai',
        aws_s3_object_key: 'victim.jsonl',
      }),
    });
    expect(res.status).toBe(400);
    expect(await errorCode(res)).toBe('virtual_key_object_name_not_allowed');
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a pool key may still name its uploads', async () => {
    upstream(OPENAI('files'), () => json(fileObj('file-named')));
    const form = new FormData();
    form.append('purpose', 'batch');
    form.append('file', new Blob(['{}'], { type: 'text/plain' }), 'x.jsonl');
    const req = new Request('http://gateway.test/v1/files', {
      method: 'POST',
      body: form,
    });
    const res = await app.request('/v1/files', {
      method: 'POST',
      headers: as(KEY_ADMIN, {
        'content-type': req.headers.get('content-type') as string,
        'x-portkey-provider-file-name': 'mine.jsonl',
      }),
      body: await req.arrayBuffer(),
    });
    expect(res.status).toBe(200);
  });
});

describe('storage URLs as references', () => {
  test('an S3 or GCS URI anywhere in the body must be the key’s', async () => {
    const s3 = 's3://shared/victim.jsonl';
    objectOwners.set(encodeURIComponent(s3), A);
    for (const content of [
      [{ type: 'file', file: { file_url: s3 } }],
      [{ type: 'image_url', image_url: { url: 'gs://shared/unknown.png' } }],
      [{ type: 'file', file: { file_url: encodeURIComponent(s3) } }],
    ]) {
      const res = await post(
        app,
        '/v1/chat/completions',
        { model: 'gpt-4o-mini', messages: [{ role: 'user', content }] },
        as(KEY_B)
      );
      expect(res.status).toBe(404);
    }
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('storage prefixes (Bedrock batch folders)', () => {
  const FOLDER = encodeURIComponent('s3://shared/');

  test('a batch reading a folder or pattern is refused', async () => {
    for (const input of [FOLDER, encodeURIComponent('s3://shared/*.jsonl')]) {
      const res = await post(
        app,
        '/v1/batches',
        {
          input_file_id: input,
          endpoint: '/v1/chat/completions',
          completion_window: '24h',
        },
        as(KEY_A)
      );
      expect(res.status).toBe(400);
      expect(await errorCode(res)).toBe(
        'virtual_key_object_prefix_not_allowed'
      );
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('a batch answer naming a folder as its output is not recorded', async () => {
    objectOwners.set('batch_f1', A);
    upstream(OPENAI('batches/batch_f1'), () =>
      json({
        id: 'batch_f1',
        object: 'batch',
        status: 'completed',
        output_file_id: FOLDER,
        error_file_id: 'file-err1',
      })
    );
    const res = await get('/v1/batches/batch_f1', KEY_A);
    expect(res.status).toBe(200);
    expect(objectOwners.has(FOLDER)).toBe(false);
    expect(objectOwners.get('file-err1')).toBe(A);
  });

  const ctxFor = (scope: 'key' | 'pool') =>
    ({
      get: (k: string) =>
        k === VIRTUAL_KEY_CONTEXT
          ? {
              virtualKey: {
                ...resolutionFor(KEY_A).virtual_key,
                object_scope: scope,
              },
              credentials: [],
            }
          : undefined,
      env: process.env,
      json: (b: unknown, status: number) =>
        new Response(JSON.stringify(b), { status }),
    }) as any;

  test('a Bedrock batch by a key-scoped key writes to a folder of its own', () => {
    const body = {
      model: 'anthropic.claude-3-haiku',
      input_file_id: encodeURIComponent('s3://shared/in.jsonl'),
      role_arn: 'arn:aws:iam::1:role/x',
    };
    const out: any = pinBatchOutput(
      ctxFor('key'),
      'createBatch',
      { provider: 'bedrock', awsServerSideEncryptionKMSKeyId: 'kms-1' },
      body
    );
    const uri: string = out.output_data_config.s3OutputDataConfig.s3Uri;
    expect(uri).toMatch(/^s3:\/\/shared\/[0-9a-f-]{36}\/$/);
    expect(out.output_data_config.s3OutputDataConfig.s3EncryptionKeyId).toBe(
      'kms-1'
    );
    const refused = pinBatchOutput(
      ctxFor('key'),
      'createBatch',
      { provider: 'bedrock' },
      { ...body, output_data_config: { s3Uri: 's3://shared/' } }
    );
    expect(refused).toBeInstanceOf(Response);
    expect((refused as Response).status).toBe(400);
    // The pool key and other providers are left alone.
    expect(
      pinBatchOutput(
        ctxFor('pool'),
        'createBatch',
        { provider: 'bedrock' },
        body
      )
    ).toBe(body);
    expect(
      pinBatchOutput(ctxFor('key'), 'createBatch', { provider: 'openai' }, body)
    ).toBe(body);
  });
});

describe('Vertex AI and Gemini resources', () => {
  test('caches, file search stores and RAG corpora are references nobody owns', async () => {
    for (const body of [
      {
        model: 'gemini-2.5-flash',
        cached_content: 'cachedContents/b1',
        messages: [{ role: 'user', content: 'hi' }],
      },
      {
        model: 'gemini-2.5-flash',
        tools: [
          { fileSearch: { fileSearchStoreNames: ['fileSearchStores/b'] } },
        ],
        messages: [{ role: 'user', content: 'hi' }],
      },
    ]) {
      const res = await post(app, '/v1/chat/completions', body, as(KEY_A));
      expect(res.status).toBe(404);
    }
    const native = await post(
      app,
      '/v1/proxy/v1beta/models/gemini-2.5-flash:generateContent',
      { cachedContent: 'cachedContents/b1', contents: [] },
      as(KEY_A, { 'x-portkey-provider': 'openai' })
    );
    expect(native.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('native Vertex AI resources are refused; publisher model calls are not', async () => {
    const base = '/v1/proxy/v1/projects/p/locations/us-central1';
    for (const [method, path] of [
      ['GET', `${base}/cachedContents`],
      ['POST', `${base}/batchPredictionJobs/1:cancel`],
      ['GET', `${base}/ragCorpora/r1`],
      ['POST', `${base}/tuningJobs`],
      ['POST', `${base}/endpoints/e1:generateContent`],
    ]) {
      const res = await app.request(path, {
        method,
        headers: as(KEY_A, {
          'content-type': 'application/json',
          'x-portkey-provider': 'openai',
        }),
        body: method === 'POST' ? '{}' : undefined,
      });
      expect(res.status).toBe(403);
    }
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('request encodings', () => {
  test('an encoded body or an audio-like type outside /v1/audio is refused', async () => {
    for (const headers of <Record<string, string>[]>[
      { 'content-type': 'application/json', 'content-encoding': 'gzip' },
      { 'content-type': 'audiox' },
    ]) {
      const res = await app.request('/v1/responses', {
        method: 'POST',
        headers: as(KEY_A, headers),
        body: '{}',
      });
      expect(res.status).toBe(400);
      expect(await errorCode(res)).toBe(
        'virtual_key_object_content_type_not_allowed'
      );
    }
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

describe('Vertex AI model calls through the proxy (#343 regressions)', () => {
  const base = '/v1/proxy/v1/projects/p/locations/us-central1';
  const call = (path: string, body: unknown, method = 'POST') =>
    app.request(path, {
      method,
      headers: as(KEY_A, {
        'content-type': 'application/json',
        'x-portkey-provider': 'openai',
      }),
      body: method === 'POST' ? JSON.stringify(body) : undefined,
    });

  test('Claude rawPredict / streamRawPredict, embeddings predict and the OpenAI-compatible endpoint pass', async () => {
    upstream(/projects\/p\/locations\/us-central1\//, () => json({ ok: true }));
    const paths = [
      `${base}/publishers/anthropic/models/claude-sonnet@1:rawPredict`,
      `${base}/publishers/anthropic/models/claude-sonnet@1:streamRawPredict`,
      `${base}/publishers/google/models/text-embedding-005:predict`,
      `${base}/endpoints/openapi/chat/completions`,
    ];
    for (const path of paths) {
      const res = await call(path, {
        anthropic_version: 'vertex-2023-10-16',
        model: 'google/gemini-2.5-flash',
        messages: [{ role: 'user', content: 'hi' }],
      });
      expect(res.status).toBe(200);
    }
    expect(upstreamCalls).toHaveLength(paths.length);
    expect(objectOwners.size).toBe(0);
  });

  test('their bodies are still checked for references', async () => {
    objectOwners.set('file-b1', B);
    for (const [path, body] of <[string, unknown][]>[
      [
        `${base}/endpoints/openapi/chat/completions`,
        {
          model: 'google/gemini-2.5-flash',
          messages: [{ role: 'user', content: 'hi' }],
          extra_body: { google: { cached_content: 'cachedContents/b1' } },
        },
      ],
      [
        `${base}/publishers/google/models/gemini-2.5-flash:predict`,
        { cachedContent: 'projects/p/locations/l/cachedContents/b1' },
      ],
      [
        `${base}/publishers/anthropic/models/claude-sonnet@1:rawPredict`,
        {
          messages: [
            {
              role: 'user',
              content: [
                {
                  type: 'document',
                  source: { type: 'file', file_id: 'file-b1' },
                },
              ],
            },
          ],
        },
      ],
      [
        `${base}/publishers/anthropic/models/claude-sonnet@1:streamRawPredict`,
        {
          messages: [
            {
              role: 'user',
              content: [
                {
                  type: 'image',
                  source: { type: 'url', url: 'gs://shared/victim.png' },
                },
              ],
            },
          ],
        },
      ],
    ]) {
      const res = await call(path, body);
      expect(res.status).toBe(404);
    }
    expect(upstreamCalls).toHaveLength(0);
  });

  test('everything else under projects/ is still refused', async () => {
    for (const [method, path] of [
      ['GET', `${base}/publishers/anthropic/models/c:rawPredict`],
      ['GET', `${base}/endpoints/openapi/chat/completions`],
      ['POST', `${base}/endpoints/e1:rawPredict`],
      ['POST', `${base}/endpoints/e1:predict`],
      ['POST', `${base}/endpoints/1234/chat/completions`],
      ['POST', `${base}/endpoints/openapi/embeddings`],
      ['POST', `${base}/publishers/anthropic/models/c:rawPredict/x`],
      ['POST', `${base}/publishers/anthropic/models/c:batchPredict`],
      ['POST', `${base}/cachedContents`],
      ['POST', `${base}/batchPredictionJobs`],
      ['POST', `${base}/ragCorpora/r1:retrieveContexts`],
      [
        'POST',
        '/v1/proxy/v1beta1/projects/p/locations/l/endpoints/openapi/chat/completions',
      ],
    ]) {
      const res = await call(path, {}, method);
      expect(res.status).toBe(403);
    }
    for (const path of [
      `${base}/publishers/anthropic/models%2Fc:rawPredict`,
      `${base}/endpoints%2Fopenapi/chat/completions`,
      `${base}/publishers/anthropic/models/c:rawPredict%2F..%2F..%2FcachedContents`,
    ]) {
      const res = await call(path, {});
      expect(res.status).toBe(400);
      expect(await errorCode(res)).toBe('virtual_key_object_path_invalid');
    }
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('Bedrock batch output through the files route (#343 regressions)', () => {
  const ARN =
    'arn:aws:bedrock:us-east-1:123456789012:model-invocation-job/ab12cd34ef56';
  const UUID = '0b6a3c1e-5f0d-4a8e-9c47-2d1f3e4a5b6c';
  const INPUT = 's3://shared/in-1.jsonl';
  const OUT_FOLDER = `s3://shared/${UUID}/`;
  const OUT_FILE = `${OUT_FOLDER}ab12cd34ef56/in-1.jsonl.out`;
  const MANIFEST = `${OUT_FOLDER}ab12cd34ef56/manifest.json.out`;
  const enc = encodeURIComponent;

  const withBedrock = () =>
    virtualKeyCollector((body) => {
      const r: any = resolutionFor(body.key);
      r.credentials = [
        {
          id: '01900000-0000-7000-8000-0000000000c2',
          provider: 'bedrock',
          label: 'bedrock',
          key_fingerprint: sha16('aws'),
          api_key: 'AKIAEXAMPLE:secret',
        },
      ];
      return json(r);
    });
  const bedrock = (key: string, path: string) =>
    app.request(path, {
      headers: as(key, {
        'x-portkey-provider': 'bedrock',
        'x-portkey-aws-region': 'us-east-1',
      }),
    });
  const job = (outputUri: string) => ({
    jobArn: ARN,
    jobName: 'j',
    modelId: 'anthropic.claude-3-haiku',
    status: 'Completed',
    submitTime: '2026-12-15T10:00:00Z',
    endTime: '2026-12-15T11:00:00Z',
    lastModifiedTime: '2026-12-15T11:00:00Z',
    jobExpirationTime: '2026-12-16T10:00:00Z',
    inputDataConfig: { s3InputDataConfig: { s3Uri: INPUT } },
    outputDataConfig: { s3OutputDataConfig: { s3Uri: outputUri } },
  });

  test('the owner reads the output of its pinned batch folder via /v1/files/{id}/content', async () => {
    withBedrock();
    objectOwners.set(enc(ARN), A);
    upstream(/bedrock\.us-east-1\.amazonaws\.com\/model-invocation-job\//, () =>
      json(job(OUT_FOLDER))
    );
    const res = await bedrock(KEY_A, `/v1/batches/${enc(ARN)}`);
    expect(res.status).toBe(200);
    expect(((await res.json()) as any).output_file_id).toBe(enc(OUT_FOLDER));
    // The exact files are A's; the folder never is.
    expect(objectOwners.get(enc(OUT_FILE))).toBe(A);
    expect(objectOwners.get(enc(MANIFEST))).toBe(A);
    expect(objectOwners.has(enc(OUT_FOLDER))).toBe(false);

    upstream(
      /shared\.s3\.us-east-1\.amazonaws\.com\//,
      () =>
        new Response('{"recordId":"1"}\n', {
          headers: { 'content-type': 'application/octet-stream' },
        })
    );
    const before = upstreamCalls.length;
    const content = await bedrock(KEY_A, `/v1/files/${enc(OUT_FILE)}/content`);
    expect(content.status).toBe(200);
    expect(upstreamCalls.length).toBe(before + 1);
    expect(upstreamCalls[upstreamCalls.length - 1].url).toContain(
      `/${UUID}/ab12cd34ef56/in-1.jsonl.out`
    );

    // Another key gets 404 for the file and the folder; nobody may use
    // the folder as a reference.
    const calls = upstreamCalls.length;
    expect(
      (await bedrock(KEY_B, `/v1/files/${enc(OUT_FILE)}/content`)).status
    ).toBe(404);
    expect(
      (await bedrock(KEY_A, `/v1/files/${enc(OUT_FOLDER)}/content`)).status
    ).toBe(404);
    const asRef = await post(
      app,
      '/v1/batches',
      {
        input_file_id: enc(OUT_FOLDER),
        endpoint: '/v1/chat/completions',
        completion_window: '24h',
      },
      as(KEY_A)
    );
    expect(asRef.status).toBe(400);
    expect(await errorCode(asRef)).toBe(
      'virtual_key_object_prefix_not_allowed'
    );
    expect(upstreamCalls.length).toBe(calls);
  });

  test('a shared or caller-chosen output folder records nothing', async () => {
    withBedrock();
    objectOwners.set(enc(ARN), A);
    for (const folder of [
      's3://shared/',
      's3://shared/out/',
      `s3://other/${UUID}/`,
      `s3://shared/x/${UUID}/`,
    ]) {
      upstream(
        /bedrock\.us-east-1\.amazonaws\.com\/model-invocation-job\//,
        () => json(job(folder))
      );
      expect((await bedrock(KEY_A, `/v1/batches/${enc(ARN)}`)).status).toBe(
        200
      );
    }
    expect([...objectOwners.keys()]).toEqual([enc(ARN)]);
  });

  test('another key’s batch records nothing, even read by the pool key', async () => {
    withBedrock();
    objectOwners.set(enc(ARN), B);
    upstream(/bedrock\.us-east-1\.amazonaws\.com\/model-invocation-job\//, () =>
      json(job(OUT_FOLDER))
    );
    expect((await bedrock(KEY_A, `/v1/batches/${enc(ARN)}`)).status).toBe(404);
    expect((await bedrock(KEY_ADMIN, `/v1/batches/${enc(ARN)}`)).status).toBe(
      200
    );
    expect(objectOwners.has(enc(OUT_FILE))).toBe(false);
  });

  test('file ids with encoded separators stay refused unless they are a whole storage URI', async () => {
    for (const path of [
      '/v1/files/a%2Fb',
      `/v1/files/${enc('s3://shared/../x')}/content`,
      `/v1/files/${enc('s3://shared/content/x.out')}/content`,
      `/v1/files/file-1%2F${enc('s3://shared/x')}`,
    ]) {
      const res = await get(path, KEY_A);
      expect(res.status).toBe(400);
      expect(await errorCode(res)).toBe('virtual_key_object_path_invalid');
    }
    expect(upstreamCalls).toHaveLength(0);
  });
});

describe('a query string cannot name another object (#343)', () => {
  const OWN_GS = encodeURIComponent('gs://b/mine.jsonl');
  const VICTIM = encodeURIComponent('gs://anybucket/victim/predictions.jsonl');
  beforeEach(() => {
    for (const id of [OWN_GS, 'file-a1', 'batch_a1', 'ftjob-a1'])
      objectOwners.set(id, A);
    // KEY_A's pool also holds a Vertex AI credential here.
    virtualKeyCollector((body) => {
      const r: any = resolutionFor(body.key);
      r.credentials.push({
        id: '01900000-0000-7000-8000-0000000000c3',
        provider: 'vertex-ai',
        label: 'vertex',
        key_fingerprint: sha16('gcp'),
        api_key: 'ya29.example',
      });
      return json(r);
    });
  });

  test.each(['openai', 'vertex-ai'])(
    'query forms on files, batches and fine-tuning are 400 (%s)',
    async (provider) => {
      for (const [method, path] of [
        ['GET', `/v1/files/${OWN_GS}/content?x=/${VICTIM}/y`],
        ['GET', `/v1/files/${OWN_GS}?x=/${VICTIM}`],
        ['GET', '/v1/files/file-a1/content?x=/file-b1/y'],
        ['GET', '/v1/files/file-a1?x=%2Ffile-b1'],
        ['DELETE', '/v1/files/file-a1?x=\\file-b1'],
        ['GET', '/v1/batches/batch_a1?/batch_b1'],
        ['POST', '/v1/batches/batch_a1/cancel?/batch_b1/x'],
        ['GET', '/v1/batches/batch_a1/output?/batch_b1/x'],
        ['GET', '/v1/fine_tuning/jobs/ftjob-a1?/ftjob-b1'],
        ['POST', '/v1/fine_tuning/jobs/ftjob-a1/cancel?/ftjob-b1/x'],
        ['GET', '/v1/files?purpose=batch&x=/y'],
        ['POST', '/v1/batches?x=%5cy'],
      ]) {
        const res = await app.request(path, {
          method,
          headers: as(KEY_A, {
            'content-type': 'application/json',
            'x-portkey-provider': provider,
          }),
          body: method === 'POST' ? '{}' : undefined,
        });
        expect(res.status).toBe(400);
        expect(await errorCode(res)).toBe('virtual_key_object_path_invalid');
      }
      expect(upstreamCalls).toHaveLength(0);
    }
  );

  test('ordinary list queries still pass', async () => {
    upstream(OPENAI('files?limit=10&after=file-a1&purpose=batch'), () =>
      json({ object: 'list', data: [] })
    );
    const res = await app.request(
      '/v1/files?limit=10&after=file-a1&purpose=batch',
      { headers: as(KEY_A, { 'x-portkey-provider': 'openai' }) }
    );
    expect(res.status).toBe(200);
  });
});

describe('Vertex AI call bodies (#343)', () => {
  const base = '/v1/proxy/v1/projects/p/locations/us-central1';
  const call = (path: string, body: unknown, extra = {}) =>
    app.request(path, {
      method: 'POST',
      headers: as(KEY_A, {
        'content-type': 'application/json',
        'x-portkey-provider': 'openai',
        ...extra,
      }),
      body: JSON.stringify(body),
    });

  test('storage URIs under a predict call’s parameters are references', async () => {
    const res = await call(
      `${base}/publishers/google/models/imagen-4.0-generate-001:predict`,
      {
        instances: [{ prompt: 'a cat' }],
        parameters: { storageUri: 'gs://shared/victim-folder/x.png' },
      }
    );
    expect(res.status).toBe(404);
    expect(upstreamCalls).toHaveLength(0);
  });

  test('the OpenAI-compatible endpoint runs publisher models only', async () => {
    for (const model of [
      'projects/p/locations/us-central1/endpoints/123',
      'endpoints/123',
      'models/123',
      'gemini-2.5-flash',
      'google/x/y',
      undefined,
    ]) {
      const res = await call(`${base}/endpoints/openapi/chat/completions`, {
        model,
        messages: [{ role: 'user', content: 'hi' }],
      });
      expect(res.status).toBe(403);
    }
    // ...nor through a config's override_params.
    const res = await call(
      `${base}/endpoints/openapi/chat/completions`,
      { model: 'google/gemini-2.5-flash', messages: [] },
      {
        'x-portkey-config': JSON.stringify({
          provider: 'openai',
          override_params: {
            model: 'projects/p/locations/us-central1/endpoints/123',
          },
        }),
      }
    );
    expect(res.status).toBe(403);
    expect(upstreamCalls).toHaveLength(0);
  });
});
