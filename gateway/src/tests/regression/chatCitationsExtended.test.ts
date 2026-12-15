/**
 * Opt-in citation mappings (#73, adapters/citationsExtended.ts), on
 * recorded fixtures against the whole gateway app, offline. Off by default;
 * on with `PS_CITATIONS_EXTENDED=true`, or per call with
 * `x-ps-citations: extended` when `PS_CITATIONS_EXTENDED=allow_header`.
 *
 * - Perplexity `search_results` / `citations` and `[n]` markers as Chat
 *   annotations, and as `web_search_result_location` for a Messages client.
 * - Anthropic → Chat client: encrypted index signed for the caller
 *   (PS_CITATIONS_SECRET) on the annotation; URL document citations as
 *   that URL.
 * - History: annotations whose signed index verifies back to Anthropic.
 * - Gemini grounding queries as web search blocks for a Messages client.
 */
jest.mock('jose', () => ({}));

import {
  json,
  post,
  resetHarness,
  sse,
  upstream,
  upstreamCalls,
} from './harness';
import app from '../../index';
import {
  checkAnthropicMessage,
  parseSSE,
  replayAnthropicStream,
} from './conformance/clientContracts';
import {
  parsePolicyBundle,
  setCentralPolicy,
} from '../../middlewares/policyPull/state';
import { CLOSE, OPEN } from '../../middlewares/psPseudonymise/core';
import {
  extendedCitationsWanted,
  groundingSearchBlocks,
  historyCitedBlocks,
  perplexityAnnotations,
  citableUrl,
  requestDocumentSources,
  signedIndex,
  stripCitationsConfig,
  urlLooksPersonal,
  validEncryptedIndex,
  verifiedIndex,
} from '../../adapters/citationsExtended';
import { isWebUrl } from '../../adapters/responses/webSearchOutput';
import { mapAllAnnotationStrings } from '../../utils/annotationText';
import { requestText } from '../../middlewares/router/pii';
import { AnthropicChatCompleteConfig } from '../../providers/anthropic/chatComplete';

const ENV = process.env.PS_CITATIONS_EXTENDED;
const SECRET_ENV = process.env.PS_CITATIONS_SECRET;
const SECRET = 'test-citations-secret-0123456789abcdef';
// Most tests turn the mode on per call: the operator allows the header.
beforeEach(() => {
  resetHarness();
  process.env.PS_CITATIONS_EXTENDED = 'allow_header';
  process.env.PS_CITATIONS_SECRET = SECRET;
});
afterEach(() => {
  setCentralPolicy(undefined);
  if (ENV === undefined) delete process.env.PS_CITATIONS_EXTENDED;
  else process.env.PS_CITATIONS_EXTENDED = ENV;
  if (SECRET_ENV === undefined) delete process.env.PS_CITATIONS_SECRET;
  else process.env.PS_CITATIONS_SECRET = SECRET_ENV;
});

const ON = { 'x-ps-citations': 'extended' };
const MSG_HEADERS = {
  'anthropic-version': '2023-06-01',
  'anthropic-beta': 'claude-code-20250219',
  'x-app': 'cli',
};
const cfg = (config: Record<string, unknown>) => ({
  'x-portkey-config': JSON.stringify(config),
});

const PERPLEXITY = {
  provider: 'perplexity-ai',
  api_key: 'pplx-cc',
  override_params: { model: 'sonar' },
};
const PERPLEXITY_URL = /api\.perplexity\.ai\/chat\/completions$/;
const ANTHROPIC = { provider: 'anthropic', api_key: 'sk-ant-cc' };
const ANTHROPIC_URL = /api\.anthropic\.com\/v1\/messages$/;
const GEMINI = {
  provider: 'google',
  api_key: 'goog-cc',
  override_params: { model: 'gemini-2.5-flash' },
};
const GEMINI_URL =
  /generativelanguage\.googleapis\.com\/v1beta\/models\/gemini-2\.5-flash:(stream)?[gG]enerateContent/;

const OPENAI = {
  provider: 'openai',
  api_key: 'sk-cc',
  override_params: { model: 'gpt-4o' },
};
const OPENAI_URL = /api\.openai\.com\/v1\/chat\/completions$/;
const OPENAI_RESPONSES_URL = /api\.openai\.com\/v1\/responses$/;
const openaiAnswer = (text: string) =>
  json({
    id: 'chatcmpl-cite',
    object: 'chat.completion',
    created: 1,
    model: 'gpt-4o',
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content: text },
        finish_reason: 'stop',
      },
    ],
    usage: { prompt_tokens: 3, completion_tokens: 1, total_tokens: 4 },
  });
const USAGE = { prompt_tokens: 40, completion_tokens: 12, total_tokens: 52 };
const URL_A = 'https://ai.google.dev/gemini-api/docs/function-calling';
const URL_B = 'https://cloud.google.com/vertex-ai/docs';
const TITLE_A = 'Function calling';
const TITLE_B = 'Vertex AI docs';

const ASK = [
  { role: 'user', content: 'Can Gemini take images in tool results?' },
];
const chatRequest = (messages: any[], stream = false) => ({
  model: 'claude-sonnet-4-5',
  max_tokens: 1024,
  stream,
  messages,
});

const cp = (s: string) => Array.from(s);
const spanOf = (text: string, a: any) =>
  cp(text).slice(a.start_index, a.end_index).join('');

// ── Mode ────────────────────────────────────────────────────────────────────

describe('mode', () => {
  test.each([
    [undefined, undefined, false],
    ['true', undefined, true],
    ['true', 'default', false],
    ['true', 'bogus', true],
    // the header alone never turns it on
    [undefined, 'extended', false],
    ['false', 'on', false],
    ['bogus', 'extended', false],
    // only where the operator allows it
    ['allow_header', undefined, false],
    ['allow_header', 'extended', true],
    ['ALLOW_HEADER', 'EXTENDED ', true],
    ['allow_header', 'bogus', false],
  ])('env %s, header %s -> %s', (envValue, header, want) => {
    expect(extendedCitationsWanted(envValue, header)).toBe(want);
  });
});

// ── Perplexity ──────────────────────────────────────────────────────────────

const PPLX_TEXT =
  'Gemini 3 takes images in function responses.[1] Vertex AI does too [2][1]. 🚀 Ok.';
const SEARCH_RESULTS = [
  { title: TITLE_A, url: URL_A, date: '2026-01-01' },
  { title: TITLE_B, url: URL_B },
];

function perplexityJSON(content = PPLX_TEXT, extra: Record<string, any> = {}) {
  return json({
    id: 'pplx-1',
    object: 'chat.completion',
    created: 1,
    model: 'sonar',
    citations: [URL_A, URL_B],
    search_results: SEARCH_RESULTS,
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content },
        finish_reason: 'stop',
      },
    ],
    usage: USAGE,
    ...extra,
  });
}

