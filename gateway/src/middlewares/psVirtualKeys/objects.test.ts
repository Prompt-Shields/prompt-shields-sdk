import { customModelRef } from './customModels';
import {
  classifyObjectRoute,
  collectRefs,
  isPrefixId,
  MAX_REFS,
  objectIsolationEnabled,
  RefsUnverifiable,
} from './objects';
import {
  MAX_IDS_PER_CALL,
  ObjectOwnerStore,
  OwnershipUnavailable,
  UNKNOWN_TTL_MS,
} from './objectStore';
import { parseResolution } from './resolver';

describe('classifyObjectRoute', () => {
  test.each([
    ['POST', '/v1/files', { kind: 'create', type: 'file' }],
    ['GET', '/v1/files', { kind: 'list', type: 'file' }],
    ['GET', '/v1/files/file-1', { kind: 'access', type: 'file', id: 'file-1' }],
    [
      'GET',
      '/v1/files/file-1/content',
      { kind: 'access', type: 'file', id: 'file-1' },
    ],
    [
      'DELETE',
      '/v1/files/file-1',
      { kind: 'access', type: 'file', id: 'file-1' },
    ],
    ['POST', '/v1/files/', { kind: 'create', type: 'file' }],
    ['POST', '/v1/batches', { kind: 'create', type: 'batch' }],
    [
      'POST',
      '/v1/batches/b_1/cancel',
      { kind: 'access', type: 'batch', id: 'b_1' },
    ],
    // Bedrock batch ids are URL-encoded ARNs: compared raw.
    [
      'GET',
      '/v1/batches/arn%3Aaws%3Abedrock%3Aus-east-1%3A1%3Amodel-invocation-job%2Fabc/output',
      {
        kind: 'access',
        type: 'batch',
        id: 'arn%3Aaws%3Abedrock%3Aus-east-1%3A1%3Amodel-invocation-job%2Fabc',
      },
    ],
    ['POST', '/v1/responses', { kind: 'create', type: 'response' }],
    ['POST', '/v1/responses/input_tokens', { kind: 'none' }],
    [
      'GET',
      '/v1/responses/resp_1/input_items',
      { kind: 'access', type: 'response', id: 'resp_1' },
    ],
    [
      'POST',
      '/v1/fine_tuning/jobs',
      { kind: 'create', type: 'fine_tuning.job' },
    ],
    [
      'GET',
      '/v1/fine_tuning/jobs/ft-1/events',
      { kind: 'access', type: 'fine_tuning.job', id: 'ft-1' },
    ],
    ['POST', '/v1/fine_tuning/checkpoints', { kind: 'refuse' }],
    ['POST', '/v1/chat/completions', { kind: 'none' }],
    ['GET', '/v1/chat/completions', { kind: 'list', type: 'chat.completion' }],
    [
      'POST',
      '/v1/chat/completions/cc-1',
      { kind: 'access', type: 'chat.completion', id: 'cc-1' },
    ],
    ['POST', '/v1/threads/runs', { kind: 'create', type: 'thread.run' }],
    [
      'POST',
      '/v1/threads/th_1/runs',
      { kind: 'access', type: 'thread', id: 'th_1' },
    ],
    ['POST', '/v1/messages/batches', { kind: 'create', type: 'message_batch' }],
    ['POST', '/v1/messages', { kind: 'none' }],
    ['POST', '/v1/messages/count_tokens', { kind: 'none' }],
    ['GET', '/v1/models/gpt-4o', { kind: 'none' }],
    ['GET', '/v1/models', { kind: 'none' }],
    [
      'DELETE',
      '/v1/models/ft:x',
      { kind: 'access', type: 'model', id: 'ft:x' },
    ],
    ['POST', '/v1/realtime/sessions', { kind: 'refuse' }],
    ['GET', '/v1/organization/usage', { kind: 'refuse' }],
    // Gemini native files (another API version): not isolated, refused.
    ['GET', '/v1/proxy/v1beta/files/abc', { kind: 'refuse' }],
    ['GET', '/v1/v1alpha/files', { kind: 'refuse' }],
    ['POST', '/v1/proxy/upload/v1beta/files', { kind: 'refuse' }],
    [
      'POST',
      '/v1/proxy/v1beta/models/gemini:generateContent',
      { kind: 'none' },
    ],
    ['DELETE', '/v1/proxy/v1beta/models/tuned', { kind: 'refuse' }],
    ['GET', '/v1/proxy/v1beta/cachedContents', { kind: 'refuse' }],
    ['POST', '/v1/proxy/v1beta/fileSearchStores', { kind: 'refuse' }],
    ['GET', '/v1/proxy/v1beta/corpora/c1', { kind: 'refuse' }],
    ['POST', '/v1/proxy/v1beta/tunedModels', { kind: 'refuse' }],
    ['GET', '/v1/proxy/v1beta/models', { kind: 'refuse' }],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/publishers/google/models/gemini-2.5-flash:generateContent',
      { kind: 'none' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/publishers/anthropic/models/claude@1:streamGenerateContent',
      { kind: 'none' },
    ],
    [
      'GET',
      '/v1/proxy/v1/projects/p/locations/l/cachedContents',
      { kind: 'refuse' },
    ],
    [
      'POST',
      '/v1/proxy/v1beta/models/gemini-2.5-flash:streamGenerateContent',
      { kind: 'none' },
    ],
    [
      'POST',
      '/v1/proxy/v1beta/models/gemini-2.5-flash:countTokens',
      { kind: 'none' },
    ],
    [
      'POST',
      '/v1/proxy/v1beta/tunedModels/t1:generateContent',
      { kind: 'refuse' },
    ],
    ['DELETE', '/v1/files', { kind: 'refuse' }],
    ['POST', '/v1/embeddings', { kind: 'none' }],
    // Spellings a provider or Hono may normalise.
    ['GET', '/v1/Files/file-1', { kind: 'access', type: 'file', id: 'file-1' }],
    [
      'GET',
      '/v1/fil%65s/file-1',
      { kind: 'access', type: 'file', id: 'file-1' },
    ],
    [
      'GET',
      '/v1/v1/files/file-1',
      { kind: 'access', type: 'file', id: 'file-1' },
    ],
    [
      'GET',
      '/v1/proxy/files/file-1',
      { kind: 'access', type: 'file', id: 'file-1' },
    ],
    [
      'GET',
      '/v1//files//file-1',
      { kind: 'access', type: 'file', id: 'file-1' },
    ],
    // Ambiguous.
    ['GET', '/v1/files/a%2F..%2Fb', { kind: 'invalid' }],
    ['GET', '/v1/files/a%2Fb', { kind: 'invalid' }],
    ['GET', '/v1/x%2F..%2Ffiles/f', { kind: 'invalid' }],
    ['GET', '/v1/a/v1/proxy/files/f', { kind: 'invalid' }],
    ['GET', '/v1/files/%E0%A4%A', { kind: 'invalid' }],
    // Bedrock model paths with encoded slashes are not object routes.
    [
      'POST',
      '/v1/model/arn%3Aaws%3Abedrock%2Fprofile/invoke',
      { kind: 'none' },
    ],
  ])('%s %s', (method, path, expected) => {
    expect(classifyObjectRoute(method, path)).toEqual(expected);
  });
});

