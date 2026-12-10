/**
 * Opt-in exact input counts for Claude on Vertex AI and Bedrock (#388/#389),
 * through the whole gateway app and offline: with
 * PS_ANTHROPIC_COUNT_TOKENS=true, a streamed Claude call on Vertex AI
 * (`:streamRawPredict`) or Bedrock (`invoke-with-response-stream`,
 * `converse-stream`) whose input count had to be estimated is counted by the
 * platform's token-counting API (`count-tokens:rawPredict`, `CountTokens`)
 * after the client's stream ended, on the same host and region as the call
 * and with the call's credentials.
 *
 * Fixture shared with the SDK (`recorded: false`, built from documented
 * shapes): schemas/stream-usage/count-tokens/claude-platforms.json.
 */
jest.mock('jose', () => ({}));

import { readFileSync } from 'fs';
import { join } from 'path';
import {
  awsEventStream,
  json,
  post,
  resetHarness,
  sse,
  telemetryEvent,
  upstream,
  upstreamCalls,
} from './harness';
import app from '../../index';
import {
  bedrockFoundationModel,
  countInputTokens,
  COUNT_TARGET_KEY,
  countTargetOf,
  recordCountTarget,
  withExactInputCount,
} from '../../middlewares/psCountTokens';

const FIXTURE = JSON.parse(
  readFileSync(
    join(
      __dirname,
      '../../../../schemas/stream-usage/count-tokens/claude-platforms.json'
    ),
    'utf8'
  )
);
const VERTEX = FIXTURE.vertex;
const BEDROCK = FIXTURE.bedrock;
const COUNTED = VERTEX.count_tokens_response.input_tokens;

const pathOf = (url: string) => decodeURIComponent(new URL(url).pathname);
const hostOf = (url: string) => new URL(url).host;
const countCalls = (platform: any) =>
  upstreamCalls.filter((c) => pathOf(c.url) === platform.count_tokens_path);

const request = (model: string) => ({
  model,
  max_tokens: FIXTURE.max_tokens,
  stream: true,
  system: FIXTURE.system,
  messages: FIXTURE.messages,
});

const vertexHeaders = {
  'x-portkey-config': JSON.stringify({
    provider: 'vertex-ai',
    api_key: 'ya29.regression-token',
    vertex_project_id: VERTEX.project_id,
    vertex_region: VERTEX.region,
  }),
};
const bedrockConfig = {
  provider: 'bedrock',
  aws_access_key_id: 'AKIAREGRESSIONTEST',
  aws_secret_access_key: 'regression-secret',
  aws_session_token: 'regression-session',
  aws_region: BEDROCK.aws_region,
};
const bedrockHeaders = { 'x-portkey-config': JSON.stringify(bedrockConfig) };