function perplexitySSE(content = PPLX_TEXT) {
  const base = {
    id: 'pplx-1',
    object: 'chat.completion.chunk',
    created: 1,
    model: 'sonar',
    citations: [URL_A, URL_B],
    search_results: SEARCH_RESULTS,
  };
  const cut = 30;
  const frames = [
    {
      ...base,
      choices: [
        {
          index: 0,
          delta: { role: 'assistant', content: content.slice(0, cut) },
        },
      ],
    },
    {
      ...base,
      choices: [{ index: 0, delta: { content: content.slice(cut) } }],
    },
    {
      ...base,
      usage: USAGE,
      choices: [{ index: 0, delta: { content: '' }, finish_reason: 'stop' }],
    },
  ];
  return sse(frames.map((f) => `data: ${JSON.stringify(f)}\r\n\r\n`).join(''));
}

describe('Perplexity search results', () => {
  test('helper: each marker cites its source over the clause before it', () => {
    const out = perplexityAnnotations(PPLX_TEXT, SEARCH_RESULTS, undefined);
    expect(
      out.map((a) => [spanOf(PPLX_TEXT, a.url_citation), a.url_citation.url])
    ).toEqual([
      ['Gemini 3 takes images in function responses.[1]', URL_A],
      ['Vertex AI does too [2]', URL_B],
      ['Vertex AI does too [2][1]', URL_A],
    ]);
    expect(out[0].url_citation.title).toBe(TITLE_A);
    // no search_results: the citations list, without titles
    const plain = perplexityAnnotations('A fact [1].', undefined, [URL_A]);
    expect(plain).toEqual([
      {
        type: 'url_citation',
        url_citation: { start_index: 0, end_index: 10, url: URL_A, title: '' },
      },
    ]);
    // out of range, zero and non-http sources are not cited
    expect(
      perplexityAnnotations('A [0] B [3] C [1]', undefined, [
        'javascript:alert(1)',
      ])
    ).toEqual([]);
  });

  test('default: a Chat client gets no annotations', async () => {
    upstream(PERPLEXITY_URL, () => perplexityJSON());
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(ASK),
      cfg(PERPLEXITY)
    );
    const body: any = await res.json();
    expect(body.choices[0].message.annotations).toBeUndefined();
  });

  test('a config cannot turn the mode on (only the header or the gateway setting)', async () => {
    upstream(PERPLEXITY_URL, () => perplexityJSON());
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(ASK),
      cfg({ ...PERPLEXITY, psCitations: 'extended' })
    );
    const body: any = await res.json();
    expect(body.choices[0].message.annotations).toBeUndefined();
  });

  test.each([false, true])(
    'extended: a Chat client gets url_citation annotations (strict %s)',
    async (strict) => {
      upstream(PERPLEXITY_URL, () => perplexityJSON());
      const res = await post(app, '/v1/chat/completions', chatRequest(ASK), {
        ...cfg(PERPLEXITY),
        ...ON,
        'x-portkey-strict-open-ai-compliance': String(strict),
      });
      const message: any = ((await res.json()) as any).choices[0].message;
      expect(message.content).toBe(PPLX_TEXT);
      expect(message.annotations).toHaveLength(3);
      expect(spanOf(PPLX_TEXT, message.annotations[1].url_citation)).toBe(
        'Vertex AI does too [2]'
      );
    }
  );

  test('the gateway setting turns it on, and the header off again', async () => {
    process.env.PS_CITATIONS_EXTENDED = 'true';
    upstream(PERPLEXITY_URL, () => perplexityJSON());
    const on: any = await (
      await post(app, '/v1/chat/completions', chatRequest(ASK), cfg(PERPLEXITY))
    ).json();
    expect(on.choices[0].message.annotations).toHaveLength(3);
    const off: any = await (
      await post(app, '/v1/chat/completions', chatRequest(ASK), {
        ...cfg(PERPLEXITY),
        'x-ps-citations': 'default',
      })
    ).json();
    expect(off.choices[0].message.annotations).toBeUndefined();
  });

  test.each([undefined, 'false', 'bogus'])(
    'setting %s: the header is ignored',
    async (setting) => {
      if (setting === undefined) delete process.env.PS_CITATIONS_EXTENDED;
      else process.env.PS_CITATIONS_EXTENDED = setting;
      upstream(PERPLEXITY_URL, () => perplexityJSON());
      const body: any = await (
        await post(app, '/v1/chat/completions', chatRequest(ASK), {
          ...cfg(PERPLEXITY),
          ...ON,
        })
      ).json();
      expect(body.choices[0].message.annotations).toBeUndefined();
    }
  );

  test('a config psCitations is removed where the config is parsed', () => {
    const config: any = {
      psCitations: 'extended',
      strategy: { mode: 'fallback' },
      targets: [
        { provider: 'anthropic', ps_citations: 'extended' },
        { targets: [{ provider: 'openai', psCitations: 'extended' }] },
      ],
    };
    stripCitationsConfig(config);
    expect(JSON.stringify(config)).not.toMatch(/ps_?[cC]itations/);
    expect(config.targets[1].targets[0].provider).toBe('openai');
  });

  test('extended stream: annotations on the finishing chunk', async () => {
    upstream(PERPLEXITY_URL, () => perplexitySSE());
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(ASK, true),
      {
        ...cfg(PERPLEXITY),
        ...ON,
      }
    );
    const rawText = await res.text();
    const chunks = rawText
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l));
    const withAnnotations = chunks.filter(
      (c) => c.choices?.[0]?.delta?.annotations
    );
    expect(withAnnotations).toHaveLength(1);
    expect(withAnnotations[0].choices[0].finish_reason).toBe('stop');
    expect(withAnnotations[0].choices[0].delta.annotations).toEqual(
      perplexityAnnotations(PPLX_TEXT, SEARCH_RESULTS, undefined)
    );
  });

  test('extended: a Messages client gets web_search_result_location citations (JSON and stream)', async () => {
    upstream(PERPLEXITY_URL, () => perplexityJSON());
    const res = await post(app, '/v1/messages', chatRequest(ASK), {
      ...MSG_HEADERS,
      ...cfg(PERPLEXITY),
      ...ON,
    });
    const msg: any = await res.json();
    checkAnthropicMessage(msg);
    expect(msg.content.map((b: any) => b.text).join('')).toBe(PPLX_TEXT);
    const cited = msg.content.filter((b: any) => b.citations);
    expect(cited[0]).toEqual({
      type: 'text',
      text: 'Gemini 3 takes images in function responses.[1]',
      citations: [
        {
          type: 'web_search_result_location',
          url: URL_A,
          title: TITLE_A,
          cited_text: 'Gemini 3 takes images in function responses.[1]',
          encrypted_index: '',
        },
      ],
    });

    resetHarness();
    upstream(PERPLEXITY_URL, () => perplexitySSE());
    const res2 = await post(app, '/v1/messages', chatRequest(ASK, true), {
      ...MSG_HEADERS,
      ...cfg(PERPLEXITY),
      ...ON,
    });
    const events = parseSSE(await res2.text());
    const replayed: any = replayAnthropicStream(events);
    const urls = events
      .map((e: any) => e.data)
      .filter((d: any) => d?.delta?.type === 'citations_delta')
      .map((d: any) => d.delta.citation.url);
    expect(urls).toEqual(expect.arrayContaining([URL_A, URL_B]));
    expect(replayed.content.map((b: any) => b.text).join('')).toBe(PPLX_TEXT);
  });

  test('bounded: 1000 markers give at most 256 annotations, in linear time', () => {
    const text = 'Fact [1]. '.repeat(1000) + 'x'.repeat(1_000_000);
    const t0 = Date.now();
    const out = perplexityAnnotations(text, undefined, [URL_A]);
    expect(out).toHaveLength(256);
    const big = perplexityAnnotations(
      'a. '.repeat(500_000) + '[1]',
      undefined,
      [URL_A]
    );
    expect(big).toHaveLength(1);
    expect(Date.now() - t0).toBeLessThan(2000);
  });

  test('output guardrails reach the titles', async () => {
    const EMAIL = 'kari.nordmann@example.no';
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              guardrails: {
                version: 1,
                rules: [
                  {
                    id: 'email-out',
                    check: 'pii',
                    categories: ['email'],
                    stages: ['output'],
                    action: 'redact',
                  },
                ],
              },
            },
          },
        },
        '"cc"'
      )
    );
    upstream(PERPLEXITY_URL, () =>
      perplexityJSON(PPLX_TEXT, {
        search_results: [{ title: `Mail ${EMAIL}`, url: URL_A }],
      })
    );
    const res = await post(app, '/v1/chat/completions', chatRequest(ASK), {
      ...cfg(PERPLEXITY),
      ...ON,
    });
    const raw = await res.text();
    expect(raw).not.toContain(EMAIL);
    expect(raw).toContain('url_citation');
  });
});

