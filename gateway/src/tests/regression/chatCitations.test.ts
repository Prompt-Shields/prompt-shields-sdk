/**
 * Citations on the Chat Completions route (#73), both directions, on
 * recorded fixtures against the whole gateway app, offline.
 *
 * - Messages client → Chat Completions target (OpenAI search models,
 *   OpenRouter, Gemini grounding): `url_citation` annotations become
 *   `web_search_result_location` citations, the text split at the cited
 *   span in JSON and a `citations_delta` on the text block in a stream.
 *   Perplexity's span-less `citations` URL list is not mapped. Citations on
 *   past assistant text are dropped, their text kept.
 * - Chat Completions client → Anthropic target: web search citations become
 *   `message.annotations` (JSON) and a `delta.annotations` chunk when the
 *   text block closes (stream). Annotations on past assistant messages are
 *   dropped.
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
import {
  CLOSE,
  OPEN,
  Pseudonymisation,
} from '../../middlewares/psPseudonymise/core';
import { citedTextBlocks } from '../../adapters/messagesViaResponses/responseTransform';
import {
  anthropicChatAnnotations,
  flatUrlCitations,
} from '../../adapters/chatCitations';
import {
  createStreamState,
  transformStreamChunk,
} from '../../adapters/messages/streamTransform';
import {
  CodePointIndex,
  googleGroundingOutput,
  mergeGroundingMetadata,
} from '../../adapters/responses/webSearchOutput';
import { transformChatCompletionsToMessages } from '../../adapters/messages/responseTransform';
import { transformResponsesToMessages } from '../../adapters/messagesViaResponses/responseTransform';
import {
  CodePointCounter,
  codePoints,
  editMap,
  moveAnnotations,
  OffsetMap,
  splitsPair,
} from '../../utils/annotationOffsets';
import { annotatedTextKey } from '../../middlewares/psGuardrails/scan';

beforeEach(() => resetHarness());
afterEach(() => setCentralPolicy(undefined));

const HEADERS = {
  'anthropic-version': '2023-06-01',
  'anthropic-beta': 'claude-code-20250219',
  'x-app': 'cli',
};
const headersFor = (config: Record<string, unknown>) => ({
  ...HEADERS,
  'x-portkey-config': JSON.stringify(config),
});

const SPAN = 'Gemini 3 takes images in function responses.';
const REST = ' Older models do not.';
const ANSWER = SPAN + REST;
const DOC_URL = 'https://ai.google.dev/gemini-api/docs/function-calling';
const TITLE = 'Function calling';
const CITATION = {
  type: 'web_search_result_location',
  url: DOC_URL,
  title: TITLE,
  cited_text: SPAN,
  encrypted_index: '',
};
/** OpenAI Chat Completions shape: the span nested under url_citation. */
const chatAnnotation = (start: number, end: number) => ({
  type: 'url_citation',
  url_citation: {
    start_index: start,
    end_index: end,
    url: DOC_URL,
    title: TITLE,
  },
});

function messagesRequest(messages: any[], stream: boolean) {
  return {
    model: 'claude-sonnet-4-5',
    max_tokens: 1024,
    stream,
    messages,
  };
}
const ASK: any[] = [
  { role: 'user', content: 'Can Gemini take images in tool results?' },
];

async function messagesJSON(config: Record<string, unknown>, messages = ASK) {
  const res = await post(
    app,
    '/v1/messages',
    messagesRequest(messages, false),
    headersFor(config)
  );
  expect(res.status).toBe(200);
  const msg: any = await res.json();
  checkAnthropicMessage(msg);
  return msg;
}

async function messagesStream(config: Record<string, unknown>) {
  const res = await post(
    app,
    '/v1/messages',
    messagesRequest(ASK, true),
    headersFor(config)
  );
  expect(res.status).toBe(200);
  const events = parseSSE(await res.text());
  return {
    msg: replayAnthropicStream(events),
    citations: events
      .map((e: any) => e.data)
      .filter((d: any) => d?.delta?.type === 'citations_delta'),
    events,
  };
}

// ── Targets and recorded answers ────────────────────────────────────────────

const OPENAI_SEARCH = {
  provider: 'openai',
  api_key: 'sk-cc',
  override_params: { model: 'gpt-4o-search-preview' },
};
const OPENAI_URL = /api\.openai\.com\/v1\/chat\/completions$/;
const OPENROUTER = {
  provider: 'openrouter',
  api_key: 'or-cc',
  override_params: { model: 'openai/gpt-4o:online' },
};
const OPENROUTER_URL = /openrouter\.ai\/api\/v1\/chat\/completions$/;
const GEMINI = {
  provider: 'google',
  api_key: 'goog-cc',
  override_params: { model: 'gemini-2.5-flash' },
};
const GEMINI_URL =
  /generativelanguage\.googleapis\.com\/v1beta\/models\/gemini-2\.5-flash:(stream)?[gG]enerateContent/;
const PERPLEXITY = {
  provider: 'perplexity-ai',
  api_key: 'pplx-cc',
  override_params: { model: 'sonar' },
};
const PERPLEXITY_URL = /api\.perplexity\.ai\/chat\/completions$/;
const ANTHROPIC = { provider: 'anthropic', api_key: 'sk-ant-cc' };
const ANTHROPIC_URL = /api\.anthropic\.com\/v1\/messages$/;

const USAGE = { prompt_tokens: 40, completion_tokens: 12, total_tokens: 52 };

function chatJSON(
  content: string,
  annotations?: any[],
  model = 'gpt-4o-search-preview'
) {
  return json({
    id: 'chatcmpl-cite',
    object: 'chat.completion',
    created: 1,
    model,
    choices: [
      {
        index: 0,
        message: {
          role: 'assistant',
          content,
          refusal: null,
          ...(annotations && { annotations }),
        },
        finish_reason: 'stop',
      },
    ],
    usage: USAGE,
  });
}

/** A chat stream: the text in two deltas, annotations on a final delta. */
function chatSSE(content: string, annotations: any[]) {
  const base = {
    id: 'chatcmpl-cite',
    object: 'chat.completion.chunk',
    created: 1,
    model: 'gpt-4o-search-preview',
  };
  const cut = Math.floor(content.length / 2);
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
    { ...base, choices: [{ index: 0, delta: { annotations } }] },
    { ...base, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] },
    { ...base, choices: [], usage: USAGE },
  ];
  return sse(
    frames.map((f) => `data: ${JSON.stringify(f)}\n\n`).join('') +
      'data: [DONE]\n\n'
  );
}

const GROUNDING = {
  webSearchQueries: ['gemini function response images'],
  groundingChunks: [{ web: { uri: DOC_URL, title: TITLE } }],
  groundingSupports: [
    {
      // UTF-8 byte offsets, as Gemini sends them
      segment: { startIndex: 0, endIndex: SPAN.length, text: SPAN },
      groundingChunkIndices: [0],
    },
  ],
};

function geminiCandidate() {
  return {
    candidates: [
      {
        content: { role: 'model', parts: [{ text: ANSWER }] },
        finishReason: 'STOP',
        index: 0,
        groundingMetadata: GROUNDING,
      },
    ],
    usageMetadata: {
      promptTokenCount: 40,
      candidatesTokenCount: 12,
      totalTokenCount: 52,
    },
    modelVersion: 'gemini-2.5-flash',
  };
}

/** An Anthropic web search answer: search, then cited and plain text. */
const ANTHROPIC_SEARCH_ANSWER = {
  id: 'msg_cite',
  type: 'message',
  role: 'assistant',
  model: 'claude-sonnet-4-5',
  content: [
    {
      type: 'server_tool_use',
      id: 'srvtoolu_1',
      name: 'web_search',
      input: { query: 'gemini function response images' },
    },
    {
      type: 'web_search_tool_result',
      tool_use_id: 'srvtoolu_1',
      content: [
        {
          type: 'web_search_result',
          url: DOC_URL,
          title: TITLE,
          encrypted_content: 'EqgfCioIARgBIiQ',
          page_age: null,
        },
      ],
    },
    { type: 'text', text: 'In short 🚀: ' },
    {
      type: 'text',
      text: SPAN,
      citations: [
        {
          type: 'web_search_result_location',
          url: DOC_URL,
          title: TITLE,
          cited_text: SPAN,
          encrypted_index: 'Eo8BCioIAhgBIiQ',
        },
      ],
    },
    { type: 'text', text: REST },
  ],
  stop_reason: 'end_turn',
  stop_sequence: null,
  usage: {
    input_tokens: 40,
    output_tokens: 12,
    server_tool_use: { web_search_requests: 1 },
  },
};
const PREFIX = 'In short 🚀: ';
const PREFIX_CP = Array.from(PREFIX).length;

