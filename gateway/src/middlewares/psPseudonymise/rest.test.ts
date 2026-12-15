/**
 * psPseudonymise (#350 follow-up): legacy completions and embeddings, the
 * per-request opt-in header, and what is counted and reported (metrics,
 * security events, the telemetry mark). Never values.
 */
import { readFileSync } from 'fs';
import { join } from 'path';
import { Hono } from 'hono';
import { PseudonymisationSettings } from './config';
import { PSEUDONYMISED_KEY } from './contextKeys';
import { CLOSE, OPEN, Pseudonymisation, hasTokenInput } from './core';
import {
  PSEUDONYMISED_HEADER,
  PSEUDONYMISE_REQUEST_HEADER,
  optInOf,
  psPseudonymise,
} from './index';
import { ChunkRestorer } from './stream';
import {
  _resetSecurityEventsForTests,
  flushSecurityEvents,
} from '../psSecurityEvents';
import { defaultRegistry } from '../psMetrics/registry';

const EMAIL = 'kari@example.no';
const PHONE = '555-123-4567';
const E1 = `${OPEN}EMAIL_1${CLOSE}`;
const P1 = `${OPEN}PHONE_1${CLOSE}`;
const ON: PseudonymisationSettings = { enabled: true, onUnsupported: 'refuse' };

interface Seen {
  raw?: string;
  mark?: unknown;
  responses: string[];
}

function makeApp(
  settings: PseudonymisationSettings | undefined,
  handler: (c: any, body: any) => Response | Promise<Response>
) {
  const seen: Seen = { responses: [] };
  const app = new Hono();
  app.use(
    '*',
    psPseudonymise(() => settings, {})
  );
  app.use('*', async (c, next) => {
    if (c.req.method === 'POST')
      seen.raw = await c.req.text().catch(() => undefined);
    seen.mark = c.get(PSEUDONYMISED_KEY as any);
    await next();
    seen.responses.push(await c.res.clone().text());
  });
  app.all('*', async (c) =>
    handler(c, await c.req.json().catch(() => undefined))
  );
  return { app, seen };
}

const post = (
  app: Hono,
  path: string,
  body: unknown,
  headers: Record<string, string> = {}
) =>
  app.request(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...headers },
    body: JSON.stringify(body),
  });

const sseResponse = (events: string[], split = 0) => {
  const bytes = new TextEncoder().encode(events.join(''));
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        if (!split) controller.enqueue(bytes);
        else
          for (let i = 0; i < bytes.length; i += split)
            controller.enqueue(bytes.slice(i, i + split));
        controller.close();
      },
    }),
    { headers: { 'content-type': 'text/event-stream' } }
  );
};