// ── Anthropic → Chat Completions client ─────────────────────────────────────

const SPAN = 'Gemini 3 takes images in function responses.';
const REST = ' Older models do not.';
const ENC = 'Eo8BCioIAhgBIiQ';
// the gateway's signed form: ps1.<HMAC-SHA256, base64url>.<Anthropic index>
const SIGNED = expect.stringMatching(
  new RegExp(`^ps1\\.[A-Za-z0-9_-]{43}\\.${ENC}$`)
);

function anthropicAnswer(content: any[]) {
  return json({
    id: 'msg_cite',
    type: 'message',
    role: 'assistant',
    model: 'claude-sonnet-4-5',
    content,
    stop_reason: 'end_turn',
    stop_sequence: null,
    usage: { input_tokens: 40, output_tokens: 12 },
  });
}

const DOC_ASK = [
  {
    role: 'user',
    content: [
      {
        type: 'file',
        file: { file_data: 'JVBERi0x', mime_type: 'application/pdf' },
        citations: { enabled: true },
      },
      {
        type: 'file',
        file: { file_url: URL_B },
        citations: { enabled: true },
      },
      { type: 'text', text: 'Which models take images in tool results?' },
    ],
  },
];

const CITED_ANSWER = [
  {
    type: 'text',
    text: SPAN,
    citations: [
      {
        type: 'web_search_result_location',
        url: URL_A,
        title: TITLE_A,
        cited_text: SPAN,
        encrypted_index: ENC,
      },
    ],
  },
  {
    type: 'text',
    text: REST,
    citations: [
      {
        type: 'page_location',
        cited_text: 'Older models',
        document_index: 1,
        document_title: 'Vertex',
        start_page_number: 2,
        end_page_number: 3,
      },
      {
        type: 'char_location',
        cited_text: 'Older',
        document_index: 0,
        document_title: 'Local notes',
        start_char_index: 0,
        end_char_index: 5,
      },
    ],
  },
];

