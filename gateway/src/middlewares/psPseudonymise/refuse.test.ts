/**
 * psPseudonymise (#36): what refuse mode refuses, shared with the SDK
 * (schemas/pseudonymisation/refuse.v1.json, generated from the SDK's
 * unsupported_reason and checked there by
 * packages/sdk/tests/test_pseudonymise_refuse.py): content the gateway
 * cannot see (file-id, URL and base64 documents and files, audio) and
 * gateway configs it cannot check (saved config ids, configs nested too
 * deeply). Passthrough mode sends them as they are.
 */
import * as fs from 'fs';
import * as path from 'path';
import { Hono } from 'hono';
import { PseudonymisationSettings } from './config';
import {
  bodyRefusal,
  configOverrideParams,
  configUnresolved,
  psPseudonymise,
} from './index';
import { _resetSecurityEventsForTests } from '../psSecurityEvents';
import { getMimeType } from '../../providers/google-vertex-ai/utils';

const ROOT = path.resolve(__dirname, '../../../..');
const VECTORS = JSON.parse(
  fs.readFileSync(
    path.join(ROOT, 'schemas/pseudonymisation/refuse.v1.json'),
    'utf8'
  )
);
const CASES: [string, any][] = VECTORS.cases.map((c: any) => [c.name, c]);

const EMAIL = 'kari@example.no';
const ON: PseudonymisationSettings = { enabled: true, onUnsupported: 'refuse' };
const PASS: PseudonymisationSettings = {
  enabled: true,
  onUnsupported: 'passthrough',
};
const PATHS: Record<string, string> = {
  chat: '/v1/chat/completions',
  messages: '/v1/messages',
  responses: '/v1/responses',
  completions: '/v1/completions',
  embeddings: '/v1/embeddings',
};

describe('refuse vectors (shared with the SDK)', () => {
  test('there are cases for every reason and for every surface', () => {
    const reasons = new Set(
      VECTORS.cases.map((c: any) => c.expected?.reason ?? null)
    );
    for (const r of [
      null,
      'unseen_content',
      'provider_side_tools',
      'provider_state',
      'token_input',
    ])
      expect(reasons.has(r)).toBe(true);
    const surfaces = new Set(VECTORS.cases.map((c: any) => c.surface));
    expect([...surfaces].sort()).toEqual(Object.keys(PATHS).sort());
  });

  test.each(CASES)('%s', (_name, c) => {
    const before = JSON.stringify(c.body);
    const got = bodyRefusal(c.surface, c.body, c.overrides ?? []);
    expect(JSON.stringify(c.body)).toBe(before); // read only
    if (c.expected === null) expect(got).toBeUndefined();
    else {
      expect(got?.reason).toBe(c.expected.reason);
      expect(got?.message).toContain(c.expected.what);
    }
  });
});

function makeApp(settings: PseudonymisationSettings) {
  const seen: { called: boolean; raw?: string } = { called: false };
  const app = new Hono();
  app.use(
    '*',
    psPseudonymise(() => settings, {})
  );
  app.all('*', async (c) => {
    seen.called = true;
    seen.raw = await c.req.text();
    return c.json({ choices: [{ message: { content: 'ok' } }] });
  });
  return { app, seen };
}

const post = (
  app: Hono,
  p: string,
  body: unknown,
  headers: Record<string, string> = {}
) =>
  app.request(p, {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...headers },
    body: JSON.stringify(body),
  });

const pdf = {
  role: 'user',
  content: [
    { type: 'text', text: `Summarise this for ${EMAIL}` },
    {
      type: 'document',
      source: { type: 'url', url: 'https://example.com/a.pdf' },
    },
  ],
};

describe('unseen content in the middleware', () => {
  beforeEach(() => _resetSecurityEventsForTests());

  test.each(CASES.filter(([, c]) => c.expected !== null))(
    'refused before any upstream call: %s',
    async (_name, c) => {
      const { app, seen } = makeApp(ON);
      const headers: Record<string, string> = {};
      if (c.overrides)
        headers['x-portkey-config'] = JSON.stringify({
          targets: c.overrides.map((o: any) => ({ override_params: o })),
        });
      const res = await post(
        app,
        PATHS[c.surface],
        { model: 'm', ...c.body },
        headers
      );
      expect(res.status).toBe(400);
      const err = ((await res.json()) as any).error;
      expect(err.code).toBe('pseudonymisation_unsupported');
      expect(err.message).toContain(c.expected.what);
      expect(seen.called).toBe(false);
    }
  );

  test.each(CASES.filter(([, c]) => c.expected === null))(
    'sent: %s',
    async (_name, c) => {
      const { app, seen } = makeApp(ON);
      const res = await post(app, PATHS[c.surface], { model: 'm', ...c.body });
      expect(res.status).toBe(200);
      expect(seen.called).toBe(true);
    }
  );

  test('images are not refused (default) and the text is pseudonymised', async () => {
    const { app, seen } = makeApp(ON);
    const res = await post(app, '/v1/chat/completions', {
      model: 'm',
      messages: [
        {
          role: 'user',
          content: [
            { type: 'text', text: `who is ${EMAIL}?` },
            { type: 'image_url', image_url: { url: 'https://e.com/a.png' } },
          ],
        },
      ],
    });
    expect(res.status).toBe(200);
    expect(seen.raw).not.toContain(EMAIL);
  });

  test('passthrough mode sends unseen content, text still pseudonymised', async () => {
    const { app, seen } = makeApp(PASS);
    const res = await post(app, '/v1/messages', {
      model: 'm',
      messages: [pdf],
    });
    expect(res.status).toBe(200);
    expect(seen.called).toBe(true);
    expect(seen.raw).not.toContain(EMAIL);
    expect(seen.raw).toContain('https://example.com/a.pdf');
  });
});