describe('legacy completions', () => {
  test('prompt and suffix replaced, choices[].text restored', async () => {
    const { app, seen } = makeApp(ON, (c, body) =>
      c.json({
        object: 'text_completion',
        choices: [{ index: 0, text: `Dear ${E1}, call ${P1}`, logprobs: null }],
        echo: body.prompt,
      })
    );
    const res = await post(app, '/v1/completions', {
      model: 'gpt-3.5-turbo-instruct',
      prompt: [`Write to ${EMAIL}`, `and ${PHONE}`],
      suffix: `Signed ${EMAIL}`,
    });
    expect(seen.raw).not.toContain(EMAIL);
    expect(seen.raw).not.toContain(PHONE);
    const sent = JSON.parse(seen.raw as string);
    expect(sent.prompt).toEqual([`Write to ${E1}`, `and ${P1}`]);
    expect(sent.suffix).toBe(`Signed ${E1}`);
    const out: any = await res.json();
    expect(out.choices[0].text).toBe(`Dear ${EMAIL}, call ${PHONE}`);
    expect(out.echo).toEqual([`Write to ${E1}`, `and ${P1}`]);
    expect(res.headers.get(PSEUDONYMISED_HEADER)).toBe('2');
    for (const r of seen.responses) expect(r).not.toContain(EMAIL);
  });

  const stream = [
    `data: {"object":"text_completion","choices":[{"index":0,"text":"Mail ${OPEN}EM","logprobs":null,"finish_reason":null}]}\n\n`,
    `data: {"object":"text_completion","choices":[{"index":0,"text":"AIL_1${CLOSE} or ${OPEN}PHO","logprobs":null,"finish_reason":null}]}\n\n`,
    `data: {"object":"text_completion","choices":[{"index":0,"text":"NE_1","logprobs":null,"finish_reason":"stop"}]}\n\n`,
    `data: [DONE]\n\n`,
  ];

  test.each([0, 1, 5, 50])(
    'stream split every %i bytes is restored, held text flushed',
    async (split) => {
      const { app } = makeApp(ON, () => sseResponse(stream, split));
      const res = await post(app, '/v1/completions', {
        model: 'm',
        prompt: `to ${EMAIL} or ${PHONE}`,
        stream: true,
      });
      const text = await res.text();
      const joined = text
        .split('\n\n')
        .filter((b) => b.startsWith('data: {'))
        .map((b) => JSON.parse(b.slice(6)).choices[0].text ?? '')
        .join('');
      // The unclosed `⟦PHONE_1` is not a placeholder: released as it is.
      expect(joined).toBe(`Mail ${EMAIL} or ${OPEN}PHONE_1`);
      expect(text.trimEnd().endsWith('data: [DONE]')).toBe(true);
    }
  );

  test('a field held back at the end of a choice comes out in a synthetic chunk', () => {
    const pseudo = new Pseudonymisation();
    pseudo.pseudonymiseBody('completions', { prompt: EMAIL });
    const r = new ChunkRestorer(pseudo);
    const a = r.process({
      choices: [{ index: 0, text: `x ${OPEN}EMAIL`, logprobs: { a: 1 } }],
    });
    expect(a[0].choices[0].text).toBe('x ');
    const end = r.finish();
    expect(end).toHaveLength(1);
    expect(end[0].choices[0].text).toBe(`${OPEN}EMAIL`);
    expect(end[0].choices[0].logprobs).toBeNull();
  });

  test('token-id prompts are refused, or sent as they are in passthrough', async () => {
    expect(hasTokenInput('completions', { prompt: [1, 2] })).toBe(true);
    expect(hasTokenInput('completions', { prompt: [[1], [2]] })).toBe(true);
    expect(hasTokenInput('embeddings', { input: ['a', 'b'] })).toBe(false);
    const strict = makeApp(ON, () => new Response('ok'));
    const res = await post(strict.app, '/v1/completions', { prompt: [1, 2] });
    expect(res.status).toBe(400);
    expect(((await res.json()) as any).error.code).toBe(
      'pseudonymisation_unsupported'
    );
    const loose = makeApp(
      { enabled: true, onUnsupported: 'passthrough' },
      () => new Response('ok')
    );
    expect(
      (await post(loose.app, '/v1/completions', { prompt: [1, 2] })).status
    ).toBe(200);
    expect(loose.seen.raw).toBe('{"prompt":[1,2]}');
  });
});

describe('embeddings', () => {
  test('inputs replaced (strings and multimodal text), answer untouched', async () => {
    const vectors = { object: 'list', data: [{ embedding: [0.1, 0.2] }] };
    const { app, seen } = makeApp(ON, (c) => c.json(vectors));
    const res = await post(app, '/v1/embeddings', {
      model: 'text-embedding-3-small',
      input: [
        `mail ${EMAIL}`,
        { text: `call ${PHONE}`, image: { url: 'u', text: `by ${EMAIL}` } },
      ],
    });
    expect(seen.raw).not.toContain(EMAIL);
    expect(seen.raw).not.toContain(PHONE);
    expect(JSON.parse(seen.raw as string).input).toEqual([
      `mail ${E1}`,
      { text: `call ${P1}`, image: { url: 'u', text: `by ${E1}` } },
    ]);
    expect(await res.json()).toEqual(vectors);
    expect(res.headers.get(PSEUDONYMISED_HEADER)).toBe('2');
    expect(seen.mark).toEqual({ entities: 2 });
  });

  test('a single string input', async () => {
    const { app, seen } = makeApp(ON, (c) => c.json({ data: [] }));
    await post(app, '/v1/embeddings', { model: 'm', input: EMAIL });
    expect(JSON.parse(seen.raw as string).input).toBe(E1);
  });
});