const vertexSse = VERTEX.sse
  .map((e: any) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`)
  .join('');
const bedrockStream = () =>
  awsEventStream(
    BEDROCK.eventstream.map((e: any) => ({
      bytes: Buffer.from(JSON.stringify(e)).toString('base64'),
    }))
  );

function serveVertex(count: () => Response | Promise<Response>) {
  upstream(/count-tokens:rawPredict$/, count);
  upstream(/:streamRawPredict$/, () => sse(vertexSse));
}

function serveBedrock(count: () => Response | Promise<Response>) {
  upstream(/\/count-tokens$/, count);
  upstream(/\/invoke-with-response-stream$/, () => bedrockStream());
}

/** Counting on, for the cloud platforms too (they are a separate opt-in). */
function on() {
  process.env.PS_ANTHROPIC_COUNT_TOKENS = 'true';
  process.env.PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS =
    'anthropic,vertex-ai,bedrock';
}

beforeEach(() => {
  resetHarness();
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES;
});

afterAll(() => {
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES;
});

describe('Claude on Vertex AI (opt-in)', () => {
  test('counted with count-tokens:rawPredict on the same host, same token', async () => {
    on();
    serveVertex(() => json(VERTEX.count_tokens_response));
    const res = await post(
      app,
      '/v1/messages',
      request(`anthropic.${VERTEX.model}`),
      vertexHeaders
    );
    expect(await res.text()).toBe(vertexSse);
    const ev = await telemetryEvent();
    expect(ev).toMatchObject({
      tokens_in: VERTEX.expect.tokens_in,
      tokens_out: VERTEX.expect.tokens_out,
      usage_source: 'counted',
    });
    const [stream] = upstreamCalls;
    expect(pathOf(stream.url)).toBe(VERTEX.stream_path);
    const [call] = countCalls(VERTEX);
    expect(hostOf(call.url)).toBe(VERTEX.host);
    expect(hostOf(stream.url)).toBe(VERTEX.host);
    expect(call.headers.authorization).toBe('Bearer ya29.regression-token');
    expect(call.body).toMatchObject(VERTEX.count_tokens_request);
    expect(upstreamCalls.indexOf(call)).toBe(upstreamCalls.length - 1);
  });

  test('off by default, and a failed count keeps the estimate', async () => {
    serveVertex(() => json(VERTEX.count_tokens_response));
    let res = await post(
      app,
      '/v1/messages',
      request(`anthropic.${VERTEX.model}`),
      vertexHeaders
    );
    expect(await res.text()).toBe(vertexSse);
    expect((await telemetryEvent()).usage_source).toBe('estimated');
    expect(countCalls(VERTEX)).toHaveLength(0);

    resetHarness();
    on();
    serveVertex(() => json({ error: { code: 403 } }, 403));
    res = await post(
      app,
      '/v1/messages',
      request(`anthropic.${VERTEX.model}`),
      vertexHeaders
    );
    expect(await res.text()).toBe(vertexSse);
    const ev = await telemetryEvent();
    expect(ev.usage_source).toBe('estimated');
    expect(ev.tokens_in).not.toBe(COUNTED);
    expect(countCalls(VERTEX)).toHaveLength(1);
  });
});

describe('Claude on Bedrock (opt-in)', () => {
  test('counted with CountTokens on the same region, SigV4 with the call credentials', async () => {
    on();
    serveBedrock(() => json(BEDROCK.count_tokens_response));
    const res = await post(
      app,
      '/v1/messages',
      request(BEDROCK.model),
      bedrockHeaders
    );
    await res.text();
    const ev = await telemetryEvent();
    expect(ev).toMatchObject({
      tokens_in: BEDROCK.expect.tokens_in,
      tokens_out: BEDROCK.expect.tokens_out,
      usage_source: 'counted',
    });
    const [stream] = upstreamCalls;
    expect(pathOf(stream.url)).toBe(BEDROCK.stream_path);
    const [call] = countCalls(BEDROCK);
    expect(hostOf(call.url)).toBe(BEDROCK.host);
    expect(hostOf(stream.url)).toBe(BEDROCK.host);
    // The exact InvokeModel body the call sent.
    const sent = Buffer.from(call.body.input.invokeModel.body, 'base64');
    expect(JSON.parse(sent.toString())).toMatchObject(
      BEDROCK.count_tokens_invoke_body
    );
    expect(sent.toString()).toBe(
      typeof stream.body === 'string'
        ? stream.body
        : JSON.stringify(stream.body)
    );
    const scope = `/${BEDROCK.aws_region}/bedrock/aws4_request`;
    for (const c of [stream, call]) {
      expect(c.headers.authorization).toContain(
        'AWS4-HMAC-SHA256 Credential=AKIAREGRESSIONTEST/'
      );
      expect(c.headers.authorization).toContain(scope);
      expect(c.headers['x-amz-security-token']).toBe('regression-session');
    }
    expect(upstreamCalls.indexOf(call)).toBe(upstreamCalls.length - 1);
  });

  test('a converse-stream Claude call is counted with input.converse', async () => {
    on();
    upstream(/\/count-tokens$/, () => json(BEDROCK.count_tokens_response));
    upstream(/\/converse-stream$/, () =>
      awsEventStream([
        { role: 'assistant' },
        { contentBlockIndex: 0, delta: { text: 'Paris.' } },
        { contentBlockIndex: 0 },
        { stopReason: 'end_turn' },
      ])
    );
    const res = await post(
      app,
      '/v1/chat/completions',
      {
        model: BEDROCK.model,
        stream: true,
        messages: [
          { role: 'system', content: FIXTURE.system },
          ...FIXTURE.messages,
        ],
      },
      bedrockHeaders
    );
    await res.text();
    const ev = await telemetryEvent();
    expect(ev.tokens_in).toBe(COUNTED);
    const [call] = countCalls(BEDROCK);
    expect(hostOf(call.url)).toBe(BEDROCK.host);
    expect(Object.keys(call.body.input)).toEqual(['converse']);
    expect(call.body.input.converse.messages).toHaveLength(1);
    expect(JSON.stringify(call.body.input.converse.system)).toContain(
      FIXTURE.system
    );
  });

  test('a count that times out keeps the estimate', async () => {
    on();
    process.env.PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS = '50';
    serveBedrock(() => new Promise<Response>(() => undefined));
    const res = await post(
      app,
      '/v1/messages',
      request(BEDROCK.model),
      bedrockHeaders
    );
    await res.text();
    const ev = await telemetryEvent();
    expect(ev.usage_source).toBe('estimated');
    expect(ev.tokens_in).not.toBe(COUNTED);
  });
});

describe('opt-in, size cap, stale and lazy targets', () => {
  test('PS_ANTHROPIC_COUNT_TOKENS alone counts Anthropic only, not Vertex AI or Bedrock', async () => {
    process.env.PS_ANTHROPIC_COUNT_TOKENS = 'true';
    serveVertex(() => json(VERTEX.count_tokens_response));
    let res = await post(
      app,
      '/v1/messages',
      request(`anthropic.${VERTEX.model}`),
      vertexHeaders
    );
    await res.text();
    expect((await telemetryEvent()).usage_source).toBe('estimated');
    expect(countCalls(VERTEX)).toHaveLength(0);

    resetHarness();
    serveBedrock(() => json(BEDROCK.count_tokens_response));
    res = await post(
      app,
      '/v1/messages',
      request(BEDROCK.model),
      bedrockHeaders
    );
    await res.text();
    expect((await telemetryEvent()).usage_source).toBe('estimated');
    expect(countCalls(BEDROCK)).toHaveLength(0);
  });

  test('a provider list without bedrock leaves Bedrock uncounted', async () => {
    on();
    process.env.PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS = 'anthropic, Vertex-AI';
    serveBedrock(() => json(BEDROCK.count_tokens_response));
    const res = await post(
      app,
      '/v1/messages',
      request(BEDROCK.model),
      bedrockHeaders
    );
    await res.text();
    expect((await telemetryEvent()).usage_source).toBe('estimated');
    expect(countCalls(BEDROCK)).toHaveLength(0);
  });

  test('a body over PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES is not counted', async () => {
    on();
    process.env.PS_ANTHROPIC_COUNT_TOKENS_MAX_BODY_BYTES = '64';
    serveVertex(() => json(VERTEX.count_tokens_response));
    const res = await post(
      app,
      '/v1/messages',
      request(`anthropic.${VERTEX.model}`),
      vertexHeaders
    );
    expect(await res.text()).toBe(vertexSse);
    expect((await telemetryEvent()).usage_source).toBe('estimated');
    expect(countCalls(VERTEX)).toHaveLength(0);
  });

  const ctx = () => {
    const store = new Map<string, unknown>();
    return {
      store,
      set: (k: string, v: unknown) => store.set(k, v),
      get: (k: string) => store.get(k),
    };
  };
  const ENV_ON = {
    PS_ANTHROPIC_COUNT_TOKENS: 'true',
    PS_ANTHROPIC_COUNT_TOKENS_PROVIDERS: 'vertex-ai,bedrock',
  };
  const BEDROCK_URL = `https://${BEDROCK.host}/model/${encodeURIComponent(BEDROCK.model)}/invoke-with-response-stream`;
  const BEDROCK_OPTIONS = {
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(BEDROCK.count_tokens_invoke_body),
  };
  const PROVIDER = {
    awsRegion: BEDROCK.aws_region,
    awsAccessKeyId: 'AKIA1',
    awsSecretAccessKey: 's',
    awsSessionToken: 't',
  };

  test('a stale target is cleared when the next call is not counted', () => {
    const c = ctx();
    recordCountTarget(
      c,
      ENV_ON,
      'bedrock',
      undefined,
      BEDROCK_URL,
      BEDROCK_OPTIONS,
      PROVIDER
    );
    expect(c.get(COUNT_TARGET_KEY)).toBeDefined();
    recordCountTarget(
      c,
      ENV_ON,
      'openai',
      undefined,
      'https://api.openai.com/v1/chat/completions',
      BEDROCK_OPTIONS
    );
    expect(c.get(COUNT_TARGET_KEY)).toBeUndefined();
    recordCountTarget(
      c,
      ENV_ON,
      'bedrock',
      undefined,
      BEDROCK_URL,
      BEDROCK_OPTIONS,
      PROVIDER
    );
    recordCountTarget(
      c,
      {},
      'bedrock',
      undefined,
      BEDROCK_URL,
      BEDROCK_OPTIONS,
      PROVIDER
    );
    expect(c.get(COUNT_TARGET_KEY)).toBeUndefined();
  });

  test('the record holds references only; the body is built and signed lazily', async () => {
    const c = ctx();
    recordCountTarget(
      c,
      ENV_ON,
      'bedrock',
      undefined,
      BEDROCK_URL,
      BEDROCK_OPTIONS,
      PROVIDER
    );
    const pending: any = c.get(COUNT_TARGET_KEY);
    expect(pending.body).toBe(BEDROCK_OPTIONS.body);
    expect(JSON.stringify(pending)).not.toContain('invokeModel');
    expect(pending.aws).toBeUndefined();

    // Provider usage: nothing is built or sent, and the record is dropped.
    const fetchImpl = jest.fn();
    await withExactInputCount(
      c,
      ENV_ON,
      { inputEstimated: false } as any,
      fetchImpl as any
    );
    expect(fetchImpl).not.toHaveBeenCalled();
    expect(c.get(COUNT_TARGET_KEY)).toBeUndefined();

    // Estimated: built, signed and sent once, then dropped.
    recordCountTarget(
      c,
      ENV_ON,
      'bedrock',
      undefined,
      BEDROCK_URL,
      BEDROCK_OPTIONS,
      PROVIDER
    );
    fetchImpl.mockResolvedValue(json(BEDROCK.count_tokens_response));
    const summary: any = { inputEstimated: true, tokens_in: 3 };
    await withExactInputCount(c, ENV_ON, summary, fetchImpl as any);
    expect(summary.tokens_in).toBe(COUNTED);
    expect(c.get(COUNT_TARGET_KEY)).toBeUndefined();
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe(
      `https://${BEDROCK.host}/model/${encodeURIComponent(BEDROCK.foundation_model)}/count-tokens`
    );
    expect(init.headers.authorization).toContain('AWS4-HMAC-SHA256');
    expect(init.redirect).toBe('error');
  });

  test('the count refuses redirects', async () => {
    const fetchImpl = jest.fn().mockResolvedValue(json({ input_tokens: 5 }));
    const n = await countInputTokens(
      {
        url: `https://${VERTEX.host}${VERTEX.count_tokens_path}`,
        headers: { authorization: 'Bearer t' },
        body: {},
      },
      1000,
      fetchImpl as any
    );
    expect(n).toBe(5);
    expect(fetchImpl.mock.calls[0][1].redirect).toBe('error');
    // A fetch that refuses the redirect rejects: the estimate stands.
    const refused = jest.fn().mockRejectedValue(new TypeError('redirect'));
    expect(
      await countInputTokens(
        {
          url: 'https://api.anthropic.com/v1/messages/count_tokens',
          headers: {},
          body: {},
        },
        1000,
        refused as any
      )
    ).toBeUndefined();
  });
});

