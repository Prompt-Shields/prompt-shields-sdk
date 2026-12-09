/**
 * Reversible pseudonymisation on the whole gateway app (#350 acceptance).
 *
 * For Chat Completions, Responses and Anthropic Messages, JSON and SSE
 * (with placeholders split across events and the byte stream cut into
 * pieces as small as one byte, inside the 3-byte `⟦`), and with tool-call
 * arguments both in the request history and in the answer:
 *
 * - no original value leaves the gateway except in the response to the
 *   client: every outbound request (provider, collector telemetry, payload
 *   logging in `full` mode, OTLP traces with content capture) and every
 *   line written to the console, stdout and stderr (security events log
 *   included) is checked;
 * - the client gets every value back, across chunk boundaries;
 * - with the switch off (no section, `enabled: false`, or only a team
 *   section the call does not name) the provider request and the client
 *   response are byte-identical to an app without the middleware at all.
 */
jest.mock('jose', () => ({}));

import {
  COLLECTOR,
  OTEL,
  events,
  resetHarness,
  until,
  upstream,
  upstreamCalls,
  UpstreamCall,
  virtualKeyCollector,
} from './harness';
import { defaultResolver } from '../../middlewares/psVirtualKeys/resolver';
import { poolState } from '../../middlewares/psVirtualKeys/pool';
import { __resetSemanticCacheForTests } from '../../middlewares/cache/semantic';
import {
  parsePolicyBundle,
  setCentralPolicy,
} from '../../middlewares/policyPull/state';
import { CLOSE, OPEN } from '../../middlewares/psPseudonymise/core';

process.env.PS_OTEL_CAPTURE_CONTENT = 'true';
process.env.PS_SECURITY_EVENTS_LOG = 'true';

// eslint-disable-next-line @typescript-eslint/no-var-requires
const app = require('../../index').default;

const EMAIL = 'kari.nordmann@example.no';
const PHONE = '555-123-4567';
const CARD = '4111 1111 1111 1111';
const ORIGINALS = [EMAIL, PHONE, CARD];
const TOKEN_RE = new RegExp(`${OPEN}([A-Z_]+)_(\\d+)${CLOSE}`, 'g');

// ── Everything that leaves the gateway, and everything it writes ────────────

const outbound: { url: string; text: string }[] = [];
const harnessFetch = global.fetch;
global.fetch = jest.fn(async (input: any, init: any = {}) => {
  const url = typeof input === 'string' ? input : input.url;
  const body = init?.body;
  const text =
    typeof body === 'string'
      ? body
      : body instanceof Uint8Array
        ? new TextDecoder().decode(body)
        : body === undefined
          ? ''
          : String(body);
  const headers: string[] = [];
  new Headers(init?.headers ?? {}).forEach((v, k) =>
    headers.push(`${k}: ${v}`)
  );
  outbound.push({ url, text: `${url}\n${headers.join('\n')}\n${text}` });
  // Payload logging (#352) posts here; the harness only knows /ingest.
  if (url === `${COLLECTOR}/ingest/payloads`)
    return new Response('{}', { status: 202 });
  return harnessFetch(input, init);
}) as any;

const written: string[] = [];
const spies: jest.SpyInstance[] = [];
beforeEach(() => {
  resetHarness();
  outbound.length = 0;
  written.length = 0;
  const keep = (...args: any[]) => {
    written.push(
      args
        .map((a) => {
          if (typeof a === 'string') return a;
          try {
            return JSON.stringify(a) ?? String(a);
          } catch {
            return String(a);
          }
        })
        .join(' ')
    );
  };
  for (const m of ['log', 'info', 'warn', 'error', 'debug'] as const)
    spies.push(jest.spyOn(console, m).mockImplementation(keep));
  for (const s of [process.stdout, process.stderr])
    spies.push(
      jest.spyOn(s, 'write').mockImplementation((chunk: any) => {
        written.push(String(chunk));
        return true;
      })
    );
});
afterEach(() => {
  spies.splice(0).forEach((s) => s.mockRestore());
  clearPolicy();
});

