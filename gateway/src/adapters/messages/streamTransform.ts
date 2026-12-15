/**
 * Stream Transform for Messages API Adapter
 *
 * Transforms Chat Completions SSE chunks to Anthropic Messages API SSE format.
 *
 * PS fork (#73): content blocks are opened lazily and numbered in the order
 * they appear (thinking, text, tool_use), each block gets its own
 * content_block_stop, reasoning streams as `thinking` blocks, the final
 * message_delta carries cache token usage, and stop reasons share the
 * non-streaming mapping. url_citation annotations (and Google Search
 * grounding) become `citations_delta` events on the text block they cover,
 * sent when that block closes (chatCitations.ts).
 */

import { randomUUID } from 'crypto';
import {
  normalizeUsage,
  plainReasoningText,
  toMessagesUsage,
  toolCallKey,
} from '../shared';
import { toAnthropicStopReason } from './responseTransform';
import { webSearchCitation } from '../messagesViaResponses/responseTransform';
import { flatUrlCitations } from '../chatCitations';
import { groundingSearchEvents } from '../citationsExtended';
import {
  MAX_CITATIONS,
  MAX_CITED_TEXT,
  CodePointIndex,
  UrlCitation,
  googleGroundingOutput,
  mergeGroundingMetadata,
} from '../responses/webSearchOutput';

type BlockType = 'thinking' | 'text' | 'tool_use';

interface ToolCall {
  id: string;
  name: string;
  /** Content block index once the block is open (streamed live) */
  index?: number;
  /** Arguments not yet sent (buffered calls) */
  args: string;
}

interface StreamState {
  messageId: string;
  model: string;
  /** Model the client asked for; used when the provider's chunks name none */
  requestedModel: string;
  hasStarted: boolean;
  completed: boolean;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheCreationTokens: number;
  /** Index the next content block will get */
  contentBlockIndex: number;
  /** Currently open content block, if any */
  openBlock: { index: number; type: BlockType } | null;
  /** Chat tool_call index → its tool call. PS fork (#73): a Map (toolCallKey) */
  toolBlocks: Map<string, ToolCall>;
  /**
   * PS fork (#73): tool calls that started while another tool_use block was
   * open. Anthropic blocks never interleave, but OpenAI-compatible streams
   * may send parallel calls' arguments interleaved, so these are buffered
   * and sent, in order, once the model finishes.
   */
  bufferedTools: ToolCall[];
  hasToolUse: boolean;
  finishReason: string | null;
  stopReason: string | null;
  /**
   * PS fork (#73): the message content streamed so far, with sparse code
   * point offsets (citation spans); no per-character arrays
   */
  textIndex: CodePointIndex;
  /** PS fork (#73): grounding annotations, mapped once when the turn ends */
  groundingAnnotations: UrlCitation[];
  groundingDone: boolean;
  /** PS fork (#73): the turn is finishing (finish_reason or [DONE]) */
  finishing: boolean;
  /** PS fork (#73): code point offset in `text` where the open text block starts */
  textBlockStart: number;
  /** PS fork (#73): url_citation annotations seen in the stream */
  annotations: UrlCitation[];
  /** PS fork (#73): Google grounding metadata seen in the stream */
  grounding: any[];
  /** PS fork (#73): citations already sent (url|start|end) */
  sentCitations: Set<string>;
  /** PS fork (#73): opt-in citation mappings (citationsExtended.ts) */
  extendedCitations: boolean;
  /** PS fork (#73): grounding web search blocks sent (opt-in) */
  searchBlocksSent: boolean;
}

/**
 * PS fork (#73, opt-in): grounding queries as web search blocks, once, after
 * the other blocks have closed (grounding arrives with the last chunk).
 */
function flushSearchBlocks(state: StreamState, events: string[]) {
  if (!state.extendedCitations || state.searchBlocksSent) return;
  if (!state.grounding.length) return;
  state.searchBlocksSent = true;
  events.push(
    ...groundingSearchEvents(
      mergeGroundingMetadata(state.grounding),
      () => state.contentBlockIndex++
    )
  );
}

