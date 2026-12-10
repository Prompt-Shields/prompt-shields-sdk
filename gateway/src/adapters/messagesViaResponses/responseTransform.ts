/**
 * PS fork (#73): OpenAI Responses response → Anthropic Messages response.
 *
 * Output items map in order: `reasoning` summaries to `thinking` blocks
 * (signed with the encrypted reasoning when the request asked for it, see
 * reasoningSignature.ts; a reasoning item with no summary but encrypted
 * content becomes `redacted_thinking`), `message` text and refusals to
 * `text` blocks, `function_call` to `tool_use`, and a `web_search_call` to
 * a `server_tool_use` + `web_search_tool_result` pair. `url_citation`
 * annotations on output text become `web_search_result_location`
 * citations, the text split into blocks at the cited spans as Anthropic
 * returns them (citedTextBlocks). Usage keeps cached tokens apart from
 * `input_tokens`, as the Messages API reports them.
 */

import { randomUUID } from 'crypto';
import { logger } from '../../apm';
import {
  ANTHROPIC_STOP_REASON,
  ContentBlock,
  MessagesResponse,
} from '../../types/messagesResponse';
import { NormalizedUsage, toMessagesError, toMessagesUsage } from '../shared';
import { encodeReasoningSignature } from './reasoningSignature';
import {
  MAX_CITATIONS,
  capCitedText,
  isWebUrl,
} from '../responses/webSearchOutput';

const pos = (v: unknown) =>
  typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : 0;

/** Responses usage: input_tokens includes cached tokens. */
export function normalizeResponsesUsage(u: any): NormalizedUsage {
  const promptTokens = pos(u?.input_tokens);
  const completionTokens = pos(u?.output_tokens);
  return {
    promptTokens,
    completionTokens,
    cacheReadTokens: pos(u?.input_tokens_details?.cached_tokens),
    cacheCreationTokens: 0,
    reasoningTokens: pos(u?.output_tokens_details?.reasoning_tokens),
    totalTokens: pos(u?.total_tokens) || promptTokens + completionTokens,
  };
}

/** Stop reason from a final Responses object. */
export function responsesStopReason(
  response: any,
  hasToolUse: boolean
): ANTHROPIC_STOP_REASON {
  if (response?.status === 'incomplete') {
    const reason = response?.incomplete_details?.reason;
    if (reason === 'max_output_tokens') return ANTHROPIC_STOP_REASON.max_tokens;
    if (reason === 'content_filter') return ANTHROPIC_STOP_REASON.refusal;
  }
  return hasToolUse
    ? ANTHROPIC_STOP_REASON.tool_use
    : ANTHROPIC_STOP_REASON.end_turn;
}

export function parseToolArguments(
  args: unknown,
  name: string,
  provider: string
): Record<string, unknown> {
  if (args && typeof args === 'object') return args as Record<string, unknown>;
  try {
    const parsed = JSON.parse((args as string) || '{}');
    return parsed !== null && typeof parsed === 'object' ? parsed : {};
  } catch (err) {
    logger.warn({
      message: 'Failed to parse tool arguments as JSON',
      provider,
      toolName: name,
      error: err instanceof Error ? err.message : String(err),
    });
    return {};
  }
}

export function reasoningSummaryText(item: any): string {
  return (item?.summary || [])
    .map((s: any) => (typeof s?.text === 'string' ? s.text : ''))
    .filter(Boolean)
    .join('\n\n');
}

/**
 * The thinking block for a reasoning item, or undefined when it carries
 * neither summary text nor encrypted reasoning.
 */
export function reasoningBlock(
  item: any,
  provider: string
): Record<string, any> | undefined {
  const thinking = reasoningSummaryText(item);
  const encrypted =
    typeof item?.encrypted_content === 'string' && item.encrypted_content
      ? encodeReasoningSignature(provider, item.encrypted_content)
      : '';
  if (thinking) return { type: 'thinking', thinking, signature: encrypted };
  if (encrypted) return { type: 'redacted_thinking', data: encrypted };
  return undefined;
}

