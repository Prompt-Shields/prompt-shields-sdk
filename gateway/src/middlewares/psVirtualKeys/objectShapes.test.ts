import { collectRefs } from './objects';
import {
  ambiguousQuery,
  publisherModel,
  vertexOpenApiPath,
  vertexProjectsPath,
  encodedStorageFileId,
  pinnedBedrockBatchOutputs,
  vertexModelCall,
} from './objectShapes';

const enc = encodeURIComponent;
const ARN =
  'arn:aws:bedrock:us-east-1:123456789012:model-invocation-job/ab12cd34ef56';
const UUID = '0b6a3c1e-5f0d-4a8e-9c47-2d1f3e4a5b6c';

const batch = (over: Record<string, unknown> = {}) => ({
  id: enc(ARN),
  object: 'batch',
  input_file_id: enc('s3://bkt/in-1.jsonl'),
  output_file_id: enc(`s3://bkt/${UUID}/`),
  ...over,
});

describe('pinnedBedrockBatchOutputs', () => {
  test('names the exact output files under the pinned per-job folder', () => {
    expect(pinnedBedrockBatchOutputs(batch())).toEqual([
      enc(`s3://bkt/${UUID}/ab12cd34ef56/in-1.jsonl.out`),
      enc(`s3://bkt/${UUID}/ab12cd34ef56/manifest.json.out`),
    ]);
    // Input in a folder: the pinned folder is under it.
    expect(
      pinnedBedrockBatchOutputs(
        batch({
          input_file_id: enc('s3://bkt/team/in.jsonl'),
          output_file_id: enc(`s3://bkt/team/${UUID}/`),
        })
      )
    ).toEqual([
      enc(`s3://bkt/team/${UUID}/ab12cd34ef56/in.jsonl.out`),
      enc(`s3://bkt/team/${UUID}/ab12cd34ef56/manifest.json.out`),
    ]);
  });

  test.each([
    // A shared folder (the input's own, Bedrock's default) or the bucket.
    ['shared folder', { output_file_id: enc('s3://bkt/') }],
    ['another folder', { output_file_id: enc(`s3://other/${UUID}/`) }],
    ['not a uuid', { output_file_id: enc('s3://bkt/shared-out/') }],
    ['nested', { output_file_id: enc(`s3://bkt/x/${UUID}/`) }],
    ['deeper', { output_file_id: enc(`s3://bkt/${UUID}/x/`) }],
    [
      'upper-case uuid',
      { output_file_id: enc(`s3://bkt/${UUID.toUpperCase()}/`) },
    ],
    ['not a folder', { output_file_id: enc(`s3://bkt/${UUID}`) }],
    ['wildcard input', { input_file_id: enc('s3://bkt/*.jsonl') }],
    ['folder input', { input_file_id: enc('s3://bkt/') }],
    ['gs input', { input_file_id: enc('gs://bkt/in.jsonl') }],
    ['not an ARN', { id: 'batch_1' }],
    ['other ARN', { id: enc('arn:aws:bedrock:us-east-1:1:custom-model/x') }],
    ['job id with a slash', { id: enc(`${ARN}/x`) }],
    [
      'job id with dots',
      { id: enc('arn:aws:bedrock:r:1:model-invocation-job/..') },
    ],
    ['no output', { output_file_id: undefined }],
    ['bad encoding', { output_file_id: '%E0%A4%A' }],
  ])('nothing for %s', (_, over) => {
    expect(pinnedBedrockBatchOutputs(batch(over))).toEqual([]);
  });

  test('nothing for a non-object', () => {
    expect(pinnedBedrockBatchOutputs(undefined)).toEqual([]);
    expect(pinnedBedrockBatchOutputs('x')).toEqual([]);
  });
});

describe('encodedStorageFileId', () => {
  test.each([
    [enc('s3://bkt/k.jsonl'), true],
    [enc('gs://bkt/a/b.jsonl'), true],
    ['S3%3a%2f%2fbkt%2Fk', true],
    [enc('s3://bkt/content/k'), false],
    [enc('s3://bkt/a/CONTENT'), false],
    ['s3%3A%2F%2Fbkt%2F%2e%2e%2Fk', false],
    ['s3%3A%2F%2Fbkt%2Fa%5cb', false],
    ['s3%3A%2F%2F%2Fk', false],
    [enc('https://bkt/k'), false],
    ['file-1%2Fx', false],
    ['s3%3A%2F%2Fbkt%2F%E0%A4%A', false],
  ])('%s -> %s', (id, ok) => {
    expect(encodedStorageFileId(id)).toBe(ok);
  });
});