// Where policies are set: this app's, and the bare app's (its own modules).
const setters: ((p: any) => void)[] = [setCentralPolicy];
const clearPolicy = () => setters.forEach((set) => set(undefined));

const policy = (
  sections: Record<string, unknown>,
  teams: Record<string, unknown> = {}
) => {
  const bundle = {
    schema: 'ps-policy-bundle.v1',
    tenant: {
      version: 'default@1',
      sections,
      ...((sections.pseudonymisation as any)?.enabled
        ? { required: ['pseudonymisation'] }
        : {}),
    },
    teams,
    projects: {},
    payload_logging: {
      mode: 'full',
      sample_rate: 1,
      on_error_only: false,
      routes: [],
      sample_key: 'regression',
    },
  };
  for (const set of setters) set(parsePolicyBundle(bundle));
};

// ── Providers that answer with the placeholders they were sent ──────────────

/** The placeholder minted for `kind` in what the provider received. */
function tokenIn(call: UpstreamCall, kind: string): string {
  const sent = JSON.stringify(call.body);
  for (const m of sent.matchAll(TOKEN_RE)) if (m[1] === kind) return m[0];
  // Switch off: the provider got the value and echoes it.
  return { EMAIL, PHONE, CREDIT_CARD: CARD }[kind] as string;
}

/** An SSE response cut into `split`-byte pieces (0: one piece). */
function sseBytes(text: string, split: number): Response {
  const bytes = new TextEncoder().encode(text);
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
    { status: 200, headers: { 'content-type': 'text/event-stream' } }
  );
}

/** `s` cut in the middle of every placeholder in it. */
const halves = (s: string): string[] => {
  const out: string[] = [];
  let last = 0;
  for (const m of s.matchAll(TOKEN_RE)) {
    const mid = (m.index as number) + Math.ceil(m[0].length / 2);
    out.push(s.slice(last, mid));
    last = mid;
  }
  out.push(s.slice(last));
  return out.filter(Boolean);
};

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  });

const usage = { prompt_tokens: 20, completion_tokens: 10, total_tokens: 30 };

interface Surface {
  path: string;
  url: RegExp;
  headers: Record<string, string>;
  body: (stream: boolean) => any;
  answer: (call: UpstreamCall, stream: boolean, split: number) => Response;
  /** The answer's text and tool arguments as the client got them. */
  read: (
    res: Response,
    stream: boolean
  ) => Promise<{ text: string; args: any }>;
}

const sseData = (raw: string) =>
  raw
    .split(/\n\n/)
    .flatMap((b) => b.split('\n').filter((l) => l.startsWith('data: ')))
    .map((l) => l.slice(6))
    .filter((d) => d !== '[DONE]')
    .map((d) => JSON.parse(d));

const OPENAI = {
  'x-portkey-config': JSON.stringify({
    provider: 'openai',
    api_key: 'sk-regression',
  }),
};