/**
 * A `web_search_call` as Anthropic web search blocks. Only `search` actions
 * map (open_page / find have no Messages equivalent). Results list the
 * sources the provider returned; the Responses API gives no titles or
 * encrypted page content, so the URL stands in for the title.
 */
export function webSearchBlocks(item: any): Record<string, any>[] {
  const action = item?.action;
  if (action && action.type && action.type !== 'search') return [];
  const id = item?.id || `srvtoolu_${randomUUID()}`;
  const query = typeof action?.query === 'string' ? action.query : '';
  const sources: any[] = Array.isArray(action?.sources) ? action.sources : [];
  return [
    {
      type: 'server_tool_use',
      id,
      name: 'web_search',
      input: { query },
    },
    {
      type: 'web_search_tool_result',
      tool_use_id: id,
      content: sources
        .filter((s: any) => typeof s?.url === 'string' && s.url)
        .map((s: any) => ({
          type: 'web_search_result',
          url: s.url,
          title: s.title || s.url,
          encrypted_content: '',
          page_age: null,
        })),
    },
  ];
}

/**
 * A Responses `url_citation` annotation as an Anthropic
 * `web_search_result_location` citation of `citedText`, or null for other
 * annotation types (`file_citation` and `container_file_citation` cite
 * provider-side files, which have no Messages equivalent). The Responses
 * API gives no encrypted index, so it is empty, as `encrypted_content` is
 * on the search results.
 */
export function webSearchCitation(
  annotation: any,
  citedText: string
): Record<string, any> | null {
  // PS fork (#73): http(s) URLs only; cited text bounded
  if (annotation?.type !== 'url_citation' || !isWebUrl(annotation.url))
    return null;
  return {
    type: 'web_search_result_location',
    url: annotation.url,
    title:
      typeof annotation.title === 'string'
        ? capCitedText(annotation.title)
        : null,
    cited_text: capCitedText(citedText),
    encrypted_index: '',
  };
}

/**
 * Output text with `url_citation` annotations as Anthropic text blocks:
 * split at every annotation boundary, each cited span its own block with
 * its citations (one per URL), the rest plain blocks. Text without usable
 * annotations is one plain block. PS fork (#73): annotation indices count
 * code points (as webSearchOutput.ts writes them), not UTF-16 units; the
 * Chat Completions route (chatCitations.ts) shares this. At most
 * MAX_CITATIONS annotations are used and at most MAX_CITATIONS citations
 * are written across all blocks (nested spans would otherwise repeat each
 * citation per segment), and no cut falls inside a `⟦…⟧`
 * pseudonymisation placeholder (a span is widened to cover it), so the
 * placeholder can still be restored.
 */
export function citedTextBlocks(
  text: string,
  annotations: unknown
): Record<string, any>[] {
  const chars = Array.from(text);
  const spans: { start: number; end: number; a: any }[] = [];
  const placeholders = placeholderRanges(chars);
  for (const a of Array.isArray(annotations) ? annotations : []) {
    if (spans.length >= MAX_CITATIONS) break;
    if (
      a?.type !== 'url_citation' ||
      !isWebUrl(a.url) ||
      !Number.isInteger(a.start_index) ||
      !Number.isInteger(a.end_index) ||
      a.start_index < 0 ||
      a.end_index > chars.length ||
      a.start_index >= a.end_index
    )
      continue;
    spans.push({
      start: snapOut(placeholders, a.start_index, false),
      end: snapOut(placeholders, a.end_index, true),
      a,
    });
  }
  if (!spans.length) return [{ type: 'text', text }];
  const cuts = new Set<number>([0, chars.length]);
  for (const sp of spans) {
    cuts.add(sp.start);
    cuts.add(sp.end);
  }
  const points = [...cuts].sort((x, y) => x - y);
  const blocks: Record<string, any>[] = [];
  let budget = MAX_CITATIONS;
  for (let i = 0; i + 1 < points.length; i++) {
    const [from, to] = [points[i], points[i + 1]];
    const segment = chars.slice(from, to).join('');
    const citations: Record<string, any>[] = [];
    const urls = new Set<string>();
    for (const { start, end, a } of spans) {
      if (budget <= 0) break;
      if (start > from || end < to || urls.has(a.url)) continue;
      const c = webSearchCitation(a, segment);
      if (c) {
        urls.add(a.url);
        citations.push(c);
        budget--;
      }
    }
    const last = blocks[blocks.length - 1];
    if (!citations.length && last && !last.citations) {
      last.text += segment;
    } else {
      blocks.push(
        citations.length
          ? { type: 'text', text: segment, citations }
          : { type: 'text', text: segment }
      );
    }
  }
  return blocks;
}