describe('X-PS-Pseudonymise opt-in', () => {
  test('header values', () => {
    expect(optInOf(undefined)).toBeUndefined();
    expect(optInOf(' TRUE ')).toBe('on');
    expect(optInOf('on')).toBe('on');
    expect(optInOf('0')).toBe('off');
    expect(optInOf('ture')).toBe('invalid');
  });

  test('turns pseudonymisation on for one request while the policy is off', async () => {
    for (const policy of [
      undefined,
      { enabled: false, onUnsupported: 'refuse' } as const,
    ]) {
      const { app, seen } = makeApp(policy, (c) =>
        c.json({ choices: [{ message: { content: `hi ${E1}` } }] })
      );
      const body = {
        model: 'm',
        messages: [{ role: 'user', content: `I am ${EMAIL}` }],
      };
      const res = await post(app, '/v1/chat/completions', body, {
        [PSEUDONYMISE_REQUEST_HEADER]: 'true',
      });
      expect(seen.raw).not.toContain(EMAIL);
      expect(((await res.json()) as any).choices[0].message.content).toBe(
        `hi ${EMAIL}`
      );
      // Without the header: untouched.
      await post(app, '/v1/chat/completions', body);
      expect(seen.raw).toBe(JSON.stringify(body));
    }
  });

  test("uses the policy section's categories and on_unsupported", async () => {
    const { app, seen } = makeApp(
      { enabled: false, categories: ['phone'], onUnsupported: 'passthrough' },
      (c) => c.json({})
    );
    await post(
      app,
      '/v1/chat/completions',
      { messages: [{ role: 'user', content: `${EMAIL} ${PHONE}` }] },
      { [PSEUDONYMISE_REQUEST_HEADER]: '1' }
    );
    expect(seen.raw).toContain(EMAIL);
    expect(seen.raw).not.toContain(PHONE);
    // passthrough: an unsupported endpoint goes through.
    expect(
      (
        await post(
          app,
          '/v1/images/generations',
          { prompt: 'x' },
          { [PSEUDONYMISE_REQUEST_HEADER]: '1' }
        )
      ).status
    ).toBe(200);
  });

  test('opted in, unsupported calls are refused by default', async () => {
    const { app } = makeApp(undefined, () => new Response('ok'));
    const res = await post(
      app,
      '/v1/images/generations',
      { prompt: EMAIL },
      { [PSEUDONYMISE_REQUEST_HEADER]: 'yes' }
    );
    expect(res.status).toBe(400);
  });

  test('false never turns off what the policy enables', async () => {
    const { app, seen } = makeApp(ON, (c) => c.json({}));
    await post(
      app,
      '/v1/chat/completions',
      { messages: [{ role: 'user', content: EMAIL }] },
      { [PSEUDONYMISE_REQUEST_HEADER]: 'false' }
    );
    expect(seen.raw).not.toContain(EMAIL);
  });

  test('an invalid value is refused (a typo never sends originals)', async () => {
    for (const policy of [undefined, ON]) {
      const { app } = makeApp(policy, () => new Response('ok'));
      const res = await post(
        app,
        '/v1/chat/completions',
        { messages: [{ role: 'user', content: EMAIL }] },
        { [PSEUDONYMISE_REQUEST_HEADER]: 'ture' }
      );
      expect(res.status).toBe(400);
      // Calls without a prompt are not affected.
      expect(
        (
          await app.request('/v1/models', {
            headers: { [PSEUDONYMISE_REQUEST_HEADER]: 'ture' },
          })
        ).status
      ).toBe(200);
    }
  });
});

// docs/security-events.schema.json: emitted events must conform.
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
    if (prop.type === 'string') expect(typeof value).toBe('string');
    if (prop.type === 'integer') expect(Number.isInteger(value)).toBe(true);
  }
}

