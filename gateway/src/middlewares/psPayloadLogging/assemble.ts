/**
 * PS fork (#352): the final text of a streamed (SSE) response, for payload
 * logging. Fed every parsed `data:` object by the stream observer
 * (../psStreamObserver.ts SSEUsageTracker) only when payload logging is on
 * for the call; otherwise nothing is kept.
 *
 * Understands the streams the gateway serves:
 *   - Chat Completions / Completions chunks: `choices[].delta.content`,
 *     `.refusal`, `.reasoning_content` / `.reasoning`, `.tool_calls`, and
 *     legacy `choices[].text`; `finish_reason`.
 *   - Messages events: `content_block_start` (tool_use name and id),
 *     `content_block_delta` (`text_delta`, `thinking_delta`,
 *     `input_json_delta`), `message_delta.delta.stop_reason`.
 *   - Responses events: `response.output_text.delta`,
 *     `response.refusal.delta`, `response.reasoning*.delta`,
 *     `response.output_item.added` (function calls) and
 *     `response.function_call_arguments.delta`; the status of
 *     `response.completed` / `.incomplete` / `.failed`.
 *
 * Bounded: at most `maxChars` characters are kept over all choices; past
 * that, deltas are dropped and the result says `capture_truncated: true`.
 */

/** Context key: set (to the char cap) before the stream is observed. */
export const PAYLOAD_STREAM_TEXT_KEY = 'psPayloadStreamText';

interface ToolCall {
  index: number;
  id?: string;
  name?: string;
  arguments: string;
}

interface Choice {
  index: number;
  text: string;
  refusal: string;
  reasoning: string;
  tools: Map<string, ToolCall>;
  finish_reason?: string;
}

export interface AssembledStream {
  stream: true;
  model?: string;
  choices: Array<{
    index: number;
    text: string;
    refusal?: string;
    /** Named as in Chat Completions, so output guardrails scan it. */
    reasoning_content?: string;
    tool_calls?: Array<{
      index: number;
      id?: string;
      name?: string;
      arguments: string;
    }>;
    finish_reason?: string;
  }>;
  capture_truncated?: true;
}

const str = (v: unknown): string | undefined =>
  typeof v === 'string' ? v : undefined;
const idx = (v: unknown): number =>
  Number.isInteger(v) && (v as number) >= 0 ? (v as number) : 0;

/** At most this many choices or tool calls are tracked. */
const MAX_ENTRIES = 64;

export class StreamTextAssembler {
  private readonly choices = new Map<number, Choice>();
  private used = 0;
  private truncated = false;
  private model?: string;

  constructor(private readonly maxChars: number) {}

  private choice(i: number): Choice | undefined {
    let ch = this.choices.get(i);
    if (!ch) {
      if (this.choices.size >= MAX_ENTRIES) return undefined;
      ch = { index: i, text: '', refusal: '', reasoning: '', tools: new Map() };
      this.choices.set(i, ch);
    }
    return ch;
  }

  /** The part of `s` that still fits; marks truncation. */
  private take(s: unknown): string {
    if (typeof s !== 'string' || !s) return '';
    const room = this.maxChars - this.used;
    if (room <= 0) {
      this.truncated = true;
      return '';
    }
    const part = s.length > room ? s.slice(0, room) : s;
    if (part.length < s.length) this.truncated = true;
    this.used += part.length;
    return part;
  }

  private tool(ch: Choice, key: string, index: number): ToolCall | undefined {
    let t = ch.tools.get(key);
    if (!t) {
      if (ch.tools.size >= MAX_ENTRIES) return undefined;
      t = { index, arguments: '' };
      ch.tools.set(key, t);
    }
    return t;
  }

  private appendTool(
    ch: Choice | undefined,
    key: string,
    index: number,
    fields: { id?: unknown; name?: unknown; args?: unknown }
  ) {
    if (!ch) return;
    const t = this.tool(ch, key, index);
    if (!t) return;
    const id = str(fields.id);
    if (id && !t.id) t.id = this.take(id) || undefined;
    const name = str(fields.name);
    if (name) t.name = (t.name ?? '') + this.take(name);
    t.arguments += this.take(fields.args);
  }