const SURFACES: Record<string, Surface> = {
  chat: {
    path: '/v1/chat/completions',
    url: /api\.openai\.com\/v1\/chat\/completions$/,
    headers: OPENAI,
    body: (stream) => ({
      model: 'gpt-4o-mini',
      stream,
      messages: [
        { role: 'system', content: `Account owner: ${EMAIL}` },
        { role: 'user', content: `Text ${PHONE} about card ${CARD}` },
        {
          role: 'assistant',
          content: null,
          tool_calls: [
            {
              id: 'call_1',
              type: 'function',
              function: {
                name: 'lookup',
                arguments: JSON.stringify({ email: EMAIL, phone: PHONE }),
              },
            },
          ],
        },
        { role: 'tool', tool_call_id: 'call_1', content: `found ${CARD}` },
      ],
    }),
    answer: (call, stream, split) => {
      const e = tokenIn(call, 'EMAIL');
      const p = tokenIn(call, 'PHONE');
      const text = `Sent to ${e} and ${p}.`;
      const args = JSON.stringify({ to: e, phone: p });
      if (!stream)
        return json({
          id: 'chatcmpl-1',
          object: 'chat.completion',
          model: 'gpt-4o-mini',
          choices: [
            {
              index: 0,
              message: {
                role: 'assistant',
                content: text,
                tool_calls: [
                  {
                    id: 'call_2',
                    type: 'function',
                    function: { name: 'send', arguments: args },
                  },
                ],
              },
              finish_reason: 'tool_calls',
            },
          ],
          usage,
        });
      const chunk = (delta: any, finish: string | null = null) =>
        `data: ${JSON.stringify({
          id: 'chatcmpl-1',
          object: 'chat.completion.chunk',
          model: 'gpt-4o-mini',
          choices: [{ index: 0, delta, finish_reason: finish }],
        })}\n\n`;
      const events = [
        chunk({ role: 'assistant', content: '' }),
        ...halves(text).map((t) => chunk({ content: t })),
        chunk({
          tool_calls: [
            {
              index: 0,
              id: 'call_2',
              type: 'function',
              function: { name: 'send', arguments: '' },
            },
          ],
        }),
        ...halves(args).map((a) =>
          chunk({ tool_calls: [{ index: 0, function: { arguments: a } }] })
        ),
        chunk({}, 'tool_calls'),
        `data: ${JSON.stringify({ id: 'chatcmpl-1', object: 'chat.completion.chunk', model: 'gpt-4o-mini', choices: [], usage })}\n\n`,
        'data: [DONE]\n\n',
      ];
      return sseBytes(events.join(''), split);
    },
    read: async (res, stream) => {
      if (!stream) {
        const m = ((await res.json()) as any).choices[0].message;
        return {
          text: m.content,
          args: JSON.parse(m.tool_calls[0].function.arguments),
        };
      }
      let text = '';
      let args = '';
      for (const c of sseData(await res.text()))
        for (const ch of c.choices ?? []) {
          text += ch.delta?.content ?? '';
          for (const tc of ch.delta?.tool_calls ?? [])
            args += tc.function?.arguments ?? '';
        }
      return { text, args: JSON.parse(args) };
    },
  },

  responses: {
    path: '/v1/responses',
    url: /api\.openai\.com\/v1\/responses$/,
    headers: OPENAI,
    body: (stream) => ({
      model: 'gpt-4o-mini',
      stream,
      instructions: `Act for ${EMAIL}`,
      input: [
        { role: 'user', content: `Text ${PHONE} about card ${CARD}` },
        {
          type: 'function_call',
          call_id: 'call_1',
          name: 'lookup',
          arguments: JSON.stringify({ email: EMAIL }),
        },
        {
          type: 'function_call_output',
          call_id: 'call_1',
          output: `found ${PHONE}`,
        },
      ],
    }),
    answer: (call, stream, split) => {
      const e = tokenIn(call, 'EMAIL');
      const p = tokenIn(call, 'PHONE');
      const text = `Sent to ${e} and ${p}.`;
      const args = JSON.stringify({ to: e, phone: p });
      const output = [
        {
          type: 'message',
          id: 'msg_1',
          role: 'assistant',
          status: 'completed',
          content: [{ type: 'output_text', text, annotations: [] }],
        },
        {
          type: 'function_call',
          id: 'fc_1',
          call_id: 'call_2',
          name: 'send',
          arguments: args,
          status: 'completed',
        },
      ];
      const response = {
        id: 'resp_1',
        object: 'response',
        status: 'completed',
        model: 'gpt-4o-mini',
        output,
        usage: { input_tokens: 20, output_tokens: 10, total_tokens: 30 },
      };
      if (!stream) return json(response);
      const ev = (e: any) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`;
      const events = [
        ev({
          type: 'response.created',
          response: { ...response, status: 'in_progress', output: [] },
        }),
        ...halves(text).map((d) =>
          ev({
            type: 'response.output_text.delta',
            item_id: 'msg_1',
            output_index: 0,
            content_index: 0,
            delta: d,
          })
        ),
        ev({
          type: 'response.output_text.done',
          item_id: 'msg_1',
          output_index: 0,
          content_index: 0,
          text,
        }),
        ...halves(args).map((d) =>
          ev({
            type: 'response.function_call_arguments.delta',
            item_id: 'fc_1',
            output_index: 1,
            delta: d,
          })
        ),
        ev({
          type: 'response.function_call_arguments.done',
          item_id: 'fc_1',
          output_index: 1,
          arguments: args,
        }),
        ev({ type: 'response.completed', response }),
      ];
      return sseBytes(events.join(''), split);
    },
    read: async (res, stream) => {
      if (!stream) {
        const r = (await res.json()) as any;
        return {
          text: r.output[0].content[0].text,
          args: JSON.parse(r.output[1].arguments),
        };
      }
      let text = '';
      let args = '';
      let completed: any;
      for (const e of sseData(await res.text())) {
        if (e.type === 'response.output_text.delta') text += e.delta;
        if (e.type === 'response.function_call_arguments.delta')
          args += e.delta;
        if (e.type === 'response.completed') completed = e.response;
      }
      // The final response object is restored too.
      expect(completed.output[0].content[0].text).toBe(text);
      expect(JSON.parse(completed.output[1].arguments)).toEqual(
        JSON.parse(args)
      );
      return { text, args: JSON.parse(args) };
    },
  },

  messages: {
    path: '/v1/messages',
    url: /api\.anthropic\.com\/v1\/messages$/,
    headers: {
      'x-portkey-config': JSON.stringify({
        provider: 'anthropic',
        api_key: 'sk-ant-regression',
      }),
      'anthropic-version': '2023-06-01',
    },
    body: (stream) => ({
      model: 'claude-sonnet-4-5',
      max_tokens: 256,
      stream,
      system: `Account owner: ${EMAIL}`,
      messages: [
        { role: 'user', content: `Text ${PHONE} about card ${CARD}` },
        {
          role: 'assistant',
          content: [
            {
              type: 'tool_use',
              id: 'toolu_1',
              name: 'lookup',
              input: { email: EMAIL },
            },
          ],
        },
        {
          role: 'user',
          content: [
            {
              type: 'tool_result',
              tool_use_id: 'toolu_1',
              content: `found ${PHONE}`,
            },
          ],
        },
      ],
    }),
    answer: (call, stream, split) => {
      const e = tokenIn(call, 'EMAIL');
      const p = tokenIn(call, 'PHONE');
      const text = `Sent to ${e} and ${p}.`;
      const input = { to: e, phone: p };
      if (!stream)
        return json({
          id: 'msg_1',
          type: 'message',
          role: 'assistant',
          model: 'claude-sonnet-4-5',
          content: [
            { type: 'text', text },
            { type: 'tool_use', id: 'toolu_2', name: 'send', input },
          ],
          stop_reason: 'tool_use',
          usage: { input_tokens: 20, output_tokens: 10 },
        });
      const ev = (e: any) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`;
      const events = [
        ev({
          type: 'message_start',
          message: {
            id: 'msg_1',
            type: 'message',
            role: 'assistant',
            model: 'claude-sonnet-4-5',
            content: [],
            stop_reason: null,
            usage: { input_tokens: 20, output_tokens: 1 },
          },
        }),
        ev({
          type: 'content_block_start',
          index: 0,
          content_block: { type: 'text', text: '' },
        }),
        ...halves(text).map((t) =>
          ev({
            type: 'content_block_delta',
            index: 0,
            delta: { type: 'text_delta', text: t },
          })
        ),
        ev({ type: 'content_block_stop', index: 0 }),
        ev({
          type: 'content_block_start',
          index: 1,
          content_block: {
            type: 'tool_use',
            id: 'toolu_2',
            name: 'send',
            input: {},
          },
        }),
        ...halves(JSON.stringify(input)).map((j) =>
          ev({
            type: 'content_block_delta',
            index: 1,
            delta: { type: 'input_json_delta', partial_json: j },
          })
        ),
        ev({ type: 'content_block_stop', index: 1 }),
        ev({
          type: 'message_delta',
          delta: { stop_reason: 'tool_use' },
          usage: { output_tokens: 10 },
        }),
        ev({ type: 'message_stop' }),
      ];
      return sseBytes(events.join(''), split);
    },
    read: async (res, stream) => {
      if (!stream) {
        const m = (await res.json()) as any;
        return { text: m.content[0].text, args: m.content[1].input };
      }
      let text = '';
      let args = '';
      for (const e of sseData(await res.text())) {
        if (e.type !== 'content_block_delta') continue;
        text += e.delta.text ?? '';
        args += e.delta.partial_json ?? '';
      }
      return { text, args: JSON.parse(args) };
    },
  },
};

