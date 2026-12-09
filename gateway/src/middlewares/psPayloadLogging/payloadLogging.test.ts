/**
 * Payload logging from the gateway (#352): the setting from the central
 * policy bundle, sampling and route matching as the collector does them,
 * stream text assembly, the bounded fail-open sender, the `x-ps-logging`
 * header and posting through ps-telemetry.
 */
process.env.PS_API_KEY = 'ps-test';
process.env.PS_PAYLOAD_LOGGING_MAX_PENDING = '50';

import { Hono } from 'hono';
import { psTelemetry } from '../ps-telemetry';
import { SSEUsageTracker } from '../psStreamObserver';
import {
  parsePolicyBundle,
  PolicyBundleError,
  setCentralPolicy,
} from '../policyPull/state';
import { StreamTextAssembler } from './assemble';
import { parsePayloadLoggingSetting, routeLogged, sampled } from './config';
import {
  LOGGING_HEADER,
  noteCollectorMode,
  payloadLoggingSetting,
  payloadSender,
  psPayloadLogging,
  psPayloadLoggingStream,
  resetPayloadLoggingOverride,
} from './index';
import { markRefused } from './refused';
import { VIRTUAL_KEY_CONTEXT } from '../psVirtualKeys';
import { psGuardrails } from '../psGuardrails';
import { PayloadSender, payloadBody } from './sender';
import { GUARDRAIL_SCRUB_KEY } from '../psGuardrails/scrub';

const TENANT = '0b9e2f6c-5a7d-4c1e-9f00-123456789abc';
const enc = new TextEncoder();
const flush = async (n = 5) => {
  for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 0));
};
/** Until the shared sender has posted what was captured (bounded, 2 s). */
const settle = async () => {
  await flush(20);
  const end = Date.now() + 2000;
  while (payloadSender.stats().pending > 0 && Date.now() < end)
    await new Promise((r) => setTimeout(r, 5));
  await flush(5);
};

const bundle = (payload_logging?: unknown) => ({
  schema: 'ps-policy-bundle.v1',
  tenant: { version: null, sections: {} },
  teams: {},
  projects: {},
  ...(payload_logging === undefined ? {} : { payload_logging }),
});

const SETTING = (over: Record<string, unknown> = {}) => ({
  mode: 'redacted',
  sample_rate: 1,
  on_error_only: false,
  routes: [],
  sample_key: TENANT,
  ...over,
});