describe('classifyObjectRoute: Vertex AI calls and storage file ids', () => {
  const cases: [string, string, unknown][] = [
    // Vertex AI model calls (#343 regressions): Claude on Vertex AI,
    // embeddings and the OpenAI-compatible endpoint.
    ...(
      [
        'publishers/anthropic/models/claude-sonnet@1:rawPredict',
        'publishers/anthropic/models/claude-sonnet@1:streamRawPredict',
        'publishers/google/models/text-embedding-005:predict',
        'publishers/Google/models/X:RAWPREDICT',
        'endpoints/openapi/chat/completions',
        'Endpoints/OpenAPI/Chat/Completions',
      ] as const
    ).map(
      (p) =>
        [
          'POST',
          `/v1/proxy/v1/projects/p/locations/l/${p}`,
          { kind: 'none' },
        ] as [string, string, unknown]
    ),
    [
      'POST',
      '/v1/projects/p/locations/l/publishers/anthropic/models/c:rawPredict',
      { kind: 'none' },
    ],
    // ...and nothing else under projects/.
    ...(
      [
        ['GET', 'publishers/anthropic/models/c:rawPredict'],
        ['PUT', 'endpoints/openapi/chat/completions'],
        ['GET', 'endpoints/openapi/chat/completions'],
        ['POST', 'endpoints/e1:rawPredict'],
        ['POST', 'endpoints/e1:predict'],
        ['POST', 'endpoints/1234/chat/completions'],
        ['POST', 'endpoints/openapi/chat/completions/x'],
        ['POST', 'endpoints/openapi/embeddings'],
        ['POST', 'endpoints/openapi'],
        ['POST', 'publishers/anthropic/models/c:rawPredict/x'],
        ['POST', 'publishers/anthropic/models/c:rawPredict:x'],
        ['POST', 'publishers/anthropic/models/c:batchPredict'],
        ['POST', 'publishers/anthropic/models/c'],
        ['POST', 'publishers/anthropic/c:rawPredict'],
        ['POST', 'x/anthropic/models/c:rawPredict'],
        ['POST', 'cachedContents'],
        ['POST', 'batchPredictionJobs'],
        ['POST', 'tuningJobs'],
        ['POST', 'ragCorpora/r1:retrieveContexts'],
      ] as const
    ).map(
      ([m, p]) =>
        [m, `/v1/proxy/v1/projects/p/locations/l/${p}`, { kind: 'refuse' }] as [
          string,
          string,
          unknown,
        ]
    ),
    [
      'POST',
      '/v1/proxy/v1/projects/p/publishers/a/models/c:rawPredict/x',
      { kind: 'refuse' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/x/y/endpoints/openapi/chat/completions',
      { kind: 'refuse' },
    ],
    // Another Vertex API version: Gemini-style model calls and the
    // OpenAI-compatible endpoint (v1beta1, Meta models); nothing else.
    [
      'POST',
      '/v1/proxy/v1beta1/projects/p/locations/l/endpoints/openapi/chat/completions',
      { kind: 'none' },
    ],
    [
      'POST',
      '/v1/proxy/v1beta1/projects/p/locations/l/publishers/google/models/x:rawPredict',
      { kind: 'refuse' },
    ],
    // Encoded separators and dot segments under projects/.
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/publishers/anthropic/models%2Fc:rawPredict',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/endpoints/openapi%2Fchat/completions',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/endpoints%2Fopenapi/chat/completions',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/publishers/anthropic/models/c%5c:rawPredict',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/publishers/anthropic/models/x\\..\\c:rawPredict',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/endpoints/e1/../openapi/chat/completions',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/endpoints/e1/%2e%2e/openapi/chat/completions',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/cachedContents/c/../../publishers/a/models/c:rawPredict',
      { kind: 'invalid' },
    ],
    [
      'POST',
      '/v1/proxy/v1/projects/p/locations/l/publishers/anthropic/models/c:rawPredict%2F..%2F..%2FcachedContents',
      { kind: 'invalid' },
    ],
    // Bedrock / Vertex AI file ids: encoded storage URIs, compared raw.
    [
      'GET',
      '/v1/files/s3%3A%2F%2Fbkt%2Fu%2Fjob1%2Fin.jsonl.out/content',
      {
        kind: 'access',
        type: 'file',
        id: 's3%3A%2F%2Fbkt%2Fu%2Fjob1%2Fin.jsonl.out',
      },
    ],
    [
      'GET',
      '/v1/files/s3%3A%2F%2Fbkt%2Fu%2Fjob1%2Fin.jsonl.out',
      {
        kind: 'access',
        type: 'file',
        id: 's3%3A%2F%2Fbkt%2Fu%2Fjob1%2Fin.jsonl.out',
      },
    ],
    [
      'DELETE',
      '/v1/files/gs%3A%2F%2Fbkt%2Fobj.jsonl',
      { kind: 'access', type: 'file', id: 'gs%3A%2F%2Fbkt%2Fobj.jsonl' },
    ],
    // ...but not with dot segments, `/content` inside, elsewhere, or as
    // anything but a storage URI.
    [
      'GET',
      '/v1/files/s3%3A%2F%2Fbkt%2F..%2Fother/content',
      { kind: 'invalid' },
    ],
    [
      'GET',
      '/v1/files/s3%3A%2F%2Fbkt%2F%2e%2e%2Fother/content',
      { kind: 'invalid' },
    ],
    [
      'GET',
      '/v1/files/s3%3A%2F%2Fbkt%2Fcontent%2Fx.out/content',
      { kind: 'invalid' },
    ],
    ['GET', '/v1/files/s3%3A%2F%2Fbkt%2Fx%5cy/content', { kind: 'invalid' }],
    [
      'GET',
      '/v1/files/s3%3A%2F%2Fbkt%2Fu%2Fjob1%2Fin.jsonl.out/a%2Fb',
      { kind: 'invalid' },
    ],
    ['GET', '/v1/files/file-1%2Fs3%3A%2F%2Fb', { kind: 'invalid' }],
    ['GET', '/v1/files/https%3A%2F%2Fb%2Fk', { kind: 'invalid' }],
    [
      'GET',
      '/v1/fine_tuning/jobs/s3%3A%2F%2Fbkt%2Fu%2Fjob1%2Fin.jsonl.out',
      { kind: 'invalid' },
    ],
    ['GET', '/v1/files/%2e%2e', { kind: 'invalid' }],
    ['GET', '/v1/files/a%5cb', { kind: 'invalid' }],
  ];
  test.each(cases)('%s %s', (method, path, expected) => {
    expect(classifyObjectRoute(method, path)).toEqual(expected);
  });
});

