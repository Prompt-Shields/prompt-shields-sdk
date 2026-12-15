/**
 * Opt-in citation mappings (#73, adapters/citationsExtended.ts), on
 * recorded fixtures against the whole gateway app, offline. Off by default;
 * on with `x-ps-citations: extended` or `PS_CITATIONS_EXTENDED=true`.
 *
 * - Perplexity `search_results` / `citations` and `[n]` markers as Chat
 *   annotations, and as `web_search_result_location` for a Messages client.
 * - Anthropic → Chat client: encrypted index kept on the annotation; URL
 *   document citations as that URL.
 * - History: annotations with an encrypted index back to Anthropic.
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
import { OPEN } from '../../middlewares/psPseudonymise/core';
import {
  extendedCitationsWanted,
  groundingSearchBlocks,
  historyCitedBlocks,
  perplexityAnnotations,
  requestDocumentSources,
  validEncryptedIndex,
} from '../../adapters/citationsExtended';
import { AnthropicChatCompleteConfig } from '../../providers/anthropic/chatComplete';

const ENV = process.env.PS_CITATIONS_EXTENDED;
beforeEach(() => {
  resetHarness();
  delete process.env.PS_CITATIONS_EXTENDED;
});
afterEach(() => {
  setCentralPolicy(undefined);
  if (ENV === undefined) delete process.env.PS_CITATIONS_EXTENDED;
  else process.env.PS_CITATIONS_EXTENDED = ENV;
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
    [undefined, 'extended', true],
    [undefined, 'EXTENDED ', true],
    ['true', 'bogus', true],
    [undefined, 'bogus', false],
    ['false', 'on', true],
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
          encrypted_index: ENC,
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
      ...CITED_ANSWER.flatMap((block, index) => [
        {
          type: 'content_block_start',
          index,
          content_block: { type: 'text', text: '', citations: [] },
        },
        ...block.citations.map((citation) => ({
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
    upstream(ANTHROPIC_URL, () =>
      sse(
        events
          .map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`)
          .join('')
      )
    );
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
    expect(annotations[0].url_citation.encrypted_index).toBe(ENC);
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
const historyAsk = (annotations: any[]) => [
  ...ASK,
  { role: 'assistant', content: ANSWER, annotations },
  { role: 'user', content: 'Thanks.' },
];
const withIndex = (encrypted_index?: string) => ({
  type: 'url_citation',
  url_citation: {
    start_index: 0,
    end_index: cp(SPAN).length,
    url: URL_A,
    title: TITLE_A,
    ...(encrypted_index !== undefined && { encrypted_index }),
  },
});

describe('history: annotations back to Anthropic', () => {
  test('extended: an annotation with an encrypted index is a text block citation', async () => {
    upstream(ANTHROPIC_URL, () =>
      anthropicAnswer([{ type: 'text', text: 'Ok.' }])
    );
    await post(
      app,
      '/v1/chat/completions',
      chatRequest(historyAsk([withIndex(ENC)])),
      {
        ...cfg(ANTHROPIC),
        ...ON,
      }
    );
    expect(upstreamCalls[0].body.messages[1]).toEqual({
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
              encrypted_index: ENC,
            },
          ],
        },
        { type: 'text', text: REST },
      ],
    });
  });

  test.each([
    ['default mode', [withIndex(ENC)], {}],
    ['no encrypted index', [withIndex()], ON],
    [
      'an encrypted index that is free text',
      [withIndex('mail kari@example.no')],
      ON,
    ],
    [
      'a non-http URL',
      [
        {
          ...withIndex(ENC),
          url_citation: {
            ...withIndex(ENC).url_citation,
            url: 'file:///etc/passwd',
          },
        },
      ],
      ON,
    ],
  ])('%s: the text goes as before', async (_name, annotations, headers) => {
    upstream(ANTHROPIC_URL, () =>
      anthropicAnswer([{ type: 'text', text: 'Ok.' }])
    );
    await post(
      app,
      '/v1/chat/completions',
      chatRequest(historyAsk(annotations)),
      {
        ...cfg(ANTHROPIC),
        ...headers,
      }
    );
    expect(upstreamCalls[0].body.messages[1]).toEqual({
      role: 'assistant',
      content: [{ type: 'text', text: ANSWER }],
    });
  });

  test('pseudonymisation: the cited text sent upstream is pseudonymised', async () => {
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
    upstream(ANTHROPIC_URL, () =>
      anthropicAnswer([{ type: 'text', text: 'Ok.' }])
    );
    const content = `Read the docs. Write to ${EMAIL} for help.`;
    await post(
      app,
      '/v1/chat/completions',
      chatRequest([
        ...ASK,
        {
          role: 'assistant',
          content,
          annotations: [
            {
              type: 'url_citation',
              url_citation: {
                start_index: 0,
                end_index: 14,
                url: URL_A,
                title: `Contact ${EMAIL}`,
                encrypted_index: ENC,
              },
            },
          ],
        },
        { role: 'user', content: 'Thanks.' },
      ]),
      { ...cfg(ANTHROPIC), ...ON }
    );
    const sent = upstreamCalls[0].body;
    expect(JSON.stringify(sent)).not.toContain(EMAIL);
    const blocks = sent.messages[1].content;
    const citation = blocks.find((b: any) => b.citations)?.citations[0];
    expect(citation.cited_text).toBe('Read the docs.');
    // the rest of the text is pseudonymised; titles are never sent
    expect(JSON.stringify(blocks)).toContain(OPEN);
    expect(citation.title).toBeNull();
    expect(citation.encrypted_index).toBe(ENC);
  });

  test('helper: bounded and never cut inside a placeholder', () => {
    const many = Array.from({ length: 1000 }, () => withIndex(ENC));
    const blocks = historyCitedBlocks(ANSWER, many)!;
    const total = blocks.reduce((n, b) => n + (b.citations?.length ?? 0), 0);
    expect(total).toBeLessThanOrEqual(256);
    const text = `Ask ⟦EMAIL_1⟧ now.`;
    const cut = historyCitedBlocks(text, [
      {
        type: 'url_citation',
        url_citation: {
          start_index: 0,
          end_index: 7,
          url: URL_A,
          encrypted_index: ENC,
        },
      },
    ])!;
    expect(cut[0].text).toBe('Ask ⟦EMAIL_1⟧');
    expect(validEncryptedIndex('a'.repeat(4097))).toBeUndefined();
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
