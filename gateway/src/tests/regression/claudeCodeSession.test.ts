/**
 * Claude Code against non-Anthropic models (#73, "Done when"): a recorded
 * Claude Code session replayed through `/v1/messages?beta=true` on the
 * whole gateway app, offline, against OpenAI Chat Completions, Gemini and an
 * OpenAI codex model (Messages → Responses route).
 *
 * The request bodies and headers are the shape Claude Code sends: system
 * prompt as text blocks with `cache_control`, `<system-reminder>` text
 * blocks, tools with JSON Schema draft-07 `$schema` and
 * `additionalProperties: false`, `metadata.user_id`, `temperature: 1`,
 * `max_tokens: 32000`, the `anthropic-beta` header, the `?beta=true` query,
 * the one-token quota probe, and a Read tool result holding a screenshot.
 * Each streamed answer is replayed through the Anthropic SDK accumulator
 * contract (conformance/clientContracts.ts) that Claude Code relies on.
 *
 * PS middlewares on the translated request: guardrails redact, and
 * pseudonymisation replaces, values in the Messages body before the adapter
 * translates it, so the provider never sees them; telemetry reports the
 * served model and usage.
 */
jest.mock('jose', () => ({}));

import {
  json,
  post,
  resetHarness,
  sse,
  telemetryEvent,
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

beforeEach(() => resetHarness());
afterEach(() => setCentralPolicy(undefined));

// ── Recorded Claude Code requests ───────────────────────────────────────────

const CLAUDE_CODE_HEADERS = {
  'anthropic-version': '2023-06-01',
  'anthropic-beta':
    'claude-code-20250219,interleaved-thinking-2025-05-14,fine-grained-tool-streaming-2025-05-14',
  'anthropic-dangerous-direct-browser-access': 'true',
  'x-app': 'cli',
  'user-agent': 'claude-cli/2.0.14 (external, cli)',
};

const SYSTEM = [
  {
    type: 'text',
    text: "You are Claude Code, Anthropic's official CLI for Claude.",
    cache_control: { type: 'ephemeral' },
  },
  {
    type: 'text',
    text: 'You are an interactive CLI tool that helps users with software engineering tasks.',
    cache_control: { type: 'ephemeral' },
  },
];

const READ_TOOL = {
  name: 'Read',
  description: 'Reads a file from the local filesystem.',
  input_schema: {
    type: 'object',
    properties: {
      file_path: {
        type: 'string',
        description: 'The absolute path to the file to read',
      },
      offset: { type: 'number' },
      limit: { type: 'number' },
    },
    required: ['file_path'],
    additionalProperties: false,
    $schema: 'http://json-schema.org/draft-07/schema#',
  },
};

const BASH_TOOL = {
  name: 'Bash',
  description: 'Executes a given bash command.',
  input_schema: {
    type: 'object',
    properties: {
      command: { type: 'string' },
      timeout: { type: 'number' },
    },
    required: ['command'],
    additionalProperties: false,
    $schema: 'http://json-schema.org/draft-07/schema#',
  },
};

const FILE_PATH = '/repo/test-output.png';
const PNG_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
const PREAMBLE = "I'll look at the screenshot.";
const ANSWER = 'The snapshot test fails because the button moved.';

const firstUserTurn = (prompt = 'Why does the snapshot test fail?') => ({
  role: 'user',
  content: [
    {
      type: 'text',
      text: '<system-reminder>\nAs you answer the user, use this context.\n</system-reminder>',
    },
    { type: 'text', text: prompt, cache_control: { type: 'ephemeral' } },
  ],
});

function claudeCodeRequest(model: string, messages: any[]) {
  return {
    model,
    max_tokens: 32000,
    temperature: 1,
    stream: true,
    metadata: {
      user_id:
        'user_4f1c0d_account_8b2e1a_session_6a9d3c40-1b2e-4f5a-9c8d-7e6f5a4b3c2d',
    },
    system: SYSTEM,
    tools: [BASH_TOOL, READ_TOOL],
    messages,
  };
}

/** Turn 2: the assistant turn Claude Code got back, and the Read result. */
function toolResultTurns(toolUseId: string) {
  return [
    {
      role: 'assistant',
      content: [
        { type: 'text', text: PREAMBLE },
        {
          type: 'tool_use',
          id: toolUseId,
          name: 'Read',
          input: { file_path: FILE_PATH },
        },
      ],
    },
    {
      role: 'user',
      content: [
        {
          type: 'tool_result',
          tool_use_id: toolUseId,
          content: [
            {
              type: 'image',
              source: {
                type: 'base64',
                media_type: 'image/png',
                data: PNG_B64,
              },
            },
          ],
          cache_control: { type: 'ephemeral' },
        },
      ],
    },
  ];
}

const QUOTA_PROBE = {
  model: 'claude-3-5-haiku-20241022',
  max_tokens: 1,
  messages: [{ role: 'user', content: 'quota' }],
  metadata: { user_id: 'user_4f1c0d_account_8b2e1a_session_6a9d' },
};

// ── Recorded upstream answers ───────────────────────────────────────────────

const USAGE = { prompt: 1200, cached: 1024, output: 30 };

function openaiSSE(
  turn: 'tool' | 'text',
  model: string,
  answer = ANSWER
): string {
  const base = {
    id: 'chatcmpl-cc1',
    object: 'chat.completion.chunk',
    created: 1,
    model,
  };
  const deltas: any[] =
    turn === 'tool'
      ? [
          { role: 'assistant', content: '' },
          { content: PREAMBLE },
          {
            tool_calls: [
              {
                index: 0,
                id: 'call_Rd7',
                type: 'function',
                function: { name: 'Read', arguments: '' },
              },
            ],
          },
          {
            tool_calls: [
              { index: 0, function: { arguments: '{"file_path":' } },
            ],
          },
          {
            tool_calls: [
              { index: 0, function: { arguments: `"${FILE_PATH}"}` } },
            ],
          },
        ]
      : [{ role: 'assistant', content: '' }, { content: answer }];
  const chunks = [
    ...deltas.map((delta) => ({
      ...base,
      choices: [{ index: 0, delta, finish_reason: null }],
    })),
    {
      ...base,
      choices: [
        {
          index: 0,
          delta: {},
          finish_reason: turn === 'tool' ? 'tool_calls' : 'stop',
        },
      ],
    },
    {
      ...base,
      choices: [],
      usage: {
        prompt_tokens: USAGE.prompt,
        completion_tokens: USAGE.output,
        total_tokens: USAGE.prompt + USAGE.output,
        prompt_tokens_details: { cached_tokens: USAGE.cached },
      },
    },
  ];
  return (
    chunks.map((c) => `data: ${JSON.stringify(c)}\n\n`).join('') +
    'data: [DONE]\n\n'
  );
}

function geminiSSE(turn: 'tool' | 'text', answer = ANSWER): string {
  const parts =
    turn === 'tool'
      ? [
          { text: PREAMBLE },
          { functionCall: { name: 'Read', args: { file_path: FILE_PATH } } },
        ]
      : [{ text: answer }];
  const frame = {
    candidates: [
      { content: { role: 'model', parts }, finishReason: 'STOP', index: 0 },
    ],
    usageMetadata: {
      promptTokenCount: USAGE.prompt,
      candidatesTokenCount: USAGE.output,
      totalTokenCount: USAGE.prompt + USAGE.output,
      cachedContentTokenCount: USAGE.cached,
    },
    modelVersion: 'gemini-2.5-pro',
  };
  return `data: ${JSON.stringify(frame)}\r\n\r\n`;
}

function responsesSSE(turn: 'tool' | 'text', answer = ANSWER): string {
  const evs: any[] = [
    {
      type: 'response.created',
      response: { id: 'resp_cc', model: 'gpt-5-codex', status: 'in_progress' },
    },
    {
      type: 'response.output_item.added',
      output_index: 0,
      item: { id: 'msg_1', type: 'message', role: 'assistant', content: [] },
    },
    {
      type: 'response.output_text.delta',
      item_id: 'msg_1',
      content_index: 0,
      delta: turn === 'tool' ? PREAMBLE : answer,
    },
    {
      type: 'response.output_item.done',
      output_index: 0,
      item: { id: 'msg_1', type: 'message' },
    },
  ];
  if (turn === 'tool') {
    const args = `{"file_path":"${FILE_PATH}"}`;
    evs.push(
      {
        type: 'response.output_item.added',
        output_index: 1,
        item: {
          id: 'fc_1',
          type: 'function_call',
          call_id: 'call_Rd7',
          name: 'Read',
          arguments: '',
        },
      },
      {
        type: 'response.function_call_arguments.delta',
        item_id: 'fc_1',
        delta: args,
      },
      {
        type: 'response.output_item.done',
        output_index: 1,
        item: { id: 'fc_1', type: 'function_call', arguments: args },
      }
    );
  }
  evs.push({
    type: 'response.completed',
    response: {
      id: 'resp_cc',
      model: 'gpt-5-codex',
      status: 'completed',
      usage: {
        input_tokens: USAGE.prompt,
        input_tokens_details: { cached_tokens: USAGE.cached },
        output_tokens: USAGE.output,
        output_tokens_details: { reasoning_tokens: 0 },
        total_tokens: USAGE.prompt + USAGE.output,
      },
    },
  });
  return evs
    .map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`)
    .join('');
}

// ── Targets ─────────────────────────────────────────────────────────────────

interface Target {
  config: Record<string, unknown>;
  servedModel: string;
  url: RegExp;
  answer: (turn: 'tool' | 'text', text?: string) => Response;
  /** The image the tool returned, as the upstream request carries it. */
  sentImage: (body: any) => unknown;
  /** The text the tool message carries upstream. */
  sentToolText: (body: any) => unknown;
  /** Tool names the upstream request offers. */
  sentTools: (body: any) => string[];
  /** The non-streaming answer to the quota probe. */
  probeAnswer: () => Response;
}

const TARGETS: Record<string, Target> = {
  'openai chat completions': {
    config: {
      provider: 'openai',
      api_key: 'sk-cc',
      override_params: { model: 'gpt-4.1' },
    },
    servedModel: 'gpt-4.1',
    url: /api\.openai\.com\/v1\/chat\/completions$/,
    answer: (turn, text) => sse(openaiSSE(turn, 'gpt-4.1', text)),
    sentImage: (b) =>
      b.messages.find(
        (m: any) =>
          m.role === 'user' &&
          Array.isArray(m.content) &&
          m.content[0]?.type === 'image_url'
      )?.content[0].image_url.url,
    sentToolText: (b) =>
      b.messages.find((m: any) => m.role === 'tool')?.content,
    sentTools: (b) => (b.tools ?? []).map((t: any) => t.function.name),
    probeAnswer: () =>
      json({
        id: 'chatcmpl-q',
        object: 'chat.completion',
        created: 1,
        model: 'gpt-4.1',
        choices: [
          {
            index: 0,
            message: { role: 'assistant', content: 'Hi' },
            finish_reason: 'length',
          },
        ],
        usage: { prompt_tokens: 8, completion_tokens: 1, total_tokens: 9 },
      }),
  },
  gemini: {
    config: {
      provider: 'google',
      api_key: 'goog-cc',
      override_params: { model: 'gemini-2.5-pro' },
    },
    servedModel: 'gemini-2.5-pro',
    url: /generativelanguage\.googleapis\.com\/v1beta\/models\/gemini-2\.5-pro:(stream)?[gG]enerateContent/,
    answer: (turn, text) => sse(geminiSSE(turn, text)),
    sentImage: (b) => {
      const part = b.contents
        .filter((c: any) => c.role === 'user')
        .flatMap((c: any) => c.parts)
        .find((p: any) => p.inlineData);
      return (
        part &&
        `data:${part.inlineData.mimeType};base64,${part.inlineData.data}`
      );
    },
    sentToolText: (b) =>
      b.contents
        .flatMap((c: any) => c.parts)
        .find((p: any) => p.functionResponse)?.functionResponse.response
        .content,
    sentTools: (b) =>
      (b.tools ?? []).flatMap((t: any) =>
        (t.functionDeclarations ?? []).map((f: any) => f.name)
      ),
    probeAnswer: () =>
      json({
        candidates: [
          {
            content: { role: 'model', parts: [{ text: 'Hi' }] },
            finishReason: 'MAX_TOKENS',
          },
        ],
        usageMetadata: {
          promptTokenCount: 8,
          candidatesTokenCount: 1,
          totalTokenCount: 9,
        },
      }),
  },
  'openai codex (via Responses)': {
    config: {
      provider: 'openai',
      api_key: 'sk-cc',
      override_params: { model: 'gpt-5-codex' },
    },
    servedModel: 'gpt-5-codex',
    url: /api\.openai\.com\/v1\/responses$/,
    answer: (turn, text) => sse(responsesSSE(turn, text)),
    sentImage: (b) =>
      b.input
        .filter((i: any) => i.type === 'function_call_output')
        .flatMap((i: any) => (Array.isArray(i.output) ? i.output : []))
        .find((p: any) => p.type === 'input_image')?.image_url,
    sentToolText: (b) => {
      const out = b.input.find(
        (i: any) => i.type === 'function_call_output'
      )?.output;
      return Array.isArray(out)
        ? out
            .filter((p: any) => p.type === 'input_text')
            .map((p: any) => p.text)
            .join('')
        : out;
    },
    sentTools: (b) => (b.tools ?? []).map((t: any) => t.name),
    probeAnswer: () =>
      json({
        id: 'resp_q',
        object: 'response',
        created_at: 1,
        model: 'gpt-5-codex',
        status: 'incomplete',
        incomplete_details: { reason: 'max_output_tokens' },
        output: [
          {
            id: 'msg_q',
            type: 'message',
            role: 'assistant',
            status: 'incomplete',
            content: [{ type: 'output_text', text: 'Hi', annotations: [] }],
          },
        ],
        usage: { input_tokens: 8, output_tokens: 1, total_tokens: 9 },
      }),
  },
};

const headersFor = (t: Target, extra: Record<string, unknown> = {}) => ({
  ...CLAUDE_CODE_HEADERS,
  'x-portkey-config': JSON.stringify({ ...t.config, ...extra }),
});

async function streamTurn(
  t: Target,
  body: any,
  extra: Record<string, unknown> = {}
) {
  const res = await post(
    app,
    '/v1/messages?beta=true',
    body,
    headersFor(t, extra)
  );
  expect(res.status).toBe(200);
  expect(res.headers.get('content-type')).toContain('text/event-stream');
  return replayAnthropicStream(parseSSE(await res.text()));
}

describe.each(Object.entries(TARGETS))(
  'Claude Code session on %s',
  (_name, t) => {
    test('quota probe (max_tokens 1) answers a valid message', async () => {
      upstream(t.url, () => t.probeAnswer());
      const res = await post(
        app,
        '/v1/messages?beta=true',
        QUOTA_PROBE,
        headersFor(t)
      );
      expect(res.status).toBe(200);
      const msg: any = await res.json();
      checkAnthropicMessage(msg);
      expect(msg.stop_reason).toBe('max_tokens');
      expect(upstreamCalls).toHaveLength(1);
    });

    test('tool turn, then the Read result with a screenshot, then the answer', async () => {
      // Turn 1: the model reads a file.
      upstream(t.url, () => t.answer('tool'));
      const first = await streamTurn(
        t,
        claudeCodeRequest('claude-sonnet-4-5-20250929', [firstUserTurn()])
      );
      expect(first.stop_reason).toBe('tool_use');
      const [text, toolUse] = first.content;
      expect(text).toEqual({ type: 'text', text: PREAMBLE });
      expect(toolUse).toMatchObject({
        type: 'tool_use',
        name: 'Read',
        input: { file_path: FILE_PATH },
      });
      expect(typeof toolUse.id).toBe('string');
      expect(first.usage.cache_read_input_tokens).toBe(USAGE.cached);
      expect(first.usage.input_tokens).toBe(USAGE.prompt - USAGE.cached);
      expect(first.usage.output_tokens).toBe(USAGE.output);

      const sent1 = upstreamCalls[0];
      expect(sent1.url).toMatch(t.url);
      expect(t.sentTools(sent1.body)).toEqual(['Bash', 'Read']);
      // Anthropic-only request headers never reach the other provider.
      expect(sent1.headers['anthropic-beta']).toBeUndefined();
      expect(sent1.headers['anthropic-version']).toBeUndefined();

      // Turn 2: Claude Code sends back the tool_use it got and the screenshot.
      resetHarness();
      upstream(t.url, () => t.answer('text'));
      const second = await streamTurn(
        t,
        claudeCodeRequest('claude-sonnet-4-5-20250929', [
          firstUserTurn(),
          ...toolResultTurns(toolUse.id),
        ])
      );
      expect(second.stop_reason).toBe('end_turn');
      expect(second.content).toEqual([{ type: 'text', text: ANSWER }]);

      // The model sees the screenshot as an image, not as JSON text.
      const sent2 = upstreamCalls[0].body;
      expect(t.sentImage(sent2)).toBe(`data:image/png;base64,${PNG_B64}`);
      expect(String(t.sentToolText(sent2) ?? '')).not.toContain(PNG_B64);
      expect(JSON.stringify(sent2)).not.toContain('"source"');
    });

    test('telemetry reports the served model and usage of an adapted stream', async () => {
      upstream(t.url, () => t.answer('text'));
      await streamTurn(
        t,
        claudeCodeRequest('claude-sonnet-4-5-20250929', [firstUserTurn()])
      );
      const ev = await telemetryEvent();
      expect(ev.api_surface).toBe('messages');
      expect(ev.stream).toBe(true);
      expect(ev.attempts.map((a: any) => a.model)).toEqual([t.servedModel]);
      expect(ev.tokens_in).toBe(USAGE.prompt);
      expect(ev.tokens_cached).toBe(USAGE.cached);
      expect(ev.tokens_out).toBe(USAGE.output);
      expect(ev.usage_source).toBe('provider');
    });
  }
);

// ── Tools Claude Code may send that other providers cannot run ──────────────

describe('server tools and Anthropic-defined tools on the Chat Completions adapter', () => {
  const openai = TARGETS['openai chat completions'];
  const WEB_SEARCH = {
    type: 'web_search_20250305',
    name: 'web_search',
    max_uses: 8,
  };

  test('are not offered to the model as parameterless functions', async () => {
    upstream(openai.url, () => openai.answer('text'));
    const body = {
      ...claudeCodeRequest('claude-sonnet-4-5', [firstUserTurn()]),
      tools: [READ_TOOL, WEB_SEARCH, { type: 'bash_20250124', name: 'bash' }],
    };
    await streamTurn(openai, body);
    expect(openai.sentTools(upstreamCalls[0].body)).toEqual(['Read']);
  });

  test('with only server tools, no tools and no tool_choice are sent', async () => {
    upstream(openai.url, () => openai.answer('text'));
    const body = {
      ...claudeCodeRequest('claude-sonnet-4-5', [firstUserTurn()]),
      tools: [WEB_SEARCH],
      tool_choice: { type: 'any' },
    };
    await streamTurn(openai, body);
    expect(upstreamCalls[0].body.tools).toBeUndefined();
    expect(upstreamCalls[0].body.tool_choice).toBeUndefined();
  });

  test('a tool_choice naming one is a 400 in the Anthropic shape, before any upstream call', async () => {
    const body = {
      ...claudeCodeRequest('claude-sonnet-4-5', [firstUserTurn()]),
      tools: [READ_TOOL, WEB_SEARCH],
      tool_choice: { type: 'tool', name: 'web_search' },
    };
    const res = await post(
      app,
      '/v1/messages?beta=true',
      body,
      headersFor(openai)
    );
    expect(res.status).toBe(400);
    const err: any = await res.json();
    expect(err.type).toBe('error');
    expect(err.error.type).toBe('invalid_request_error');
    expect(err.error.message).toContain('web_search');
    expect(upstreamCalls).toHaveLength(0);
  });
});

// ── Documents (Claude Code's Read tool on a PDF) ────────────────────────────

describe('documents on the Chat Completions adapter', () => {
  const PDF_B64 =
    'JVBERi0xLjQKJcfsj6IKMSAwIG9iago8PD4+CmVuZG9iagp0cmFpbGVyCjw8Pj4KJSVFT0YK';
  const pdfResult = (id: string) => ({
    role: 'user',
    content: [
      {
        type: 'tool_result',
        tool_use_id: id,
        content: [
          { type: 'text', text: 'PDF file read: /repo/spec.pdf' },
          {
            type: 'document',
            source: {
              type: 'base64',
              media_type: 'application/pdf',
              data: PDF_B64,
            },
          },
        ],
      },
    ],
  });
  const history = (id: string) => [
    firstUserTurn('Summarise spec.pdf'),
    {
      role: 'assistant',
      content: [
        {
          type: 'tool_use',
          id,
          name: 'Read',
          input: { file_path: '/repo/spec.pdf' },
        },
      ],
    },
    pdfResult(id),
  ];

  test('OpenAI gets the PDF as a file part after the tool message', async () => {
    const t = TARGETS['openai chat completions'];
    upstream(t.url, () => t.answer('text'));
    await streamTurn(
      t,
      claudeCodeRequest('claude-sonnet-4-5', history('toolu_pdf'))
    );
    const msgs = upstreamCalls[0].body.messages;
    const toolIdx = msgs.findIndex((m: any) => m.role === 'tool');
    expect(msgs[toolIdx].content).toBe(
      'PDF file read: /repo/spec.pdf\n[1 attachment from this tool result follows in the next message]'
    );
    expect(msgs[toolIdx + 1]).toEqual({
      role: 'user',
      content: [
        {
          type: 'file',
          file: {
            file_data: `data:application/pdf;base64,${PDF_B64}`,
            filename: 'document.pdf',
          },
        },
      ],
    });
  });

  test('Gemini gets the PDF as inline data', async () => {
    const t = TARGETS.gemini;
    upstream(t.url, () => t.answer('text'));
    await streamTurn(
      t,
      claudeCodeRequest('claude-sonnet-4-5', history('toolu_pdf'))
    );
    const parts = upstreamCalls[0].body.contents.flatMap((c: any) => c.parts);
    expect(parts).toContainEqual({
      inlineData: { mimeType: 'application/pdf', data: PDF_B64 },
    });
  });

  test('a plain-text document in a user turn is sent as text', async () => {
    const t = TARGETS['openai chat completions'];
    upstream(t.url, () => t.answer('text'));
    await streamTurn(
      t,
      claudeCodeRequest('claude-sonnet-4-5', [
        {
          role: 'user',
          content: [
            {
              type: 'document',
              title: 'NOTES.md',
              source: {
                type: 'text',
                media_type: 'text/plain',
                data: 'Release on Friday.',
              },
            },
            { type: 'text', text: 'When do we release?' },
          ],
        },
      ])
    );
    const user = upstreamCalls[0].body.messages.find(
      (m: any) => m.role === 'user'
    );
    expect(user.content).toEqual([
      { type: 'text', text: 'NOTES.md\n\nRelease on Friday.' },
      { type: 'text', text: 'When do we release?' },
    ]);
  });
});

// ── PS middlewares on translated requests ───────────────────────────────────

function policy(sections: Record<string, unknown>) {
  setCentralPolicy(
    parsePolicyBundle(
      {
        schema: 'ps-policy-bundle.v1',
        tenant: { version: 'default@1', sections },
      },
      '"cc"'
    )
  );
}

describe('PS middlewares on a Claude Code session against non-Anthropic models', () => {
  const OPENAI_KEY = 'sk-proj-' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0';
  const bashResult = (id: string) => [
    {
      role: 'assistant',
      content: [
        { type: 'tool_use', id, name: 'Bash', input: { command: 'cat .env' } },
      ],
    },
    {
      role: 'user',
      content: [
        {
          type: 'tool_result',
          tool_use_id: id,
          content: [{ type: 'text', text: `OPENAI_API_KEY=${OPENAI_KEY}` }],
        },
      ],
    },
  ];

  test.each(Object.entries(TARGETS))(
    'guardrails redact a secret in a tool result before translation (%s)',
    async (_name, t) => {
      policy({
        guardrails: {
          version: 1,
          rules: [
            {
              id: 'keys',
              check: 'secrets',
              stages: ['input'],
              action: 'redact',
            },
          ],
        },
      });
      upstream(t.url, () => t.answer('text'));
      await streamTurn(
        t,
        claudeCodeRequest('claude-sonnet-4-5', [
          firstUserTurn('Check the env'),
          ...bashResult('toolu_env'),
        ])
      );
      const sent = JSON.stringify(upstreamCalls[0].body);
      expect(sent).not.toContain(OPENAI_KEY);
      expect(String(t.sentToolText(upstreamCalls[0].body))).toContain(
        'OPENAI_API_KEY=['
      );
    }
  );

  test.each(Object.entries(TARGETS))(
    'pseudonymisation replaces values upstream and restores them in the stream (%s)',
    async (_name, t) => {
      policy({
        pseudonymisation: { version: 1, enabled: true, categories: ['email'] },
      });
      const EMAIL = 'kari.nordmann@example.no';
      const token = `${OPEN}EMAIL_1${CLOSE}`;
      // The model answers with the placeholder it was given.
      upstream(t.url, () => t.answer('text', `Report sent to ${token}.`));
      const res = await post(
        app,
        '/v1/messages?beta=true',
        claudeCodeRequest('claude-sonnet-4-5', [
          firstUserTurn(`Email ${EMAIL} the report`),
        ]),
        headersFor(t)
      );
      expect(res.status).toBe(200);
      const msg = replayAnthropicStream(parseSSE(await res.text()));
      expect(msg.content).toEqual([
        { type: 'text', text: `Report sent to ${EMAIL}.` },
      ]);
      const sent = JSON.stringify(upstreamCalls[0].body);
      expect(sent).not.toContain(EMAIL);
      expect(sent).toContain(token);
    }
  );
});