const send = (
  s: Surface,
  stream: boolean,
  extra: Record<string, string> = {},
  replace = false
) =>
  app.request(s.path, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      ...(replace ? {} : s.headers),
      ...extra,
    },
    body: JSON.stringify(s.body(stream)),
  }) as Promise<Response>;

const CASES: [string, boolean, number][] = [];
for (const name of Object.keys(SURFACES)) {
  CASES.push([name, false, 0]);
  for (const split of [0, 1, 2, 5]) CASES.push([name, true, split]);
}

/**
 * `t` with \u escapes decoded, URL-encoding decoded (where it decodes) and
 * whitespace removed, so a value that left in another spelling is found.
 */
function normalised(t: string): string {
  let out = t.replace(/\\u([0-9a-fA-F]{4})/g, (_m, h) =>
    String.fromCharCode(parseInt(h, 16))
  );
  out = out.replace(/(%[0-9a-fA-F]{2})+/g, (m) => {
    try {
      return decodeURIComponent(m);
    } catch {
      return m;
    }
  });
  return out.replace(/\s+/g, '');
}
const SPELLINGS = ORIGINALS.flatMap((v) => [
  v,
  encodeURIComponent(v),
  v.replace(/\s+/g, ''),
]);
const STRIPPED = ORIGINALS.map((v) => v.replace(/\s+/g, ''));
const leaks = (texts: string[]) =>
  texts.filter(
    (t) =>
      SPELLINGS.some((v) => t.includes(v)) ||
      STRIPPED.some((v) => normalised(t).includes(v))
  );