function anthropicSSE(events: any[]) {
  return sse(
    events
      .map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`)
      .join('')
  );
}

const ANTHROPIC_STREAM = [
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
  {
    type: 'content_block_start',
    index: 0,
    content_block: { type: 'text', text: '' },
  },
  {
    type: 'content_block_delta',
    index: 0,
    delta: { type: 'text_delta', text: PREFIX },
  },
  { type: 'content_block_stop', index: 0 },
  {
    type: 'content_block_start',
    index: 1,
    content_block: { type: 'text', text: '', citations: [] },
  },
  {
    type: 'content_block_delta',
    index: 1,
    delta: {
      type: 'citations_delta',
      citation: {
        type: 'web_search_result_location',
        url: DOC_URL,
        title: TITLE,
        cited_text: SPAN,
        encrypted_index: 'Eo8BCioIAhgBIiQ',
      },
    },
  },
  {
    type: 'content_block_delta',
    index: 1,
    delta: { type: 'text_delta', text: SPAN },
  },
  { type: 'content_block_stop', index: 1 },
  {
    type: 'content_block_start',
    index: 2,
    content_block: { type: 'text', text: '' },
  },
  {
    type: 'content_block_delta',
    index: 2,
    delta: { type: 'text_delta', text: REST },
  },
  { type: 'content_block_stop', index: 2 },
  {
    type: 'message_delta',
    delta: { stop_reason: 'end_turn', stop_sequence: null },
    usage: { output_tokens: 12 },
  },
  { type: 'message_stop' },
];

const EXPECTED_CHAT_ANNOTATION = chatAnnotation(
  PREFIX_CP,
  PREFIX_CP + SPAN.length
);

// ── (1) Messages client → Chat Completions target ───────────────────────────

describe('Messages client on a Chat Completions target', () => {
  test('OpenAI url_citation annotations become web_search_result_location citations, split at the cited span', async () => {
    upstream(OPENAI_URL, () =>
      chatJSON(ANSWER, [chatAnnotation(0, SPAN.length)])
    );
    const msg = await messagesJSON(OPENAI_SEARCH);
    expect(msg.content).toEqual([
      { type: 'text', text: SPAN, citations: [CITATION] },
      { type: 'text', text: REST },
    ]);
  });

  test('offsets count code points: text after an emoji is cited correctly', async () => {
    const text = PREFIX + ANSWER;
    upstream(OPENAI_URL, () =>
      chatJSON(text, [chatAnnotation(PREFIX_CP, PREFIX_CP + SPAN.length)])
    );
    const msg = await messagesJSON(OPENAI_SEARCH);
    expect(msg.content).toEqual([
      { type: 'text', text: PREFIX },
      { type: 'text', text: SPAN, citations: [CITATION] },
      { type: 'text', text: REST },
    ]);
  });

  test('in the stream, annotations are citations_delta events on the text block, before it closes', async () => {
    upstream(OPENAI_URL, () =>
      chatSSE(ANSWER, [chatAnnotation(0, SPAN.length)])
    );
    const { msg, citations, events } = await messagesStream(OPENAI_SEARCH);
    expect(msg.content).toEqual([{ type: 'text', text: ANSWER }]);
    expect(citations).toEqual([
      {
        type: 'content_block_delta',
        index: 0,
        delta: { type: 'citations_delta', citation: CITATION },
      },
    ]);
    const types = events.map((e: any) => e.data?.type);
    expect(types.lastIndexOf('content_block_delta')).toBeLessThan(
      types.indexOf('content_block_stop')
    );
  });

  test('OpenRouter (:online) annotations survive the provider transform', async () => {
    upstream(OPENROUTER_URL, () =>
      chatJSON(ANSWER, [chatAnnotation(0, SPAN.length)], 'openai/gpt-4o:online')
    );
    const msg = await messagesJSON(OPENROUTER);
    expect(msg.content[0]).toEqual({
      type: 'text',
      text: SPAN,
      citations: [CITATION],
    });
  });

  test('Gemini Google Search grounding maps as on the Responses route (JSON and stream)', async () => {
    upstream(GEMINI_URL, () => json(geminiCandidate()));
    const msg = await messagesJSON(GEMINI);
    expect(msg.content).toEqual([
      { type: 'text', text: SPAN, citations: [CITATION] },
      { type: 'text', text: REST },
    ]);

    resetHarness();
    upstream(GEMINI_URL, () =>
      sse(`data: ${JSON.stringify(geminiCandidate())}\r\n\r\n`)
    );
    const { msg: streamed, citations } = await messagesStream(GEMINI);
    expect(streamed.content).toEqual([{ type: 'text', text: ANSWER }]);
    expect(citations.map((d: any) => d.delta.citation)).toEqual([CITATION]);
  });

  test("Perplexity's span-less citations list is not mapped; the text is kept whole", async () => {
    upstream(PERPLEXITY_URL, () =>
      json({
        id: 'pplx-1',
        object: 'chat.completion',
        created: 1,
        model: 'sonar',
        citations: [DOC_URL],
        choices: [
          {
            index: 0,
            message: { role: 'assistant', content: `${SPAN} [1]` },
            finish_reason: 'stop',
          },
        ],
        usage: USAGE,
      })
    );
    const msg = await messagesJSON(PERPLEXITY);
    expect(msg.content).toEqual([{ type: 'text', text: `${SPAN} [1]` }]);
  });

  test('history: citations on past assistant text are dropped, their text kept', async () => {
    upstream(OPENAI_URL, () => chatJSON('Thanks.'));
    await messagesJSON(OPENAI_SEARCH, [
      ...ASK,
      {
        role: 'assistant',
        content: [
          {
            type: 'text',
            text: SPAN,
            citations: [{ ...CITATION, encrypted_index: 'Eo8BCioIAhgBIiQ' }],
          },
          {
            type: 'text',
            text: REST,
            citations: [
              {
                type: 'char_location',
                cited_text: REST,
                document_index: 0,
                document_title: null,
                start_char_index: 0,
                end_char_index: REST.length,
              },
            ],
          },
        ],
      },
      { role: 'user', content: 'Thanks.' },
    ]);
    const body = upstreamCalls[0].body;
    expect(body.messages[1]).toEqual({
      role: 'assistant',
      content: [
        { type: 'text', text: SPAN },
        { type: 'text', text: REST },
      ],
    });
    const raw = JSON.stringify(body);
    expect(raw).not.toContain('annotations');
    expect(raw).not.toContain('Eo8BCioIAhgBIiQ');
  });
});

// ── (2) Chat Completions client → Anthropic target ──────────────────────────

function chatRequest(messages: any[], stream: boolean) {
  return { model: 'claude-sonnet-4-5', max_tokens: 1024, stream, messages };
}
const CHAT_ASK = [
  { role: 'user', content: 'Can Gemini take images in tool results?' },
];

describe('Chat Completions client on an Anthropic target', () => {
  test.each([false, true])(
    'web search citations become message.annotations (strict compliance %s)',
    async (strict) => {
      upstream(ANTHROPIC_URL, () => json(ANTHROPIC_SEARCH_ANSWER));
      const res = await post(
        app,
        '/v1/chat/completions',
        chatRequest(CHAT_ASK, false),
        {
          'x-portkey-config': JSON.stringify(ANTHROPIC),
          'x-portkey-strict-open-ai-compliance': String(strict),
        }
      );
      expect(res.status).toBe(200);
      const body: any = await res.json();
      const message = body.choices[0].message;
      expect(message.content).toBe(PREFIX + ANSWER);
      expect(message.annotations).toEqual([EXPECTED_CHAT_ANNOTATION]);
      // the annotation's span is the cited text, counted in code points
      const a = message.annotations[0].url_citation;
      expect(
        Array.from(message.content).slice(a.start_index, a.end_index).join('')
      ).toBe(SPAN);
      if (strict) expect(JSON.stringify(body)).not.toContain('Eo8BCioIAhgBIiQ');
    }
  );

  test('in the stream, a delta.annotations chunk follows the cited text block', async () => {
    upstream(ANTHROPIC_URL, () => anthropicSSE(ANTHROPIC_STREAM));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(CHAT_ASK, true),
      {
        'x-portkey-config': JSON.stringify(ANTHROPIC),
        'x-portkey-strict-open-ai-compliance': 'true',
      }
    );
    expect(res.status).toBe(200);
    const chunks = (await res.text())
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l));
    const content = chunks
      .map((c) => c.choices?.[0]?.delta?.content ?? '')
      .join('');
    expect(content).toBe(PREFIX + ANSWER);
    const withAnnotations = chunks.filter(
      (c) => c.choices?.[0]?.delta?.annotations
    );
    expect(withAnnotations).toHaveLength(1);
    expect(withAnnotations[0].choices[0].delta.annotations).toEqual([
      EXPECTED_CHAT_ANNOTATION,
    ]);
    // after the cited text, before the rest
    const at = chunks.indexOf(withAnnotations[0]);
    const before = chunks
      .slice(0, at)
      .map((c) => c.choices?.[0]?.delta?.content ?? '')
      .join('');
    expect(before).toBe(PREFIX + SPAN);
  });

  test('history: annotations on a past assistant message are dropped', async () => {
    upstream(ANTHROPIC_URL, () =>
      json({
        ...ANTHROPIC_SEARCH_ANSWER,
        content: [{ type: 'text', text: 'Ok.' }],
      })
    );
    await post(
      app,
      '/v1/chat/completions',
      chatRequest(
        [
          ...CHAT_ASK,
          {
            role: 'assistant',
            content: ANSWER,
            annotations: [chatAnnotation(0, SPAN.length)],
          },
          { role: 'user', content: 'Thanks.' },
        ],
        false
      ),
      { 'x-portkey-config': JSON.stringify(ANTHROPIC) }
    );
    const sent = upstreamCalls[0].body;
    expect(sent.messages[1]).toEqual({
      role: 'assistant',
      content: [{ type: 'text', text: ANSWER }],
    });
    expect(JSON.stringify(sent)).not.toContain('url_citation');
  });
});

// ── (3) Pseudonymisation ────────────────────────────────────────────────────

describe('pseudonymisation and citations on the Chat Completions route', () => {
  const EMAIL = 'kari.nordmann@example.no';
  const TOKEN = `${OPEN}EMAIL_1${CLOSE}`;
  beforeEach(() =>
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
    )
  );

  test('Messages client: the cited text is restored', async () => {
    const cited = `Write to ${TOKEN}.`;
    upstream(OPENAI_URL, () =>
      chatJSON(`${cited} Done.`, [chatAnnotation(0, Array.from(cited).length)])
    );
    const msg = await messagesJSON(OPENAI_SEARCH, [
      { role: 'user', content: `Who handles ${EMAIL}?` },
    ]);
    expect(msg.content[0].text).toBe(`Write to ${EMAIL}.`);
    expect(msg.content[0].citations[0].cited_text).toBe(`Write to ${EMAIL}.`);
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(EMAIL);
  });

  test('Chat client: annotation offsets follow the restored content', async () => {
    const lead = `Ask ${TOKEN}: `;
    upstream(ANTHROPIC_URL, () =>
      json({
        ...ANTHROPIC_SEARCH_ANSWER,
        content: [
          { type: 'text', text: lead },
          ANTHROPIC_SEARCH_ANSWER.content[3],
        ],
      })
    );
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest([{ role: 'user', content: `Who handles ${EMAIL}?` }], false),
      { 'x-portkey-config': JSON.stringify(ANTHROPIC) }
    );
    const message = ((await res.json()) as any).choices[0].message;
    expect(message.content).toBe(`Ask ${EMAIL}: ${SPAN}`);
    const a = message.annotations[0].url_citation;
    expect(message.content.slice(a.start_index, a.end_index)).toBe(SPAN);
  });
});

// ── (4) Helpers ─────────────────────────────────────────────────────────────

describe('citation helpers', () => {
  test('citedTextBlocks counts code points (shared with the Responses route)', () => {
    const text = '🚀 ' + SPAN;
    expect(
      citedTextBlocks(text, [
        {
          type: 'url_citation',
          start_index: 2,
          end_index: 2 + SPAN.length,
          url: DOC_URL,
          title: TITLE,
        },
      ])
    ).toEqual([
      { type: 'text', text: '🚀 ' },
      { type: 'text', text: SPAN, citations: [CITATION] },
    ]);
  });

  test('flatUrlCitations takes nested and flat url_citations and drops the rest', () => {
    expect(
      flatUrlCitations([
        chatAnnotation(0, 3),
        {
          type: 'url_citation',
          start_index: 1,
          end_index: 2,
          url: 'https://u.example',
        },
        { type: 'file_citation', file_id: 'f' },
        { type: 'url_citation', url_citation: { url: 'no-span' } },
        null,
      ])
    ).toEqual([
      {
        type: 'url_citation',
        start_index: 0,
        end_index: 3,
        url: DOC_URL,
        title: TITLE,
      },
      {
        type: 'url_citation',
        start_index: 1,
        end_index: 2,
        url: 'https://u.example',
        title: '',
      },
    ]);
  });

  test('anthropicChatAnnotations leaves document citations out', () => {
    expect(
      anthropicChatAnnotations([
        {
          type: 'text',
          text: 'Ship on Friday.',
          citations: [
            {
              type: 'char_location',
              cited_text: 'Ship on Friday.',
              document_index: 0,
              start_char_index: 0,
              end_char_index: 15,
            },
          ],
        },
      ])
    ).toEqual([]);
  });
});

// ── (5) Hardening: bounds, placeholders, guardrails, input ──────────────────

describe('citation hardening', () => {
  const EMAIL = 'kari.nordmann@example.no';
  const tok = (n: number) => `${OPEN}EMAIL_${n}${CLOSE}`;
  const policy = (sections: Record<string, unknown>) =>
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: { version: 'default@1', sections },
        },
        '"cc"'
      )
    );

  test('restoreAnnotated is linear: 50k placeholders restore quickly', () => {
    const p = new Pseudonymisation();
    p.pseudonymiseChat([{ role: 'user', content: `mail ${EMAIL}` }]);
    const text = `${tok(1)} `.repeat(50_000);
    const length = Array.from(text).length;
    const annotations: any[] = [chatAnnotation(0, length)];
    const t0 = Date.now();
    const out = p.restoreAnnotated(text, annotations);
    const ms = Date.now() - t0;
    expect(out).toBe(`${EMAIL} `.repeat(50_000));
    expect(annotations[0].url_citation.end_index).toBe(Array.from(out).length);
    // ~90 ms locally; was tens of seconds before the single-pass rewrite
    expect(ms).toBeLessThan(500);
  });

  test('restoreAnnotated moves each annotation on its own and drops one inside a placeholder', () => {
    const p = new Pseudonymisation();
    p.pseudonymiseChat([{ role: 'user', content: `mail ${EMAIL}` }]);
    const text = `Ask ${tok(1)}. ${SPAN}`;
    const at = Array.from(`Ask ${tok(1)}. `).length;
    const annotations: any[] = [
      chatAnnotation(at, at + SPAN.length),
      chatAnnotation(5, at), // starts inside the placeholder
      chatAnnotation(0, 10_000), // out of range
      { type: 'file_citation', index: 1 },
    ];
    const out = p.restoreAnnotated(text, annotations);
    expect(out).toBe(`Ask ${EMAIL}. ${SPAN}`);
    expect(annotations).toHaveLength(2);
    const a = annotations[0].url_citation;
    expect(out.slice(a.start_index, a.end_index)).toBe(SPAN);
    expect(annotations[1]).toEqual({ type: 'file_citation', index: 1 });
  });

  test('a citation cut is never inside a placeholder', () => {
    const text = `Write to ${tok(1)} today.`;
    const inside = Array.from('Write to ').length + 3;
    const blocks = citedTextBlocks(text, [
      {
        type: 'url_citation',
        start_index: inside,
        end_index: Array.from(text).length,
        url: DOC_URL,
        title: TITLE,
      },
    ]);
    expect(blocks.map((b) => b.text)).toEqual([
      'Write to ',
      `${tok(1)} today.`,
    ]);
  });

  test('only http(s) URLs are cited; annotations and cited text are bounded', () => {
    expect(
      flatUrlCitations([
        {
          type: 'url_citation',
          url_citation: {
            start_index: 0,
            end_index: 1,
            url: 'javascript:alert(1)',
          },
        },
        {
          type: 'url_citation',
          url_citation: {
            start_index: 0,
            end_index: 1,
            url: 'data:text/html,x',
          },
        },
      ])
    ).toEqual([]);
    const many = Array.from({ length: 5000 }, (_, i) =>
      chatAnnotation(i, i + 1)
    );
    expect(flatUrlCitations(many)).toHaveLength(256);
    const long = 'x'.repeat(10_000);
    const blocks = citedTextBlocks(long, [
      {
        type: 'url_citation',
        start_index: 0,
        end_index: 10_000,
        url: DOC_URL,
        title: TITLE,
      },
    ]);
    expect(blocks[0].text).toHaveLength(10_000);
    expect(blocks[0].citations[0].cited_text).toHaveLength(2048);
  });

  test('a stream with thousands of annotations sends at most 256 citations', async () => {
    const text = 'x'.repeat(4000);
    const many = Array.from({ length: 4000 }, (_, i) =>
      chatAnnotation(i, i + 1)
    );
    upstream(OPENAI_URL, () => chatSSE(text, many));
    const { msg, citations } = await messagesStream(OPENAI_SEARCH);
    expect(msg.content[0].text).toBe(text);
    expect(citations).toHaveLength(256);
  });

  test('output redact guardrails reach cited text and titles (JSON and stream)', async () => {
    policy({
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
    });
    const cited = `Mail ${EMAIL}.`;
    const annotation = {
      type: 'url_citation',
      url_citation: {
        start_index: 0,
        end_index: cited.length,
        url: DOC_URL,
        title: `Contact ${EMAIL}`,
      },
    };
    upstream(OPENAI_URL, () => chatJSON(cited, [annotation]));
    const res = await post(
      app,
      '/v1/messages',
      messagesRequest(ASK, false),
      headersFor(OPENAI_SEARCH)
    );
    const raw = await res.text();
    expect(raw).not.toContain(EMAIL);
    const msg = JSON.parse(raw);
    expect(msg.content[0].citations[0].cited_text).toContain('[EMAIL]');
    expect(msg.content[0].citations[0].title).toContain('[EMAIL]');

    resetHarness();
    upstream(OPENAI_URL, () => chatSSE(cited, [annotation]));
    const res2 = await post(
      app,
      '/v1/messages',
      messagesRequest(ASK, true),
      headersFor(OPENAI_SEARCH)
    );
    expect(await res2.text()).not.toContain(EMAIL);

    resetHarness();
    upstream(ANTHROPIC_URL, () =>
      json({
        ...ANTHROPIC_SEARCH_ANSWER,
        content: [
          {
            type: 'text',
            text: SPAN,
            citations: [{ ...CITATION, title: `Contact ${EMAIL}` }],
          },
        ],
      })
    );
    const res3 = await post(
      app,
      '/v1/chat/completions',
      chatRequest(CHAT_ASK, false),
      {
        'x-portkey-config': JSON.stringify(ANTHROPIC),
        'x-portkey-strict-open-ai-compliance': 'true',
      }
    );
    const body3 = await res3.text();
    expect(body3).not.toContain(EMAIL);
    expect(body3).toContain('url_citation');
  });

  test('history: cited text and titles are pseudonymised before an Anthropic target', async () => {
    policy({
      pseudonymisation: { version: 1, enabled: true, categories: ['email'] },
    });
    upstream(ANTHROPIC_URL, () =>
      json({
        ...ANTHROPIC_SEARCH_ANSWER,
        content: [{ type: 'text', text: 'Ok.' }],
      })
    );
    const res = await post(
      app,
      '/v1/messages',
      messagesRequest(
        [
          ...ASK,
          {
            role: 'assistant',
            content: [
              {
                type: 'text',
                text: `Write to ${EMAIL}.`,
                citations: [
                  {
                    ...CITATION,
                    title: `Contact ${EMAIL}`,
                    cited_text: `Write to ${EMAIL}.`,
                    encrypted_index: 'Eo8BCioIAhgBIiQ',
                  },
                  {
                    type: 'char_location',
                    cited_text: `Write to ${EMAIL}.`,
                    document_index: 0,
                    document_title: `Notes for ${EMAIL}`,
                    start_char_index: 0,
                    end_char_index: 10,
                  },
                ],
              },
            ],
          },
          { role: 'user', content: 'Thanks.' },
        ],
        false
      ),
      headersFor(ANTHROPIC)
    );
    expect(res.status).toBe(200);
    const sent = upstreamCalls[0].body;
    expect(JSON.stringify(sent)).not.toContain(EMAIL);
    const citations = sent.messages[1].content[0].citations;
    expect(citations[0].cited_text).toContain(OPEN);
    expect(citations[0].title).toContain(OPEN);
    expect(citations[1].document_title).toContain(OPEN);
    // the encrypted index travels unchanged
    expect(citations[0].encrypted_index).toBe('Eo8BCioIAhgBIiQ');
  });
});

// ── (6) Work bounded on hostile answers ─────────────────────────────────────

describe('citation work stays linear on hostile answers', () => {
  const nested = (n: number, length: number) =>
    Array.from({ length: n }, (_, i) => ({
      type: 'url_citation',
      start_index: i,
      end_index: length - i,
      url: `https://example.com/${i}`,
      title: 't'.repeat(2048),
    }));

  test('citedTextBlocks writes at most 256 citations per message', () => {
    const text = 'x'.repeat(1_000_000);
    const t0 = Date.now();
    const blocks = citedTextBlocks(text, nested(256, text.length));
    const ms = Date.now() - t0;
    const citations = blocks.reduce(
      (n, b) => n + (b.citations ? b.citations.length : 0),
      0
    );
    expect(citations).toBeLessThanOrEqual(256);
    expect(blocks.map((b) => b.text).join('')).toBe(text);
    expect(JSON.stringify(blocks).length).toBeLessThan(3_000_000);
    expect(ms).toBeLessThan(2000);
  });

  const chunk = (delta: any, extra: any = {}) =>
    `data: ${JSON.stringify({
      id: 'c',
      object: 'chat.completion.chunk',
      model: 'm',
      choices: [{ index: 0, delta, ...extra }],
    })}`;

  test('many text blocks with annotations and grounding: linear stream work', () => {
    const grounding = {
      webSearchQueries: Array.from({ length: 2000 }, (_, i) => `q${i}`),
      groundingChunks: Array.from({ length: 2000 }, (_, i) => ({
        web: { uri: `https://example.com/${i}`, title: `t${i}` },
      })),
      groundingSupports: Array.from({ length: 2000 }, (_, i) => ({
        segment: { startIndex: i, endIndex: i + 5, text: 'xxxxx' },
        groundingChunkIndices: [i],
      })),
    };
    const state = createStreamState('m');
    const t0 = Date.now();
    transformStreamChunk(
      chunk({ role: 'assistant', annotations: [chatAnnotation(0, 5)] }),
      state
    );
    transformStreamChunk(chunk({}, { groundingMetadata: grounding }), state);
    transformStreamChunk(chunk({}, { groundingMetadata: grounding }), state);
    let out = '';
    for (let i = 0; i < 20_000; i++) {
      out +=
        transformStreamChunk(chunk({ reasoning_content: 'r' }), state) ?? '';
      out +=
        transformStreamChunk(chunk({ content: 'x'.repeat(10) }), state) ?? '';
    }
    out +=
      transformStreamChunk(chunk({}, { finish_reason: 'stop' }), state) ?? '';
    const ms = Date.now() - t0;
    expect(out).toContain('citations_delta');
    expect(out.split('citations_delta').length - 1).toBeLessThanOrEqual(256);
    expect(ms).toBeLessThan(5000);
  });

  test('grounding with thousands of supports and chunks maps quickly', () => {
    const text = 'abcde '.repeat(40_000);
    const n = 5000;
    const grounding = {
      groundingChunks: Array.from({ length: n }, (_, i) => ({
        web: { uri: `https://example.com/${i}`, title: `t${i}` },
      })),
      groundingSupports: Array.from({ length: n }, (_, i) => ({
        segment: { startIndex: 6 * i, endIndex: 6 * i + 5, text: 'abcde' },
        groundingChunkIndices: [i],
      })),
    };
    const t0 = Date.now();
    const merged = mergeGroundingMetadata([grounding, grounding, grounding]);
    const out = googleGroundingOutput(merged, text, true);
    const ms = Date.now() - t0;
    expect(out.annotations.length).toBeLessThanOrEqual(256);
    expect(out.annotations[1]).toMatchObject({ start_index: 6, end_index: 11 });
    expect(ms).toBeLessThan(2000);
  });
});

