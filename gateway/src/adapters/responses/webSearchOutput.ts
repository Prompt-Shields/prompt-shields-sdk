/**
 * PS fork (#73): web search results as Responses output, for targets reached
 * through the Responses adapter (requestFields.ts maps a `web_search` tool to
 * Anthropic's web_search server tool and to Google Search grounding).
 *
 * - Anthropic `server_tool_use` (name `web_search`) + `web_search_tool_result`
 *   blocks → `web_search_call` output items, in block order.
 * - Anthropic text block `citations` of type `web_search_result_location` →
 *   `url_citation` annotations covering that text block.
 * - Google `groundingMetadata` → one `web_search_call` per
 *   `webSearchQueries` entry (after the message and any function calls,
 *   in JSON as in the stream) and `url_citation`
 *   annotations from `groundingSupports` / `groundingChunks[].web`.
 *
 * Only a result's URL (and a citation's URL and title) are copied. Anthropic's
 * `encrypted_content` / `encrypted_index` and the cited text never reach the
 * response. Sources are listed only when the request's `include` asks for
 * `web_search_call.action.sources`, as with the Responses API.
 *
 * Annotation `start_index` / `end_index` count Unicode code points of the
 * output_text. Google segment offsets are UTF-8 byte offsets and are
 * converted; a segment whose offsets do not match its text is located by its
 * text, or skipped.
 */

import { randomUUID } from 'crypto';

export const WEB_SEARCH_SOURCES_INCLUDE = 'web_search_call.action.sources';

export interface UrlCitation {
  type: 'url_citation';
  start_index: number;
  end_index: number;
  url: string;
  title: string;
}

export type WebSearchCallStatus =
  | 'in_progress'
  | 'searching'
  | 'completed'
  | 'failed';

export interface WebSearchCallItem {
  id: string;
  type: 'web_search_call';
  status: WebSearchCallStatus;
  action: {
    type: 'search';
    query: string;
    sources?: { type: 'url'; url: string }[];
  };
}

/** Whether the request's `include` lists web search sources. */
export function wantsWebSearchSources(originalRequest?: any): boolean {
  const include = originalRequest?.include;
  return Array.isArray(include) && include.includes(WEB_SEARCH_SOURCES_INCLUDE);
}

export function newWebSearchCallId(): string {
  return `ws_${randomUUID().replace(/-/g, '')}`;
}

export function webSearchCallItem(
  id: string,
  status: WebSearchCallStatus,
  query: string,
  sources?: string[]
): WebSearchCallItem {
  return {
    id,
    type: 'web_search_call',
    status,
    action: {
      type: 'search',
      query,
      ...(sources
        ? { sources: sources.map((url) => ({ type: 'url', url })) }
        : {}),
    },
  };
}

/**
 * PS fork (#73): bounds on citations taken from a provider answer, which is
 * untrusted (a custom host, or text a prompt injection steered): at most
 * MAX_CITATIONS per message, cited text cut to MAX_CITED_TEXT UTF-16 units.
 */
export const MAX_CITATIONS = 256;
export const MAX_CITED_TEXT = 2048;

/**
 * PS fork (#73): an http(s) URL of at most MAX_URL characters, without
 * whitespace or control characters, that parses as a URL; citations to
 * anything else are dropped.
 */