describe('setting', () => {
  test('parses the bundle field; off and absent mean no logging', () => {
    expect(parsePayloadLoggingSetting(SETTING({ routes: ['/v1/*'] }))).toEqual({
      mode: 'redacted',
      sampleRate: 1,
      onErrorOnly: false,
      routes: ['/v1/*'],
      sampleKey: TENANT,
    });
    expect(
      parsePayloadLoggingSetting(SETTING({ mode: 'off' }))
    ).toBeUndefined();
    expect(parsePolicyBundle(bundle()).payloadLogging).toBeUndefined();
    expect(
      parsePolicyBundle(bundle(SETTING({ mode: 'full' }))).payloadLogging?.mode
    ).toBe('full');
  });

  test.each([
    ['unknown mode', SETTING({ mode: 'everything' })],
    ['rate above 1', SETTING({ sample_rate: 1.5 })],
    ['rate not a number', SETTING({ sample_rate: '0.1' })],
    ['bad on_error_only', SETTING({ on_error_only: 'yes' })],
    ['route with a space', SETTING({ routes: ['/v1/a b'] })],
    ['too many routes', SETTING({ routes: Array(51).fill('/v1') })],
    ['no sample key', SETTING({ sample_key: undefined })],
    ['not an object', 'redacted'],
  ])('a malformed setting refuses the whole bundle: %s', (_n, raw) => {
    expect(() => parsePolicyBundle(bundle(raw))).toThrow(PolicyBundleError);
  });

  test('routes: exact or prefix with *, empty means all', () => {
    expect(routeLogged('/v1/chat/completions', [])).toBe(true);
    expect(routeLogged('/v1/chat/completions', ['/v1/chat/completions'])).toBe(
      true
    );
    expect(
      routeLogged('/v1/chat/completions/x', ['/v1/chat/completions'])
    ).toBe(false);
    expect(routeLogged('/v1/responses/abc', ['/v1/responses*'])).toBe(true);
    expect(routeLogged('/v1/messages', ['/v1/responses*'])).toBe(false);
    expect(routeLogged(undefined, ['/v1/*'])).toBe(false);
  });

  test('sampling matches the collector hash (collector/payload_policy.py sampled)', async () => {
    // Values from Python: int.from_bytes(sha256(f"{k}:{c}")[:8], "big") / 2**64.
    const vectors: Array<[string, number]> = [
      ['call-1', 0.9806671254279362],
      ['call-2', 0.44514692863348015],
      ['call-3', 0.2645600888596565],
      ['call-4', 0.1908210278943548],
    ];
    for (const [call, v] of vectors) {
      expect(await sampled(TENANT, call, v + 1e-12)).toBe(true);
      expect(await sampled(TENANT, call, v - 1e-12)).toBe(false);
    }
    expect(await sampled(TENANT, 'x', 0)).toBe(false);
    expect(await sampled(TENANT, 'x', 1)).toBe(true);
  });

  test('sample_rate 0.1 keeps about 10% of 10k calls (the collector keeps the same 991)', async () => {
    let kept = 0;
    for (let i = 0; i < 10_000; i++)
      if (await sampled(TENANT, `c${i}`, 0.1)) kept++;
    expect(kept).toBe(991);
  });
});

describe('stream text assembly', () => {
  const run = (chunks: string[], max = 10_000) => {
    const t = new SSEUsageTracker();
    t.captureText(max);
    chunks.forEach((c) => t.push(enc.encode(c)));
    return t.end().payloadText;
  };

  test('not kept unless asked for', () => {
    const t = new SSEUsageTracker();
    t.push(enc.encode('data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'));
    expect(t.end().payloadText).toBeUndefined();
  });

  test('Chat Completions: text, tool calls, finish reason', () => {
    expect(
      run([
        'data: {"model":"gpt-4o","choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t1","function":{"name":"get","arguments":"{\\"a\\""}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":":1}"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
        'data: [DONE]\n\n',
      ])
    ).toEqual({
      stream: true,
      model: 'gpt-4o',
      choices: [
        {
          index: 0,
          text: 'Hello',
          tool_calls: [
            { index: 0, id: 't1', name: 'get', arguments: '{"a":1}' },
          ],
          finish_reason: 'tool_calls',
        },
      ],
    });
  });

  test('Messages: text, thinking, tool input, stop reason', () => {
    const out = run([
      'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-x"}}\n\n',
      'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"hmm"}}\n\n',
      'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Hi"}}\n\n',
      'data: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"tu","name":"f"}}\n\n',
      'data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{}"}}\n\n',
      'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n',
    ]);
    expect(out?.choices[0]).toEqual({
      index: 0,
      text: 'Hi',
      reasoning_content: 'hmm',
      tool_calls: [{ index: 2, id: 'tu', name: 'f', arguments: '{}' }],
      finish_reason: 'tool_use',
    });
    expect(out?.model).toBe('claude-x');
  });

  test('Responses: output text, function call, status', () => {
    const out = run([
      'data: {"type":"response.output_text.delta","delta":"Hi "}\n\n',
      'data: {"type":"response.output_text.delta","delta":"there"}\n\n',
      'data: {"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","id":"fc","call_id":"c1","name":"g","arguments":""}}\n\n',
      'data: {"type":"response.function_call_arguments.delta","output_index":1,"item_id":"fc","delta":"{\\"q\\":1}"}\n\n',
      'data: {"type":"response.completed","response":{"status":"completed","model":"gpt-4.1"}}\n\n',
    ]);
    expect(out?.choices[0]).toEqual({
      index: 0,
      text: 'Hi there',
      tool_calls: [{ index: 1, id: 'c1', name: 'g', arguments: '{"q":1}' }],
      finish_reason: 'completed',
    });
  });

  test('bounded: past the cap the text is cut and marked', () => {
    const a = new StreamTextAssembler(5);
    a.feed({ choices: [{ delta: { content: 'abc' } }] });
    a.feed({ choices: [{ delta: { content: 'defgh' } }] });
    a.feed({ choices: [{ delta: { content: 'ij' } }] });
    expect(a.result()).toEqual({
      stream: true,
      choices: [{ index: 0, text: 'abcde' }],
      capture_truncated: true,
    });
  });
});