function anthropicStream(blocks: any[]): string {
  const events = [
    {
      type: 'message_start',
      message: {
        id: 'msg_cite',
        type: 'message',
        role: 'assistant',
        model: 'claude-sonnet-4-5',
        content: [],
        stop_reason: null,
        stop_sequence: null,
        usage: { input_tokens: 40, output_tokens: 1 },
      },
    },
    ...blocks.flatMap((block: any, index: number) => [
      {
        type: 'content_block_start',
        index,
        content_block: { type: 'text', text: '', citations: [] },
      },
      ...block.citations.map((citation: any) => ({
        type: 'content_block_delta',
        index,
        delta: { type: 'citations_delta', citation },
      })),
      {
        type: 'content_block_delta',
        index,
        delta: { type: 'text_delta', text: block.text },
      },
      { type: 'content_block_stop', index },
    ]),
    {
      type: 'message_delta',
      delta: { stop_reason: 'end_turn', stop_sequence: null },
      usage: { output_tokens: 12 },
    },
    { type: 'message_stop' },
  ];
  return events
    .map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`)
    .join('');
}

describe('Anthropic answers for a Chat Completions client', () => {
  test('default: no encrypted index, no document citations, no citations config upstream', async () => {
    upstream(ANTHROPIC_URL, () => anthropicAnswer(CITED_ANSWER));
    const res = await post(app, '/v1/chat/completions', chatRequest(DOC_ASK), {
      ...cfg(ANTHROPIC),
      'x-portkey-strict-open-ai-compliance': 'true',
    });
    const message: any = ((await res.json()) as any).choices[0].message;
    expect(message.annotations).toEqual([
      {
        type: 'url_citation',
        url_citation: {
          start_index: 0,
          end_index: cp(SPAN).length,
          url: URL_A,
          title: TITLE_A,
        },
      },
    ]);
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain('citations');
  });

  test('extended: encrypted index kept, URL document cited, data document not', async () => {
    upstream(ANTHROPIC_URL, () => anthropicAnswer(CITED_ANSWER));
    const res = await post(app, '/v1/chat/completions', chatRequest(DOC_ASK), {
      ...cfg(ANTHROPIC),
      ...ON,
      'x-portkey-strict-open-ai-compliance': 'true',
    });
    const message: any = ((await res.json()) as any).choices[0].message;
    const spanEnd = cp(SPAN).length;
    expect(message.annotations).toEqual([
      {
        type: 'url_citation',
        url_citation: {
          start_index: 0,
          end_index: spanEnd,
          url: URL_A,
          title: TITLE_A,
          encrypted_index: SIGNED,
        },
      },
      {
        type: 'url_citation',
        url_citation: {
          start_index: spanEnd,
          end_index: spanEnd + cp(REST).length,
          url: URL_B,
          title: 'Vertex',
        },
      },
    ]);
    // citations asked for on both documents, nothing else passed through
    const docs = upstreamCalls[0].body.messages[0].content.filter(
      (c: any) => c.type === 'document'
    );
    expect(docs.map((d: any) => d.citations)).toEqual([
      { enabled: true },
      { enabled: true },
    ]);
  });

  test('extended stream: the same annotations on the delta chunks', async () => {
    upstream(ANTHROPIC_URL, () => sse(anthropicStream(CITED_ANSWER)));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(DOC_ASK, true),
      {
        ...cfg(ANTHROPIC),
        ...ON,
      }
    );
    const annotations = (await res.text())
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l))
      .flatMap((c) => c.choices?.[0]?.delta?.annotations ?? []);
    expect(annotations.map((a: any) => a.url_citation.url)).toEqual([
      URL_A,
      URL_B,
    ]);
    expect(annotations[0].url_citation.encrypted_index).toEqual(SIGNED);
  });

  test('extended stream with a pseudonymised prompt: offsets follow the restored text', async () => {
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              pseudonymisation: {
                version: 1,
                enabled: true,
                categories: ['email'],
              },
            },
          },
        },
        '"cc"'
      )
    );
    const EMAIL = 'kari.nordmann@example.no';
    const TOKEN = `${OPEN}EMAIL_1${CLOSE}`;
    upstream(ANTHROPIC_URL, () =>
      sse(
        anthropicStream([
          { type: 'text', text: `🚀 Ask ${TOKEN}. `, citations: [] },
          CITED_ANSWER[0],
        ])
      )
    );
    const ask = [{ role: 'user', content: `Mail ${EMAIL} the answer.` }];
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(ask, true),
      {
        ...cfg(ANTHROPIC),
        ...ON,
      }
    );
    const chunks = (await res.text())
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l));
    const text = chunks
      .map((c) => c.choices?.[0]?.delta?.content ?? '')
      .join('');
    expect(text).toBe(`🚀 Ask ${EMAIL}. ${SPAN}`);
    const got = chunks.flatMap((c) => c.choices?.[0]?.delta?.annotations ?? []);
    expect(got).toHaveLength(1);
    expect(spanOf(text, got[0].url_citation)).toBe(SPAN);
    expect(got[0].url_citation.encrypted_index).toEqual(SIGNED);
  });

  test('without PS_CITATIONS_SECRET (or a short one) no encrypted index leaves', async () => {
    for (const secret of [undefined, 'short']) {
      if (secret === undefined) delete process.env.PS_CITATIONS_SECRET;
      else process.env.PS_CITATIONS_SECRET = secret;
      resetHarness();
      upstream(ANTHROPIC_URL, () => anthropicAnswer(CITED_ANSWER));
      const res = await post(
        app,
        '/v1/chat/completions',
        chatRequest(DOC_ASK),
        { ...cfg(ANTHROPIC), ...ON }
      );
      const message: any = ((await res.json()) as any).choices[0].message;
      expect(message.annotations[0].url_citation.url).toBe(URL_A);
      expect(JSON.stringify(message)).not.toContain('encrypted_index');
      expect(JSON.stringify(message)).not.toContain(ENC);
    }
  });

  test('requestDocumentSources numbers documents as the Anthropic transform does', () => {
    const params: any = {
      messages: [
        { role: 'system', content: 'Be brief.' },
        {
          role: 'user',
          content: [
            {
              type: 'image_url',
              image_url: { url: 'data:image/png;base64,iVBO' },
            },
            {
              type: 'image_url',
              image_url: { url: 'data:application/pdf;base64,JVBE' },
            },
            {
              type: 'image_url',
              image_url: { url: 'https://example.com/a.png' },
            },
            { type: 'file', file: { file_url: URL_A } },
            { type: 'file', file: {} },
            { type: 'text', text: 'hi' },
          ],
        },
        { role: 'assistant', content: 'Ok.' },
        {
          role: 'user',
          content: [
            {
              type: 'file',
              file: { file_data: 'aGk=', mime_type: 'text/plain' },
            },
            { type: 'file', file: { file_url: URL_B } },
          ],
        },
      ],
    };
    const transform = (AnthropicChatCompleteConfig.messages as any)[0]
      .transform;
    const sent = transform(params, { psCitations: 'extended' });
    const docs = sent
      .flatMap((m: any) => (Array.isArray(m.content) ? m.content : []))
      .filter((c: any) => c.type === 'document')
      .map((d: any) => (d.source.type === 'url' ? { url: d.source.url } : {}));
    expect(requestDocumentSources(params)).toEqual(docs);
    expect(docs).toEqual([{}, { url: URL_A }, {}, { url: URL_B }]);
    // a document passed through in an assistant message: numbering unknown
    expect(
      requestDocumentSources({
        messages: [{ role: 'assistant', content: [{ type: 'document' }] }],
      })
    ).toBeNull();
  });
});

// ── History: Chat Completions client → Anthropic ────────────────────────────

const ANSWER = SPAN + REST;
const historyAsk = (annotations: any[], content = ANSWER) => [
  ...ASK,
  { role: 'assistant', content, annotations },
  { role: 'user', content: 'Thanks.' },
];
const withIndex = (encrypted_index?: string, url = URL_A) => ({
  type: 'url_citation',
  url_citation: {
    start_index: 0,
    end_index: cp(SPAN).length,
    url,
    title: TITLE_A,
    ...(encrypted_index !== undefined && { encrypted_index }),
  },
});
const OK_ANSWER = () => anthropicAnswer([{ type: 'text', text: 'Ok.' }]);
const UNCITED = {
  role: 'assistant',
  content: [{ type: 'text', text: ANSWER }],
};

/** The signed index an extended Anthropic answer gives this caller. */
async function signedFor(
  config: Record<string, unknown> = ANTHROPIC,
  url = URL_A
): Promise<string> {
  const answer = CITED_ANSWER.map((b) => ({
    ...b,
    citations: b.citations.map((c: any) =>
      c.type === 'web_search_result_location' ? { ...c, url } : c
    ),
  }));
  upstream(ANTHROPIC_URL, () => anthropicAnswer(answer));
  const res = await post(app, '/v1/chat/completions', chatRequest(DOC_ASK), {
    ...cfg(config),
    ...ON,
  });
  const message: any = ((await res.json()) as any).choices[0].message;
  const tag = message.annotations[0].url_citation.encrypted_index;
  expect(tag).toEqual(SIGNED);
  resetHarness();
  return tag;
}

async function sendHistory(
  annotations: any[],
  headers: Record<string, string> = ON,
  config: Record<string, unknown> = ANTHROPIC,
  content = ANSWER
) {
  upstream(ANTHROPIC_URL, OK_ANSWER);
  await post(
    app,
    '/v1/chat/completions',
    chatRequest(historyAsk(annotations, content)),
    { ...cfg(config), ...headers }
  );
  return upstreamCalls[0].body.messages[1];
}

const KEY_CALL = {
  key: Buffer.alloc(32, 7),
  binding: 'vk:test',
};

describe('history: annotations back to Anthropic', () => {
  test('extended: an annotation with a verified signed index is a text block citation', async () => {
    const tag = await signedFor();
    expect(await sendHistory([withIndex(tag)])).toEqual({
      role: 'assistant',
      content: [
        {
          type: 'text',
          text: SPAN,
          citations: [
            {
              type: 'web_search_result_location',
              url: URL_A,
              title: null,
              cited_text: SPAN,
              // Anthropic's own index, the signature stripped
              encrypted_index: ENC,
            },
          ],
        },
        { type: 'text', text: REST },
      ],
    });
  });

  test('the query and fragment of a cited URL never go upstream', async () => {
    const withQuery = `${URL_A}?hl=nb&ref=chat#calling`;
    const tag = await signedFor(ANTHROPIC, withQuery);
    const sent = await sendHistory([withIndex(tag, withQuery)]);
    expect(sent.content[0].citations[0].url).toBe(URL_A);
    expect(JSON.stringify(sent)).not.toContain('hl=nb');
    expect(JSON.stringify(sent)).not.toContain('#calling');
  });

  test.each([
    ['unsigned (Anthropic index as is)', async () => [withIndex(ENC)]],
    ['no encrypted index', async () => [withIndex()]],
    [
      'an encrypted index that is free text',
      async () => [withIndex('mail kari@example.no')],
    ],
    [
      'a forged signature',
      async () => [withIndex(`ps1.${'A'.repeat(43)}.${ENC}`)],
    ],
    [
      'a signed index with its Anthropic index swapped',
      async () => [withIndex((await signedFor()).replace(ENC, 'Zm9vYmFy'))],
    ],
    [
      "another caller's signed index",
      async () => [
        withIndex(await signedFor({ ...ANTHROPIC, api_key: 'sk-ant-other' })),
      ],
    ],
    [
      'a signed index moved to another URL',
      async () => [withIndex(await signedFor(), URL_B)],
    ],
    [
      'a non-http URL',
      async () => [withIndex(await signedFor(), 'file:///etc/passwd')],
    ],
  ])('%s: the text goes as before', async (_name, annotations) => {
    expect(await sendHistory(await annotations())).toEqual(UNCITED);
  });

  test('not sent when the call is not extended', async () => {
    const tag = await signedFor();
    expect(await sendHistory([withIndex(tag)], {})).toEqual(UNCITED);
    process.env.PS_CITATIONS_EXTENDED = 'false';
    resetHarness();
    expect(await sendHistory([withIndex(tag)])).toEqual(UNCITED);
  });

  test('fails closed without the secret, or after it changes', async () => {
    const tag = await signedFor();
    delete process.env.PS_CITATIONS_SECRET;
    expect(await sendHistory([withIndex(tag)])).toEqual(UNCITED);
    process.env.PS_CITATIONS_SECRET = SECRET + '-rotated';
    resetHarness();
    expect(await sendHistory([withIndex(tag)])).toEqual(UNCITED);
  });

  test('pseudonymisation: offsets follow the pseudonymised text, and no annotation strings leak', async () => {
    const EMAIL = 'kari.nordmann@example.no';
    // signed before pseudonymisation is on (it refuses DOC_ASK's documents)
    const tag = await signedFor();
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              pseudonymisation: {
                version: 1,
                enabled: true,
                categories: ['email'],
              },
            },
          },
        },
        '"cc"'
      )
    );
    const content = `Read the docs. Write to ${EMAIL} for help.`;
    const sent = await sendHistory(
      [
        {
          type: 'url_citation',
          url_citation: {
            start_index: 0,
            end_index: 14,
            url: URL_A,
            title: `Contact ${EMAIL}`,
            encrypted_index: tag,
          },
        },
      ],
      ON,
      ANTHROPIC,
      content
    );
    const raw = JSON.stringify(upstreamCalls[0].body);
    expect(raw).not.toContain(EMAIL);
    expect(raw).toContain(OPEN);
    const citation = sent.content.find((b: any) => b.citations)?.citations[0];
    expect(citation.cited_text).toBe('Read the docs.');
    expect(citation.title).toBeNull();
    expect(citation.encrypted_index).toBe(ENC);
  });

  test('pseudonymisation: a span after a placeholder moves with it', async () => {
    const EMAIL = 'kari.nordmann@example.no';
    // signed before pseudonymisation is on (it refuses DOC_ASK's documents)
    const tag = await signedFor();
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              pseudonymisation: {
                version: 1,
                enabled: true,
                categories: ['email'],
              },
            },
          },
        },
        '"cc"'
      )
    );
    const content = `Write to ${EMAIL}. ${SPAN}`;
    const start = cp(content).length - cp(SPAN).length;
    const sent = await sendHistory(
      [
        {
          type: 'url_citation',
          url_citation: {
            start_index: start,
            end_index: cp(content).length,
            url: URL_A,
            title: TITLE_A,
            encrypted_index: tag,
          },
        },
      ],
      ON,
      ANTHROPIC,
      content
    );
    expect(JSON.stringify(sent)).not.toContain(EMAIL);
    const cited = sent.content.find((b: any) => b.citations);
    expect(cited.text).toBe(SPAN);
    expect(cited.citations[0].cited_text).toBe(SPAN);
  });

  test('input redaction of a history message drops its citations', async () => {
    const EMAIL = 'kari.nordmann@example.no';
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              guardrails: {
                version: 1,
                rules: [
                  {
                    id: 'email-in',
                    check: 'pii',
                    categories: ['email'],
                    stages: ['input'],
                    action: 'redact',
                  },
                ],
              },
            },
          },
        },
        '"cc"'
      )
    );
    const tag = await signedFor();
    // the old span stays inside the shorter redacted text, over other words
    const content = `Write to ${EMAIL}. ${SPAN}${' More.'.repeat(8)}`;
    const start = cp(`Write to ${EMAIL}. `).length;
    const sent = await sendHistory(
      [
        {
          type: 'url_citation',
          url_citation: {
            start_index: start,
            end_index: start + cp(SPAN).length,
            url: URL_A,
            title: TITLE_A,
            encrypted_index: tag,
          },
        },
      ],
      ON,
      ANTHROPIC,
      content
    );
    const raw = JSON.stringify(sent);
    expect(raw).not.toContain(EMAIL);
    expect(raw).not.toContain('web_search_result_location');
  });

  test('pseudonymisation reaches annotation strings sent to any provider', async () => {
    const EMAIL = 'kari.nordmann@example.no';
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              pseudonymisation: {
                version: 1,
                enabled: true,
                categories: ['email'],
              },
            },
          },
        },
        '"cc"'
      )
    );
    upstream(OPENAI_URL, () => openaiAnswer('Ok.'));
    await post(
      app,
      '/v1/chat/completions',
      chatRequest(
        historyAsk([
          {
            type: 'url_citation',
            url_citation: {
              start_index: 0,
              end_index: 3,
              url: `${URL_A}?to=${EMAIL}`,
              title: `Contact ${EMAIL}`,
            },
          },
        ])
      ),
      cfg(OPENAI)
    );
    const raw = JSON.stringify(upstreamCalls[0].body);
    expect(raw).not.toContain(EMAIL);
  });

  test.each(['deny', 'redact'])(
    'input guardrails see annotation titles and URLs (%s)',
    async (action) => {
      const EMAIL = 'kari.nordmann@example.no';
      setCentralPolicy(
        parsePolicyBundle(
          {
            schema: 'ps-policy-bundle.v1',
            tenant: {
              version: 'default@1',
              sections: {
                guardrails: {
                  version: 1,
                  rules: [
                    {
                      id: 'email-in',
                      check: 'pii',
                      categories: ['email'],
                      stages: ['input'],
                      action,
                    },
                  ],
                },
              },
            },
          },
          '"cc"'
        )
      );
      upstream(OPENAI_URL, () => openaiAnswer('Ok.'));
      const res = await post(
        app,
        '/v1/chat/completions',
        chatRequest(
          historyAsk([
            {
              type: 'url_citation',
              url_citation: {
                start_index: 0,
                end_index: 3,
                url: `${URL_A}?to=${EMAIL}`,
                title: `Contact ${EMAIL}`,
              },
            },
          ])
        ),
        cfg(OPENAI)
      );
      if (action === 'deny') {
        expect(res.status).toBeGreaterThanOrEqual(400);
        expect(upstreamCalls).toHaveLength(0);
      } else {
        expect(upstreamCalls).toHaveLength(1);
        expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(EMAIL);
      }
    }
  );

  const inputRule = (action: string) =>
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              guardrails: {
                version: 1,
                rules: [
                  {
                    id: 'email-in',
                    check: 'pii',
                    categories: ['email'],
                    stages: ['input'],
                    action,
                  },
                ],
              },
            },
          },
        },
        '"cc"'
      )
    );
  const pseudonymiseEmail = () =>
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              pseudonymisation: {
                version: 1,
                enabled: true,
                categories: ['email'],
              },
            },
          },
        },
        '"cc"'
      )
    );

  test.each([
    [
      'an extra field',
      () => [{ type: 'url_citation', text: 'jane@example.com', url: URL_A }],
    ],
    [
      'a nested extra field',
      () => [
        {
          type: 'url_citation',
          url_citation: { url: URL_A, extra: { note: 'jane@example.com' } },
        },
      ],
    ],
    [
      'the title of annotation 1025',
      () => [
        ...Array.from({ length: 1024 }, () => withIndex()),
        {
          type: 'url_citation',
          url_citation: { url: URL_A, title: 'Mail jane@example.com' },
        },
      ],
    ],
  ])('input guardrails scan %s (deny and redact)', async (_name, make) => {
    inputRule('deny');
    upstream(OPENAI_URL, () => openaiAnswer('Ok.'));
    const denied = await post(
      app,
      '/v1/chat/completions',
      chatRequest(historyAsk(make())),
      cfg(OPENAI)
    );
    expect(denied.status).toBeGreaterThanOrEqual(400);
    expect(upstreamCalls).toHaveLength(0);
    resetHarness();
    inputRule('redact');
    upstream(OPENAI_URL, () => openaiAnswer('Ok.'));
    await post(
      app,
      '/v1/chat/completions',
      chatRequest(historyAsk(make())),
      cfg(OPENAI)
    );
    expect(upstreamCalls).toHaveLength(1);
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(
      'jane@example.com'
    );
  });

  test('annotation objects nested too deep are dropped, not skipped', () => {
    let deep: any = { note: 'jane@example.com' };
    for (let i = 0; i < 40; i++) deep = { next: deep };
    const annotations: any[] = [{ type: 'url_citation', deep }];
    const seen: string[] = [];
    mapAllAnnotationStrings(annotations, (t) => (seen.push(t), t));
    expect(JSON.stringify(annotations)).not.toContain('jane@example.com');
    expect(seen).toContain('url_citation');
  });

  test('pseudonymisation reaches every string of content-part annotations (Responses)', async () => {
    pseudonymiseEmail();
    upstream(OPENAI_RESPONSES_URL, () => json({}));
    await post(
      app,
      '/v1/responses',
      {
        model: 'gpt-4o',
        input: [
          { role: 'user', content: 'Docs?' },
          {
            type: 'message',
            role: 'assistant',
            content: [
              {
                type: 'output_text',
                text: 'See the docs.',
                annotations: [
                  {
                    type: 'url_citation',
                    start_index: 0,
                    end_index: 13,
                    url: 'https://x.example/?e=jane@example.com',
                    title: 'Docs',
                    note: 'jane@example.com',
                  },
                ],
              },
            ],
          },
          { role: 'user', content: 'Thanks.' },
        ],
      },
      cfg(OPENAI)
    );
    expect(upstreamCalls).toHaveLength(1);
    const raw = JSON.stringify(upstreamCalls[0].body);
    expect(raw).not.toContain('jane@example.com');
    expect(raw).toContain(OPEN);
  });

  test('pseudonymisation reaches every string of chat content-part annotations', async () => {
    pseudonymiseEmail();
    upstream(OPENAI_URL, () => openaiAnswer('Ok.'));
    await post(
      app,
      '/v1/chat/completions',
      chatRequest([
        ...ASK,
        {
          role: 'assistant',
          content: [
            {
              type: 'text',
              text: 'See the docs.',
              annotations: [
                {
                  type: 'url_citation',
                  url_citation: {
                    start_index: 0,
                    end_index: 13,
                    url: 'https://x.example/?e=jane@example.com',
                    encrypted_index: 'jane@example.com',
                  },
                },
              ],
            },
          ],
        },
        { role: 'user', content: 'Thanks.' },
      ]),
      cfg(OPENAI)
    );
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(
      'jane@example.com'
    );
  });

  test("another team's signed index (shared credential) is dropped", async () => {
    upstream(ANTHROPIC_URL, () => anthropicAnswer(CITED_ANSWER));
    const res = await post(app, '/v1/chat/completions', chatRequest(DOC_ASK), {
      ...cfg(ANTHROPIC),
      ...ON,
      'x-ps-team': 'team-a',
    });
    const tag = ((await res.json()) as any).choices[0].message.annotations[0]
      .url_citation.encrypted_index;
    resetHarness();
    expect(
      await sendHistory([withIndex(tag)], { ...ON, 'x-ps-team': 'team-b' })
    ).toEqual(UNCITED);
    resetHarness();
    const same = await sendHistory([withIndex(tag)], {
      ...ON,
      'x-ps-team': 'team-a',
    });
    expect(same.content[0].citations[0].encrypted_index).toBe(ENC);
  });

  // Anthropic text block citations sent back by a Messages client
  const citedHistory = () => ({
    model: 'claude-sonnet-4-5',
    max_tokens: 64,
    messages: [
      { role: 'user', content: 'Docs?' },
      {
        role: 'assistant',
        content: [
          {
            type: 'text',
            text: 'See the docs.',
            citations: [
              {
                type: 'web_search_result_location',
                url: 'https://x.example/u/jane@example.com',
                title: 'Docs',
                cited_text: 'See the docs.',
                encrypted_index: 'jane@example.com',
              },
            ],
          },
        ],
      },
      { role: 'user', content: 'Thanks.' },
    ],
  });
  const viaMessages = async () => {
    upstream(ANTHROPIC_URL, OK_ANSWER);
    return post(app, '/v1/messages', citedHistory(), {
      ...MSG_HEADERS,
      ...cfg(ANTHROPIC),
    });
  };

  test.each(['url', 'encrypted_index', 'cited_text', 'title'])(
    'input guardrails scan a Messages citation %s',
    async (field) => {
      const body = citedHistory();
      const c: any = (body.messages[1].content as any[])[0].citations[0];
      for (const f of ['url', 'encrypted_index', 'cited_text', 'title'])
        if (f !== field)
          c[f] = f === 'url' ? URL_A : f === 'encrypted_index' ? ENC : 'x';
      c[field] =
        field === 'url'
          ? 'https://x.example/u/jane@example.com'
          : 'Mail jane@example.com';
      inputRule('deny');
      upstream(ANTHROPIC_URL, OK_ANSWER);
      const denied = await post(app, '/v1/messages', body, {
        ...MSG_HEADERS,
        ...cfg(ANTHROPIC),
      });
      expect(denied.status).toBeGreaterThanOrEqual(400);
      expect(upstreamCalls).toHaveLength(0);
    }
  );

  test('input guardrails redact every string of a Messages citation', async () => {
    inputRule('redact');
    await viaMessages();
    expect(upstreamCalls).toHaveLength(1);
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(
      'jane@example.com'
    );
  });

  test('pseudonymisation reaches every string of a Messages citation', async () => {
    pseudonymiseEmail();
    await viaMessages();
    expect(upstreamCalls).toHaveLength(1);
    const raw = JSON.stringify(upstreamCalls[0].body);
    expect(raw).not.toContain('jane@example.com');
    expect(raw).toContain(OPEN);
  });

  test('requestText reads annotations without changing the body', () => {
    let deep: any = { note: 'jane@example.com' };
    for (let i = 0; i < 40; i++) deep = { next: deep };
    const body: any = {
      messages: [{ role: 'assistant', content: 'x', annotations: [{ deep }] }],
    };
    const before = JSON.stringify(body);
    expect(requestText(body)).toContain('jane@example.com');
    expect(JSON.stringify(body)).toBe(before);
  });

  test('a URL whose path reads as personal data is cited but not signed', async () => {
    const dated = 'https://news.example/2024/03/15/article-1234567890';
    expect(urlLooksPersonal(dated)).toBe(true);
    expect(urlLooksPersonal(URL_A)).toBe(false);
    const answer = CITED_ANSWER.map((b) => ({
      ...b,
      citations: b.citations.map((c: any) =>
        c.type === 'web_search_result_location' ? { ...c, url: dated } : c
      ),
    }));
    upstream(ANTHROPIC_URL, () => anthropicAnswer(answer));
    const res = await post(app, '/v1/chat/completions', chatRequest(DOC_ASK), {
      ...cfg(ANTHROPIC),
      ...ON,
    });
    const a = ((await res.json()) as any).choices[0].message.annotations[0];
    expect(a.url_citation.url).toBe(dated);
    expect(a.url_citation.encrypted_index).toBeUndefined();
  });

  test('helper: bounded, and nothing for a message with placeholders', () => {
    const signed = signedIndex(KEY_CALL, URL_A, ENC)!;
    expect(verifiedIndex(KEY_CALL, URL_A, signed)).toBe(ENC);
    const many = Array.from({ length: 1000 }, () => withIndex(signed));
    const blocks = historyCitedBlocks(ANSWER, many, KEY_CALL)!;
    const total = blocks.reduce((n, b) => n + (b.citations?.length ?? 0), 0);
    expect(total).toBeGreaterThan(0);
    expect(total).toBeLessThanOrEqual(256);
    // a span ending inside a placeholder is cut after it, never inside
    const cut = historyCitedBlocks(
      `Ask ⟦EMAIL_1⟧ now.`,
      [
        {
          type: 'url_citation',
          url_citation: {
            start_index: 0,
            end_index: 7,
            url: URL_A,
            encrypted_index: signed,
          },
        },
      ],
      KEY_CALL
    )!;
    expect(cut[0].text).toBe('Ask ⟦EMAIL_1⟧');
    // no key: nothing verifies
    expect(historyCitedBlocks(ANSWER, [withIndex(signed)], undefined)).toBe(
      null
    );
    expect(
      historyCitedBlocks(ANSWER, [withIndex(signed)], {
        ...KEY_CALL,
        key: undefined,
      })
    ).toBeNull();
    expect(validEncryptedIndex('a'.repeat(4097))).toBeUndefined();
    expect(verifiedIndex(KEY_CALL, URL_A, signed + 'x'.repeat(5000))).toBe(
      undefined
    );
    expect(verifiedIndex(KEY_CALL, URL_A, signed.slice(1))).toBeUndefined();
    expect(
      verifiedIndex({ ...KEY_CALL, binding: 'vk:other' }, URL_A, signed)
    ).toBeUndefined();
  });
});