/** PS fork (#73): a plain (non-null, non-array) object. */
function isRecord(value: unknown): value is Record<string, any> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function sse(event: string, data: Record<string, unknown>): string {
  return `event: ${event}\ndata: ${JSON.stringify({ type: event, ...data })}\n\n`;
}

/**
 * PS fork (#73): citations_delta events for the open text block: every
 * url_citation (from annotations or grounding) overlapping the block's span
 * of the message, cited text clipped to the block. Spans of blocks already
 * closed cannot be cited any more and are skipped.
 */
function flushCitations(state: StreamState, events: string[]) {
  const block = state.openBlock;
  if (block?.type !== 'text') return;
  // Grounding comes with the last chunk: it is mapped once, when the turn
  // finishes (on the last text block's close), against the whole text
  if (state.finishing && state.grounding.length && !state.groundingDone) {
    state.groundingDone = true;
    state.groundingAnnotations = googleGroundingOutput(
      mergeGroundingMetadata(state.grounding),
      state.textIndex.text,
      false,
      state.textIndex
    ).annotations;
  }
  if (!state.annotations.length && !state.groundingAnnotations.length) return;
  if (state.sentCitations.size >= MAX_CITATIONS) return;
  const idx = state.textIndex;
  const blockEnd = idx.length;
  const candidates = state.annotations
    .concat(state.groundingAnnotations)
    .slice(0, MAX_CITATIONS);
  for (const a of candidates) {
    const from = Math.max(a.start_index, state.textBlockStart);
    const to = Math.min(a.end_index, blockEnd);
    if (from >= to) continue;
    const key = `${a.url}|${from}|${to}`;
    if (state.sentCitations.has(key)) continue;
    if (state.sentCitations.size >= MAX_CITATIONS) break;
    const citation = webSearchCitation(
      a,
      idx.slice(from, Math.min(to, from + MAX_CITED_TEXT))
    );
    if (!citation) continue;
    state.sentCitations.add(key);
    events.push(
      sse('content_block_delta', {
        index: block.index,
        delta: { type: 'citations_delta', citation },
      })
    );
  }
}

function closeOpenBlock(state: StreamState, events: string[]) {
  if (!state.openBlock) return;
  flushCitations(state, events);
  events.push(sse('content_block_stop', { index: state.openBlock.index }));
  state.openBlock = null;
}

function openBlock(
  state: StreamState,
  events: string[],
  type: BlockType,
  contentBlock: Record<string, unknown>
): number {
  closeOpenBlock(state, events);
  const index = state.contentBlockIndex++;
  state.openBlock = { index, type };
  events.push(
    sse('content_block_start', { index, content_block: contentBlock })
  );
  return index;
}

/** PS fork (#73): send buffered tool calls, one complete block each. */
function flushBufferedTools(state: StreamState, events: string[]) {
  for (const call of state.bufferedTools) {
    call.index = openBlock(state, events, 'tool_use', {
      type: 'tool_use',
      id: call.id,
      name: call.name,
      input: {},
    });
    if (call.args) {
      events.push(
        sse('content_block_delta', {
          index: call.index,
          delta: { type: 'input_json_delta', partial_json: call.args },
        })
      );
    }
    closeOpenBlock(state, events);
  }
  state.bufferedTools = [];
}

/** Ensure an open block of the given type and return its index. */
function ensureBlock(
  state: StreamState,
  events: string[],
  type: 'thinking' | 'text'
): number {
  if (state.openBlock?.type === type) return state.openBlock.index;
  return openBlock(
    state,
    events,
    type,
    type === 'thinking'
      ? { type: 'thinking', thinking: '', signature: '' }
      : { type: 'text', text: '' }
  );
}

/**
 * Transform a single Chat Completions stream chunk to Messages API stream events
 */
