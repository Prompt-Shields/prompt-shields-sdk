/**
 * Opt-in exact input counts for Claude streams that end without usage
 * (#389), through the whole gateway app and offline: with
 * PS_ANTHROPIC_COUNT_TOKENS=true, a streamed Anthropic call whose input
 * count had to be estimated is counted by Anthropic's token-counting
 * endpoint after the client's stream ended, and marked
 * `usage_source: "counted"` (or still `estimated` when the output is an
 * estimate). The client's stream is byte-identical either way.
 *
 * Fixture shared with the SDK: schemas/stream-usage/count-tokens/anthropic.json.
 */
jest.mock('jose', () => ({}));

import { readFileSync } from 'fs';
import { join } from 'path';
import {
  json,
  otelSpans,
  post,
  resetHarness,
  spanAttrs,
  sse,
  telemetryEvent,
  until,
  upstream,
  upstreamCalls,
} from './harness';
import app from '../../index';
import { countTargetOf } from '../../middlewares/psCountTokens';

const FIXTURE = JSON.parse(
  readFileSync(
    join(
      __dirname,
      '../../../../schemas/stream-usage/count-tokens/anthropic.json'
    ),
    'utf8'
  )
);
const CASE = Object.fromEntries(
  FIXTURE.cases.map((c: any) => [c.name, c])
) as Record<string, any>;
const COUNTED = FIXTURE.count_tokens_response.input_tokens;

const HEADERS = {
  'x-portkey-provider': 'anthropic',
  'x-api-key': 'sk-ant-regression',
};
const STREAM_URL = /api\.anthropic\.com\/v1\/messages$/;
const COUNT_URL = /api\.anthropic\.com\/v1\/messages\/count_tokens$/;

const countCalls = () =>
  upstreamCalls.filter((c) => c.url.endsWith('/v1/messages/count_tokens'));

function serve(stream: string, count: () => Response | Promise<Response>) {
  upstream(COUNT_URL, count);
  upstream(STREAM_URL, () => sse(stream));
}

beforeEach(() => {
  resetHarness();
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS;
});

afterAll(() => {
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS;
  delete process.env.PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS;
});