// ── URLs ────────────────────────────────────────────────────────────────────

describe('cited URLs', () => {
  test.each([
    [URL_A, URL_A],
    ['HTTPS://Example.com/a b', undefined],
    ['https://example.com/a\tb', undefined],
    ['https://example.com/\u0000', undefined],
    ['https://example.com/\u007f', undefined],
    [' https://example.com/', undefined],
    ['javascript:alert(1)', undefined],
    ['data:text/html,hi', undefined],
    ['https://', undefined],
    ['https://user:pw@example.com/', undefined],
    [`https://example.com/${'a'.repeat(2100)}`, undefined],
    ['https://example.com/?q=docs', 'https://example.com/?q=docs'],
    ['https://example.com/?to=kari%40example.no', undefined],
    ['https://example.com/#kari@example.no', undefined],
    ['https://EXAMPLE.com/p', 'https://example.com/p'],
  ])('%j -> %j', (url, want) => {
    expect(citableUrl(url)).toBe(want);
  });

  test('isWebUrl parses and bounds', () => {
    expect(isWebUrl(URL_A)).toBe(true);
    expect(isWebUrl(`https://example.com/${'a'.repeat(2048)}`)).toBe(false);
    expect(isWebUrl('https://exa mple.com/')).toBe(false);
    expect(isWebUrl('https://[::1')).toBe(false);
    expect(isWebUrl('ftp://example.com/')).toBe(false);
  });

  test('a citation whose URL query carries personal data is dropped', async () => {
    upstream(PERPLEXITY_URL, () =>
      perplexityJSON(PPLX_TEXT, {
        search_results: [
          { title: TITLE_A, url: `${URL_A}?mail=kari.nordmann@example.no` },
          { title: TITLE_B, url: URL_B },
        ],
      })
    );
    const res = await post(app, '/v1/chat/completions', chatRequest(ASK), {
      ...cfg(PERPLEXITY),
      ...ON,
    });
    const raw = await res.text();
    expect(raw).not.toContain('kari.nordmann');
    expect(raw).toContain(URL_B);
  });
});

