/**
 * #351: the extended PII detector as an opt-in telemetry signal
 * (detected_pii_extended): category counts only, on the prompt as sent,
 * off by default, never changing the call.
 */
process.env.PS_API_KEY = 'ps-test';
process.env.PS_TELEMETRY_MAX_ATTEMPTS = '1';

import { Hono } from 'hono';
import { psTelemetry } from './ps-telemetry';
import { psPseudonymise } from './psPseudonymise';
import {
  PII_EXTENDED_MAX_CHARS,
  piiExtendedCounts,
  piiExtendedEnabled,
  psPiiTelemetry,
  requestTextParts,
} from './psPiiTelemetry';

const NAME = 'Anna Schmidt';
const ADDRESS = 'Hauptstraße 12, 10115 Berlin';
const PROMPT = `My name is ${NAME} and I live at ${ADDRESS}.`;

const post = (app: Hono, body: any, contentType = 'application/json') =>
  app.request('/v1/chat/completions', {
    method: 'POST',
    headers: { 'content-type': contentType },
    body: typeof body === 'string' ? body : JSON.stringify(body),
  });

describe('piiExtendedEnabled', () => {
  test('off unless explicitly on', () => {
    expect(piiExtendedEnabled({})).toBe(false);
    expect(piiExtendedEnabled({ PS_TELEMETRY_PII_EXTENDED: '' })).toBe(false);
    expect(piiExtendedEnabled({ PS_TELEMETRY_PII_EXTENDED: 'false' })).toBe(
      false
    );
    for (const v of ['true', '1', 'yes', ' TRUE '])
      expect(piiExtendedEnabled({ PS_TELEMETRY_PII_EXTENDED: v })).toBe(true);
  });
});

describe('requestTextParts / piiExtendedCounts', () => {
  test('counts the parts each category is in; categories only', () => {
    const parts = requestTextParts({
      model: 'gpt-4o-mini',
      messages: [
        { role: 'system', content: 'You are helpful.' },
        { role: 'user', content: PROMPT },
        { role: 'user', content: [{ type: 'text', text: `I am ${NAME}.` }] },
      ],
    });
    expect(parts).toHaveLength(3);
    const counts = piiExtendedCounts(parts)!;
    expect(counts.person_name).toBe(2);
    expect(counts.postal_address).toBe(1);
    expect(JSON.stringify(counts)).not.toContain('Anna');
    expect(piiExtendedCounts(['You are helpful.'])).toBeUndefined();
  });

  test('scans at most PII_EXTENDED_MAX_CHARS characters', () => {
    const big = 'x'.repeat(PII_EXTENDED_MAX_CHARS - 5);
    const parts = requestTextParts({
      messages: [
        { role: 'user', content: big },
        { role: 'user', content: PROMPT },
        { role: 'user', content: PROMPT },
      ],
    });
    expect(parts.join('').length).toBe(PII_EXTENDED_MAX_CHARS);
    expect(parts).toHaveLength(2);
    expect(parts[1]).toBe(PROMPT.slice(0, 5));
  });
});

describe('psPiiTelemetry + psTelemetry', () => {
  const origFetch = global.fetch;
  let sent: any;
  let upstream: any;

  beforeEach(() => {
    sent = undefined;
    upstream = undefined;
    global.fetch = jest.fn(async (_url: any, init: any) => {
      sent = JSON.parse(init.body);
      return { ok: true } as any;
    }) as any;
  });
  afterAll(() => {
    global.fetch = origFetch;
  });

  // The detector runs on a later macrotask, then the sender posts.
  const flush = async () => {
    for (let i = 0; i < 3; i++) await new Promise((r) => setTimeout(r, 0));
  };

  function makeApp(withPii: boolean, extra?: (app: Hono) => void) {
    const app = new Hono();
    if (withPii) app.use('/v1/chat/completions', psPiiTelemetry());
    extra?.(app);
    app.use('/v1/chat/completions', psTelemetry());
    app.post('/v1/chat/completions', async (c) => {
      upstream = await c.req.json();
      return c.json({ model: 'gpt-4o-mini' });
    });
    return app;
  }

  const chat = (content: string) => ({
    model: 'gpt-4o-mini',
    messages: [{ role: 'user', content }],
  });

  test('reports category counts, never the text', async () => {
    const res = await post(makeApp(true), chat(PROMPT));
    expect(res.status).toBe(200);
    await flush();
    const ev = sent.events[0];
    expect(ev.detected_pii_extended).toEqual({
      person_name: 1,
      postal_address: 1,
    });
    expect(JSON.stringify(sent)).not.toContain(NAME);
    expect(JSON.stringify(sent)).not.toContain('Hauptstraße');
  });

  test('the request reaches the handler unchanged', async () => {
    await post(makeApp(true), chat(PROMPT));
    await flush();
    expect(upstream).toEqual(chat(PROMPT));
  });

  test('off (not mounted): no field, as before', async () => {
    await post(makeApp(false), chat(PROMPT));
    await flush();
    expect(sent.events[0]).not.toHaveProperty('detected_pii_extended');
  });

  test('nothing found: no field', async () => {
    await post(makeApp(true), chat('What is the capital of France?'));
    await flush();
    expect(sent.events[0]).not.toHaveProperty('detected_pii_extended');
  });

  test('scans the prompt as sent, before pseudonymisation', async () => {
    const app = makeApp(true, (a) =>
      a.use(
        '/v1/chat/completions',
        psPseudonymise(() => ({ enabled: true, onUnsupported: 'refuse' }), {})
      )
    );
    await post(app, chat('mail kari@example.no please'));
    await flush();
    expect(JSON.stringify(upstream)).not.toContain('kari@example.no');
    expect(sent.events[0].detected_pii_extended).toEqual({ email: 1 });
    expect(JSON.stringify(sent)).not.toContain('kari@example.no');
  });

  test('a streamed answer: reported once the stream ends', async () => {
    const sse =
      'data: {"model":"gpt-4o","choices":[{"delta":{"content":"Hi"},"finish_reason":"stop"}]}\n\n' +
      'data: [DONE]\n\n';
    const app = new Hono();
    app.use('/v1/chat/completions', psPiiTelemetry());
    app.use('/v1/chat/completions', psTelemetry());
    app.post(
      '/v1/chat/completions',
      () =>
        new Response(sse, { headers: { 'content-type': 'text/event-stream' } })
    );
    const res = await post(app, { ...chat(PROMPT), stream: true });
    expect(await res.text()).toBe(sse);
    await flush();
    const ev = sent.events[0];
    expect(ev.stream).toBe(true);
    expect(ev.detected_pii_extended).toEqual({
      person_name: 1,
      postal_address: 1,
    });
  });

  test('a body that is not JSON passes through unscanned', async () => {
    const app = new Hono();
    app.use('/v1/chat/completions', psPiiTelemetry());
    app.use('/v1/chat/completions', psTelemetry());
    app.post('/v1/chat/completions', (c) => c.json({ model: 'm' }));
    const res = await post(app, '{not json', 'application/json');
    expect(res.status).toBe(200);
    await flush();
    expect(sent.events[0]).not.toHaveProperty('detected_pii_extended');
  });
});