export const MAX_URL = 2048;
export function isWebUrl(url: unknown): url is string {
  if (typeof url !== 'string' || url.length > MAX_URL) return false;
  if (!/^https?:\/\//i.test(url) || /[\s\u0000-\u001f\u007f]/.test(url))
    return false;
  try {
    const u = new URL(url);
    return u.protocol === 'http:' || u.protocol === 'https:';
  } catch {
    return false;
  }
}

/** PS fork (#73): `text` cut to MAX_CITED_TEXT, never inside a pair. */
export function capCitedText(text: string): string {
  if (text.length <= MAX_CITED_TEXT) return text;
  let end = MAX_CITED_TEXT;
  const c = text.charCodeAt(end - 1);
  if (c >= 0xd800 && c <= 0xdbff) end--;
  return text.slice(0, end);
}

/**
 * PS fork (#73): a text with sparse offsets, for citation spans counted in
 * code points (and Google grounding offsets counted in UTF-8 bytes). It
 * keeps the text, the code point count, and the UTF-16 index and UTF-8
 * byte offset of every CODE_POINT_STEP-th code point, so memory stays a
 * small fraction of the text; a lookup walks at most CODE_POINT_STEP code
 * points from the nearest checkpoint. Built incrementally (`append`) for a
 * stream.
 */
const CODE_POINT_STEP = 256;

export class CodePointIndex {
  text = '';
  /** Number of code points in `text`. */
  length = 0;
  /** UTF-16 index of code point k * CODE_POINT_STEP */
  #units: number[] = [0];
  /** UTF-8 byte offset of code point k * CODE_POINT_STEP */
  #bytes: number[] = [0];
  #byteLength = 0;
  #endsHigh = false;

  constructor(text = '') {
    if (text) this.append(text);
  }

  /** Checkpoints kept (for tests: about length / CODE_POINT_STEP). */
  get checkpoints(): number {
    return this.#units.length;
  }

  append(s: string): void {
    // Reads `s` only: reading `text` would flatten the growing string on
    // every append.
    const base = this.text.length;
    this.text += s;
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      const prevHigh = i > 0 ? isHigh(s.charCodeAt(i - 1)) : this.#endsHigh;
      // a low surrogate continues the code point before it (whose width
      // was counted as a lone surrogate's 3 bytes when split across chunks)
      if (c >= 0xdc00 && c <= 0xdfff && prevHigh) {
        if (i === 0) this.#byteLength += 1;
        continue;
      }
      if (this.length > 0 && this.length % CODE_POINT_STEP === 0) {
        this.#units.push(base + i);
        this.#bytes.push(this.#byteLength);
      }
      this.length++;
      this.#byteLength += utf8Width(s, i);
    }
    if (s.length) this.#endsHigh = isHigh(s.charCodeAt(s.length - 1));
  }

  /** UTF-16 index of code point `cp` (0..length), or -1 out of range. */
  unitAt(cp: number): number {
    if (!Number.isInteger(cp) || cp < 0 || cp > this.length) return -1;
    if (cp === this.length) return this.text.length;
    const k = Math.floor(cp / CODE_POINT_STEP);
    let u = this.#units[k];
    for (let n = k * CODE_POINT_STEP; n < cp; n++) u += unitWidth(this.text, u);
    return u;
  }

  /** `text` from code point `from` to code point `to` (clamped). */
  slice(from: number, to: number): string {
    const a = this.unitAt(Math.max(0, Math.min(from, this.length)));
    const b = this.unitAt(Math.max(0, Math.min(to, this.length)));
    return b > a ? this.text.slice(a, b) : '';
  }

  /** The code point starting at UTF-16 index `unit` (or the end), or -1. */
  cpAtUnit(unit: number): number {
    return this.#find(this.#units, unit, (u) => unitWidth(this.text, u), true);
  }

  /** The code point starting at UTF-8 byte offset `byte` (or the end), or -1. */
  cpAtByte(byte: number): number {
    return this.#find(this.#bytes, byte, (u) => utf8Width(this.text, u), false);
  }

  #find(
    marks: number[],
    target: number,
    width: (unit: number) => number,
    unitsAreTarget: boolean
  ): number {
    if (!Number.isInteger(target) || target < 0) return -1;
    // last checkpoint at or before target
    let lo = 0;
    let hi = marks.length - 1;
    let k = 0;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (marks[mid] <= target) {
        k = mid;
        lo = mid + 1;
      } else hi = mid - 1;
    }
    let cp = k * CODE_POINT_STEP;
    let u = this.#units[k];
    let pos = marks[k];
    while (pos < target && cp < this.length) {
      const w = width(u);
      pos += w;
      u += unitsAreTarget ? w : unitWidth(this.text, u);
      cp++;
    }
    return pos === target ? cp : -1;
  }
}

function isHigh(c: number): boolean {
  return c >= 0xd800 && c <= 0xdbff;
}