  feed(obj: any): void {
    if (!obj || typeof obj !== 'object') return;
    const model = obj.model ?? obj.message?.model ?? obj.response?.model;
    if (typeof model === 'string' && model) this.model = model.slice(0, 256);

    if (Array.isArray(obj.choices)) {
      for (const c of obj.choices) {
        if (!c || typeof c !== 'object') continue;
        const ch = this.choice(idx(c.index));
        if (!ch) continue;
        ch.text += this.take(c.text);
        const d = c.delta;
        if (d && typeof d === 'object') {
          ch.text += this.take(d.content);
          ch.refusal += this.take(d.refusal);
          ch.reasoning += this.take(d.reasoning_content);
          ch.reasoning += this.take(d.reasoning);
          if (Array.isArray(d.tool_calls)) {
            for (const tc of d.tool_calls) {
              if (!tc || typeof tc !== 'object') continue;
              const i = idx(tc.index);
              this.appendTool(ch, String(i), i, {
                id: tc.id,
                name: tc.function?.name,
                args: tc.function?.arguments,
              });
            }
          }
        }
        if (typeof c.finish_reason === 'string' && c.finish_reason)
          ch.finish_reason = c.finish_reason.slice(0, 64);
      }
      return;
    }

    const type = obj.type;
    if (typeof type !== 'string') return;
    // Messages API.
    if (type === 'content_block_start') {
      const b = obj.content_block;
      if (b?.type === 'tool_use' || b?.type === 'server_tool_use') {
        const i = idx(obj.index);
        this.appendTool(this.choice(0), String(i), i, {
          id: b.id,
          name: b.name,
        });
      } else if (b?.type === 'text') {
        const ch = this.choice(0);
        if (ch) ch.text += this.take(b.text);
      }
      return;
    }
    if (type === 'content_block_delta') {
      const d = obj.delta;
      const ch = this.choice(0);
      if (!ch || !d) return;
      if (d.type === 'input_json_delta') {
        const i = idx(obj.index);
        this.appendTool(ch, String(i), i, { args: d.partial_json });
      } else {
        ch.text += this.take(d.text);
        ch.reasoning += this.take(d.thinking);
      }
      return;
    }
    if (type === 'message_delta') {
      const r = obj.delta?.stop_reason;
      const ch = this.choice(0);
      if (ch && typeof r === 'string' && r) ch.finish_reason = r.slice(0, 64);
      return;
    }
    // Responses API.
    if (type === 'response.output_text.delta') {
      const ch = this.choice(0);
      if (ch) ch.text += this.take(obj.delta);
      return;
    }
    if (type === 'response.refusal.delta') {
      const ch = this.choice(0);
      if (ch) ch.refusal += this.take(obj.delta);
      return;
    }
    if (
      type === 'response.reasoning_summary_text.delta' ||
      type === 'response.reasoning_text.delta' ||
      type === 'response.reasoning.delta'
    ) {
      const ch = this.choice(0);
      if (ch) ch.reasoning += this.take(obj.delta);
      return;
    }
    if (type === 'response.output_item.added') {
      const item = obj.item;
      if (item?.type === 'function_call') {
        const i = idx(obj.output_index);
        this.appendTool(this.choice(0), str(item.id) ?? String(i), i, {
          id: item.call_id ?? item.id,
          name: item.name,
          args: item.arguments,
        });
      }
      return;
    }
    if (type === 'response.function_call_arguments.delta') {
      const i = idx(obj.output_index);
      this.appendTool(this.choice(0), str(obj.item_id) ?? String(i), i, {
        args: obj.delta,
      });
      return;
    }
    if (
      type === 'response.completed' ||
      type === 'response.incomplete' ||
      type === 'response.failed'
    ) {
      const status = obj.response?.status;
      const ch = this.choice(0);
      if (ch && typeof status === 'string' && status)
        ch.finish_reason = status.slice(0, 64);
    }
  }

  result(): AssembledStream {
    const choices = [...this.choices.values()]
      .sort((a, b) => a.index - b.index)
      .map((ch) => {
        const out: AssembledStream['choices'][number] = {
          index: ch.index,
          text: ch.text,
        };
        if (ch.refusal) out.refusal = ch.refusal;
        if (ch.reasoning) out.reasoning_content = ch.reasoning;
        if (ch.tools.size)
          out.tool_calls = [...ch.tools.values()]
            .sort((a, b) => a.index - b.index)
            .map((t) => ({
              index: t.index,
              ...(t.id ? { id: t.id } : {}),
              ...(t.name ? { name: t.name } : {}),
              arguments: t.arguments,
            }));
        if (ch.finish_reason) out.finish_reason = ch.finish_reason;
        return out;
      });
    return {
      stream: true,
      ...(this.model ? { model: this.model } : {}),
      choices,
      ...(this.truncated ? { capture_truncated: true as const } : {}),
    };
  }
}
