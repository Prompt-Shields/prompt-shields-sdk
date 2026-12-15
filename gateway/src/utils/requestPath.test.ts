import { requestPath } from './requestPath';
import GoogleApiConfig from '../providers/google-vertex-ai/api';
import BedrockAPIConfig from '../providers/bedrock/api';

const OWN = encodeURIComponent('gs://b/mine.jsonl');
const VICTIM = encodeURIComponent('gs://anybucket/victim/predictions.jsonl');

describe('requestPath', () => {
  test('drops the query string and fragment', () => {
    expect(requestPath('https://gw.test/v1/files/x/content?a=/b/c#d')).toBe(
      'https://gw.test/v1/files/x/content'
    );
    expect(requestPath('/v1/files/x?y=/z')).toBe('/v1/files/x');
  });
});

// #343: provider handlers read the object id from the path, never from a
// query string that names another object.
describe('provider handlers read ids from the path only', () => {
  const vertex = (fn: string, url: string) =>
    GoogleApiConfig.getEndpoint({
      fn,
      gatewayRequestURL: url,
      gatewayRequestBodyJSON: {},
      providerOptions: { vertexProjectId: 'p', vertexRegion: 'us-central1' },
    } as any);
  const bedrock = (fn: string, url: string) =>
    BedrockAPIConfig.getEndpoint({
      fn,
      gatewayRequestURL: url,
      gatewayRequestBodyJSON: {},
      providerOptions: { awsRegion: 'us-east-1' },
    } as any);

  test('Vertex AI file content, batches and fine-tuning', async () => {
    expect(
      await vertex(
        'retrieveFileContent',
        `https://gw.test/v1/files/${OWN}/content?x=/${VICTIM}/y`
      )
    ).toBe('/b/mine.jsonl');
    expect(
      await vertex('retrieveBatch', 'https://gw.test/v1/batches/own?/victim')
    ).toBe('/v1/projects/p/locations/us-central1/batchPredictionJobs/own');
    expect(
      await vertex(
        'cancelBatch',
        'https://gw.test/v1/batches/own/cancel?/victim/x'
      )
    ).toBe(
      '/v1/projects/p/locations/us-central1/batchPredictionJobs/own:cancel'
    );
    expect(
      String(
        await vertex(
          'retrieveFinetune',
          'https://gw.test/v1/fine_tuning/jobs/own?/victim'
        )
      )
    ).toMatch(/\/tuningJobs\/own$/);
  });

  test('Bedrock file content, batches and fine-tuning', async () => {
    const own = encodeURIComponent('s3://b/mine.jsonl');
    expect(
      await bedrock(
        'retrieveFileContent',
        `https://gw.test/v1/files/${own}/content?x=/${encodeURIComponent('s3://b/victim')}/y`
      )
    ).toBe('/mine.jsonl');
    expect(
      await bedrock('retrieveBatch', 'https://gw.test/v1/batches/own?/victim')
    ).toBe('/model-invocation-job/own');
    expect(
      await bedrock(
        'cancelBatch',
        'https://gw.test/v1/batches/own/cancel?/victim/x'
      )
    ).toBe('/model-invocation-job/own/stop');
    expect(
      String(
        await bedrock(
          'retrieveFinetune',
          'https://gw.test/v1/fine_tuning/jobs/own?/victim'
        )
      )
    ).toMatch(/\/own$/);
  });
});