describe('PayloadSender', () => {
  const record = (i = 0) => ({
    call_id: `call-${i}`,
    route: '/v1/chat/completions',
    status_code: 200,
    error: false,
    request: { messages: [{ role: 'user', content: 'hi' }] },
    response: { choices: [] },
  });
  const ok = (body: unknown = { stored: true, mode: 'redacted' }) =>
    ({ ok: true, status: 202, json: async () => body }) as any;

  test('posts one call per request with the ingest key', async () => {
    const calls: any[] = [];
    const s = new PayloadSender({
      url: 'http://localhost:8000/ingest/payloads',
      apiKey: 'k',
      fetch: (async (url: string, init: any) => {
        calls.push({ url, init });
        return ok();
      }) as any,
    });
    s.enqueue(record());
    await s.shutdown(1000);
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('http://localhost:8000/ingest/payloads');
    expect(calls[0].init.headers.Authorization).toBe('Bearer k');
    expect(JSON.parse(calls[0].init.body)).toEqual(record());
    expect(s.stats()).toMatchObject({ sent: 1, stored: 1, pending: 0 });
  });

  test('bounded queue: overflow is dropped at once, never waited for', async () => {
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const s = new PayloadSender({
      url: 'http://localhost:8000/ingest/payloads',
      apiKey: 'k',
      maxPending: 3,
      concurrency: 1,
      fetch: (async () => {
        await gate;
        return ok();
      }) as any,
    });
    const t0 = Date.now();
    for (let i = 0; i < 10; i++) s.enqueue(record(i));
    expect(Date.now() - t0).toBeLessThan(100);
    expect(s.stats().dropped.queue_full).toBe(7);
    release();
    await s.shutdown(1000);
    expect(s.stats().sent).toBe(3);
  });

  test('fail-open: network errors are retried once then dropped, never thrown', async () => {
    let n = 0;
    const s = new PayloadSender({
      url: 'http://localhost:8000/ingest/payloads',
      apiKey: 'k',
      sleep: async () => {},
      fetch: (async () => {
        n++;
        throw new Error('ECONNREFUSED');
      }) as any,
    });
    expect(() => s.enqueue(record())).not.toThrow();
    await flush();
    await s.shutdown(1000);
    expect(n).toBe(2);
    expect(s.stats().dropped.send_failed).toBe(1);
  });

  test('a 429 pauses sending and drops what arrives meanwhile', async () => {
    const s = new PayloadSender({
      url: 'http://localhost:8000/ingest/payloads',
      apiKey: 'k',
      fetch: (async () => ({
        ok: false,
        status: 429,
        headers: new Headers({ 'retry-after': '30' }),
      })) as any,
    });
    s.enqueue(record(1));
    await flush();
    s.enqueue(record(2));
    await s.shutdown(1000);
    expect(s.stats().dropped.rate_limited).toBe(2);
  });

  test('hands the mode the collector applied to onMode', async () => {
    const modes: string[] = [];
    const s = new PayloadSender({
      url: 'http://localhost:8000/ingest/payloads',
      apiKey: 'k',
      onMode: (m) => modes.push(m),
      fetch: (async () =>
        ok({ stored: false, mode: 'off', reason: 'off' })) as any,
    });
    s.enqueue(record());
    await s.shutdown(1000);
    expect(modes).toEqual(['off']);
  });

  test('an oversized payload has its larger side replaced by a marker', () => {
    const big = 'x'.repeat(5000);
    const body = JSON.parse(
      payloadBody({ ...record(), response: { text: big } }, 2000)
    );
    expect(body.response).toEqual({ ps_truncated: true, bytes: 5011 });
    expect(body.request).toEqual(record().request);
    const both = JSON.parse(
      payloadBody(
        { ...record(), request: { t: big }, response: { text: big } },
        2000
      )
    );
    expect(both.request.ps_truncated).toBe(true);
    expect(both.response.ps_truncated).toBe(true);
  });
});