test('leaks() finds values in other spellings', () => {
  expect(leaks(['ok ⟦EMAIL_1⟧ 555 0100'])).toEqual([]);
  for (const t of [
    EMAIL,
    'kari.nordmann\\u0040example.no',
    JSON.stringify(EMAIL).replace(/./g, (ch) =>
      ch === '"' ? '' : `\\u${ch.charCodeAt(0).toString(16).padStart(4, '0')}`
    ),
    encodeURIComponent(EMAIL),
    '4111111111111111',
    '4111 1111\n1111 1111',
    'tel%3A555-123-4567',
  ])
    expect(leaks([t])).toEqual([t]);
});

/**
 * One pseudonymised call on `s`: the client gets every value back, and no
 * value is in anything that left the gateway or that it wrote.
 */
async function expectPseudonymised(
  s: Surface,
  stream: boolean,
  split: number,
  extra: Record<string, string> = {},
  replace = false
) {
  upstream(s.url, (call) => s.answer(call, stream, split));

  const res = await send(s, stream, extra, replace);
  expect(res.status).toBe(200);
  expect(res.headers.get('x-ps-pseudonymised')).toBe('3');
  // Restored for the client, across every chunk boundary.
  const got = await s.read(res, stream);
  expect(got.text).toBe(`Sent to ${EMAIL} and ${PHONE}.`);
  expect(got.args).toMatchObject({ to: EMAIL, phone: PHONE });

  // Wait for what is sent after the response: telemetry, the payload log.
  await until(() => events.length > 0, 'telemetry event');
  await until(
    () => outbound.some((o) => o.url.endsWith('/ingest/payloads')),
    'payload log'
  );
  // The OTel span (content is captured for JSON answers only).
  await until(
    () =>
      outbound.some(
        (o) =>
          o.url === OTEL &&
          (stream || o.text.includes(`${OPEN}EMAIL_1${CLOSE}`))
      ),
    'OTel span'
  );
  await new Promise((r) => setTimeout(r, 20));

  // Positive controls: the provider got placeholders (system prompt,
  // user text and tool-call arguments in the history), and the payload
  // log and telemetry were really captured.
  expect(upstreamCalls).toHaveLength(1);
  const provider = outbound.filter((o) => s.url.test(o.url));
  expect(provider).toHaveLength(1);
  for (const kind of ['EMAIL_1', 'PHONE_1', 'CREDIT_CARD_1'])
    expect(provider[0].text).toContain(`${OPEN}${kind}${CLOSE}`);
  const payload = outbound.find((o) => o.url.endsWith('/ingest/payloads'))!;
  expect(payload.text).toContain(`${OPEN}EMAIL_1${CLOSE}`);
  expect(events[0].pseudonymised_entities).toBe(3);

  // Nothing that left the gateway, and nothing it wrote, holds a value.
  expect(leaks(outbound.map((o) => o.text))).toEqual([]);
  expect(leaks(written)).toEqual([]);
  expect(
    written.some((w) => w.includes('"event.name":"pii.pseudonymised"'))
  ).toBe(true);
}