// ── Gemini grounding queries ────────────────────────────────────────────────

const GROUNDING = {
  webSearchQueries: ['gemini function response images', 'vertex images'],
  groundingChunks: [
    { web: { uri: URL_A, title: TITLE_A } },
    { web: { uri: 'ftp://example.com/x', title: 'ftp' } },
    { web: { uri: URL_B } },
  ],
  groundingSupports: [
    {
      segment: { startIndex: 0, endIndex: SPAN.length, text: SPAN },
      groundingChunkIndices: [0],
    },
  ],
};

function geminiJSON(grounding: any = GROUNDING) {
  return json({
    candidates: [
      {
        content: { role: 'model', parts: [{ text: ANSWER }] },
        finishReason: 'STOP',
        index: 0,
        groundingMetadata: grounding,
      },
    ],
    usageMetadata: {
      promptTokenCount: 40,
      candidatesTokenCount: 12,
      totalTokenCount: 52,
    },
    modelVersion: 'gemini-2.5-flash',
  });
}

function geminiSSE(grounding: any = GROUNDING) {
  const frames = [
    {
      candidates: [
        { content: { role: 'model', parts: [{ text: SPAN }] }, index: 0 },
      ],
      modelVersion: 'gemini-2.5-flash',
    },
    {
      candidates: [
        {
          content: { role: 'model', parts: [{ text: REST }] },
          finishReason: 'STOP',
          index: 0,
          groundingMetadata: grounding,
        },
      ],
      usageMetadata: {
        promptTokenCount: 40,
        candidatesTokenCount: 12,
        totalTokenCount: 52,
      },
      modelVersion: 'gemini-2.5-flash',
    },
  ];
  return sse(frames.map((f) => `data: ${JSON.stringify(f)}\r\n\r\n`).join(''));
}