describe('Anthropic token counting (opt-in)', () => {
  test('message_start without usage: input counted, usage_source counted', async () => {
    process.env.PS_ANTHROPIC_COUNT_TOKENS = 'true';
    const c = CASE.message_start_without_usage;
    serve(c.stream, () => json(FIXTURE.count_tokens_response));
    const res = await post(app, '/v1/messages', FIXTURE.request, HEADERS);
    expect(await res.text()).toBe(c.stream);
    const ev = await telemetryEvent();
    expect(ev).toMatchObject(c.expect);
    const [call] = countCalls();
    expect(call.body).toEqual(FIXTURE.count_tokens_request);
    expect(call.headers['x-api-key']).toBe('sk-ant-regression');
    expect(call.headers['anthropic-version']).toBeTruthy();
    // After the client's stream.
    expect(upstreamCalls.indexOf(call)).toBe(upstreamCalls.length - 1);
    await until(() => otelSpans().length > 0, 'span');
    expect(spanAttrs(otelSpans()[0])['ps.usage_source']).toBe('counted');
  });

  test('error before message_start: input counted, output still estimated', async () => {
    process.env.PS_ANTHROPIC_COUNT_TOKENS = 'true';
    const c = CASE.error_before_message_start;
    serve(c.stream, () => json(FIXTURE.count_tokens_response));
    const res = await post(app, '/v1/messages', FIXTURE.request, HEADERS);
    expect(await res.text()).toBe(c.stream);
    expect(await telemetryEvent()).toMatchObject(c.expect);
    expect(countCalls()).toHaveLength(1);
  });

  test('off by default: no count, the estimate stands, same bytes', async () => {
    const c = CASE.message_start_without_usage;
    serve(c.stream, () => json(FIXTURE.count_tokens_response));
    const res = await post(app, '/v1/messages', FIXTURE.request, HEADERS);
    expect(await res.text()).toBe(c.stream);
    const ev = await telemetryEvent();
    expect(ev.usage_source).toBe('estimated');
    expect(countCalls()).toHaveLength(0);
  });

  test('a failed count keeps the estimate and is not retried', async () => {
    process.env.PS_ANTHROPIC_COUNT_TOKENS = 'true';
    const c = CASE.message_start_without_usage;
    serve(c.stream, () =>
      json({ type: 'error', error: { type: 'api_error', message: 'x' } }, 500)
    );
    const res = await post(app, '/v1/messages', FIXTURE.request, HEADERS);
    expect(await res.text()).toBe(c.stream);
    const ev = await telemetryEvent();
    expect(ev.usage_source).toBe('estimated');
    expect(ev.tokens_in).not.toBe(COUNTED);
    expect(countCalls()).toHaveLength(1);
  });

  test('a count that times out keeps the estimate', async () => {
    process.env.PS_ANTHROPIC_COUNT_TOKENS = 'true';
    process.env.PS_ANTHROPIC_COUNT_TOKENS_TIMEOUT_MS = '50';
    const c = CASE.message_start_without_usage;
    serve(c.stream, () => new Promise<Response>(() => undefined));
    const res = await post(app, '/v1/messages', FIXTURE.request, HEADERS);
    expect(await res.text()).toBe(c.stream);
    const ev = await telemetryEvent();
    expect(ev.usage_source).toBe('estimated');
    expect(ev.tokens_in).not.toBe(COUNTED);
  });

  test('provider usage is not recounted', async () => {
    process.env.PS_ANTHROPIC_COUNT_TOKENS = 'true';
    const stream = CASE.message_start_without_usage.stream.replace(
      '"stop_sequence":null}}',
      '"stop_sequence":null,"usage":{"input_tokens":30,"output_tokens":1}}}'
    );
    serve(stream, () => json(FIXTURE.count_tokens_response));
    const res = await post(app, '/v1/messages', FIXTURE.request, HEADERS);
    expect(await res.text()).toBe(stream);
    expect(await telemetryEvent()).toMatchObject({
      tokens_in: 30,
      usage_source: 'provider',
    });
    expect(countCalls()).toHaveLength(0);
  });
});

describe('countTargetOf', () => {
  const options = {
    headers: {
      'x-api-key': 'k',
      'anthropic-version': '2023-06-01',
      'x-portkey-trace-id': 'not copied',
    },
    body: JSON.stringify({ ...FIXTURE.request, metadata: { user_id: 'u' } }),
  };
  test('Anthropic Messages streams only, with the count fields and auth headers', () => {
    expect(
      countTargetOf(
        'anthropic',
        undefined,
        'https://api.anthropic.com/v1/messages',
        options
      )
    ).toEqual({
      url: 'https://api.anthropic.com/v1/messages/count_tokens',
      headers: {
        'content-type': 'application/json',
        'x-api-key': 'k',
        'anthropic-version': '2023-06-01',
      },
      body: FIXTURE.count_tokens_request,
    });
  });
  test('not for a custom host, another provider or a non-streamed call', () => {
    const url = 'https://api.anthropic.com/v1/messages';
    expect(
      countTargetOf('anthropic', 'https://proxy.test/v1', url, options)
    ).toBeUndefined();
    expect(countTargetOf('vertex-ai', undefined, url, options)).toBeUndefined();
    expect(
      countTargetOf(
        'anthropic',
        undefined,
        'https://evil.test/v1/messages',
        options
      )
    ).toBeUndefined();
    expect(
      countTargetOf('anthropic', undefined, url, {
        ...options,
        body: JSON.stringify({ ...FIXTURE.request, stream: false }),
      })
    ).toBeUndefined();
  });
});