describe('switch on: originals reach only the client', () => {
  test.each(CASES)(
    '%s (stream: %s, %d-byte pieces)',
    async (name, stream, split) => {
      policy({ pseudonymisation: { version: 1, enabled: true } });
      await expectPseudonymised(SURFACES[name], stream, split);
    }
  );
});

// A team whose own policy turns pseudonymisation on (the tenant's is off).
const TEAM_ID = '01900000-0000-7000-8000-00000000aaaa';
const teamOn = () =>
  policy(
    {},
    {
      [TEAM_ID]: {
        name: 'eng',
        version: 'default@1+eng@1',
        sections: { pseudonymisation: { version: 1, enabled: true } },
        required: ['pseudonymisation', 'pseudonymisation_scoped'],
      },
    }
  );

describe('switch on for a team only', () => {
  test.each(CASES.filter(([, , split]) => split !== 1))(
    'named in X-PS-Team: %s (stream: %s, %d-byte pieces)',
    async (name, stream, split) => {
      teamOn();
      await expectPseudonymised(SURFACES[name], stream, split, {
        'x-ps-team': 'eng',
      });
    }
  );

  describe('by a virtual key bound to the team', () => {
    const VK = 'ps-vk-pseudo-0123456789abcdefghijklmnopqrstuvwxyz';
    beforeEach(() => {
      defaultResolver.clear();
      poolState.reset();
      process.env.PS_VIRTUAL_KEYS_ENABLED = 'true';
      process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP = 'true';
    });
    afterEach(() => {
      delete process.env.PS_VIRTUAL_KEYS_ENABLED;
      delete process.env.PS_VIRTUAL_KEYS_ALLOW_HTTP;
    });
    test.each([
      [false, 0],
      [true, 1],
    ])('chat (stream: %s, %d-byte pieces)', async (stream, split) => {
      teamOn();
      virtualKeyCollector(() =>
        json({
          active: true,
          cache_ttl_seconds: 30,
          virtual_key: {
            id: 'vk-1',
            name: 'pseudo',
            team_id: TEAM_ID,
            project_id: null,
            principal_id: null,
            user_id: null,
            allowed_models: null,
            strategy: 'round_robin',
            expires_at: null,
          },
          credentials: [
            {
              id: 'c1',
              provider: 'openai',
              label: 'c1',
              key_fingerprint: '0123456789abcdef',
              api_key: 'sk-proj-pool-one-0001',
            },
          ],
          unavailable_credentials: [],
        })
      );
      // The caller names another team: the key's binding wins.
      await expectPseudonymised(
        SURFACES.chat,
        stream,
        split,
        {
          authorization: `Bearer ${VK}`,
          'x-portkey-provider': 'openai',
          'x-ps-team': 'ops',
        },
        true
      );
    });
  });
});