/** UTF-16 units of the code point at `i` of `s`. */
function unitWidth(s: string, i: number): number {
  const c = s.charCodeAt(i);
  if (c >= 0xd800 && c <= 0xdbff && i + 1 < s.length) {
    const d = s.charCodeAt(i + 1);
    if (d >= 0xdc00 && d <= 0xdfff) return 2;
  }
  return 1;
}

/** UTF-8 bytes of the code point at `i` of `s`. */
function utf8Width(s: string, i: number): number {
  const c = s.codePointAt(i)!;
  if (c < 0x80) return 1;
  if (c < 0x800) return 2;
  if (c < 0x10000) return 3;
  return 4;
}

/** Number of Unicode code points in `s` (low surrogates are not counted). */
export function codePointLength(s: string): number {
  let n = 0;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c < 0xdc00 || c > 0xdfff) n++;
  }
  return n;
}

// ── Anthropic ───────────────────────────────────────────────────────────────

/** The query of a web_search server_tool_use input (object or JSON text). */
export function anthropicSearchQuery(input: unknown): string {
  let value: any = input;
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch {
      return '';
    }
  }
  return typeof value?.query === 'string' ? value.query : '';
}

/**
 * Status and result URLs of a `web_search_tool_result` block's content: a
 * list of `web_search_result` entries, or an error object.
 */
export function anthropicSearchResult(content: unknown): {
  status: 'completed' | 'failed';
  urls: string[];
} {
  if (!Array.isArray(content)) return { status: 'failed', urls: [] };
  const urls: string[] = [];
  for (const r of content) {
    if (
      r?.type === 'web_search_result' &&
      typeof r.url === 'string' &&
      !urls.includes(r.url)
    ) {
      urls.push(r.url);
    }
  }
  return { status: 'completed', urls };
}

/**
 * A web_search_result_location citation as a url_citation (URL and title
 * only), or null for any other citation type.
 */
export function anthropicCitation(
  citation: any,
  start: number,
  end: number
): UrlCitation | null {
  if (
    citation?.type !== 'web_search_result_location' ||
    !isWebUrl(citation.url)
  ) {
    return null;
  }
  return {
    type: 'url_citation',
    start_index: start,
    end_index: end,
    url: citation.url,
    title: typeof citation.title === 'string' ? citation.title : '',
  };
}

/** url_citations for one text block's citations, one per distinct URL. */
export function anthropicBlockAnnotations(
  citations: unknown,
  start: number,
  end: number
): UrlCitation[] {
  const out: UrlCitation[] = [];
  if (!Array.isArray(citations) || end <= start) return out;
  const seen = new Set<string>();
  for (const c of citations) {
    if (out.length >= MAX_CITATIONS) break;
    const a = anthropicCitation(c, start, end);
    if (a && !seen.has(a.url)) {
      seen.add(a.url);
      out.push(a);
    }
  }
  return out;
}

export type AnthropicSegment =
  | { kind: 'text'; text: string; annotations: UrlCitation[] }
  | { kind: 'web_search_call'; item: WebSearchCallItem };

/** Whether Anthropic content blocks carry web search calls or citations. */
export function hasAnthropicWebSearch(blocks: unknown): boolean {
  return (
    Array.isArray(blocks) &&
    blocks.some(
      (b) =>
        (b?.type === 'server_tool_use' && b.name === 'web_search') ||
        b?.type === 'web_search_tool_result' ||
        (b?.type === 'text' &&
          Array.isArray(b.citations) &&
          b.citations.some(
            (c: any) => c?.type === 'web_search_result_location'
          ))
    )
  );
}

/**
 * Anthropic content blocks (a non-streamed message's `content_blocks`) as
 * text segments with annotations and web_search_call items, in block order.
 * Consecutive text blocks form one segment; a web search call starts a new
 * one, as the streamed output does.
 */