/**
 * PS fork (#73): code point ranges [start, end) of `⟦…⟧` runs (at most 64
 * code points; pseudonymisation placeholders), in order.
 */
function placeholderRanges(chars: string[]): [number, number][] {
  const out: [number, number][] = [];
  let open = -1;
  for (let i = 0; i < chars.length; i++) {
    if (chars[i] === '⟦') open = i;
    else if (chars[i] === '⟧' && open >= 0) {
      if (i - open < 64) out.push([open, i + 1]);
      open = -1;
    }
  }
  return out;
}

/**
 * PS fork (#73): `i` moved out of any placeholder range it falls inside:
 * to the range's end when `toEnd`, else to its start.
 */
function snapOut(ranges: [number, number][], i: number, toEnd: boolean) {
  let lo = 0;
  let hi = ranges.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const [s, e] = ranges[mid];
    if (i <= s) hi = mid - 1;
    else if (i >= e) lo = mid + 1;
    else return toEnd ? e : s;
  }
  return i;
}

/** Messages usage, with the web search count when searches ran. */
export function messagesUsage(usage: any, webSearches: number) {
  const out: Record<string, any> = toMessagesUsage(
    normalizeResponsesUsage(usage)
  );
  if (webSearches > 0) {
    out.server_tool_use = { web_search_requests: webSearches };
  }
  return out;
}

export function transformResponsesToMessages(
  response: any,
  responseStatus: number,
  provider: string
): MessagesResponse | Record<string, any> {
  if (responseStatus !== 200 || response?.error) {
    return toMessagesError(response, responseStatus || 500, provider);
  }

  const content: ContentBlock[] = [];
  let hasToolUse = false;
  let webSearches = 0;
  for (const item of response?.output || []) {
    switch (item?.type) {
      case 'reasoning': {
        const block = reasoningBlock(item, provider);
        if (block) content.push(block as any);
        break;
      }
      case 'web_search_call': {
        const blocks = webSearchBlocks(item);
        if (blocks.length) webSearches++;
        content.push(...(blocks as any[]));
        break;
      }
      case 'message':
        for (const part of item.content || []) {
          const text =
            part?.type === 'output_text'
              ? part.text
              : part?.type === 'refusal'
                ? part.refusal
                : undefined;
          if (typeof text === 'string' && text) {
            content.push(
              ...(citedTextBlocks(
                text,
                part.type === 'output_text' ? part.annotations : undefined
              ) as any[])
            );
          }
        }
        break;
      case 'function_call':
        hasToolUse = true;
        content.push({
          type: 'tool_use',
          id: item.call_id || item.id || `toolu_${randomUUID()}`,
          name: item.name,
          input: parseToolArguments(item.arguments, item.name, provider),
        } as any);
        break;
    }
  }

  return {
    id: response?.id || `msg_${randomUUID()}`,
    type: 'message',
    role: 'assistant',
    content,
    model: response?.model,
    stop_reason: responsesStopReason(response, hasToolUse),
    stop_sequence: null,
    usage: messagesUsage(response?.usage, webSearches),
  } as MessagesResponse;
}
