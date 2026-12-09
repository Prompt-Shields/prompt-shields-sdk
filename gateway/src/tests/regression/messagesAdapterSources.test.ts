/**
 * Messages adapter (#73 remainder): what the Chat Completions and Responses
 * routes do with tool-result media on Gemini 3, URL PDFs, Files API ids and
 * citations. Recorded fixtures on the whole gateway app, offline, in the
 * shape Claude Code / the Anthropic SDK send.
 *
 * - Gemini 3+: a tool result's images and PDFs go inside the
 *   functionResponse (`parts`); older Gemini models keep the follow-up user
 *   message (claudeCodeSession.test.ts).
 * - URL PDFs: Responses `input_file.file_url`; Gemini `fileData`; refused
 *   (400) on OpenAI Chat Completions, which cannot fetch a URL.
 * - Files API ids: the provider's own id passes through (OpenAI `file-…`);
 *   an Anthropic id (`file_011…`) is refused (400) before any upstream call.
 * - Citations: Responses `url_citation` annotations ↔ Anthropic
 *   `web_search_result_location` citations, in JSON and in the stream; PS
 *   pseudonymisation restores the cited text too.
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
import { transformUsingProviderConfig } from '../../services/transformToProviderRequest';
import { VertexGoogleChatCompleteConfig } from '../../providers/google-vertex-ai/chatComplete';
import { transformMessagesToChatCompletions } from '../../adapters/messages/requestTransform';

beforeEach(() => resetHarness());
afterEach(() => setCentralPolicy(undefined));

const HEADERS = {
  'anthropic-version': '2023-06-01',
  'anthropic-beta': 'claude-code-20250219',
  'x-app': 'cli',
};

const READ_TOOL = {
  name: 'Read',
  description: 'Reads a file from the local filesystem.',
  input_schema: {
    type: 'object',
    properties: { file_path: { type: 'string' } },
    required: ['file_path'],
    additionalProperties: false,
    $schema: 'http://json-schema.org/draft-07/schema#',
  },
};

const PNG_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
const PDF_B64 =
  'JVBERi0xLjQKJcfsj6IKMSAwIG9iago8PD4+CmVuZG9iagp0cmFpbGVyCjw8Pj4KJSVFT0YK';
const ANSWER = 'The snapshot test fails because the button moved.';
const PDF_URL = 'https://example.com/spec.pdf';
const ANTHROPIC_FILE = 'file_011CNha8iCJcU1wXNR6q4V8w';
const OPENAI_FILE = 'file-6F2ksmvXxt4VdoqmHRw6kL';

function request(model: string, messages: any[], stream = true) {
  return {
    model,
    max_tokens: 32000,
    stream,
    system: [{ type: 'text', text: 'You are Claude Code.' }],
    tools: [READ_TOOL],
    messages,
  };
}

/** A Read tool call and its result holding `content`. */
function readTurns(id: string, content: any[]) {
  return [
    { role: 'user', content: 'Why does the snapshot test fail?' },
    {
      role: 'assistant',
      content: [
        {
          type: 'tool_use',
          id,
          name: 'Read',
          input: { file_path: '/repo/test-output.png' },
        },
      ],
    },
    {
      role: 'user',
      content: [{ type: 'tool_result', tool_use_id: id, content }],
    },
  ];
}

const SCREENSHOT = [
  { type: 'text', text: 'Screenshot of /repo/test-output.png' },
  {
    type: 'image',
    source: { type: 'base64', media_type: 'image/png', data: PNG_B64 },
  },
];

const headersFor = (config: Record<string, unknown>) => ({
  ...HEADERS,
  'x-portkey-config': JSON.stringify(config),
});

async function streamTurn(config: Record<string, unknown>, body: any) {
  const res = await post(
    app,
    '/v1/messages?beta=true',
    body,
    headersFor(config)
  );
  expect(res.status).toBe(200);
  return replayAnthropicStream(parseSSE(await res.text()));
}

async function expectRefused(
  config: Record<string, unknown>,
  body: any,
  ...fragments: string[]
) {
  const res = await post(
    app,
    '/v1/messages?beta=true',
    body,
    headersFor(config)
  );
  expect(res.status).toBe(400);
  const err: any = await res.json();
  expect(err.type).toBe('error');
  expect(err.error.type).toBe('invalid_request_error');
  for (const f of fragments) expect(err.error.message).toContain(f);
  expect(upstreamCalls).toHaveLength(0);
}