export function anthropicWebSearchSegments(
  blocks: any[],
  includeSources: boolean
): AnthropicSegment[] {
  const segments: AnthropicSegment[] = [];
  // a Map: tool ids come from the provider (a `__proto__` key must not
  // reach Object.prototype)
  const calls = new Map<unknown, WebSearchCallItem>();
  let text: Extract<AnthropicSegment, { kind: 'text' }> | null = null;
  let textLength = 0;
  for (const block of blocks) {
    if (block?.type === 'text' && typeof block.text === 'string') {
      if (!text) {
        text = { kind: 'text', text: '', annotations: [] };
        textLength = 0;
        segments.push(text);
      }
      const start = textLength;
      text.text += block.text;
      textLength += codePointLength(block.text);
      text.annotations.push(
        ...anthropicBlockAnnotations(block.citations, start, textLength)
      );
    } else if (
      block?.type === 'server_tool_use' &&
      block.name === 'web_search'
    ) {
      const item = webSearchCallItem(
        newWebSearchCallId(),
        // no result block (e.g. a paused turn): the search did not complete
        'failed',
        anthropicSearchQuery(block.input),
        includeSources ? [] : undefined
      );
      if (typeof block.id === 'string') calls.set(block.id, item);
      segments.push({ kind: 'web_search_call', item });
      text = null;
    } else if (block?.type === 'web_search_tool_result') {
      const item = calls.get(block.tool_use_id);
      if (!item) continue;
      const { status, urls } = anthropicSearchResult(block.content);
      item.status = status;
      if (includeSources) {
        item.action.sources = urls.map((url) => ({ type: 'url', url }));
      }
    }
  }
  return segments;
}

// ── Google ──────────────────────────────────────────────────────────────────

/**
 * PS fork (#73): text searches a grounding mapping may make when a
 * segment's offsets do not match (each scans the text), and the longest
 * segment text searched for.
 */
const MAX_SEGMENT_SEARCHES = 16;
const MAX_SEGMENT_TEXT = 4096;

/** A grounding segment's [start, end) code point range in `text`, or null. */
function segmentRange(
  idx: CodePointIndex,
  segment: any,
  searches: { left: number }
): [number, number] | null {
  if (!segment || typeof segment !== 'object') return null;
  const segText = typeof segment.text === 'string' ? segment.text : undefined;
  // proto3 JSON leaves out a zero startIndex
  const startByte = Number.isInteger(segment.startIndex)
    ? segment.startIndex
    : 0;
  if (Number.isInteger(segment.endIndex)) {
    const start = idx.cpAtByte(startByte);
    const end = start >= 0 ? idx.cpAtByte(segment.endIndex) : -1;
    if (start >= 0 && end > start) {
      if (segText === undefined) return [start, end];
      const from = idx.unitAt(start);
      if (
        idx.unitAt(end) - from === segText.length &&
        idx.text.startsWith(segText, from)
      )
        return [start, end];
    }
  }
  // Offsets relative to another part, or not matching: find the text
  // (bounded: each search scans the whole text)
  if (segText && segText.length <= MAX_SEGMENT_TEXT && searches.left > 0) {
    searches.left--;
    const at = idx.text.indexOf(segText);
    if (at >= 0) {
      const start = idx.cpAtUnit(at);
      const end = start >= 0 ? idx.cpAtUnit(at + segText.length) : -1;
      if (start >= 0 && end > start) return [start, end];
    }
  }
  return null;
}

/** PS fork (#73): entries taken from each grounding list (untrusted). */
const MAX_GROUNDING = 256;

/**
 * Grounding metadata from several stream chunks as one: queries and web
 * chunks deduplicated, support chunk indices renumbered to match.
 */