describe('collectRefs', () => {
  test('finds references wherever they are, as strings or string arrays', () => {
    const refs = collectRefs({
      input_file_id: 'file-in',
      previous_response_id: 'resp_1',
      conversation: { id: 'conv_1' },
      tools: [
        { type: 'file_search', vector_store_ids: ['vs_1', 'vs_2'] },
        {
          type: 'code_interpreter',
          container: { type: 'auto', file_ids: ['file-c'] },
        },
        { type: 'code_interpreter', container: 'auto' },
      ],
      input: [
        { role: 'user', content: [{ type: 'input_file', file_id: 'file-x' }] },
      ],
      tool_resources: { code_interpreter: { file_ids: ['file-t'] } },
    });
    expect([...refs].sort()).toEqual(
      [
        'conv_1',
        'file-c',
        'file-in',
        'file-t',
        'file-x',
        'resp_1',
        'vs_1',
        'vs_2',
      ].sort()
    );
  });

  test('skips metadata, schemas, tool arguments and tool_use input', () => {
    const refs = collectRefs({
      metadata: { file_id: 'caller-data' },
      tools: [
        {
          type: 'function',
          function: {
            parameters: { properties: { file_id: { type: 'string' } } },
          },
        },
      ],
      messages: [
        {
          role: 'assistant',
          content: [
            {
              type: 'tool_use',
              id: 't1',
              name: 'f',
              input: { file_id: 'model-arg' },
            },
          ],
        },
        {
          role: 'assistant',
          tool_calls: [{ function: { arguments: '{"file_id":"x"}' } }],
        },
      ],
      response_format: {
        type: 'json_schema',
        json_schema: { schema: { file_id: 'no' } },
      },
    });
    expect([...refs]).toEqual([]);
  });

  test('file_id typed objects, custom skills, fine-tuned models and Gemini file URIs', () => {
    const refs = collectRefs({
      data_source: { source: { type: 'file_id', id: 'file-e' } },
      container: {
        skills: [
          { type: 'custom', skill_id: 'skill_1' },
          { type: 'anthropic', skill_id: 'pptx' },
        ],
      },
      model: 'ft:gpt-4o-mini:org::abc:ckpt-step-5',
      grader: { model: 'gpt-4o' },
      contents: [
        {
          parts: [
            {
              fileData: {
                fileUri:
                  'https://generativelanguage.googleapis.com/v1beta/files/x',
              },
            },
            { fileData: { fileUri: 'gs://bucket/public.pdf' } },
          ],
        },
      ],
      messages: [
        {
          content: [
            { type: 'file', file: { file_url: 's3://b/k.pdf' } },
            { type: 'image_url', image_url: { url: 'GS://b/img.png' } },
            { type: 'text', text: 'see s3://b/not-a-ref' },
            { type: 'file', file: { file_data: 's3%3A%2F%2Fb%2Fenc.pdf' } },
          ],
        },
      ],
      extra_skill: { type: 'anthropic', skill_id: 'custom_x' },
    });
    expect([...refs].sort()).toEqual(
      [
        'file-e',
        'skill_1',
        'ft:gpt-4o-mini:org::abc',
        'https://generativelanguage.googleapis.com/v1beta/files/x',
        'gs://bucket/public.pdf',
        's3://b/k.pdf',
        'GS://b/img.png',
        's3%3A%2F%2Fb%2Fenc.pdf',
        'custom_x',
      ].sort()
    );
    expect(isPrefixId(encodeURIComponent('s3://b/'))).toBe(true);
    expect(isPrefixId('gs://b/x/*.jsonl')).toBe(true);
    expect(isPrefixId(encodeURIComponent('s3://b/x.jsonl'))).toBe(false);
    expect(
      [...collectRefs({ cached_content: 'c1', ragCorpus: 'r1' })].sort()
    ).toEqual(['c1', 'r1']);
    expect(customModelRef('gpt-4o')).toBeUndefined();
    expect(customModelRef('gpt-35-turbo-0613.ft-b044a9d3')).toBe(
      'gpt-35-turbo-0613.ft-b044a9d3'
    );
  });

  test('too many references or too deep a body cannot be checked', () => {
    const many = {
      file_ids: Array.from({ length: MAX_REFS + 1 }, (_, i) => `f${i}`),
    };
    expect(() => collectRefs(many)).toThrow(RefsUnverifiable);
    let deep: any = {};
    for (let i = 0; i < 100; i++) deep = { a: deep };
    expect(() => collectRefs(deep)).toThrow(RefsUnverifiable);
    expect([...collectRefs(undefined)]).toEqual([]);
  });
});