// ── Targets and recorded answers ────────────────────────────────────────────

const GEMINI_3 = {
  provider: 'google',
  api_key: 'goog-cc',
  override_params: { model: 'gemini-3-pro-preview' },
};
const GEMINI_3_URL =
  /generativelanguage\.googleapis\.com\/v1beta\/models\/gemini-3-pro-preview:(stream)?[gG]enerateContent/;
const GEMINI_25 = {
  provider: 'google',
  api_key: 'goog-cc',
  override_params: { model: 'gemini-2.5-pro' },
};
const GEMINI_25_URL =
  /generativelanguage\.googleapis\.com\/v1beta\/models\/gemini-2\.5-pro:(stream)?[gG]enerateContent/;
const OPENAI_CHAT = {
  provider: 'openai',
  api_key: 'sk-cc',
  override_params: { model: 'gpt-4.1' },
};
const OPENAI_CHAT_URL = /api\.openai\.com\/v1\/chat\/completions$/;
const CODEX = {
  provider: 'openai',
  api_key: 'sk-cc',
  override_params: { model: 'gpt-5-codex' },
};
const RESPONSES_URL = /api\.openai\.com\/v1\/responses$/;

function geminiSSE(model: string, answer = ANSWER) {
  const frame = {
    candidates: [
      {
        content: { role: 'model', parts: [{ text: answer }] },
        finishReason: 'STOP',
        index: 0,
      },
    ],
    usageMetadata: {
      promptTokenCount: 900,
      candidatesTokenCount: 12,
      totalTokenCount: 912,
    },
    modelVersion: model,
  };
  return sse(`data: ${JSON.stringify(frame)}\r\n\r\n`);
}

function openaiSSE(answer = ANSWER) {
  const base = {
    id: 'chatcmpl-src',
    object: 'chat.completion.chunk',
    created: 1,
    model: 'gpt-4.1',
  };
  const frames = [
    {
      ...base,
      choices: [{ index: 0, delta: { role: 'assistant', content: answer } }],
    },
    { ...base, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] },
    {
      ...base,
      choices: [],
      usage: { prompt_tokens: 900, completion_tokens: 12, total_tokens: 912 },
    },
  ];
  return sse(
    frames.map((f) => `data: ${JSON.stringify(f)}\n\n`).join('') +
      'data: [DONE]\n\n'
  );
}

const RESP_USAGE = {
  input_tokens: 900,
  input_tokens_details: { cached_tokens: 0 },
  output_tokens: 12,
  output_tokens_details: { reasoning_tokens: 0 },
  total_tokens: 912,
};