describe('semantic cache', () => {
  const SEMANTIC_ENV = [
    'PS_SEMANTIC_CACHE_EMBEDDER',
    'PS_SEMANTIC_CACHE_THRESHOLD',
    'PS_SEMANTIC_CACHE_ALLOW_PII',
    'PS_SEMANTIC_CACHE_MAX_SENSITIVITY',
  ];
  beforeEach(() => {
    __resetSemanticCacheForTests();
    process.env.PS_SEMANTIC_CACHE_EMBEDDER = 'local';
    process.env.PS_SEMANTIC_CACHE_THRESHOLD = '0.9';
    // A deployment that lets prompts with personal data into the semantic
    // cache: the case where the two kinds of call could meet.
    process.env.PS_SEMANTIC_CACHE_ALLOW_PII = 'true';
    process.env.PS_SEMANTIC_CACHE_MAX_SENSITIVITY = 'restricted';
  });
  afterEach(() => {
    for (const k of SEMANTIC_ENV) delete process.env[k];
    __resetSemanticCacheForTests();
  });

  const HEADERS = {
    'content-type': 'application/json',
    'x-portkey-provider': 'openai',
    authorization: 'Bearer sk-regression',
    'x-ps-cache': 'semantic',
  };
  // Long enough that the address is a small part of what is embedded.
  const PROMPT =
    'Please draft a short, friendly reminder about the quarterly invoice ' +
    'that is due next Friday. Mention the invoice number, the amount due, ' +
    'the payment terms we agreed on last spring, the bank details on file, ' +
    'and thank them for being a loyal customer for many years. Keep it ' +
    'under one hundred words, sign it from the accounts team, and send it to ';
  const ask = (to: string, extra: Record<string, string> = {}) =>
    app.request('/v1/chat/completions', {
      method: 'POST',
      headers: { ...HEADERS, ...extra },
      body: JSON.stringify({
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: PROMPT + to }],
      }),
    }) as Promise<Response>;

  test("a pseudonymised call never gets a plain call's cached answer, nor the reverse", async () => {
    const OTHER = 'ola.hansen@example.no';
    let n = 0;
    upstream(SURFACES.chat.url, (call) => {
      const to = tokenIn(call, 'EMAIL');
      const sent = JSON.stringify(call.body);
      return json({
        id: `chatcmpl-${++n}`,
        object: 'chat.completion',
        model: 'gpt-4o-mini',
        choices: [
          {
            index: 0,
            message: {
              role: 'assistant',
              content: `Reminder sent to ${sent.includes(OTHER) ? OTHER : to}.`,
            },
            finish_reason: 'stop',
          },
        ],
        usage,
      });
    });
    // A plain call (pseudonymisation off) about another person: cached.
    const plain = await ask(OTHER);
    expect(((await plain.json()) as any).choices[0].message.content).toBe(
      `Reminder sent to ${OTHER}.`
    );
    // The same plain prompt again is a semantic hit (the cache is on).
    const again = await ask(OTHER);
    expect(again.headers.get('x-portkey-cache-status')).toMatch(/HIT/);
    await again.text();

    // A near-duplicate from a pseudonymised caller: not served the plain
    // answer (another person's value); it goes to the provider.
    const pseudo = await ask(EMAIL, { 'x-ps-pseudonymise': 'true' });
    const content = ((await pseudo.json()) as any).choices[0].message.content;
    expect(content).not.toContain(OTHER);
    expect(content).toBe(`Reminder sent to ${EMAIL}.`);
    expect(pseudo.headers.get('x-portkey-cache-status')).not.toMatch(/HIT/);
    expect(upstreamCalls).toHaveLength(2);
    expect(JSON.stringify(upstreamCalls[1].body)).toContain(
      `${OPEN}EMAIL_1${CLOSE}`
    );

    // A plain call is never served the pseudonymised answer (placeholders).
    const plain2 = await ask('ola@example.org');
    const text2 = ((await plain2.json()) as any).choices[0].message.content;
    expect(text2).not.toContain(OPEN);
  });
});