// ── (7) Memory and shared budgets ───────────────────────────────────────────

describe('citation memory and budgets', () => {
  test('CodePointIndex matches a code point array, across split appends', () => {
    const pieces = ['ab😀c', '\ud83d', '\ude00é漢字', 'x'.repeat(600), '🚀z'];
    const idx = new CodePointIndex();
    for (const p of pieces) idx.append(p);
    const text = pieces.join('');
    const cps = Array.from(text);
    expect(idx.text).toBe(text);
    expect(idx.length).toBe(cps.length);
    const bytes = [0];
    for (const c of cps)
      bytes.push(bytes[bytes.length - 1] + Buffer.byteLength(c));
    const units = [0];
    for (const c of cps) units.push(units[units.length - 1] + c.length);
    for (let i = 0; i <= cps.length; i++) {
      expect(idx.unitAt(i)).toBe(units[i]);
      expect(idx.cpAtByte(bytes[i])).toBe(i);
      expect(idx.cpAtUnit(units[i])).toBe(i);
    }
    expect(idx.cpAtUnit(units[2] + 1)).toBe(-1); // inside a pair
    expect(idx.cpAtByte(bytes[2] + 1)).toBe(-1); // inside a code point
    expect(idx.slice(2, 8)).toBe(cps.slice(2, 8).join(''));
    expect(idx.slice(600, 10_000)).toBe(cps.slice(600).join(''));
  });

  const chunk = (delta: any, extra: any = {}) =>
    `data: ${JSON.stringify({
      id: 'c',
      object: 'chat.completion.chunk',
      model: 'm',
      choices: [{ index: 0, delta, ...extra }],
    })}`;

  test('a 5M-character stream without citations keeps no per-character arrays', () => {
    const state: any = createStreamState('m');
    const piece = '漢字かな'.repeat(2500); // 10k code points
    for (let i = 0; i < 500; i++)
      transformStreamChunk(chunk({ content: piece }), state);
    transformStreamChunk(chunk({}, { finish_reason: 'stop' }), state);
    expect(state.textIndex.length).toBe(5_000_000);
    expect(state.textIndex.checkpoints).toBeLessThanOrEqual(
      5_000_000 / 256 + 2
    );
    for (const v of Object.values(state))
      if (Array.isArray(v)) expect(v.length).toBeLessThan(1000);
  });

  test('stream grounding over 10 MB with 64 chunks of mismatching supports stays fast', () => {
    const state = createStreamState('m');
    const piece = 'abcdefghij'.repeat(100_000); // 1 MB
    for (let i = 0; i < 10; i++)
      transformStreamChunk(chunk({ content: piece }), state);
    const grounding = {
      groundingChunks: [{ web: { uri: 'https://example.com/', title: 't' } }],
      groundingSupports: Array.from({ length: 256 }, (_, i) => ({
        segment: { startIndex: 3, endIndex: 9, text: `missing ${i}` },
        groundingChunkIndices: [0],
      })),
    };
    const t0 = Date.now();
    for (let i = 0; i < 64; i++)
      transformStreamChunk(chunk({}, { groundingMetadata: grounding }), state);
    transformStreamChunk(chunk({}, { finish_reason: 'stop' }), state);
    expect(Date.now() - t0).toBeLessThan(5000);
  });

  test('googleGroundingOutput over 10 MB with 256 mismatching supports stays fast', () => {
    const text = 'abcdefghij'.repeat(1_000_000);
    const grounding = {
      groundingChunks: Array.from({ length: 64 }, (_, i) => ({
        web: { uri: `https://example.com/${i}`, title: 't' },
      })),
      groundingSupports: Array.from({ length: 256 }, (_, i) => ({
        segment: { startIndex: 3, endIndex: 9, text: `missing ${i}` },
        groundingChunkIndices: [i % 64],
      })),
    };
    const t0 = Date.now();
    const out = googleGroundingOutput(grounding, text, false);
    expect(out.annotations).toEqual([]);
    expect(Date.now() - t0).toBeLessThan(5000);
  });

  const nestedChat = (length: number) =>
    Array.from({ length: 256 }, (_, i) => ({
      type: 'url_citation',
      url_citation: {
        start_index: i,
        end_index: length - i,
        url: `https://example.com/${i}`,
        title: 't',
      },
    }));

  test('one budget across choices: at most 256 citations per Messages response', () => {
    const text = 'x'.repeat(10_000);
    const choice = (index: number) => ({
      index,
      message: {
        role: 'assistant',
        content: text,
        annotations: nestedChat(text.length),
      },
      finish_reason: 'stop',
    });
    const msg: any = transformChatCompletionsToMessages(
      {
        id: 'c',
        object: 'chat.completion',
        created: 1,
        model: 'm',
        choices: Array.from({ length: 40 }, (_, i) => choice(i)),
        usage: USAGE,
      } as any,
      200,
      'openai'
    );
    const n = msg.content.reduce(
      (k: number, b: any) => k + (b.citations?.length ?? 0),
      0
    );
    expect(n).toBeGreaterThan(0);
    expect(n).toBeLessThanOrEqual(256);
  });

  test('one budget across output_text parts on the Responses route', () => {
    const text = 'x'.repeat(10_000);
    const flat = nestedChat(text.length).map((a) => ({
      type: 'url_citation',
      ...a.url_citation,
    }));
    const msg: any = transformResponsesToMessages(
      {
        id: 'r',
        model: 'm',
        status: 'completed',
        output: Array.from({ length: 40 }, (_, i) => ({
          id: `msg_${i}`,
          type: 'message',
          role: 'assistant',
          content: [{ type: 'output_text', text, annotations: flat }],
        })),
        usage: {},
      },
      200,
      'openai'
    );
    const n = msg.content.reduce(
      (k: number, b: any) => k + (b.citations?.length ?? 0),
      0
    );
    expect(n).toBeGreaterThan(0);
    expect(n).toBeLessThanOrEqual(256);
  });

  test('the cited text budget is shared too', () => {
    const text = 'y'.repeat(4000);
    // cited text is cut to 2,048: the third citation finds the budget spent
    const budget = { count: 1000, chars: 3000 };
    const blocks = citedTextBlocks(
      text,
      [
        {
          type: 'url_citation',
          start_index: 0,
          end_index: 4000,
          url: DOC_URL,
          title: '',
        },
      ],
      budget
    );
    const more = citedTextBlocks(
      text,
      [
        {
          type: 'url_citation',
          start_index: 0,
          end_index: 4000,
          url: DOC_URL,
          title: '',
        },
      ],
      budget
    );
    expect(blocks[0].citations).toHaveLength(1);
    expect(more[0].citations).toHaveLength(1);
    const last = citedTextBlocks(
      text,
      [
        {
          type: 'url_citation',
          start_index: 0,
          end_index: 4000,
          url: DOC_URL,
          title: '',
        },
      ],
      budget
    );
    expect(last[0].citations).toBeUndefined();
  });
});