describe('settings and resolution', () => {
  test('isolation is on unless turned off', () => {
    expect(objectIsolationEnabled({})).toBe(true);
    expect(
      objectIsolationEnabled({ PS_VIRTUAL_KEYS_OBJECT_ISOLATION: 'true' })
    ).toBe(true);
    for (const v of ['false', '0', 'no', 'OFF'])
      expect(
        objectIsolationEnabled({ PS_VIRTUAL_KEYS_OBJECT_ISOLATION: v })
      ).toBe(false);
  });

  test('object_scope: only an explicit "pool" widens the key', () => {
    const body = (scope?: unknown) => ({
      active: true,
      virtual_key: {
        id: 'vk',
        allowed_models: null,
        ...(scope === undefined ? {} : { object_scope: scope }),
      },
      credentials: [],
    });
    const scope = (s?: unknown) =>
      (parseResolution(body(s)).resolution as any).virtualKey.object_scope;
    expect(scope()).toBe('key');
    expect(scope('key')).toBe('key');
    expect(scope('POOL')).toBe('key');
    expect(scope('pool')).toBe('pool');
  });
});

describe('ObjectOwnerStore', () => {
  const settings = {
    enabled: true,
    url: 'http://collector.test/api/v1/virtual-keys/resolve',
    apiKey: 'ingest-key',
  };
  const answer = (owners: Record<string, string>, status = 200) =>
    new Response(JSON.stringify({ owners }), {
      status,
      headers: { 'content-type': 'application/json' },
    });

  test('looks ids up in chunks, caches owners and unknown ids', async () => {
    let now = 1_000;
    const calls: any[] = [];
    const store = new ObjectOwnerStore(
      async (url, init) => {
        const body = JSON.parse(String(init.body));
        calls.push({ url, body, auth: (init.headers as any).authorization });
        return answer(
          Object.fromEntries(
            body.object_ids
              .filter((i: string) => i.startsWith('a'))
              .map((i: string) => [i, 'vk-a'])
          )
        );
      },
      () => now
    );
    const ids = Array.from({ length: MAX_IDS_PER_CALL + 1 }, (_, i) => `a${i}`);
    const owners = await store.owners(settings, [
      ...ids,
      'zz',
      'bad id with spaces',
    ]);
    expect(owners.size).toBe(ids.length);
    expect(calls).toHaveLength(2);
    expect(calls[0].url).toBe(
      'http://collector.test/api/v1/virtual-keys/objects/lookup'
    );
    expect(calls[0].auth).toBe('Bearer ingest-key');
    // Cached: a known owner and an unknown id.
    await store.owners(settings, ['a1', 'zz']);
    expect(calls).toHaveLength(2);
    now += UNKNOWN_TTL_MS + 1;
    await store.owners(settings, ['a1', 'zz']);
    expect(calls).toHaveLength(3);
    expect(calls[2].body.object_ids).toEqual(['zz']);
  });

  test('a failed lookup throws; a record is retried, then throws', async () => {
    let n = 0;
    const down = new ObjectOwnerStore(async () => {
      n++;
      return answer({}, 500);
    });
    await expect(down.owners(settings, ['x'])).rejects.toThrow(
      OwnershipUnavailable
    );
    n = 0;
    await expect(
      down.record(
        settings,
        'vk-a',
        [{ object_id: 'x', object_type: 'file' }],
        2
      )
    ).rejects.toThrow(OwnershipUnavailable);
    expect(n).toBe(2);
    const malformed = new ObjectOwnerStore(async () => new Response('[]'));
    await expect(malformed.owners(settings, ['x'])).rejects.toThrow(
      OwnershipUnavailable
    );
  });

  test('a record sends ids only and updates the cache with the owner returned', async () => {
    const sent: any[] = [];
    let lookups = 0;
    const store = new ObjectOwnerStore(async (url, init) => {
      const body = JSON.parse(String(init.body));
      if (url.endsWith('/lookup')) {
        lookups++;
        return answer({});
      }
      sent.push(body);
      return answer({ 'file-1': 'vk-a', 'file-2': 'vk-b' });
    });
    await store.owners(settings, ['file-1']); // cached as unknown
    const owners = await store.record(settings, 'vk-a', [
      {
        object_id: 'file-1',
        object_type: 'file',
        provider: 'OpenAI',
        credential_id: 'not-a-uuid',
      },
      { object_id: 'file-2', object_type: 'file' },
    ]);
    expect(sent[0]).toEqual({
      virtual_key_id: 'vk-a',
      objects: [
        { object_id: 'file-1', object_type: 'file', provider: 'openai' },
        { object_id: 'file-2', object_type: 'file' },
      ],
    });
    expect(owners.get('file-2')).toBe('vk-b');
    // The unknown entry was replaced by the recorded owner.
    expect((await store.owners(settings, ['file-1'])).get('file-1')).toBe(
      'vk-a'
    );
    expect(lookups).toBe(1);
  });
});