describe('countTargetOf (platforms)', () => {
  const vertexUrl = `https://${VERTEX.host}${VERTEX.stream_path}`;
  const vertexOptions = {
    headers: {
      Authorization: 'Bearer ya29.t',
      'anthropic-beta': 'b1',
      'x-portkey-trace-id': 'not copied',
    },
    body: JSON.stringify({
      anthropic_version: 'vertex-2023-10-16',
      stream: true,
      max_tokens: 64,
      system: FIXTURE.system,
      messages: FIXTURE.messages,
    }),
  };

  test('Vertex: same project, location and host; token and beta copied', () => {
    expect(
      countTargetOf('vertex-ai', undefined, vertexUrl, vertexOptions)
    ).toEqual({
      url: `https://${VERTEX.host}${VERTEX.count_tokens_path}`,
      headers: {
        'content-type': 'application/json',
        authorization: 'Bearer ya29.t',
        'anthropic-beta': 'b1',
      },
      body: {
        ...VERTEX.count_tokens_request,
        anthropic_version: 'vertex-2023-10-16',
      },
    });
    // Global endpoint.
    const global = vertexUrl
      .replace(VERTEX.host, 'aiplatform.googleapis.com')
      .replace('locations/us-east5', 'locations/global');
    expect(
      countTargetOf('vertex-ai', undefined, global, vertexOptions)?.url
    ).toBe(
      'https://aiplatform.googleapis.com/v1/projects/ps-test-project/locations/global/publishers/anthropic/models/count-tokens:rawPredict'
    );
  });

  test('Vertex: not for a host/location mismatch, other hosts, Gemini, a custom host or no token', () => {
    const cases = [
      vertexUrl.replace('locations/us-east5', 'locations/europe-west1'),
      vertexUrl.replace('aiplatform.googleapis.com', 'aiplatform.evil.test'),
      vertexUrl.replace('https://', 'http://'),
      vertexUrl.replace(VERTEX.host, `${VERTEX.host}:8443`),
      vertexUrl.replace('publishers/anthropic', 'publishers/google'),
      vertexUrl.replace(':streamRawPredict', ':rawPredict'),
    ];
    for (const url of cases)
      expect(
        countTargetOf('vertex-ai', undefined, url, vertexOptions)
      ).toBeUndefined();
    expect(
      countTargetOf('vertex-ai', 'https://proxy.test', vertexUrl, vertexOptions)
    ).toBeUndefined();
    expect(
      countTargetOf('vertex-ai', undefined, vertexUrl, {
        ...vertexOptions,
        headers: {},
      })
    ).toBeUndefined();
    expect(
      countTargetOf('google', undefined, vertexUrl, vertexOptions)
    ).toBeUndefined();
  });

  const bedrockUrl = `https://${BEDROCK.host}/model/${encodeURIComponent(BEDROCK.model)}/invoke-with-response-stream`;
  const bedrockBody = JSON.stringify(BEDROCK.count_tokens_invoke_body);
  const creds = {
    awsRegion: BEDROCK.aws_region,
    awsAccessKeyId: 'AKIA1',
    awsSecretAccessKey: 's',
    awsSessionToken: 't',
  };

  test('Bedrock: foundation model on the same host, signed for the same region', () => {
    const target = countTargetOf(
      'bedrock',
      undefined,
      bedrockUrl,
      { headers: { authorization: 'AWS4-HMAC-SHA256 old' }, body: bedrockBody },
      creds
    );
    expect(target).toEqual({
      url: `https://${BEDROCK.host}/model/${encodeURIComponent(BEDROCK.foundation_model)}/count-tokens`,
      headers: { 'content-type': 'application/json' },
      body: {
        input: {
          invokeModel: { body: Buffer.from(bedrockBody).toString('base64') },
        },
      },
      field: 'inputTokens',
      aws: {
        region: BEDROCK.aws_region,
        accessKeyId: 'AKIA1',
        secretAccessKey: 's',
        sessionToken: 't',
      },
    });
  });

  test('Bedrock API key: the call bearer is reused, nothing else', () => {
    const target = countTargetOf(
      'bedrock',
      undefined,
      bedrockUrl,
      { headers: { Authorization: 'Bearer bk' }, body: bedrockBody },
      { awsAuthType: 'apiKey', awsRegion: BEDROCK.aws_region }
    );
    expect(target?.headers).toEqual({
      'content-type': 'application/json',
      authorization: 'Bearer bk',
    });
    expect(target?.aws).toBeUndefined();
  });

  test('Bedrock: not for another region, a non-AWS host, a custom host, a non-Claude model or missing credentials', () => {
    const opts = { headers: {}, body: bedrockBody };
    expect(
      countTargetOf('bedrock', undefined, bedrockUrl, opts, {
        ...creds,
        awsRegion: 'us-east-1',
      })
    ).toBeUndefined();
    expect(
      countTargetOf(
        'bedrock',
        undefined,
        bedrockUrl.replace('amazonaws.com', 'amazonaws.com.evil.test'),
        opts,
        creds
      )
    ).toBeUndefined();
    expect(
      countTargetOf('bedrock', 'https://proxy.test', bedrockUrl, opts, creds)
    ).toBeUndefined();
    expect(
      countTargetOf(
        'bedrock',
        undefined,
        bedrockUrl.replace(
          encodeURIComponent(BEDROCK.model),
          'meta.llama3-70b-instruct-v1%3A0'
        ),
        opts,
        creds
      )
    ).toBeUndefined();
    expect(
      countTargetOf('bedrock', undefined, bedrockUrl, opts, {
        awsRegion: BEDROCK.aws_region,
      })
    ).toBeUndefined();
    expect(
      countTargetOf('bedrock', undefined, bedrockUrl, opts, undefined)
    ).toBeUndefined();
  });

  test('bedrockFoundationModel', () => {
    expect(
      bedrockFoundationModel('global.anthropic.claude-sonnet-4-5-20250929-v1:0')
    ).toBe('anthropic.claude-sonnet-4-5-20250929-v1:0');
    expect(
      bedrockFoundationModel(
        'arn:aws:bedrock:eu-west-1:123456789012:inference-profile/eu.anthropic.claude-sonnet-4-20250514-v1:0'
      )
    ).toBe('anthropic.claude-sonnet-4-20250514-v1:0');
    const app =
      'arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/a1b2';
    expect(bedrockFoundationModel(app)).toBeUndefined();
    expect(
      bedrockFoundationModel(app, 'anthropic.claude-3-haiku-20240307-v1:0')
    ).toBe('anthropic.claude-3-haiku-20240307-v1:0');
    expect(bedrockFoundationModel('anthropic.claude/../x')).toBeUndefined();
    expect(bedrockFoundationModel('amazon.nova-pro-v1:0')).toBeUndefined();
  });

  test('a signed count refuses a URL outside the AWS domain', async () => {
    const fetchImpl = jest.fn();
    const n = await countInputTokens(
      {
        url: 'https://evil.test/model/x/count-tokens',
        headers: {},
        body: {},
        field: 'inputTokens',
        aws: { region: 'eu-west-1', accessKeyId: 'a', secretAccessKey: 's' },
      },
      1000,
      fetchImpl as any
    );
    expect(n).toBeUndefined();
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});