describe('switch off: byte-identical to a gateway without pseudonymisation', () => {
  // The same app with psPseudonymise replaced by a pass-through.
  let bare: any;
  beforeAll(() => {
    jest.isolateModules(() => {
      jest.doMock('../../middlewares/psPseudonymise', () => ({
        ...jest.requireActual('../../middlewares/psPseudonymise'),
        psPseudonymise: () => (_c: any, next: any) => next(),
      }));
      bare = require('../../index').default;
      setters.push(
        require('../../middlewares/policyPull/state').setCentralPolicy
      );
    });
  });

  // Per-request values (ids, timing, trace context) differ between runs.
  const VOLATILE =
    /^(date|x-ps-call-id|traceparent|tracestate|x-portkey-trace-id|x-request-id|x-ps-request-id|request-id|x-ps-latency.*|server-timing)$/;
  const stable = (h: Headers) =>
    [...h.entries()].filter(([k]) => !VOLATILE.test(k)).sort();

  async function run(
    target: any,
    s: Surface,
    stream: boolean,
    split: number,
    extra = {}
  ) {
    resetHarness();
    outbound.length = 0;
    upstream(s.url, (call) => s.answer(call, stream, split));
    const res: Response = await target.request(s.path, {
      method: 'POST',
      headers: { 'content-type': 'application/json', ...s.headers, ...extra },
      body: JSON.stringify(s.body(stream)),
    });
    const body = new Uint8Array(await res.arrayBuffer());
    const provider = outbound.filter((o) => s.url.test(o.url));
    expect(provider).toHaveLength(1);
    const sent = upstreamCalls[0];
    return {
      status: res.status,
      headers: stable(res.headers),
      body: Buffer.from(body).toString('base64'),
      providerBody: provider[0].text.split('\n').pop(),
      providerHeaders: Object.entries(sent.headers)
        .filter(([k]) => !VOLATILE.test(k))
        .sort(),
    };
  }

  const OFF: [string, () => void, Record<string, string>][] = [
    ['no section', clearPolicy, {}],
    [
      'enabled: false',
      () => policy({ pseudonymisation: { version: 1, enabled: false } }),
      {},
    ],
    [
      'a team section the call does not name',
      () =>
        policy(
          {},
          {
            't-1': {
              name: 'eng',
              version: 'default@1+eng@1',
              sections: { pseudonymisation: { version: 1, enabled: true } },
              required: ['pseudonymisation', 'pseudonymisation_scoped'],
            },
          }
        ),
      { 'x-ps-team': 'ops' },
    ],
  ];

  const OFF_CASES: [string, string, boolean, number][] = [];
  for (const [label] of OFF)
    for (const name of Object.keys(SURFACES))
      for (const [stream, split] of [
        [false, 0],
        [true, 3],
      ] as const)
        OFF_CASES.push([label, name, stream, split]);

  test.each(OFF_CASES)(
    '%s: %s (stream: %s)',
    async (label, name, stream, split) => {
      const [, set, extra] = OFF.find(([l]) => l === label)!;
      const s = SURFACES[name];
      set();
      const without = await run(bare, s, stream, split, extra);
      const withMw = await run(app, s, stream, split, extra);
      expect(withMw).toEqual(without);
      // The provider got the values as written: nothing was replaced.
      for (const v of ORIGINALS) expect(withMw.providerBody).toContain(v);
      expect(withMw.headers.some(([k]) => k === 'x-ps-pseudonymised')).toBe(
        false
      );
    }
  );
});