describe('gateway middleware', () => {
  const origFetch = global.fetch;
  let posted: any[];
  let answerMode: string;

  beforeEach(async () => {
    // Nothing a previous test captured may land in this one.
    await settle();
    posted = [];
    answerMode = '';
    resetPayloadLoggingOverride();
    global.fetch = jest.fn(async (url: any, init: any) => {
      if (String(url).endsWith('/ingest/payloads')) {
        const body = JSON.parse(init.body);
        posted.push(body);
        return {
          ok: true,
          status: 202,
          json: async () => ({ stored: true, mode: answerMode || 'redacted' }),
        } as any;
      }
      return { ok: true, json: async () => ({}) } as any;
    }) as any;
  });
  afterEach(() => setCentralPolicy(undefined));
  afterAll(() => {
    global.fetch = origFetch;
  });

  const activate = (over: Record<string, unknown> = {}) =>
    setCentralPolicy(parsePolicyBundle(bundle(SETTING(over))));

  function makeApp(
    handler: (c: any) => Response | Promise<Response>,
    scrub?: (obj: any) => boolean,
    vk?: { project_id?: string; team_id?: string; user_id?: string }
  ) {
    const app = new Hono();
    app.use('*', psPayloadLogging());
    if (vk)
      // What psVirtualKeys keeps for a call made with a virtual key.
      app.use('*', async (c: any, next) => {
        c.set(VIRTUAL_KEY_CONTEXT, { virtualKey: { id: 'vk-1', ...vk } });
        await next();
      });
    app.use('*', psPayloadLoggingStream());
    if (scrub)
      app.use('*', async (c: any, next) => {
        c.set(GUARDRAIL_SCRUB_KEY, scrub);
        await next();
      });
    app.use('*', psTelemetry());
    app.post('/v1/chat/completions', handler);
    app.post('/v1/embeddings', handler);
    app.get('/v1/models', (c) => c.json({ data: [] }));
    return app;
  }

  const post = (app: Hono, path = '/v1/chat/completions', headers = {}) =>
    app.request(path, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-portkey-provider': 'openai',
        ...headers,
      },
      body: JSON.stringify({
        model: 'gpt-4o',
        messages: [{ role: 'user', content: 'mail me at a@b.co' }],
      }),
    });

  const json =
    (body: unknown, status = 200) =>
    () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { 'content-type': 'application/json' },
      });

  test('off by default: nothing is posted and no header is set', async () => {
    const app = makeApp(json({ model: 'gpt-4o', choices: [] }));
    const res = await post(app);
    await res.text();
    await flush();
    expect(posted).toHaveLength(0);
    expect(res.headers.get(LOGGING_HEADER)).toBeNull();
  });

  test('posts the request and answer after the response, with the call id', async () => {
    activate();
    const answer = {
      model: 'gpt-4o',
      choices: [{ message: { content: 'ok' } }],
    };
    const app = makeApp(json(answer));
    const res = await post(app, '/v1/chat/completions', {
      'x-ps-call-id': 'call-abc',
    });
    expect(posted).toHaveLength(0); // not on the request path
    await res.text();
    await flush();
    expect(posted).toEqual([
      {
        call_id: 'call-abc',
        route: '/v1/chat/completions',
        status_code: 200,
        error: false,
        request: {
          model: 'gpt-4o',
          messages: [{ role: 'user', content: 'mail me at a@b.co' }],
        },
        response: answer,
      },
    ]);
    // Not full: no header.
    expect(res.headers.get(LOGGING_HEADER)).toBeNull();
  });

  test('x-ps-logging: full on every response while full logging is on', async () => {
    activate({ mode: 'full', routes: ['/v1/embeddings'] });
    const app = makeApp(json({ model: 'gpt-4o' }));
    for (const res of [
      await post(app),
      await app.request('/v1/models'),
      await post(app, '/v1/embeddings'),
    ])
      expect(res.headers.get(LOGGING_HEADER)).toBe('full');
    await flush();
    // Only the logged route was posted.
    expect(posted.map((p) => p.route)).toEqual(['/v1/embeddings']);
  });

  test('routes, on_error_only and sampling decide what is posted', async () => {
    activate({ on_error_only: true });
    const app = makeApp(json({ error: { message: 'bad' } }, 400));
    await (await post(app)).text();
    const okApp = makeApp(json({ choices: [] }));
    await (await post(okApp)).text();
    await flush();
    expect(posted).toHaveLength(1);
    expect(posted[0]).toMatchObject({ status_code: 400, error: true });

    posted = [];
    activate({ sample_rate: 0.5 });
    // call-1 hashes to 0.98 (out), call-2 to 0.45 (in).
    await (await post(okApp, undefined, { 'x-ps-call-id': 'call-1' })).text();
    await (await post(okApp, undefined, { 'x-ps-call-id': 'call-2' })).text();
    await flush();
    expect(posted.map((p) => p.call_id)).toEqual(['call-2']);
  });

  test('streams: the assembled text is posted once the stream ends', async () => {
    activate();
    const chunks = [
      'data: {"model":"gpt-4o","choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
      'data: {"choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n',
      'data: [DONE]\n\n',
    ];
    const app = makeApp(
      () =>
        new Response(
          new ReadableStream({
            start(ctl) {
              chunks.forEach((c) => ctl.enqueue(enc.encode(c)));
              ctl.close();
            },
          }),
          { headers: { 'content-type': 'text/event-stream' } }
        )
    );
    const res = await post(app);
    await flush();
    expect(posted).toHaveLength(0);
    expect(await res.text()).toBe(chunks.join('')); // unchanged for the client
    await flush(10);
    expect(posted).toHaveLength(1);
    expect(posted[0].response).toEqual({
      stream: true,
      model: 'gpt-4o',
      choices: [{ index: 0, text: 'Hello', finish_reason: 'stop' }],
    });
    expect(posted[0].error).toBe(false);
  });

  test('metadata mode posts sizes only, never the content', async () => {
    activate({ mode: 'metadata' });
    const answer = { choices: [{ message: { content: 'secret answer' } }] };
    const app = makeApp(json(answer));
    await (await post(app, undefined, { 'x-ps-call-id': 'call-m' })).text();
    await flush();
    expect(posted).toHaveLength(1);
    const body = JSON.stringify(posted[0]);
    expect(body).not.toContain('a@b.co');
    expect(body).not.toContain('secret answer');
    expect(posted[0]).toEqual({
      call_id: 'call-m',
      route: '/v1/chat/completions',
      status_code: 200,
      error: false,
      request: null,
      response: null,
      request_bytes: enc.encode(
        JSON.stringify({
          model: 'gpt-4o',
          messages: [{ role: 'user', content: 'mail me at a@b.co' }],
        })
      ).length,
      response_bytes: enc.encode(JSON.stringify(answer)).length,
    });
  });

  test('metadata mode: a stream posts its size, not its text', async () => {
    activate({ mode: 'metadata' });
    const app = makeApp(
      () =>
        new Response(
          new ReadableStream({
            start(ctl) {
              ctl.enqueue(
                enc.encode(
                  'data: {"choices":[{"index":0,"delta":{"content":"secret"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                )
              );
              ctl.close();
            },
          }),
          { headers: { 'content-type': 'text/event-stream' } }
        )
    );
    await (await post(app)).text();
    await flush(10);
    expect(posted).toHaveLength(1);
    expect(JSON.stringify(posted[0])).not.toContain('secret');
    expect(posted[0].response).toBeNull();
    expect(posted[0].response_bytes).toBeGreaterThan(0);
  });

  test('the answer follows the output guardrails: redacted, or withheld when denied', async () => {
    activate({ mode: 'full' });
    const answer = { choices: [{ message: { content: 'call 555-0100' } }] };
    // A redact rule.
    const redacting = makeApp(json(answer), (obj: any) => {
      obj.choices[0].message.content = 'call [PHONE]';
      return false;
    });
    await (await post(redacting)).text();
    await flush();
    expect(posted[0].response).toEqual({
      choices: [{ message: { content: 'call [PHONE]' } }],
    });
    // A deny rule.
    posted = [];
    const denying = makeApp(json(answer), () => true);
    await (await post(denying)).text();
    await flush();
    expect(posted[0].response).toEqual({ ps_guardrail_denied: true });
    expect(JSON.stringify(posted[0])).not.toContain('555-0100');
  });

  test('the assembled stream text follows the output guardrails', async () => {
    activate({ mode: 'full' });
    const app = makeApp(
      () =>
        new Response(
          new ReadableStream({
            start(ctl) {
              ctl.enqueue(
                enc.encode(
                  'data: {"choices":[{"index":0,"delta":{"content":"blocked words"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                )
              );
              ctl.close();
            },
          }),
          { headers: { 'content-type': 'text/event-stream' } }
        ),
      (obj: any) => JSON.stringify(obj).includes('blocked')
    );
    await (await post(app)).text();
    await flush(10);
    expect(posted).toHaveLength(1);
    expect(posted[0].response).toEqual({ ps_guardrail_denied: true });
  });

  test('a collector answer of off stops posting until the next bundle', async () => {
    activate({ mode: 'full' });
    answerMode = 'off';
    const app = makeApp(json({ choices: [] }));
    await (await post(app)).text();
    await flush(10);
    expect(posted).toHaveLength(1);
    expect(payloadLoggingSetting()).toBeUndefined();
    const res = await post(app);
    await res.text();
    await flush(10);
    expect(posted).toHaveLength(1);
    expect(res.headers.get(LOGGING_HEADER)).toBeNull();
    // A new bundle supersedes the answer.
    activate({ mode: 'full' });
    expect(payloadLoggingSetting()?.mode).toBe('full');
    noteCollectorMode('metadata');
    expect(payloadLoggingSetting()?.mode).toBe('metadata');
  });

  test('PS_PAYLOAD_LOGGING_DISABLED stops posting', async () => {
    activate();
    process.env.PS_PAYLOAD_LOGGING_DISABLED = 'true';
    try {
      const app = makeApp(json({ choices: [] }));
      await (await post(app)).text();
      await flush();
      expect(posted).toHaveLength(0);
    } finally {
      delete process.env.PS_PAYLOAD_LOGGING_DISABLED;
    }
  });

  const PROJECT = '7d3f8c1a-2b4e-4f60-9a1b-0c2d3e4f5a6b';
  const OTHER = '11111111-2222-4333-8444-555555555555';
  const activateWithProjects = (
    tenant: Record<string, unknown> | undefined,
    projects: Record<string, unknown>
  ) =>
    setCentralPolicy(
      parsePolicyBundle({
        ...bundle(tenant),
        payload_logging_projects: projects,
      })
    );

  test("a project's own setting applies only to a credential-bound project", async () => {
    // Tenant off, the project logs in full.
    activateWithProjects(undefined, { [PROJECT]: SETTING({ mode: 'full' }) });
    const answer = { model: 'gpt-4o', choices: [] };
    const keyed = makeApp(json(answer), undefined, { project_id: PROJECT });
    const res = await post(keyed, undefined, { 'x-ps-call-id': 'call-p1' });
    await res.text();
    await settle();
    expect(res.headers.get(LOGGING_HEADER)).toBe('full');
    expect(posted).toHaveLength(1);
    expect(posted[0]).toMatchObject({
      call_id: 'call-p1',
      project_id: PROJECT,
    });

    // Naming the project in a header widens nothing: the tenant's (off).
    posted = [];
    const plain = makeApp(json(answer));
    const named = await post(plain, undefined, { 'x-ps-project': PROJECT });
    await named.text();
    await settle();
    expect(posted).toHaveLength(0);
    expect(named.headers.get(LOGGING_HEADER)).toBeNull();

    // A key bound to another project gets the tenant's setting.
    const other = makeApp(json(answer), undefined, { project_id: OTHER });
    await (await post(other)).text();
    await settle();
    expect(posted).toHaveLength(0);
  });

  test('a project set to off is not logged while the tenant is; header calls keep the tenant setting', async () => {
    activateWithProjects(SETTING({ mode: 'metadata' }), {
      [PROJECT]: { mode: 'off' },
    });
    expect(payloadLoggingSetting(PROJECT)).toBeUndefined();
    expect(payloadLoggingSetting()?.mode).toBe('metadata');
    const keyed = makeApp(json({ choices: [] }), undefined, {
      project_id: PROJECT,
    });
    await (await post(keyed)).text();
    const plain = makeApp(json({ choices: [] }));
    await (await post(plain, undefined, { 'x-ps-project': PROJECT })).text();
    await settle();
    expect(posted).toHaveLength(1);
    expect(posted[0].project_id).toBeUndefined();
    expect(posted[0].request).toBeNull();
  });

  test('payload_logging_projects is validated with the bundle', () => {
    expect(() =>
      parsePolicyBundle({
        ...bundle(),
        payload_logging_projects: { [PROJECT]: { mode: 'loud' } },
      })
    ).toThrow(PolicyBundleError);
    expect(() =>
      parsePolicyBundle({
        ...bundle(),
        payload_logging_projects: { 'not a project': SETTING() },
      })
    ).toThrow(PolicyBundleError);
    expect(() =>
      parsePolicyBundle({ ...bundle(), payload_logging_projects: [] })
    ).toThrow(PolicyBundleError);
    const parsed = parsePolicyBundle({
      ...bundle(),
      payload_logging_projects: { [PROJECT]: { mode: 'off' } },
    });
    expect(parsed.projectPayloadLogging).toEqual({ [PROJECT]: null });
  });

  test("collector answers correct the mode of the setting's own scope", async () => {
    activateWithProjects(SETTING({ mode: 'redacted' }), {
      [PROJECT]: SETTING({ mode: 'full' }),
    });
    noteCollectorMode('off', PROJECT);
    expect(payloadLoggingSetting(PROJECT)).toBeUndefined();
    expect(payloadLoggingSetting()?.mode).toBe('redacted');
    noteCollectorMode('metadata', null);
    expect(payloadLoggingSetting()?.mode).toBe('metadata');
    expect(payloadLoggingSetting(PROJECT)).toBeUndefined();
    // A project the bundle has no setting for is not corrected.
    noteCollectorMode('full', OTHER);
    expect(payloadLoggingSetting(OTHER)?.mode).toBe('metadata');
  });

  /** An app whose `refuse` middleware answers for the call, as budgets do. */
  function refusingApp(
    refusal: 'guardrails' | 'budget' | 'rate_limit',
    status = 429,
    vk?: { project_id?: string; user_id?: string }
  ) {
    const app = new Hono();
    app.use('*', psPayloadLogging());
    if (vk)
      app.use('*', async (c: any, next) => {
        c.set(VIRTUAL_KEY_CONTEXT, { virtualKey: { id: 'vk-1', ...vk } });
        await next();
      });
    app.use('*', psPayloadLoggingStream());
    app.use('*', async (c: any) => {
      markRefused(c, refusal);
      return c.json({ error: { message: 'refused: a@b.co' } }, status as any);
    });
    app.use('*', psTelemetry());
    app.post('/v1/chat/completions', json({ choices: [] }));
    return app;
  }

  test.each(['metadata', 'redacted', 'full'])(
    'a refused call is logged as metadata only, never its content (%s)',
    async (mode) => {
      activate({ mode });
      const app = refusingApp('rate_limit', 429, { user_id: 'principal:p1' });
      const res = await post(app, undefined, {
        'x-ps-call-id': 'call-refused',
        // The declared size is posted; the body is never read.
        'content-length': '80',
      });
      expect(res.status).toBe(429);
      expect(res.headers.get('x-ps-call-id')).toBe('call-refused');
      await res.text();
      await settle();
      expect(posted).toHaveLength(1);
      const [row] = posted;
      expect(row).toMatchObject({
        call_id: 'call-refused',
        route: '/v1/chat/completions',
        status_code: 429,
        error: true,
        user_id: 'principal:p1',
        request: null,
        response: null,
        refused_by: 'rate_limit',
      });
      expect(row.request_bytes).toBe(80);
      // Neither the blocked prompt nor the refusal body leaves the gateway.
      expect(JSON.stringify(row)).not.toContain('a@b.co');
      expect(res.headers.get(LOGGING_HEADER)).toBe(
        mode === 'full' ? 'full' : null
      );
    }
  );

  test("refusals follow the call's setting: off, routes, sampling and the key's project", async () => {
    const app = refusingApp('budget');
    await (await post(app)).text();
    await settle();
    expect(posted).toHaveLength(0); // off by default

    activate({ routes: ['/v1/embeddings'] });
    await (await post(app)).text();
    await settle();
    expect(posted).toHaveLength(0);

    activate({ sample_rate: 0.5, on_error_only: true });
    await (await post(app, undefined, { 'x-ps-call-id': 'call-1' })).text();
    await (await post(app, undefined, { 'x-ps-call-id': 'call-2' })).text();
    await settle();
    expect(posted.map((p) => [p.call_id, p.refused_by])).toEqual([
      ['call-2', 'budget'],
    ]);

    posted = [];
    activateWithProjects(undefined, { [PROJECT]: SETTING({ mode: 'full' }) });
    const keyed = refusingApp('guardrails', 446, { project_id: PROJECT });
    await (await post(keyed)).text();
    await (await post(app, undefined, { 'x-ps-project': PROJECT })).text();
    await settle();
    expect(posted).toHaveLength(1);
    expect(posted[0]).toMatchObject({
      refused_by: 'guardrails',
      project_id: PROJECT,
      request: null,
      response: null,
    });
  });

  test('an input guardrail deny is logged as a refusal without the prompt', async () => {
    setCentralPolicy(
      parsePolicyBundle({
        ...bundle(SETTING({ mode: 'full' })),
        tenant: {
          version: 'default@1',
          sections: {
            guardrails: {
              version: 1,
              rules: [
                {
                  id: 'no-pii',
                  check: 'pii',
                  action: 'deny',
                  stages: ['input'],
                },
              ],
            },
          },
        },
      })
    );
    const app = new Hono();
    app.use('*', psPayloadLogging());
    app.use('*', psPayloadLoggingStream());
    app.use('*', psGuardrails());
    app.use('*', psTelemetry());
    app.post('/v1/chat/completions', json({ choices: [] }));
    const res = await post(app, undefined, { 'x-ps-call-id': 'call-denied' });
    expect(res.status).toBeGreaterThanOrEqual(400);
    await res.text();
    await settle();
    expect(posted).toHaveLength(1);
    expect(posted[0]).toMatchObject({
      call_id: 'call-denied',
      refused_by: 'guardrails',
      request: null,
      response: null,
    });
    expect(JSON.stringify(posted)).not.toContain('a@b.co');
  });

  // Last: its capture fails late and must not leak into another test.
  test('a failing collector never affects the response', async () => {
    activate();
    global.fetch = jest.fn(async () => {
      throw new Error('down');
    }) as any;
    const app = makeApp(json({ choices: [{ message: { content: 'ok' } }] }));
    const res = await post(app);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      choices: [{ message: { content: 'ok' } }],
    });
    await flush();
  });
});