describe('vertexModelCall', () => {
  const split = (p: string) => p.toLowerCase().split('/');
  test('only POST', () => {
    const p = split('projects/p/locations/l/publishers/a/models/c:rawPredict');
    expect(vertexModelCall('POST', p)).toBe(true);
    expect(vertexModelCall('GET', p)).toBe(false);
    expect(vertexModelCall('DELETE', p)).toBe(false);
  });
  test('empty segments are not a project, location or publisher', () => {
    for (const p of [
      [
        'projects',
        '',
        'locations',
        'l',
        'publishers',
        'a',
        'models',
        'c:predict',
      ],
      [
        'projects',
        'p',
        'locations',
        '',
        'publishers',
        'a',
        'models',
        'c:predict',
      ],
      [
        'projects',
        'p',
        'locations',
        'l',
        'publishers',
        '',
        'models',
        'c:predict',
      ],
    ])
      expect(vertexModelCall('POST', p)).toBe(false);
  });
});

describe('ambiguousQuery', () => {
  test.each([
    ['/v1/files/x', false],
    ['/v1/files?limit=10&after=file-1&order=desc', false],
    ['/v1/files/x/content?x=/y', true],
    ['/v1/files/x?x=%2Fy', true],
    ['/v1/files/x?x=%2fy', true],
    ['/v1/files/x?x=\\y', true],
    ['/v1/files/x?x=%5Cy', true],
    ['/v1/files/x#/y', false],
  ])('%s -> %s', (url, out) => {
    expect(ambiguousQuery(`https://gw.test${url}`)).toBe(out);
  });
});

describe('Vertex AI bodies', () => {
  test('publisherModel', () => {
    for (const m of [
      'google/gemini-2.5-flash',
      'meta/llama-4-maverick-17b-128e-instruct-maas',
      'anthropic/claude-sonnet@1',
      'deepseek-ai/deepseek-r1-0528-maas',
      'qwen/qwen3-coder-480b-a35b-instruct-maas',
      'openai/gpt-oss-120b-maas',
    ])
      expect(publisherModel(m)).toBe(true);
    for (const m of [
      'projects/p/locations/l/endpoints/1',
      'endpoints/1',
      'publishers/google',
      'models/123',
      'models/tuned-abc',
      'tunedmodels/x',
      'acme/my-model',
      'gemini-2.5-flash',
      'google/a/b',
      'google/',
      '/x',
      'Google/x',
      undefined,
      1,
    ])
      expect(publisherModel(m)).toBe(false);
  });

  test('paths', () => {
    const P = '/v1/proxy/v1/projects/p/locations/l';
    expect(vertexOpenApiPath(`${P}/endpoints/openapi/chat/completions`)).toBe(
      true
    );
    expect(vertexOpenApiPath(`${P}/endpoints/OpenAPI/Chat/Completions`)).toBe(
      true
    );
    expect(vertexOpenApiPath('/v1/chat/completions')).toBe(false);
    expect(vertexOpenApiPath(`${P}/endpoints/1/chat/completions`)).toBe(false);
    expect(vertexProjectsPath(`${P}/publishers/g/models/m:predict`)).toBe(true);
    expect(vertexProjectsPath('/v1/embeddings')).toBe(false);
  });

  test('storage URIs under parameters count only for Vertex AI calls', () => {
    const body = {
      parameters: { storageUri: 'gs://b/out/', nested: ['s3://b/k'] },
      tools: [{ function: { parameters: { description: 'gs://b/x' } } }],
    };
    expect([...collectRefs(body)]).toEqual([]);
    expect([...collectRefs(body, undefined, true)].sort()).toEqual(
      ['gs://b/out/', 'gs://b/x', 's3://b/k'].sort()
    );
  });
});