// ── (7) Offsets after guardrail redaction, titles and pseudonymisation ─────

describe('citation offsets follow output guardrail redaction', () => {
  const EMAIL = 'kari.nordmann@example.no';
  const policy = (sections: Record<string, unknown>) =>
    setCentralPolicy(
      parsePolicyBundle(
        {
          schema: 'ps-policy-bundle.v1',
          tenant: { version: 'default@1', sections },
        },
        '"cc"'
      )
    );
  const redactEmail = () =>
    policy({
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
    });
  beforeEach(redactEmail);

  const cp = (s: string) => Array.from(s).length;
  const slice = (text: string, a: any) =>
    Array.from(text).slice(a.start_index, a.end_index).join('');
  // '🚀 Mail <email> or see <SPAN>': four citations over it
  const LEAD = `🚀 Mail `;
  const CONTENT = `${LEAD}${EMAIL} or see ${SPAN}`;
  const AT = cp(LEAD);
  const AFTER = AT + cp(EMAIL);
  const SPAN_AT = cp(CONTENT) - cp(SPAN);
  const ANNOTATIONS = () => [
    chatAnnotation(SPAN_AT, cp(CONTENT)), // after the email: moves
    chatAnnotation(AT, AFTER), // the email itself: dropped
    chatAnnotation(2, AFTER), // ends at the email's end
    chatAnnotation(AT + 3, AFTER + 3), // starts inside it: widened
  ];
  const REDACTED = `${LEAD}[EMAIL] or see ${SPAN}`;
  const expectMoved = (content: string, annotations: any[]) => {
    expect(content).toBe(REDACTED);
    const spans = annotations.map((a: any) =>
      slice(content, a.url_citation ?? a)
    );
    expect(spans).toEqual([SPAN, 'Mail [EMAIL]', '[EMAIL] or']);
  };

  test('Chat Completions JSON: annotations move, one over the redacted value is dropped', async () => {
    upstream(OPENAI_URL, () => chatJSON(CONTENT, ANNOTATIONS()));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(CHAT_ASK, false),
      { 'x-portkey-config': JSON.stringify(OPENAI_SEARCH) }
    );
    expect(res.status).toBe(200);
    const message = ((await res.json()) as any).choices[0].message;
    expectMoved(message.content, message.annotations);
  });

  test('Chat Completions stream: delta.annotations move with the redacted deltas', async () => {
    upstream(OPENAI_URL, () => chatSSE(CONTENT, ANNOTATIONS()));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(CHAT_ASK, true),
      { 'x-portkey-config': JSON.stringify(OPENAI_SEARCH) }
    );
    const raw = await res.text();
    expect(raw).not.toContain(EMAIL);
    const chunks = raw
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l));
    const content = chunks
      .map((c) => c.choices?.[0]?.delta?.content ?? '')
      .join('');
    const annotations = chunks.flatMap(
      (c) => c.choices?.[0]?.delta?.annotations ?? []
    );
    expectMoved(content, annotations);
  });

  test('Anthropic target, Chat client stream: the gateway-made annotations move too', async () => {
    const lead = `Mail ${EMAIL}: `;
    const events = JSON.parse(JSON.stringify(ANTHROPIC_STREAM));
    events[2].delta.text = lead;
    upstream(ANTHROPIC_URL, () => anthropicSSE(events));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(CHAT_ASK, true),
      {
        'x-portkey-config': JSON.stringify(ANTHROPIC),
        'x-portkey-strict-open-ai-compliance': 'true',
      }
    );
    const chunks = (await res.text())
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l));
    const content = chunks
      .map((c) => c.choices?.[0]?.delta?.content ?? '')
      .join('');
    expect(content).toBe(`Mail [EMAIL]: ${ANSWER}`);
    const [a] = chunks.flatMap((c) => c.choices?.[0]?.delta?.annotations ?? []);
    expect(slice(content, a.url_citation)).toBe(SPAN);
  });

  test('Anthropic target, Chat client JSON: annotations move', async () => {
    upstream(ANTHROPIC_URL, () =>
      json({
        ...ANTHROPIC_SEARCH_ANSWER,
        content: [
          { type: 'text', text: `Mail ${EMAIL}: ` },
          ANTHROPIC_SEARCH_ANSWER.content[3],
        ],
      })
    );
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(CHAT_ASK, false),
      { 'x-portkey-config': JSON.stringify(ANTHROPIC) }
    );
    const message = ((await res.json()) as any).choices[0].message;
    expect(message.content).toBe(`Mail [EMAIL]: ${SPAN}`);
    expect(slice(message.content, message.annotations[0].url_citation)).toBe(
      SPAN
    );
  });

  // ── Responses API ──
  const RESPONSES_URL = /api\.openai\.com\/v1\/responses$/;
  const flat = (a: any) => ({ type: 'url_citation', ...a.url_citation });
  const responsesBody = (stream: boolean) => ({
    model: 'gpt-5',
    input: 'Can Gemini take images in tool results?',
    stream,
  });
  const outputMessage = (text: string, annotations: any[]) => ({
    id: 'msg_r',
    type: 'message',
    role: 'assistant',
    status: 'completed',
    content: [{ type: 'output_text', text, annotations }],
  });

  test('Responses JSON: output_text annotations move', async () => {
    upstream(RESPONSES_URL, () =>
      json({
        id: 'resp_r',
        object: 'response',
        status: 'completed',
        model: 'gpt-5',
        output: [outputMessage(CONTENT, ANNOTATIONS().map(flat))],
        usage: { input_tokens: 3, output_tokens: 1 },
      })
    );
    const res = await post(app, '/v1/responses', responsesBody(false), {
      'x-portkey-config': JSON.stringify({
        provider: 'openai',
        api_key: 'sk-r',
      }),
    });
    expect(res.status).toBe(200);
    const part = ((await res.json()) as any).output[0].content[0];
    expectMoved(part.text, part.annotations);
  });

  test('Responses stream: annotation.added, content_part.done and response.completed move; a dropped citation is not sent', async () => {
    const annotations = ANNOTATIONS().map(flat);
    const half = Math.floor(CONTENT.length / 2);
    const base = { output_index: 0, content_index: 0, item_id: 'msg_r' };
    const events: any[] = [
      {
        type: 'response.created',
        response: { id: 'resp_r', status: 'in_progress', output: [] },
      },
      {
        type: 'response.output_text.delta',
        ...base,
        delta: CONTENT.slice(0, half),
      },
      {
        type: 'response.output_text.delta',
        ...base,
        delta: CONTENT.slice(half),
      },
      ...annotations.map((annotation, i) => ({
        type: 'response.output_text.annotation.added',
        ...base,
        annotation_index: i,
        annotation,
      })),
      { type: 'response.output_text.done', ...base, text: CONTENT },
      {
        type: 'response.content_part.done',
        ...base,
        part: { type: 'output_text', text: CONTENT, annotations },
      },
      {
        type: 'response.completed',
        response: {
          id: 'resp_r',
          object: 'response',
          status: 'completed',
          output: [outputMessage(CONTENT, annotations)],
        },
      },
    ];
    upstream(RESPONSES_URL, () =>
      sse(
        events
          .map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`)
          .join('')
      )
    );
    const res = await post(app, '/v1/responses', responsesBody(true), {
      'x-portkey-config': JSON.stringify({
        provider: 'openai',
        api_key: 'sk-r',
      }),
    });
    const raw = await res.text();
    expect(raw).not.toContain(EMAIL);
    const out = parseSSE(raw).map((e: any) => e.data);
    const text = out
      .filter((d: any) => d?.type === 'response.output_text.delta')
      .map((d: any) => d.delta)
      .join('');
    const added = out
      .filter((d: any) => d?.type === 'response.output_text.annotation.added')
      .map((d: any) => d.annotation);
    expectMoved(text, added);
    const part = out.find(
      (d: any) => d?.type === 'response.content_part.done'
    ).part;
    expectMoved(part.text, part.annotations);
    const done = out.find((d: any) => d?.type === 'response.completed').response
      .output[0].content[0];
    expectMoved(done.text, done.annotations);
  });

  test('a long stream with surrogate pairs and many redactions, past the window', async () => {
    // text far longer than the stream window, in many small deltas
    let content = '';
    for (let i = 0; i < 200; i++) content += `𝒜 ${i} ${EMAIL} é `;
    const lead = content;
    content += SPAN;
    const at = cp(lead);
    const annotations = [chatAnnotation(at, at + cp(SPAN))];
    const base = {
      id: 'chatcmpl-long',
      object: 'chat.completion.chunk',
      created: 1,
      model: 'gpt-4o-search-preview',
    };
    const pieces: string[] = [];
    for (let i = 0; i < content.length; i += 7)
      pieces.push(content.slice(i, i + 7));
    const frames = [
      ...pieces.map((p) => ({
        ...base,
        choices: [{ index: 0, delta: { content: p } }],
      })),
      { ...base, choices: [{ index: 0, delta: { annotations } }] },
      { ...base, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] },
    ];
    upstream(OPENAI_URL, () =>
      sse(
        frames.map((f) => `data: ${JSON.stringify(f)}\n\n`).join('') +
          'data: [DONE]\n\n'
      )
    );
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(CHAT_ASK, true),
      { 'x-portkey-config': JSON.stringify(OPENAI_SEARCH) }
    );
    const chunks = (await res.text())
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l));
    const text = chunks
      .map((c) => c.choices?.[0]?.delta?.content ?? '')
      .join('');
    expect(text).not.toContain(EMAIL);
    expect(text.split('[EMAIL]')).toHaveLength(201);
    const [a] = chunks.flatMap((c) => c.choices?.[0]?.delta?.annotations ?? []);
    expect(slice(text, a.url_citation)).toBe(SPAN);
  });
});

describe('annotation offset maps', () => {
  test('editMap and moveAnnotations: moved, widened, dropped, out of range', () => {
    const text = '𝒜bc' + 'XXXX' + 'def';
    // 'XXXX' (code points 3..7) became 1 code point
    const { map, total } = editMap(text, [{ start: 4, end: 8, length: 1 }]);
    expect(total).toBe(10);
    const list: any[] = [
      { type: 'url_citation', start_index: 0, end_index: 3 }, // before
      { type: 'url_citation', start_index: 7, end_index: 10 }, // after
      { type: 'url_citation', start_index: 3, end_index: 7 }, // the edit
      { type: 'url_citation', start_index: 4, end_index: 6 }, // inside
      { type: 'url_citation', start_index: 1, end_index: 5 }, // ends inside
      { type: 'url_citation', start_index: 0, end_index: 11 }, // past the end
      { type: 'file_citation', index: 5, file_id: 'f' }, // inside
      { type: 'other' }, // no offsets
    ];
    expect(moveAnnotations(list, map, total)).toBe(true);
    expect(list).toEqual([
      { type: 'url_citation', start_index: 0, end_index: 3 },
      { type: 'url_citation', start_index: 4, end_index: 7 },
      { type: 'url_citation', start_index: 1, end_index: 4 },
      { type: 'file_citation', index: 3, file_id: 'f' },
      { type: 'other' },
    ]);
  });

  test('no edits: annotations are never changed', () => {
    const list: any[] = [
      { type: 'url_citation', start_index: -5, end_index: 'x' },
    ];
    expect(moveAnnotations(list, new OffsetMap())).toBe(false);
    expect(list).toHaveLength(1);
  });

  test('linear: 100k edits and 10k annotations move quickly', () => {
    const unit = 'ab@c ';
    const text = unit.repeat(100_000);
    const edits = Array.from({ length: 100_000 }, (_, i) => ({
      start: i * 5,
      end: i * 5 + 4,
      length: 7,
    }));
    const t0 = Date.now();
    const { map, total } = editMap(text, edits);
    const list = Array.from({ length: 10_000 }, (_, i) => ({
      type: 'url_citation',
      url_citation: { start_index: i * 50 + 4, end_index: i * 50 + 9 },
    }));
    moveAnnotations(list, map, total);
    expect(Date.now() - t0).toBeLessThan(1000);
    expect(list[1].url_citation).toEqual({
      // [54, 59): 11 and 12 edits before, each 3 code points longer
      start_index: 54 + 11 * 3,
      end_index: 59 + 12 * 3,
    });
  });
});

describe('pseudonymisation of annotation titles and offsets', () => {
  const EMAIL = 'kari.nordmann@example.no';
  const TOKEN = `${OPEN}EMAIL_1${CLOSE}`;
  beforeEach(() =>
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
    )
  );
  const cp = (s: string) => Array.from(s).length;
  const slice = (text: string, a: any) =>
    Array.from(text).slice(a.start_index, a.end_index).join('');
  const LEAD = `🚀 Mail ${EMAIL} or see `;
  const CONTENT = LEAD + SPAN;
  const titled = (a: any) => ({
    ...a,
    url_citation: { ...a.url_citation, title: `Contact ${EMAIL}` },
  });
  const HISTORY_ANNOTATIONS = () => [
    titled(chatAnnotation(cp(LEAD), cp(CONTENT))),
    chatAnnotation(7, 7 + cp(EMAIL)), // the email itself
  ];

  test('Chat history to an OpenAI-compatible target: titles pseudonymised, offsets follow the content', async () => {
    upstream(OPENAI_URL, () => chatJSON('Ok.'));
    const history = [
      ...CHAT_ASK,
      {
        role: 'assistant',
        content: CONTENT,
        annotations: HISTORY_ANNOTATIONS(),
      },
      { role: 'user', content: 'Thanks.' },
    ];
    const before = JSON.stringify(history);
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(history, false),
      { 'x-portkey-config': JSON.stringify(OPENAI_SEARCH) }
    );
    expect(res.status).toBe(200);
    expect(JSON.stringify(history)).toBe(before);
    const sent = upstreamCalls[0].body;
    expect(JSON.stringify(sent)).not.toContain(EMAIL);
    const message = sent.messages[1];
    expect(message.content).toBe(`🚀 Mail ${TOKEN} or see ${SPAN}`);
    // the annotation over the email alone is dropped
    expect(message.annotations).toHaveLength(1);
    const a = message.annotations[0].url_citation;
    expect(a.title).toBe(`Contact ${TOKEN}`);
    expect(a.url).toBe(DOC_URL);
    expect(slice(message.content, a)).toBe(SPAN);
  });

  test('Responses history: output_text annotation titles pseudonymised, offsets follow the text', async () => {
    const RESPONSES_URL = /api\.openai\.com\/v1\/responses$/;
    upstream(RESPONSES_URL, () =>
      json({
        id: 'resp_r',
        object: 'response',
        status: 'completed',
        model: 'gpt-5',
        output: [],
        usage: { input_tokens: 3, output_tokens: 1 },
      })
    );
    const [a] = HISTORY_ANNOTATIONS();
    const res = await post(
      app,
      '/v1/responses',
      {
        model: 'gpt-5',
        input: [
          { role: 'user', content: 'Can Gemini take images in tool results?' },
          {
            type: 'message',
            role: 'assistant',
            content: [
              {
                type: 'output_text',
                text: CONTENT,
                annotations: [{ type: 'url_citation', ...a.url_citation }],
              },
            ],
          },
          { role: 'user', content: 'Thanks.' },
        ],
      },
      {
        'x-portkey-config': JSON.stringify({
          provider: 'openai',
          api_key: 'sk-r',
        }),
      }
    );
    expect(res.status).toBe(200);
    const sent = upstreamCalls[0].body;
    expect(JSON.stringify(sent)).not.toContain(EMAIL);
    const part = sent.input[1].content[0];
    expect(part.annotations[0].title).toBe(`Contact ${TOKEN}`);
    expect(slice(part.text, part.annotations[0])).toBe(SPAN);
  });

  test('titles are restored on the way back (JSON and stream), URLs never', async () => {
    const back = (a: any) => ({
      ...a,
      url_citation: {
        ...a.url_citation,
        title: `Contact ${TOKEN}`,
        url: `https://example.com/${TOKEN}`,
      },
    });
    const content = `Ask ${TOKEN}. ${SPAN}`;
    const annotation = back(
      chatAnnotation(cp(content) - cp(SPAN), cp(content))
    );
    const ask = [{ role: 'user', content: `Who handles ${EMAIL}?` }];
    upstream(OPENAI_URL, () => chatJSON(content, [annotation]));
    const res = await post(
      app,
      '/v1/chat/completions',
      chatRequest(ask, false),
      {
        'x-portkey-config': JSON.stringify(OPENAI_SEARCH),
      }
    );
    const message = ((await res.json()) as any).choices[0].message;
    const a = message.annotations[0].url_citation;
    expect(a.title).toBe(`Contact ${EMAIL}`);
    expect(a.url).toBe(`https://example.com/${TOKEN}`);
    expect(slice(message.content, a)).toBe(SPAN);

    resetHarness();
    upstream(OPENAI_URL, () => chatSSE(content, [annotation]));
    const res2 = await post(
      app,
      '/v1/chat/completions',
      chatRequest(ask, true),
      {
        'x-portkey-config': JSON.stringify(OPENAI_SEARCH),
      }
    );
    const raw = await res2.text();
    const chunk = raw
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l))
      .find((c) => c.choices?.[0]?.delta?.annotations);
    const s = chunk.choices[0].delta.annotations[0].url_citation;
    expect(s.title).toBe(`Contact ${EMAIL}`);
    expect(s.url).toBe(`https://example.com/${TOKEN}`);
  });
});

