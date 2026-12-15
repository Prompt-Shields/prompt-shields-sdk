import {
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