export function transformStreamChunk(
  chunk: string,
  state: StreamState
): string | undefined {
  const trimmed = chunk.trim();

  // Handle [DONE]
  if (trimmed === 'data: [DONE]') {
    if (!state.hasStarted || state.completed) return undefined;
    state.completed = true;

    const events: string[] = [];
    state.finishing = true;
    closeOpenBlock(state, events);
    flushBufferedTools(state, events);
    flushSearchBlocks(state, events);
    state.stopReason = toAnthropicStopReason(
      state.finishReason,
      state.hasToolUse
    );

    const usage: Record<string, number> = {
      input_tokens: state.inputTokens,
      output_tokens: state.outputTokens,
    };
    if (state.cacheReadTokens || state.cacheCreationTokens) {
      usage.cache_creation_input_tokens = state.cacheCreationTokens;
      usage.cache_read_input_tokens = state.cacheReadTokens;
    }

    events.push(
      sse('message_delta', {
        delta: { stop_reason: state.stopReason, stop_sequence: null },
        usage,
      }),
      sse('message_stop', {})
    );
    return events.join('');
  }

  // Skip non-data lines
  if (!trimmed || !trimmed.startsWith('data: ')) return undefined;

  // Parse the chunk
  let parsed: any;
  try {
    parsed = JSON.parse(trimmed.slice(6));
  } catch {
    return undefined;
  }
  // PS fork (#73): a chunk that is not an object carries nothing
  if (!isRecord(parsed)) return undefined;

  const events: string[] = [];

  // PS fork (#73): a mid-stream provider error becomes an Anthropic `error`
  // event, and the stream ends without message_stop (as Anthropic does).
  if (parsed.error) {
    if (state.completed) return undefined;
    state.completed = true;
    const err = parsed.error;
    const message = typeof err === 'string' ? err : err?.message;
    return sse('error', {
      error: {
        type: (typeof err?.type === 'string' && err.type) || 'api_error',
        message: (typeof message === 'string' && message) || 'Stream error',
      },
    });
  }

  // Track usage (OpenAI sends it on a final chunk with empty choices)
  if (parsed.usage) {
    const u = normalizeUsage(parsed.usage);
    const mu = toMessagesUsage(u);
    if (u.promptTokens) {
      state.inputTokens = mu.input_tokens;
      state.cacheReadTokens = u.cacheReadTokens;
      state.cacheCreationTokens = u.cacheCreationTokens;
    }
    if (u.completionTokens) state.outputTokens = u.completionTokens;
  }

  // Initialize on first chunk
  if (!state.hasStarted) {
    state.hasStarted = true;
    state.messageId = `msg_${randomUUID()}`;
    // PS fork (#208, from the Portkey enterprise changelog 2.31): providers
    // whose chunks carry no model (e.g. Vertex Gemini) used to get an empty
    // message_start.model, which breaks clients that group by model.
    state.model =
      (typeof parsed.model === 'string' && parsed.model) ||
      state.requestedModel;

    events.push(
      sse('message_start', {
        message: {
          id: state.messageId,
          type: 'message',
          role: 'assistant',
          content: [],
          model: state.model,
          stop_reason: null,
          stop_sequence: null,
          usage: { input_tokens: state.inputTokens, output_tokens: 0 },
        },
      })
    );
  }

  // PS fork (#73): null or badly typed entries in the provider's arrays are
  // skipped, never dereferenced
  const first = Array.isArray(parsed.choices) ? parsed.choices[0] : undefined;
  const choice: Record<string, any> | undefined = isRecord(first)
    ? first
    : undefined;
  const delta: Record<string, any> | undefined = isRecord(choice?.delta)
    ? choice.delta
    : undefined;

  // Thinking: content_blocks (Anthropic/Gemini/OpenRouter transforms) first,
  // otherwise OpenAI-compatible reasoning_content / reasoning strings.
  let sawBlockThinking = false;
  const blocks: unknown[] = Array.isArray(delta?.content_blocks)
    ? delta.content_blocks
    : [];
  for (const block of blocks) {
    if (!isRecord(block)) continue;
    const d = isRecord(block.delta) ? block.delta : {};
    if (typeof d.thinking === 'string' && d.thinking) {
      sawBlockThinking = true;
      const index = ensureBlock(state, events, 'thinking');
      events.push(
        sse('content_block_delta', {
          index,
          delta: { type: 'thinking_delta', thinking: d.thinking },
        })
      );
    }
    if (typeof d.signature === 'string' && d.signature) {
      sawBlockThinking = true;
      const index = ensureBlock(state, events, 'thinking');
      events.push(
        sse('content_block_delta', {
          index,
          delta: { type: 'signature_delta', signature: d.signature },
        })
      );
    }
  }
  if (!sawBlockThinking) {
    const reasoning = plainReasoningText(delta);
    if (reasoning) {
      const index = ensureBlock(state, events, 'thinking');
      events.push(
        sse('content_block_delta', {
          index,
          delta: { type: 'thinking_delta', thinking: reasoning },
        })
      );
    }
  }

  // Text
  if (typeof delta?.content === 'string' && delta.content) {
    if (state.openBlock?.type !== 'text') {
      state.textBlockStart = state.textIndex.length;
    }
    const index = ensureBlock(state, events, 'text');
    state.textIndex.append(delta.content);
    events.push(
      sse('content_block_delta', {
        index,
        delta: { type: 'text_delta', text: delta.content },
      })
    );
  }

  // PS fork (#73): citations, sent when their text block closes
  // (bounded: the provider's stream is untrusted)
  for (const a of flatUrlCitations(delta?.annotations)) {
    if (state.annotations.length >= MAX_CITATIONS) break;
    state.annotations.push(a);
  }
  if (isRecord(choice?.groundingMetadata) && state.grounding.length < 64) {
    state.grounding.push(choice.groundingMetadata);
  }

  // Tool calls
  if (Array.isArray(delta?.tool_calls)) {
    for (const tc of delta.tool_calls) {
      if (!isRecord(tc)) continue;
      const fn = isRecord(tc.function) ? tc.function : {};
      const id = typeof tc.id === 'string' ? tc.id : '';
      const toolIdx = toolCallKey(tc.index);
      let call: ToolCall | undefined = state.toolBlocks.get(toolIdx);
      // A new id on a known index is a new call (Gemini restarts at 0)
      if (!call || (id && id !== call.id)) {
        call = {
          id: id || `toolu_${randomUUID()}`,
          name: typeof fn.name === 'string' ? fn.name : '',
          args: '',
        };
        state.toolBlocks.set(toolIdx, call);
        state.hasToolUse = true;
        // PS fork (#73): stream it live unless another tool_use block is
        // open (its arguments may still be coming); buffer it otherwise.
        if (
          state.openBlock?.type === 'tool_use' ||
          state.bufferedTools.length
        ) {
          state.bufferedTools.push(call);
        } else {
          call.index = openBlock(state, events, 'tool_use', {
            type: 'tool_use',
            id: call.id,
            name: call.name,
            input: {},
          });
        }
      }

      const args = typeof fn.arguments === 'string' ? fn.arguments : '';
      if (args) {
        if (call.index === undefined) {
          call.args += args;
        } else if (state.openBlock?.index === call.index) {
          events.push(
            sse('content_block_delta', {
              index: call.index,
              delta: { type: 'input_json_delta', partial_json: args },
            })
          );
        }
      }
    }
  }

  // Track stop reason; close the open block once the choice finishes
  if (typeof choice?.finish_reason === 'string' && choice.finish_reason) {
    state.finishReason = choice.finish_reason;
    state.stopReason = toAnthropicStopReason(
      state.finishReason,
      state.hasToolUse
    );
    state.finishing = true;
    closeOpenBlock(state, events);
    flushBufferedTools(state, events);
    flushSearchBlocks(state, events);
  }

  return events.length > 0 ? events.join('') : undefined;
}

/**
 * Create initial stream state
 */
export function createStreamState(
  requestedModel?: unknown,
  extendedCitations = false
): StreamState {
  return {
    messageId: '',
    model: '',
    requestedModel: typeof requestedModel === 'string' ? requestedModel : '',
    hasStarted: false,
    completed: false,
    inputTokens: 0,
    outputTokens: 0,
    cacheReadTokens: 0,
    cacheCreationTokens: 0,
    contentBlockIndex: 0,
    openBlock: null,
    toolBlocks: new Map(),
    bufferedTools: [],
    hasToolUse: false,
    finishReason: null,
    stopReason: null,
    textIndex: new CodePointIndex(),
    groundingAnnotations: [],
    groundingDone: false,
    finishing: false,
    textBlockStart: 0,
    annotations: [],
    grounding: [],
    sentCitations: new Set(),
    extendedCitations,
    searchBlocksSent: false,
  };
}