const messagesRequest = (stream = false) => ({
  model: 'claude-sonnet-4-5',
  max_tokens: 1024,
  stream,
  messages: ASK,
});

describe('Gemini grounding queries as web search blocks', () => {
  test('helper: one search per query, sources on the first, http(s) only', () => {
    const blocks = groundingSearchBlocks(GROUNDING);
    expect(blocks.map((b) => b.type)).toEqual([
      'server_tool_use',
      'web_search_tool_result',
      'server_tool_use',
      'web_search_tool_result',
    ]);
    expect(blocks[0].input).toEqual({
      query: 'gemini function response images',
    });
    expect(blocks[1].tool_use_id).toBe(blocks[0].id);
    expect(blocks[1].content.map((r: any) => [r.url, r.title])).toEqual([
      [URL_A, TITLE_A],
      [URL_B, URL_B],
    ]);
    expect(blocks[3].content).toEqual([]);
    expect(
      groundingSearchBlocks({ webSearchQueries: Array(100).fill('q') })
    ).toHaveLength(32);
  });

  test('default: no web search blocks', async () => {
    upstream(GEMINI_URL, () => geminiJSON());
    const res = await post(app, '/v1/messages', messagesRequest(), {
      ...MSG_HEADERS,
      ...cfg(GEMINI),
    });
    const msg: any = await res.json();
    expect(msg.content.some((b: any) => b.type === 'server_tool_use')).toBe(
      false
    );
  });

  test('extended JSON: search blocks before the cited text', async () => {
    upstream(GEMINI_URL, () => geminiJSON());
    const res = await post(app, '/v1/messages', messagesRequest(), {
      ...MSG_HEADERS,
      ...cfg(GEMINI),
      ...ON,
    });
    const msg: any = await res.json();
    expect(msg.content.map((b: any) => b.type)).toEqual([
      'server_tool_use',
      'web_search_tool_result',
      'server_tool_use',
      'web_search_tool_result',
      'text',
      'text',
    ]);
    expect(msg.content[4].citations[0].url).toBe(URL_A);
    expect(msg.stop_reason).toBe('end_turn');
  });

  test('extended stream: search blocks after the text, before message_delta', async () => {
    upstream(GEMINI_URL, () => geminiSSE());
    const res = await post(app, '/v1/messages', messagesRequest(true), {
      ...MSG_HEADERS,
      ...cfg(GEMINI),
      ...ON,
    });
    const events = parseSSE(await res.text());
    const data = events.map((e: any) => e.data);
    const starts = data.filter((d: any) => d?.type === 'content_block_start');
    expect(starts.map((d: any) => [d.index, d.content_block.type])).toEqual([
      [0, 'text'],
      [1, 'server_tool_use'],
      [2, 'web_search_tool_result'],
      [3, 'server_tool_use'],
      [4, 'web_search_tool_result'],
    ]);
    const input = data.find(
      (d: any) => d?.index === 1 && d?.delta?.type === 'input_json_delta'
    );
    expect(JSON.parse(input.delta.partial_json)).toEqual({
      query: 'gemini function response images',
    });
    expect(starts[2].content_block.tool_use_id).toBe(
      starts[1].content_block.id
    );
    // every block is closed once, in order
    expect(
      data
        .filter((d: any) => d?.type === 'content_block_stop')
        .map((d: any) => d.index)
    ).toEqual([0, 1, 2, 3, 4]);
    const types = data.map((d: any) => d?.type);
    expect(types.lastIndexOf('content_block_stop')).toBeLessThan(
      types.indexOf('message_delta')
    );
  });

  test('output guardrails reach the queries', async () => {
    const EMAIL = 'kari.nordmann@example.no';
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: {
            version: 'default@1',
            sections: {
              guardrails: {
                version: 1,
                rules: [
                  {
                    id: 'email-out',
                    check: 'pii',
                    categories: ['email'],
                    stages: ['output'],
                    action: 'redact',
                  },
                ],
              },
            },
          },
        },
        '"cc"'
      )
    );
    const grounding = { ...GROUNDING, webSearchQueries: [`who is ${EMAIL}`] };
    upstream(GEMINI_URL, () => geminiJSON(grounding));
    const res = await post(app, '/v1/messages', messagesRequest(), {
      ...MSG_HEADERS,
      ...cfg(GEMINI),
      ...ON,
    });
    const raw = await res.text();
    expect(raw).toContain('server_tool_use');
    expect(raw).not.toContain(EMAIL);

    resetHarness();
    upstream(GEMINI_URL, () => geminiSSE(grounding));
    const res2 = await post(app, '/v1/messages', messagesRequest(true), {
      ...MSG_HEADERS,
      ...cfg(GEMINI),
      ...ON,
    });
    const raw2 = await res2.text();
    expect(raw2).toContain('server_tool_use');
    expect(raw2).not.toContain(EMAIL);
  });
});

describe('cache', () => {
  test('extended and default calls never share cache entries', async () => {
    const { computeCacheScope } = await import('../../middlewares/cache');
    const base = {
      provider: 'perplexity-ai',
      requestURL: 'https://api.perplexity.ai/chat/completions',
    };
    const plain = await computeCacheScope(base);
    expect(await computeCacheScope({ ...base, citations: undefined })).toBe(
      plain
    );
    expect(
      await computeCacheScope({ ...base, citations: 'extended' })
    ).not.toBe(plain);
  });
});