describe('metrics and security events', () => {
  const written: string[] = [];
  let write: jest.SpyInstance;
  beforeEach(() => {
    process.env.PS_METRICS_ENABLED = 'true';
    process.env.PS_SECURITY_EVENTS_LOG = 'true';
    _resetSecurityEventsForTests();
    written.length = 0;
    write = jest
      .spyOn(process.stdout, 'write')
      .mockImplementation((chunk: any) => {
        written.push(String(chunk));
        return true;
      });
  });
  afterEach(() => {
    write.mockRestore();
    _resetSecurityEventsForTests();
    delete process.env.PS_METRICS_ENABLED;
    delete process.env.PS_SECURITY_EVENTS_LOG;
  });

  const metric = (line: string) => {
    const m = defaultRegistry
      .render()
      .split('\n')
      .find((l) => l.startsWith(line + ' '));
    return m ? Number(m.split(' ')[1]) : 0;
  };
  const events = () => {
    flushSecurityEvents(true);
    return written
      .join('')
      .split('\n')
      .filter(Boolean)
      .map((l) => JSON.parse(l));
  };

  test('a pseudonymised call: counts, a pii.pseudonymised event, no values', async () => {
    const calls =
      'ps_gateway_pseudonymisation_requests_total{surface="chat",outcome="pseudonymised",source="policy"}';
    const emails = 'ps_gateway_pseudonymised_entities_total{category="email"}';
    const before = [metric(calls), metric(emails)];
    const { app } = makeApp(ON, (c) => c.json({}));
    await post(app, '/v1/chat/completions', {
      messages: [{ role: 'user', content: `${EMAIL} ${PHONE} ${EMAIL}` }],
    });
    expect(metric(calls)).toBe(before[0] + 1);
    expect(metric(emails)).toBe(before[1] + 1);
    const [event] = events();
    expectConforms(event);
    expect(event).toMatchObject({
      'event.name': 'pii.pseudonymised',
      'ps.pseudonymisation.surface': 'chat',
      'ps.pseudonymisation.source': 'policy',
      'ps.pii.count': 2,
      'ps.pseudonymisation.categories': 'email,phone',
    });
    expect(written.join('')).not.toContain(EMAIL);
    expect(written.join('')).not.toContain(PHONE);
  });

  test('nothing found and passthrough are counted, without an event', async () => {
    const nothing =
      'ps_gateway_pseudonymisation_requests_total{surface="embeddings",outcome="nothing_found",source="header"}';
    const passed =
      'ps_gateway_pseudonymisation_requests_total{surface="other",outcome="passthrough",source="policy"}';
    const before = [metric(nothing), metric(passed)];
    const { app } = makeApp(undefined, (c) => c.json({}));
    await post(
      app,
      '/v1/embeddings',
      { input: 'hello' },
      { [PSEUDONYMISE_REQUEST_HEADER]: 'true' }
    );
    const loose = makeApp(
      { enabled: true, onUnsupported: 'passthrough' },
      () => new Response('ok')
    );
    await post(loose.app, '/v1/images/generations', { prompt: 'x' });
    expect(metric(nothing)).toBe(before[0] + 1);
    expect(metric(passed)).toBe(before[1] + 1);
    expect(events()).toEqual([]);
  });

  test.each([
    ['/v1/images/generations', { prompt: 'x' }, {}, 'unsupported_endpoint'],
    ['/v1/completions', { prompt: [1] }, {}, 'token_input'],
    [
      '/v1/responses',
      { input: 'x', previous_response_id: 'r' },
      {},
      'provider_state',
    ],
    [
      '/v1/chat/completions',
      { messages: [] },
      { 'x-portkey-config': '{"override_params":{"messages":[]}}' },
      'config_override',
    ],
    [
      '/v1/chat/completions',
      { messages: [] },
      { [PSEUDONYMISE_REQUEST_HEADER]: 'maybe' },
      'invalid_header',
    ],
    [
      '/v1/messages',
      {
        messages: [
          {
            role: 'user',
            content: [
              { type: 'document', source: { type: 'file', file_id: 'f' } },
            ],
          },
        ],
      },
      {},
      'unseen_content',
    ],
    [
      '/v1/chat/completions',
      { messages: [] },
      { 'x-portkey-config': 'pc-saved-config' },
      'config_unresolved',
    ],
  ])(
    'a refusal of %s: counted and a payload.rejected event (%s)',
    async (path, body, headers, reason) => {
      const { app } = makeApp(ON, () => new Response('ok'));
      const res = await post(app, path, body, headers);
      expect(res.status).toBe(400);
      const [event] = events();
      expectConforms(event);
      expect(event).toMatchObject({
        'event.name': 'payload.rejected',
        'ps.payload.reason': 'pseudonymisation_unsupported',
        'ps.pseudonymisation.reason': reason,
        'http.response.status_code': 400,
      });
      expect(defaultRegistry.render()).toMatch(
        /ps_gateway_pseudonymisation_requests_total\{surface="[a-z]+",outcome="refused",source="(policy|header)"\} \d+/
      );
    }
  );

  test('off: nothing counted or written', async () => {
    const before = defaultRegistry.render();
    const { app } = makeApp(undefined, (c) => c.json({}));
    await post(app, '/v1/chat/completions', {
      messages: [{ role: 'user', content: EMAIL }],
    });
    expect(defaultRegistry.render()).toBe(before);
    expect(events()).toEqual([]);
  });
});