describe('pseudonymisation and redaction together: one coordinate system', () => {
  const EMAIL = 'kari.nordmann@example.no';
  const TOKEN = `${OPEN}EMAIL_1${CLOSE}`;
  const policy = (guardrails: boolean) =>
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
              ...(guardrails && {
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
              }),
            },
          },
        },
        '"cc"'
      )
    );
  const cp = (s: string) => Array.from(s).length;
  const slice = (text: string, a: any) =>
    Array.from(text).slice(a.start_index, a.end_index).join('');
  const ask = [{ role: 'user', content: `Who handles ${EMAIL}?` }];
  const content = `🚀 Ask ${TOKEN}. ${SPAN}`;
  const annotations = () => [
    chatAnnotation(cp(content) - cp(SPAN), cp(content)),
    chatAnnotation(7, 9), // inside the placeholder
  ];
  const chunksOf = (raw: string) =>
    raw
      .split('\n\n')
      .map((l) => l.replace(/^data: /, '').trim())
      .filter((l) => l && l !== '[DONE]')
      .map((l) => JSON.parse(l));

  test.each([false, true])(
    'chat stream: offsets follow the restored text (output redaction %s)',
    async (redact) => {
      policy(redact);
      upstream(OPENAI_URL, () => chatSSE(content, annotations()));
      const res = await post(
        app,
        '/v1/chat/completions',
        chatRequest(ask, true),
        { 'x-portkey-config': JSON.stringify(OPENAI_SEARCH) }
      );
      const chunks = chunksOf(await res.text());
      const text = chunks
        .map((c) => c.choices?.[0]?.delta?.content ?? '')
        .join('');
      expect(text).toBe(`🚀 Ask ${redact ? '[EMAIL]' : EMAIL}. ${SPAN}`);
      const got = chunks.flatMap(
        (c) => c.choices?.[0]?.delta?.annotations ?? []
      );
      expect(got).toHaveLength(1);
      expect(slice(text, got[0].url_citation)).toBe(SPAN);
    }
  );

  test.each([false, true])(
    'chat JSON: offsets follow the restored text (output redaction %s)',
    async (redact) => {
      policy(redact);
      upstream(OPENAI_URL, () => chatJSON(content, annotations()));
      const res = await post(
        app,
        '/v1/chat/completions',
        chatRequest(ask, false),
        { 'x-portkey-config': JSON.stringify(OPENAI_SEARCH) }
      );
      const message = ((await res.json()) as any).choices[0].message;
      expect(message.annotations).toHaveLength(1);
      expect(slice(message.content, message.annotations[0].url_citation)).toBe(
        SPAN
      );
    }
  );

  test('Responses stream: annotation.added follows the restored text; one inside a placeholder is not sent', async () => {
    policy(true);
    const base = { output_index: 0, content_index: 0, item_id: 'msg_r' };
    const flat = annotations().map((a) => ({
      type: 'url_citation',
      ...a.url_citation,
    }));
    const events: any[] = [
      {
        type: 'response.output_text.delta',
        ...base,
        delta: content.slice(0, 9),
      },
      { type: 'response.output_text.delta', ...base, delta: content.slice(9) },
      ...flat.map((annotation, i) => ({
        type: 'response.output_text.annotation.added',
        ...base,
        annotation_index: i,
        annotation,
      })),
      { type: 'response.output_text.done', ...base, text: content },
    ];
    upstream(/api\.openai\.com\/v1\/responses$/, () =>
      sse(
        events
          .map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`)
          .join('')
      )
    );
    const res = await post(
      app,
      '/v1/responses',
      { model: 'gpt-5', input: `Who handles ${EMAIL}?`, stream: true },
      {
        'x-portkey-config': JSON.stringify({
          provider: 'openai',
          api_key: 'sk-r',
        }),
      }
    );
    const out = parseSSE(await res.text()).map((e: any) => e.data);
    const text = out
      .filter((d: any) => d?.type === 'response.output_text.delta')
      .map((d: any) => d.delta)
      .join('');
    expect(text).toBe(`🚀 Ask [EMAIL]. ${SPAN}`);
    const added = out.filter(
      (d: any) => d?.type === 'response.output_text.annotation.added'
    );
    expect(added).toHaveLength(1);
    expect(slice(text, added[0].annotation)).toBe(SPAN);
  });

  test('JSON restore: file_citation index moves; past 256 annotations, offsets are dropped, not left wrong', () => {
    const p = new Pseudonymisation();
    p.pseudonymiseChat([{ role: 'user', content: `mail ${EMAIL}` }]);
    const text = `Ask ${TOKEN}. ${SPAN}`;
    const at = cp(`Ask ${TOKEN}. `);
    const list: any[] = [{ type: 'file_citation', index: at, file_id: 'f' }];
    const out = p.restoreAnnotated(text, list);
    expect(Array.from(out).slice(list[0].index).join('')).toBe(SPAN);

    const many: any[] = Array.from({ length: 300 }, () =>
      chatAnnotation(at, at + cp(SPAN))
    );
    many.push({ type: 'other' });
    expect(p.restoreAnnotated(text, many)).toBe(`Ask ${EMAIL}. ${SPAN}`);
    expect(many).toEqual([{ type: 'other' }]);
  });

  test('chat JSON: titles are restored when content is null', () => {
    const p = new Pseudonymisation();
    p.pseudonymiseChat([{ role: 'user', content: `mail ${EMAIL}` }]);
    const res: any = {
      choices: [
        {
          message: {
            content: null,
            annotations: [
              {
                type: 'url_citation',
                url_citation: { title: `Contact ${TOKEN}`, url: DOC_URL },
              },
            ],
          },
        },
      ],
    };
    p.restoreResponse(res);
    expect(res.choices[0].message.annotations[0].url_citation.title).toBe(
      `Contact ${EMAIL}`
    );
  });
});

describe('code point counting', () => {
  test('a lone low surrogate counts as one, as Array.from does', () => {
    for (const s of ['\udc00x', 'a\udc00', '\ud800', '𝒜\udc00', 'a𝒜b'])
      expect(codePoints(s)).toBe(Array.from(s).length);
    // additive, also across a split pair
    const s = 'a𝒜b';
    expect(codePoints(s, 0, 2) + codePoints(s, 2)).toBe(3);
    const counter = new CodePointCounter();
    counter.add('a\ud835');
    counter.add('\udc9cb');
    expect(counter.total).toBe(3);
    expect(splitsPair(s, 2)).toBe(true);
    expect(splitsPair(s, 1)).toBe(false);
  });

  test('one annotations list beside both text and content is moved once', () => {
    expect(
      annotatedTextKey({ text: 'x', content: 'y', annotations: [] }, 'text')
    ).toBe(true);
    expect(
      annotatedTextKey({ text: 'x', content: 'y', annotations: [] }, 'content')
    ).toBe(false);
    expect(annotatedTextKey({ content: 'y', annotations: [] }, 'content')).toBe(
      true
    );
  });
});