describe('gateway configs that cannot be checked', () => {
  const body = {
    model: 'm',
    messages: [{ role: 'user', content: `mail ${EMAIL}` }],
  };

  test.each([
    ['pc-saved-config-id', 'a saved config id'],
    ['"pc-saved-config-id"', 'a saved config id'],
    ['[1, 2]', 'a saved config id'],
    ['not json {', 'a saved config id'],
  ])(
    'a saved config id is refused in refuse mode: %s',
    async (header, what) => {
      expect(configUnresolved(header)).toContain(what);
      const { app, seen } = makeApp(ON);
      const res = await post(app, '/v1/chat/completions', body, {
        'x-portkey-config': header,
      });
      expect(res.status).toBe(400);
      expect(((await res.json()) as any).error.message).toContain(what);
      expect(seen.called).toBe(false);
    }
  );

  test('a config nested deeper than the walk reads is refused', async () => {
    let config: any = { override_params: { messages: [] } };
    for (let i = 0; i < 40; i++) config = { targets: [config] };
    const header = JSON.stringify(config);
    // The walk would not find the deep override_params ...
    expect(configOverrideParams(header)).toEqual([]);
    // ... so the config is refused as a whole.
    expect(configUnresolved(header)).toContain('nested too deeply');
    const { app, seen } = makeApp(ON);
    const res = await post(app, '/v1/chat/completions', body, {
      'x-portkey-config': header,
    });
    expect(res.status).toBe(400);
    expect(seen.called).toBe(false);
  });

  // The handler camelCases config keys (src/utils.ts): any spelling that
  // becomes overrideParams is merged over the body, so it is checked too.
  test.each([
    ['override_Params', { messages: [{ role: 'user', content: EMAIL }] }],
    ['overrideParams', { messages: [{ role: 'user', content: EMAIL }] }],
    ['override_Params', { tools: [{ type: 'web_search_preview' }] }],
    ['override_Params', { previous_response_id: 'resp_1' }],
    ['overrideParams', { cached_content: 'projects/p/cachedContents/c' }],
  ])('%s spelling is refused: %j', async (key, op) => {
    const header = JSON.stringify({
      targets: [{ provider: 'openai', [key]: op }],
    });
    expect(configOverrideParams(header).length).toBeGreaterThan(0);
    const { app, seen } = makeApp(ON);
    const res = await post(app, '/v1/chat/completions', body, {
      'x-portkey-config': header,
    });
    expect(res.status).toBe(400);
    expect(seen.called).toBe(false);
  });

  test('the camelCased reading of override_Params is checked too', () => {
    const header = JSON.stringify({
      override_Params: { web_search_options: {}, user_id: 'u' },
    });
    const found = configOverrideParams(header);
    expect(found).toContainEqual({ web_search_options: {}, user_id: 'u' });
    expect(found).toContainEqual({ webSearchOptions: {}, userId: 'u' });
  });

  test('inline configs, blank headers and no config pass', async () => {
    expect(configUnresolved(undefined)).toBeUndefined();
    expect(configUnresolved('  ')).toBeUndefined();
    const inline = JSON.stringify({
      targets: [{ provider: 'openai', override_params: { model: 'x' } }],
    });
    expect(configUnresolved(inline)).toBeUndefined();
    const { app, seen } = makeApp(ON);
    const res = await post(app, '/v1/chat/completions', body, {
      'x-portkey-config': inline,
    });
    expect(res.status).toBe(200);
    expect(seen.raw).not.toContain(EMAIL);
  });

  test('passthrough mode does not refuse a saved config id', async () => {
    const { app, seen } = makeApp(PASS);
    const res = await post(app, '/v1/chat/completions', body, {
      'x-portkey-config': 'pc-saved-config-id',
    });
    expect(res.status).toBe(200);
    expect(seen.raw).not.toContain(EMAIL);
  });
});

describe('getMimeType agrees with the refuse-mode image check', () => {
  test.each([
    ['https://x/doc.png?x=.pdf', 'image/png'],
    ['https://x/doc.png#.pdf', 'image/png'],
    ['gs://b/a.pdf?sig=1', 'application/pdf'],
    ['https://x/a.jpeg', 'image/jpeg'],
    ['https://x/report', undefined],
  ])('%s', (url, mime) => {
    expect(getMimeType(url)).toBe(mime);
  });
});