/** A Responses stream answering `text`, with url_citation annotations. */
function responsesSSE(text = ANSWER, annotations: any[] = []) {
  const evs: any[] = [
    {
      type: 'response.created',
      response: { id: 'resp_src', model: 'gpt-5-codex', status: 'in_progress' },
    },
    {
      type: 'response.output_item.added',
      output_index: 0,
      item: { id: 'msg_1', type: 'message', role: 'assistant', content: [] },
    },
    {
      type: 'response.output_text.delta',
      item_id: 'msg_1',
      output_index: 0,
      content_index: 0,
      delta: text,
    },
    ...annotations.map((annotation, i) => ({
      type: 'response.output_text.annotation.added',
      item_id: 'msg_1',
      output_index: 0,
      content_index: 0,
      annotation_index: i,
      annotation,
    })),
    {
      type: 'response.output_text.done',
      item_id: 'msg_1',
      output_index: 0,
      content_index: 0,
      text,
    },
    {
      type: 'response.output_item.done',
      output_index: 0,
      item: {
        id: 'msg_1',
        type: 'message',
        role: 'assistant',
        content: [{ type: 'output_text', text, annotations }],
      },
    },
    {
      type: 'response.completed',
      response: {
        id: 'resp_src',
        model: 'gpt-5-codex',
        status: 'completed',
        usage: RESP_USAGE,
      },
    },
  ];
  return sse(
    evs.map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`).join('')
  );
}

function responsesJSON(text: string, annotations: any[]) {
  return json({
    id: 'resp_src',
    object: 'response',
    created_at: 1,
    model: 'gpt-5-codex',
    status: 'completed',
    output: [
      {
        id: 'msg_1',
        type: 'message',
        role: 'assistant',
        status: 'completed',
        content: [{ type: 'output_text', text, annotations }],
      },
    ],
    usage: RESP_USAGE,
  });
}

// ── (1) Tool-result images and PDFs inside Gemini's functionResponse ─────────

describe('tool-result media on Gemini', () => {
  test('Gemini 3: the screenshot goes inside the functionResponse, with no follow-up user message', async () => {
    upstream(GEMINI_3_URL, () => geminiSSE('gemini-3-pro-preview'));
    const msg = await streamTurn(
      GEMINI_3,
      request('claude-sonnet-4-5', readTurns('toolu_img', SCREENSHOT))
    );
    expect(msg.content).toEqual([{ type: 'text', text: ANSWER }]);

    const contents = upstreamCalls[0].body.contents;
    const fr = contents
      .flatMap((c: any) => c.parts)
      .filter((p: any) => p.functionResponse);
    expect(fr).toEqual([
      {
        functionResponse: {
          name: 'Read',
          response: { content: 'Screenshot of /repo/test-output.png' },
          parts: [
            {
              inlineData: {
                mimeType: 'image/png',
                data: PNG_B64,
                displayName: 'Read-attachment-1',
              },
            },
          ],
        },
      },
    ]);
    // The image is sent once, inside the function response.
    expect(JSON.stringify(upstreamCalls[0].body).split(PNG_B64)).toHaveLength(
      2
    );
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(
      'follows in the next message'
    );
    // The function response is the last turn: nothing after it.
    expect(
      contents[contents.length - 1].parts[0].functionResponse
    ).toBeDefined();
  });

  test('Gemini 3: a PDF from the Read tool goes inside the functionResponse too', async () => {
    upstream(GEMINI_3_URL, () => geminiSSE('gemini-3-pro-preview'));
    await streamTurn(
      GEMINI_3,
      request(
        'claude-sonnet-4-5',
        readTurns('toolu_pdf', [
          { type: 'text', text: 'PDF file read: /repo/spec.pdf' },
          {
            type: 'document',
            source: {
              type: 'base64',
              media_type: 'application/pdf',
              data: PDF_B64,
            },
          },
        ])
      )
    );
    const fr = upstreamCalls[0].body.contents
      .flatMap((c: any) => c.parts)
      .find((p: any) => p.functionResponse).functionResponse;
    expect(fr.parts).toEqual([
      {
        inlineData: {
          mimeType: 'application/pdf',
          data: PDF_B64,
          displayName: 'Read-attachment-1',
        },
      },
    ]);
  });

  test('Gemini 2.5 keeps the follow-up user message (no multimodal function responses)', async () => {
    upstream(GEMINI_25_URL, () => geminiSSE('gemini-2.5-pro'));
    await streamTurn(
      GEMINI_25,
      request('claude-sonnet-4-5', readTurns('toolu_img', SCREENSHOT))
    );
    const contents = upstreamCalls[0].body.contents;
    const fr = contents
      .flatMap((c: any) => c.parts)
      .find((p: any) => p.functionResponse).functionResponse;
    expect(fr.parts).toBeUndefined();
    expect(fr.response.content).toContain('follows in the next message');
    const last = contents[contents.length - 1];
    expect(last.role).toBe('user');
    expect(last.parts).toContainEqual({
      inlineData: { mimeType: 'image/png', data: PNG_B64 },
    });
  });

  test('Vertex AI Gemini 3 builds the same functionResponse parts', () => {
    const chat = transformMessagesToChatCompletions(
      request('gemini-3-pro-preview', readTurns('toolu_img', SCREENSHOT)),
      'vertex-ai'
    );
    const body: any = transformUsingProviderConfig(
      VertexGoogleChatCompleteConfig,
      chat
    );
    const fr = body.contents
      .flatMap((c: any) => c.parts)
      .find((p: any) => p.functionResponse).functionResponse;
    expect(fr.parts).toEqual([
      {
        inlineData: {
          mimeType: 'image/png',
          data: PNG_B64,
          displayName: 'Read-attachment-1',
        },
      },
    ]);
    expect(
      body.contents
        .flatMap((c: any) => c.parts)
        .filter((p: any) => p.inlineData)
    ).toHaveLength(0);
  });
});

// ── (2) URL PDFs and Files API ids ──────────────────────────────────────────

const urlPdf = {
  type: 'document',
  title: 'spec.pdf',
  source: { type: 'url', url: PDF_URL },
};
const fileDoc = (file_id: string) => ({
  type: 'document',
  source: { type: 'file', file_id },
});
const fileImage = (file_id: string) => ({
  type: 'image',
  source: { type: 'file', file_id },
});
const userTurn = (block: any) => [
  {
    role: 'user',
    content: [block, { type: 'text', text: 'Summarise this.' }],
  },
];

describe('URL PDFs', () => {
  test('Responses route: sent as input_file file_url', async () => {
    upstream(RESPONSES_URL, () => responsesSSE());
    await streamTurn(CODEX, request('claude-sonnet-4-5', userTurn(urlPdf)));
    const msg = upstreamCalls[0].body.input.find(
      (i: any) => i.type === 'message'
    );
    expect(msg.content).toEqual([
      { type: 'input_file', file_url: PDF_URL },
      { type: 'input_text', text: 'Summarise this.' },
    ]);
  });

  test('Responses route: a URL PDF in a tool result is a function output part', async () => {
    upstream(RESPONSES_URL, () => responsesSSE());
    await streamTurn(
      CODEX,
      request('claude-sonnet-4-5', readTurns('toolu_u', [urlPdf]))
    );
    const out = upstreamCalls[0].body.input.find(
      (i: any) => i.type === 'function_call_output'
    ).output;
    expect(out).toEqual([{ type: 'input_file', file_url: PDF_URL }]);
  });

  test('Gemini: sent as fileData with the URL', async () => {
    upstream(GEMINI_25_URL, () => geminiSSE('gemini-2.5-pro'));
    await streamTurn(GEMINI_25, request('claude-sonnet-4-5', userTurn(urlPdf)));
    const parts = upstreamCalls[0].body.contents.flatMap((c: any) => c.parts);
    expect(parts).toContainEqual({
      fileData: { mimeType: 'application/pdf', fileUri: PDF_URL },
    });
  });

  test('OpenAI Chat Completions: refused with a 400 naming the fix, before any upstream call', async () => {
    await expectRefused(
      OPENAI_CHAT,
      request('claude-sonnet-4-5', userTurn(urlPdf)),
      "document source of type 'url'",
      "provider 'openai'",
      'base64'
    );
  });

  test('OpenAI Chat Completions: refused in a tool result too', async () => {
    await expectRefused(
      OPENAI_CHAT,
      request('claude-sonnet-4-5', readTurns('toolu_u', [urlPdf])),
      "document source of type 'url'"
    );
  });
});

describe('Files API ids', () => {
  test('OpenAI Chat Completions: an OpenAI file id becomes a file part with that id', async () => {
    upstream(OPENAI_CHAT_URL, () => openaiSSE());
    await streamTurn(
      OPENAI_CHAT,
      request('claude-sonnet-4-5', userTurn(fileDoc(OPENAI_FILE)))
    );
    const user = upstreamCalls[0].body.messages.find(
      (m: any) => m.role === 'user'
    );
    expect(user.content).toEqual([
      { type: 'file', file: { file_id: OPENAI_FILE } },
      { type: 'text', text: 'Summarise this.' },
    ]);
  });

  test('Responses route: OpenAI file ids pass through for documents and images', async () => {
    upstream(RESPONSES_URL, () => responsesSSE());
    await streamTurn(
      CODEX,
      request('claude-sonnet-4-5', [
        {
          role: 'user',
          content: [
            fileDoc(OPENAI_FILE),
            fileImage('file-Img9'),
            { type: 'text', text: 'Compare.' },
          ],
        },
      ])
    );
    const msg = upstreamCalls[0].body.input.find(
      (i: any) => i.type === 'message'
    );
    expect(msg.content).toEqual([
      { type: 'input_file', file_id: OPENAI_FILE },
      { type: 'input_image', file_id: 'file-Img9', detail: 'auto' },
      { type: 'input_text', text: 'Compare.' },
    ]);
  });

  test.each([
    ['OpenAI Chat Completions', OPENAI_CHAT],
    ['Gemini', GEMINI_25],
    ['the Responses route', CODEX],
  ])(
    '%s: an Anthropic Files API document id is a 400 before any upstream call',
    async (_name, config) => {
      await expectRefused(
        config,
        request('claude-sonnet-4-5', userTurn(fileDoc(ANTHROPIC_FILE))),
        ANTHROPIC_FILE,
        'Anthropic'
      );
    }
  );

  test.each([
    ['OpenAI Chat Completions', OPENAI_CHAT],
    ['Gemini', GEMINI_3],
    ['the Responses route', CODEX],
  ])(
    '%s: an Anthropic Files API image id in a tool result is a 400',
    async (_name, config) => {
      await expectRefused(
        config,
        request(
          'claude-sonnet-4-5',
          readTurns('toolu_f', [fileImage(ANTHROPIC_FILE)])
        ),
        "image source of type 'file'"
      );
    }
  );

  test('Gemini count_tokens leaves an unresolvable file out of the count instead of failing', async () => {
    upstream(
      /generativelanguage\.googleapis\.com\/v1beta\/models\/gemini-2\.5-pro:countTokens/,
      () => json({ totalTokens: 42 })
    );
    const res = await post(
      app,
      '/v1/messages/count_tokens',
      {
        model: 'claude-sonnet-4-5',
        messages: userTurn(fileDoc(ANTHROPIC_FILE)),
      },
      headersFor(GEMINI_25)
    );
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ input_tokens: 42 });
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(ANTHROPIC_FILE);
  });
});

// ── (3) Citations ↔ Responses url_citation annotations ──────────────────────

const CITED_ANSWER =
  'Gemini 3 takes images in function responses. Older models do not.';
const SPAN = 'Gemini 3 takes images in function responses.';
const DOC_URL = 'https://ai.google.dev/gemini-api/docs/function-calling';
const ANNOTATION = {
  type: 'url_citation',
  start_index: 0,
  end_index: SPAN.length,
  url: DOC_URL,
  title: 'Function calling',
};

describe('citations on the Responses route', () => {
  test('url_citation annotations become web_search_result_location citations, the text split at the cited span', async () => {
    upstream(RESPONSES_URL, () => responsesJSON(CITED_ANSWER, [ANNOTATION]));
    const res = await post(
      app,
      '/v1/messages',
      request(
        'claude-sonnet-4-5',
        userTurn({ type: 'text', text: 'Q' }),
        false
      ),
      headersFor(CODEX)
    );
    expect(res.status).toBe(200);
    const msg: any = await res.json();
    checkAnthropicMessage(msg);
    expect(msg.content).toEqual([
      {
        type: 'text',
        text: SPAN,
        citations: [
          {
            type: 'web_search_result_location',
            url: DOC_URL,
            title: 'Function calling',
            cited_text: SPAN,
            encrypted_index: '',
          },
        ],
      },
      { type: 'text', text: ' Older models do not.' },
    ]);
  });

  test('file citations (provider-side files) have no Messages equivalent and leave the text whole', async () => {
    upstream(RESPONSES_URL, () =>
      responsesJSON(CITED_ANSWER, [
        {
          type: 'file_citation',
          file_id: 'file-x',
          filename: 'a.pdf',
          index: 3,
        },
      ])
    );
    const res = await post(
      app,
      '/v1/messages',
      request(
        'claude-sonnet-4-5',
        userTurn({ type: 'text', text: 'Q' }),
        false
      ),
      headersFor(CODEX)
    );
    const msg: any = await res.json();
    expect(msg.content).toEqual([{ type: 'text', text: CITED_ANSWER }]);
  });

  test('in the stream, an annotation is a citations_delta on its text block', async () => {
    upstream(RESPONSES_URL, () => responsesSSE(CITED_ANSWER, [ANNOTATION]));
    const res = await post(
      app,
      '/v1/messages',
      request('claude-sonnet-4-5', userTurn({ type: 'text', text: 'Q' })),
      headersFor(CODEX)
    );
    const events = parseSSE(await res.text());
    const msg = replayAnthropicStream(events);
    expect(msg.content).toEqual([{ type: 'text', text: CITED_ANSWER }]);
    const deltas = events
      .map((e: any) => e.data)
      .filter((d: any) => d?.delta?.type === 'citations_delta');
    expect(deltas).toEqual([
      {
        type: 'content_block_delta',
        index: 0,
        delta: {
          type: 'citations_delta',
          citation: {
            type: 'web_search_result_location',
            url: DOC_URL,
            title: 'Function calling',
            cited_text: SPAN,
            encrypted_index: '',
          },
        },
      },
    ]);
  });

  test('history: web search citations go back as url_citation annotations; document citations are dropped, their text kept', async () => {
    upstream(RESPONSES_URL, () => responsesSSE());
    await streamTurn(
      CODEX,
      request('claude-sonnet-4-5', [
        {
          role: 'user',
          content: [
            {
              type: 'document',
              source: {
                type: 'text',
                media_type: 'text/plain',
                data: 'Ship on Friday.',
              },
              citations: { enabled: true },
            },
            { type: 'text', text: 'When do we ship?' },
          ],
        },
        {
          role: 'assistant',
          content: [
            {
              type: 'text',
              text: SPAN,
              citations: [
                {
                  type: 'web_search_result_location',
                  url: DOC_URL,
                  title: 'Function calling',
                  cited_text: SPAN,
                  encrypted_index: 'Eo8BCioIAhgBIiQ',
                },
              ],
            },
            {
              type: 'text',
              text: 'Ship on Friday.',
              citations: [
                {
                  type: 'char_location',
                  cited_text: 'Ship on Friday.',
                  document_index: 0,
                  document_title: null,
                  start_char_index: 0,
                  end_char_index: 15,
                },
              ],
            },
          ],
        },
        { role: 'user', content: 'Thanks.' },
      ])
    );
    const input = upstreamCalls[0].body.input;
    expect(input[0].content).toEqual([
      { type: 'input_text', text: 'Ship on Friday.' },
      { type: 'input_text', text: 'When do we ship?' },
    ]);
    expect(input[1]).toEqual({
      type: 'message',
      role: 'assistant',
      content: [
        {
          type: 'output_text',
          text: SPAN,
          annotations: [
            {
              type: 'url_citation',
              start_index: 0,
              end_index: SPAN.length,
              url: DOC_URL,
              title: 'Function calling',
            },
          ],
        },
        { type: 'output_text', text: 'Ship on Friday.' },
      ],
    });
  });

  test('pseudonymisation restores the cited text in the stream and in JSON', async () => {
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
    const token = `${OPEN}EMAIL_1${CLOSE}`;
    const text = `Write to ${token}.`;
    const annotation = {
      ...ANNOTATION,
      start_index: 0,
      end_index: text.length,
    };
    const body = (stream: boolean) =>
      request(
        'claude-sonnet-4-5',
        userTurn({ type: 'text', text: `Who handles ${EMAIL}?` }),
        stream
      );

    upstream(RESPONSES_URL, () => responsesSSE(text, [annotation]));
    const res = await post(app, '/v1/messages', body(true), headersFor(CODEX));
    const raw = await res.text();
    expect(raw).not.toContain(token);
    const cited = parseSSE(raw)
      .map((e: any) => e.data)
      .find((d: any) => d?.delta?.type === 'citations_delta');
    expect(cited.delta.citation.cited_text).toBe(`Write to ${EMAIL}.`);
    expect(JSON.stringify(upstreamCalls[0].body)).not.toContain(EMAIL);

    resetHarness();
    upstream(RESPONSES_URL, () => responsesJSON(text, [annotation]));
    const res2 = await post(
      app,
      '/v1/messages',
      body(false),
      headersFor(CODEX)
    );
    const msg: any = await res2.json();
    expect(msg.content[0].text).toBe(`Write to ${EMAIL}.`);
    expect(msg.content[0].citations[0].cited_text).toBe(`Write to ${EMAIL}.`);
  });
});