export function mergeGroundingMetadata(list: any[]): any {
  if (list.length === 1) return list[0];
  // PS fork (#73): Set / Map dedupe and MAX_GROUNDING bounds (untrusted)
  const queries = new Set<string>();
  const chunks: any[] = [];
  const chunkAt = new Map<string, number>();
  const supports: any[] = [];
  for (const g of list) {
    for (const q of Array.isArray(g?.webSearchQueries)
      ? g.webSearchQueries.slice(0, MAX_GROUNDING)
      : []) {
      if (typeof q === 'string' && queries.size < MAX_GROUNDING) queries.add(q);
    }
    const local: any[] = Array.isArray(g?.groundingChunks)
      ? g.groundingChunks.slice(0, MAX_GROUNDING)
      : [];
    const remap = local.map((c) => {
      const uri = c?.web?.uri;
      const at = typeof uri === 'string' ? chunkAt.get(uri) : undefined;
      if (at !== undefined) return at;
      if (chunks.length >= MAX_GROUNDING) return undefined;
      chunks.push(c);
      if (typeof uri === 'string') chunkAt.set(uri, chunks.length - 1);
      return chunks.length - 1;
    });
    for (const sp of Array.isArray(g?.groundingSupports)
      ? g.groundingSupports.slice(0, MAX_GROUNDING)
      : []) {
      if (supports.length >= MAX_GROUNDING) break;
      supports.push({
        ...sp,
        groundingChunkIndices: (Array.isArray(sp?.groundingChunkIndices)
          ? sp.groundingChunkIndices.slice(0, MAX_GROUNDING)
          : []
        ).map((i: unknown) =>
          // an index, not a key such as "length"
          Number.isInteger(i) ? remap[i as number] : undefined
        ),
      });
    }
  }
  return {
    webSearchQueries: [...queries],
    groundingChunks: chunks,
    groundingSupports: supports,
  };
}

/** Web search calls and annotations from Google grounding metadata. */
export function googleGroundingOutput(
  grounding: any,
  text: string,
  includeSources: boolean,
  /** PS fork (#73): an index of `text` the caller already keeps */
  index?: CodePointIndex
): { calls: WebSearchCallItem[]; annotations: UrlCitation[] } {
  if (!grounding || typeof grounding !== 'object') {
    return { calls: [], annotations: [] };
  }
  // PS fork (#73): bounded (untrusted), text offsets indexed once
  const chunks: any[] = Array.isArray(grounding.groundingChunks)
    ? grounding.groundingChunks.slice(0, MAX_GROUNDING)
    : [];
  const web = (i: unknown) => {
    const w = typeof i === 'number' ? chunks[i]?.web : undefined;
    return typeof w?.uri === 'string' ? w : undefined;
  };

  const annotations: UrlCitation[] = [];
  const supports: any[] = Array.isArray(grounding.groundingSupports)
    ? grounding.groundingSupports.slice(0, MAX_GROUNDING)
    : [];
  if (text && supports.length) {
    const idx = index && index.text === text ? index : new CodePointIndex(text);
    const searches = { left: MAX_SEGMENT_SEARCHES };
    for (const support of supports) {
      if (annotations.length >= MAX_CITATIONS) break;
      const range = segmentRange(idx, support?.segment, searches);
      if (!range) continue;
      const indices = Array.isArray(support.groundingChunkIndices)
        ? support.groundingChunkIndices.slice(0, MAX_GROUNDING)
        : [];
      const seen = new Set<string>();
      for (const i of indices) {
        const w = web(i);
        if (!w || seen.has(w.uri)) continue;
        seen.add(w.uri);
        annotations.push({
          type: 'url_citation',
          start_index: range[0],
          end_index: range[1],
          url: w.uri,
          title: typeof w.title === 'string' ? w.title : '',
        });
      }
    }
    annotations.sort((a, b) => a.start_index - b.start_index);
  }

  const urlSet = new Set<string>();
  for (let i = 0; i < chunks.length; i++) {
    const w = web(i);
    if (w) urlSet.add(w.uri);
  }
  const urls = [...urlSet];
  const queries: string[] = (
    Array.isArray(grounding.webSearchQueries)
      ? grounding.webSearchQueries.slice(0, MAX_GROUNDING)
      : []
  ).filter((q: unknown): q is string => typeof q === 'string');
  if (!queries.length && urls.length) queries.push('');
  // Sources are not reported per query: they go on the first call
  const calls = queries.map((q, i) =>
    webSearchCallItem(
      newWebSearchCallId(),
      'completed',
      q,
      includeSources ? (i === 0 ? urls : []) : undefined
    )
  );
  return { calls, annotations };
}
