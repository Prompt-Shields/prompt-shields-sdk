/**
 * PS fork (#73): opt-in citation mappings the default mapping
 * (chatCitations.ts) leaves out. Off unless the operator sets
 * `PS_CITATIONS_EXTENDED`: `true` turns them on for every call
 * (`x-ps-citations: default` turns them off for one call), `allow_header`
 * lets a call turn them on with `x-ps-citations: extended`, anything else
 * (or unset) keeps them off and ignores the header.
 *
 * - Perplexity `search_results` / `citations` (URL lists with `[n]` markers
 *   in the text) as Chat Completions `url_citation` annotations, each over
 *   the clause that ends at its marker. A Messages client then gets them as
 *   `web_search_result_location` citations through the default mapping.
 * - Anthropic text block citations for a Chat Completions client: web search
 *   citations carry a gateway-signed `encrypted_index` on the annotation
 *   (`url_citation.encrypted_index`, `ps1.<mac>.<index>`; needs
 *   `PS_CITATIONS_SECRET`), and document citations (`char_location`,
 *   `page_location`, `content_block_location`) of a document the request
 *   gave by URL cite that URL.
 * - History: an assistant message's `url_citation` annotations whose signed
 *   index verifies (same secret, same caller, same URL) go back to
 *   Anthropic as text block citations.
 * - Google Search grounding queries as Anthropic `server_tool_use` +
 *   `web_search_tool_result` blocks for a Messages client.
 *
 * Everything from a provider answer is untrusted and bounded as in the
 * default mapping: http(s) URLs only (citableUrl), at most MAX_CITATIONS
 * citations per message, titles and cited text cut to MAX_CITED_TEXT.
 */

import { createHash, createHmac, randomUUID, timingSafeEqual } from 'crypto';
import { Context } from 'hono';
import { env } from 'hono/adapter';
import { Options, SYSTEM_MESSAGE_ROLES } from '../types/requestBody';
import {
  MAX_CITATIONS,
  capCitedText,
  codePointLength,
  isWebUrl,
} from './responses/webSearchOutput';
import {
  citedTextBlocks,
  newCitationBudget,
} from './messagesViaResponses/responseTransform';
import { ChatUrlCitation } from './chatCitations';
import { findEntitySpans } from '../middlewares/router/pii';

// ── Mode ────────────────────────────────────────────────────────────────────

/** Request header: `extended` turns the mappings on, `default` off. */
export const CITATIONS_HEADER = 'x-ps-citations';
/** Gateway setting: `true`, `allow_header`, or off (default). */
export const CITATIONS_ENV = 'PS_CITATIONS_EXTENDED';
/** Gateway secret for signed encrypted indices (at least 32 characters). */
export const CITATIONS_SECRET_ENV = 'PS_CITATIONS_SECRET';

const ON = new Set(['extended', 'true', '1', 'yes', 'on']);
const OFF = new Set(['default', 'false', '0', 'no', 'off']);

const lower = (v: unknown) =>
  String(v ?? '')
    .trim()
    .toLowerCase();

/** The operator's setting: on for all calls, on by header, or off. */
export function citationsSetting(envValue: unknown): 'on' | 'header' | 'off' {
  const v = lower(envValue);
  if (v === 'true' || v === '1' || v === 'on') return 'on';
  if (v === 'allow_header') return 'header';
  return 'off';
}

/**
 * Whether a call gets the extended mappings. Off unless the operator turned
 * them on (`true`; a call may say `default`) or allowed the header
 * (`allow_header`; a call must say `extended`). Other header values are
 * ignored.
 */
export function extendedCitationsWanted(
  envValue: unknown,
  header: string | undefined | null
): boolean {
  const setting = citationsSetting(envValue);
  const h = lower(header);
  if (setting === 'on') return !OFF.has(h);
  if (setting === 'header') return ON.has(h);
  return false;
}

/** Whether this call gets the extended mappings. */
export function extendedCitationsFor(c: Context): boolean {
  try {
    return extendedCitationsWanted(
      env(c)?.[CITATIONS_ENV],
      c.req.header(CITATIONS_HEADER)
    );
  } catch {
    return false;
  }
}

/**
 * What the transforms of one extended call need: the signing key (absent:
 * no encrypted index leaves or comes back) and the caller it binds tags
 * to. Offsets under pseudonymisation are moved by psPseudonymise (history
 * before this transform, answers after it; utils/annotationOffsets.ts).
 */
export interface CitationCall {
  key?: Buffer;
  binding: string;
}

// Keyed by the call's provider options (request transforms) and gateway
// request body (response transforms). WeakMaps: a field on either could be
// set by the caller.
const callByOption = new WeakMap<object, CitationCall>();
const callByRequest = new WeakMap<object, CitationCall>();

/**
 * Who a tag is bound to: the virtual key, else the OIDC subject, else a
 * digest of the call's provider credential, provider and custom host and
 * the caller's `x-ps-team` / `x-ps-project` (unauthenticated, so they only
 * keep apart callers that share a credential and say who they are).
 */
function bindingOf(c: Context, option: Options): string {
  const get = (k: string): any => {
    try {
      return c.get(k as any);
    } catch {
      return undefined;
    }
  };
  const vk = get('psVirtualKey')?.virtualKey?.id;
  if (typeof vk === 'string' && vk) return `vk:${vk}`;
  const sub = get('psOidcIdentity')?.subjectHash;
  if (typeof sub === 'string' && sub) return `oidc:${sub}`;
  const o: any = option ?? {};
  const header = (name: string) => {
    try {
      return c.req.header(name) ?? '';
    } catch {
      return '';
    }
  };
  return (
    'cred:' +
    createHash('sha256')
      .update(
        JSON.stringify([
          o.provider ?? '',
          o.apiKey ?? '',
          o.customHost ?? '',
          o.awsAccessKeyId ?? '',
          o.awsRoleArn ?? '',
          o.vertexProjectId ?? '',
          o.resourceName ?? '',
          header('x-ps-team'),
          header('x-ps-project'),
        ])
      )
      .digest('hex')
  );
}

/** The signing key from PS_CITATIONS_SECRET (at least 32 characters). */
function signingKey(c: Context): Buffer | undefined {
  let secret = '';
  try {
    secret = String(env(c)?.[CITATIONS_SECRET_ENV] ?? '').trim();
  } catch {
    secret = '';
  }
  if (secret.length < 32) return undefined;
  return createHmac('sha256', secret).update('ps-citations-v1').digest();
}

/**
 * The provider options of a call with `psCitations` set from the gateway
 * setting and the request header, never from the caller's config (a value
 * there is removed). Unchanged (same object) when off and nothing to remove.
 */
export function withCitationsMode(c: Context, option: Options): Options {
  if (extendedCitationsFor(c)) {
    const out: Options = { ...option, psCitations: 'extended' };
    callByOption.set(out, {
      key: signingKey(c),
      binding: bindingOf(c, option),
    });
    return out;
  }
  if (!option || !('psCitations' in option)) return option;
  const { psCitations: _drop, ...rest } = option;
  return rest as Options;
}

/** The extended call of provider options, if any. */
export function citationCallOf(option: unknown): CitationCall | undefined {
  return option && typeof option === 'object'
    ? callByOption.get(option)
    : undefined;
}

/** Whether provider options ask for the extended mappings. */
export function extendedOption(option: unknown): boolean {
  return !!citationCallOf(option);
}

/** Marks a call's gateway request body when its options ask for it. */
export function markCitationsMode(request: unknown, option: unknown): void {
  const call = citationCallOf(option);
  if (call && request && typeof request === 'object')
    callByRequest.set(request, call);
}

/** The extended call of a response transform's gateway request, if any. */
export function citationCallOfRequest(
  request: unknown
): CitationCall | undefined {
  return request && typeof request === 'object'
    ? callByRequest.get(request)
    : undefined;
}

/** Whether a response transform's gateway request was marked. */
export function extendedRequest(request: unknown): boolean {
  return !!citationCallOfRequest(request);
}

/**
 * Removes `psCitations` / `ps_citations` from a parsed `x-portkey-config`
 * and its targets, in place (the mode is the operator's, never a config's).
 */
export function stripCitationsConfig(config: unknown, depth = 0): void {
  if (depth > 16 || !config || typeof config !== 'object') return;
  if (Array.isArray(config)) {
    for (const t of config) stripCitationsConfig(t, depth + 1);
    return;
  }
  const o = config as Record<string, unknown>;
  delete o.psCitations;
  delete o.ps_citations;
  if (Array.isArray(o.targets)) stripCitationsConfig(o.targets, depth + 1);
}

// ── Signed encrypted indices ────────────────────────────────────────────────

const TAG_PREFIX = 'ps1.';

function mac(key: Buffer, binding: string, url: string, index: string) {
  return createHmac('sha256', key)
    .update(`${binding}\u0000${url}\u0000${index}`)
    .digest('base64url');
}

/**
 * Anthropic's `encrypted_index` for `url` signed for this caller
 * (`ps1.<mac>.<index>`), or undefined without a signing key or for an
 * index that is not a base64 token of at most 4,096 characters.
 */
export function signedIndex(
  call: CitationCall | undefined,
  url: string,
  index: unknown
): string | undefined {
  const idx = validEncryptedIndex(index);
  if (!call?.key || !idx) return undefined;
  return `${TAG_PREFIX}${mac(call.key, call.binding, url, idx)}.${idx}`;
}

/**
 * The Anthropic index inside a signed one, when its signature verifies for
 * this caller and `url`; else undefined (unsigned, forged, another caller's
 * or another URL's indices never go upstream).
 */
export function verifiedIndex(
  call: CitationCall | undefined,
  url: string,
  tagged: unknown
): string | undefined {
  if (!call?.key || typeof tagged !== 'string') return undefined;
  if (tagged.length > 4096 + 64 || !tagged.startsWith(TAG_PREFIX))
    return undefined;
  const rest = tagged.slice(TAG_PREFIX.length);
  const dot = rest.indexOf('.');
  if (dot <= 0) return undefined;
  const given = rest.slice(0, dot);
  const idx = validEncryptedIndex(rest.slice(dot + 1));
  if (!idx) return undefined;
  const want = mac(call.key, call.binding, url, idx);
  const a = Buffer.from(given);
  const b = Buffer.from(want);
  return a.length === b.length && timingSafeEqual(a, b) ? idx : undefined;
}

// ── URLs ────────────────────────────────────────────────────────────────────

/**
 * A URL fit to cite, re-serialised: http(s) (isWebUrl: parsed, at most
 * 2,048 characters, no whitespace or control characters), no user info,
 * and no personal data detected in its decoded query or fragment (a
 * citation to such a URL is dropped). Undefined otherwise.
 */
export function citableUrl(url: unknown): string | undefined {
  if (!isWebUrl(url)) return undefined;
  let u: URL;
  try {
    u = new URL(url);
  } catch {
    return undefined;
  }
  if (u.username || u.password) return undefined;
  const tail = u.search + u.hash;
  if (tail) {
    let decoded = tail;
    try {
      decoded = decodeURIComponent(tail.replace(/\+/g, ' '));
    } catch {
      decoded = tail;
    }
    if (findEntitySpans(decoded).length) return undefined;
  }
  return u.href;
}

/** Whether any part of `url` (decoded) holds detected personal data. */
export function urlLooksPersonal(url: string): boolean {
  let decoded = url;
  try {
    decoded = decodeURIComponent(url.replace(/\+/g, ' '));
  } catch {
    decoded = url;
  }
  return findEntitySpans(decoded).length > 0;
}

/** `url` without its query and fragment (what history sends upstream). */
function upstreamUrl(url: string): string {
  const u = new URL(url);
  u.search = '';
  u.hash = '';
  return u.href;
}

// ── Perplexity ──────────────────────────────────────────────────────────────

const MARKER = /\[(\d{1,3})\]/g;

/** Perplexity's sources, in marker order: `search_results`, else `citations`. */
function perplexitySources(
  searchResults: unknown,
  citations: unknown
): { url: string; title: string }[] {
  const out: { url: string; title: string }[] = [];
  if (Array.isArray(searchResults) && searchResults.length) {
    for (const r of searchResults.slice(0, MAX_CITATIONS)) {
      out.push({
        url: typeof r?.url === 'string' ? r.url : '',
        title: typeof r?.title === 'string' ? capCitedText(r.title) : '',
      });
    }
  } else if (Array.isArray(citations)) {
    for (const u of citations.slice(0, MAX_CITATIONS)) {
      out.push({ url: typeof u === 'string' ? u : '', title: '' });
    }
  }
  return out;
}

const isSpace = (ch: string) => ch === ' ' || ch === '\t' || ch === '\r';

/**
 * Chat Completions annotations for Perplexity's `[n]` markers: marker n
 * cites source n (1-based) of `search_results` (else `citations`), over the
 * clause that ends at the marker (from the last sentence end, line break or
 * marker run before it). Markers in one run (`[1][2]`) cover the same
 * clause. Offsets count code points. One pass over the text.
 */
export function perplexityAnnotations(
  text: unknown,
  searchResults: unknown,
  citations: unknown
): ChatUrlCitation[] {
  const out: ChatUrlCitation[] = [];
  if (typeof text !== 'string' || !text) return out;
  const sources = perplexitySources(searchResults, citations);
  if (!sources.length) return out;
  let unit = 0; // UTF-16 index scanned up to
  let cp = 0; // code points before `unit`
  let clauseStart = 0; // code point where the current clause starts
  let pending = false; // a break was seen: the clause starts at the next word
  let runEnd = -1; // UTF-16 index where the last marker ended
  let runStart = 0; // clause start of the current marker run
  MARKER.lastIndex = 0;
  for (let m = MARKER.exec(text); m; m = MARKER.exec(text)) {
    const at = m.index;
    const sameRun = runEnd >= 0 && text.slice(runEnd, at).trim() === '';
    for (let i = unit; i < at; i++) {
      const ch = text[i];
      const c = ch.charCodeAt(0);
      if (c >= 0xdc00 && c <= 0xdfff) continue; // second half of a pair
      if (ch === '\n') {
        pending = true;
      } else if (!isSpace(ch)) {
        if (pending && !(runEnd >= 0 && /[,;:]/.test(ch))) {
          clauseStart = cp;
          pending = false;
        }
        if (
          (ch === '.' || ch === '!' || ch === '?') &&
          i + 1 < text.length &&
          /\s/.test(text[i + 1])
        ) {
          pending = true;
        }
      }
      cp++;
    }
    const markerStart = cp;
    const markerEnd = cp + m[0].length; // ASCII
    const start = sameRun ? runStart : pending ? markerStart : clauseStart;
    runStart = start;
    const n = Number(m[1]);
    const source = n >= 1 && n <= sources.length ? sources[n - 1] : undefined;
    const url = source ? citableUrl(source.url) : undefined;
    if (url) {
      out.push({
        type: 'url_citation',
        url_citation: {
          start_index: start,
          end_index: markerEnd,
          url,
          title: source?.title ?? '',
        },
      });
      if (out.length >= MAX_CITATIONS) break;
    }
    unit = at + m[0].length;
    cp = markerEnd;
    runEnd = unit;
    clauseStart = markerEnd;
    pending = true;
  }
  MARKER.lastIndex = 0;
  return out;
}

/** Stream state the Perplexity transform keeps for the extended mapping. */
export interface PerplexityCitationState {
  text: string;
  searchResults?: unknown[];
  citations?: unknown[];
}

/**
 * Records one Perplexity stream chunk (its content delta and the latest
 * source lists); returns the annotations over the whole text when the
 * chunk finishes the choice, else undefined.
 */
export function perplexityStreamAnnotations(
  state: PerplexityCitationState,
  chunk: any
): ChatUrlCitation[] | undefined {
  const delta = chunk?.choices?.[0]?.delta;
  if (typeof delta?.content === 'string') state.text += delta.content;
  if (Array.isArray(chunk?.search_results) && chunk.search_results.length)
    state.searchResults = chunk.search_results.slice(0, MAX_CITATIONS);
  if (Array.isArray(chunk?.citations) && chunk.citations.length)
    state.citations = chunk.citations.slice(0, MAX_CITATIONS);
  if (!chunk?.choices?.[0]?.finish_reason) return undefined;
  return perplexityAnnotations(
    state.text,
    state.searchResults,
    state.citations
  );
}

// ── Anthropic → Chat Completions ────────────────────────────────────────────

/**
 * An Anthropic `encrypted_index` worth keeping: a non-empty token of
 * base64 / base64url characters, at most 4096 long. Anything else is
 * dropped. (A client's index never goes upstream unless the gateway signed
 * it: see verifiedIndex.)
 */
export function validEncryptedIndex(value: unknown): string | undefined {
  return typeof value === 'string' && /^[A-Za-z0-9+/=_-]{1,4096}$/.test(value)
    ? value
    : undefined;
}

const DOCUMENT_CITATIONS = new Set([
  'char_location',
  'page_location',
  'content_block_location',
]);

/** A request document as Anthropic receives it: its URL, if it has one. */
type DocumentSource = { url?: string };

const documentCache = new WeakMap<object, DocumentSource[] | null>();

/**
 * The documents a Chat Completions request gives Anthropic, in the order
 * Anthropic numbers them (`document_index`, over all messages), mirroring
 * the Anthropic request transform (providers/anthropic/chatComplete.ts):
 * user `file` parts (`file_url` → a URL document, `file_data` → data) and
 * `image_url` data URLs of PDFs. Null when the numbering cannot be known
 * (a document block passed through in an assistant or tool message).
 */
export function requestDocumentSources(request: any): DocumentSource[] | null {
  if (!request || typeof request !== 'object') return null;
  if (documentCache.has(request)) return documentCache.get(request)!;
  let out: DocumentSource[] | null = [];
  const messages: any[] = Array.isArray(request.messages)
    ? request.messages
    : [];
  for (const msg of messages) {
    if (!msg || typeof msg !== 'object') continue;
    if (SYSTEM_MESSAGE_ROLES.includes(msg.role)) continue;
    if (msg.role === 'assistant' || msg.role === 'tool') {
      const items =
        msg.role === 'assistant'
          ? msg.content_blocks ?? msg.content
          : msg.content;
      if (
        Array.isArray(items) &&
        items.some((i: any) => i?.type === 'document')
      ) {
        out = null;
        break;
      }
      continue;
    }
    if (!Array.isArray(msg.content) || !msg.content.length) continue;
    for (const item of msg.content) {
      if (item?.type === 'file') {
        if (item.file?.file_url) out.push({ url: item.file.file_url });
        else if (item.file?.file_data) out.push({});
      } else if (
        item?.type === 'image_url' &&
        isPdfDataUrl(item.image_url?.url)
      ) {
        out.push({});
      }
    }
  }
  documentCache.set(request, out);
  return out;
}

/** An `image_url` the Anthropic transform sends as a base64 PDF document. */
function isPdfDataUrl(url: unknown): boolean {
  if (typeof url !== 'string' || !url.startsWith('data:')) return false;
  const parts = url.split(';');
  if (parts.length !== 2) return false;
  const data = parts[1].split(',')[1];
  const media = parts[0].split(':');
  return media.length === 2 && !!data && media[1] === 'application/pdf';
}

/**
 * Chat Completions annotations for one Anthropic text block's citations
 * over code points [start, end) of the content: web search citations with
 * their encrypted index, and document citations of a URL document as that
 * URL (title: the document title). One per URL, at most MAX_CITATIONS.
 */
export function extendedBlockAnnotations(
  citations: unknown,
  start: number,
  end: number,
  request: unknown
): ChatUrlCitation[] {
  const out: ChatUrlCitation[] = [];
  if (!Array.isArray(citations) || end <= start) return out;
  const seen = new Set<string>();
  const call = citationCallOfRequest(request);
  let docs: DocumentSource[] | null | undefined;
  for (const c of citations.slice(0, MAX_CITATIONS)) {
    if (out.length >= MAX_CITATIONS) break;
    let url: string | undefined;
    let title: unknown;
    let encrypted: string | undefined;
    if (c?.type === 'web_search_result_location') {
      url = citableUrl(c.url);
      title = c.title;
      // not signed when anything in the URL reads as personal data: it would
      // be pseudonymised on the way back and the citation dropped
      if (url && !urlLooksPersonal(url))
        encrypted = signedIndex(call, url, c.encrypted_index);
    } else if (
      DOCUMENT_CITATIONS.has(c?.type) &&
      Number.isInteger(c.document_index) &&
      c.document_index >= 0
    ) {
      docs ??= requestDocumentSources(request);
      url = citableUrl(docs?.[c.document_index]?.url);
      title = c.document_title;
    }
    if (!url || seen.has(url)) continue;
    seen.add(url);
    out.push({
      type: 'url_citation',
      url_citation: {
        start_index: start,
        end_index: end,
        url,
        title: typeof title === 'string' ? capCitedText(title) : '',
        ...(encrypted ? { encrypted_index: encrypted } : {}),
      },
    } as ChatUrlCitation);
  }
  return out;
}

/** extendedBlockAnnotations over every text block of an Anthropic answer. */
export function extendedChatAnnotations(
  blocks: unknown,
  request: unknown
): ChatUrlCitation[] {
  const out: ChatUrlCitation[] = [];
  if (!Array.isArray(blocks)) return out;
  let offset = 0;
  for (const block of blocks) {
    if (block?.type !== 'text' || typeof block.text !== 'string') continue;
    const end = offset + codePointLength(block.text);
    for (const a of extendedBlockAnnotations(
      block.citations,
      offset,
      end,
      request
    )) {
      if (out.length >= MAX_CITATIONS) break;
      out.push(a);
    }
    offset = end;
  }
  return out;
}

// ── History: Chat Completions → Anthropic ───────────────────────────────────

/**
 * An assistant message's text with `url_citation` annotations as Anthropic
 * text blocks with `web_search_result_location` citations, or null when no
 * annotation can go (Anthropic accepts a web search citation only with the
 * `encrypted_index` it issued, so annotations without one are left out).
 * The cited text is the annotated span of the message (Anthropic's own
 * cited text, an excerpt of the page, is not in a Chat Completions
 * message); titles are not sent. Bounded as an answer is.
 */
export function historyCitedBlocks(
  text: unknown,
  annotations: unknown,
  call: CitationCall | undefined
): Record<string, any>[] | null {
  if (typeof text !== 'string' || !text || !Array.isArray(annotations))
    return null;
  // no signing key: no index can be verified, nothing goes
  if (!call?.key) return null;
  const flat: {
    type: 'url_citation';
    start_index: number;
    end_index: number;
    url: string;
    title: string;
    encrypted_index: string;
  }[] = [];
  for (const a of annotations.slice(0, MAX_CITATIONS)) {
    if (a?.type !== 'url_citation') continue;
    const s =
      a.url_citation && typeof a.url_citation === 'object' ? a.url_citation : a;
    const url = citableUrl(s.url);
    const encrypted = url
      ? verifiedIndex(call, url, s.encrypted_index)
      : undefined;
    if (
      !url ||
      !encrypted ||
      !Number.isInteger(s.start_index) ||
      !Number.isInteger(s.end_index)
    )
      continue;
    flat.push({
      type: 'url_citation',
      start_index: s.start_index,
      end_index: s.end_index,
      url,
      title: '',
      encrypted_index: encrypted,
    });
  }
  if (!flat.length) return null;
  const blocks = citedTextBlocks(text, flat, newCitationBudget());
  let offset = 0;
  let cited = false;
  for (const block of blocks) {
    const from = offset;
    offset += codePointLength(block.text);
    if (!Array.isArray(block.citations)) continue;
    const kept: Record<string, any>[] = [];
    for (const c of block.citations) {
      const a = flat.find(
        (f) => f.url === c.url && f.start_index < offset && f.end_index > from
      );
      if (!a) continue;
      kept.push({
        ...c,
        url: upstreamUrl(a.url),
        title: null,
        encrypted_index: a.encrypted_index,
      });
    }
    if (kept.length) {
      block.citations = kept;
      cited = true;
    } else {
      delete block.citations;
    }
  }
  return cited ? blocks : null;
}

// ── Google grounding → Anthropic web search blocks ──────────────────────────

const MAX_QUERIES = 16;

/**
 * Google Search grounding as Anthropic web search blocks: one
 * `server_tool_use` (`web_search`, `input.query`) and one
 * `web_search_tool_result` per `webSearchQueries` entry (at most 16).
 * Google does not say which query found which page, so every web source
 * goes on the first result and the others list none. Results carry the
 * URL and title only (no encrypted content or page age).
 */
export function groundingSearchBlocks(grounding: any): Record<string, any>[] {
  if (!grounding || typeof grounding !== 'object') return [];
  const results: Record<string, any>[] = [];
  const seen = new Set<string>();
  const chunks: any[] = Array.isArray(grounding.groundingChunks)
    ? grounding.groundingChunks.slice(0, MAX_CITATIONS)
    : [];
  for (const chunk of chunks) {
    const w = chunk?.web;
    const url = citableUrl(w?.uri);
    if (!url || seen.has(url)) continue;
    seen.add(url);
    results.push({
      type: 'web_search_result',
      url,
      title:
        typeof w.title === 'string' && w.title ? capCitedText(w.title) : url,
      encrypted_content: '',
      page_age: null,
    });
  }
  const queries: string[] = (
    Array.isArray(grounding.webSearchQueries)
      ? grounding.webSearchQueries.slice(0, MAX_QUERIES)
      : []
  )
    .filter((q: unknown): q is string => typeof q === 'string')
    .map(capCitedText);
  if (!queries.length && results.length) queries.push('');
  const blocks: Record<string, any>[] = [];
  queries.forEach((query, i) => {
    const id = `srvtoolu_${randomUUID().replace(/-/g, '')}`;
    blocks.push(
      { type: 'server_tool_use', id, name: 'web_search', input: { query } },
      {
        type: 'web_search_tool_result',
        tool_use_id: id,
        content: i === 0 ? results : [],
      }
    );
  });
  return blocks;
}

/**
 * groundingSearchBlocks as Messages stream events, numbered from
 * `nextIndex()`: each block opened, its input sent as one
 * `input_json_delta`, and closed.
 */
export function groundingSearchEvents(
  grounding: any,
  nextIndex: () => number
): string[] {
  const events: string[] = [];
  const sse = (event: string, data: Record<string, unknown>) =>
    `event: ${event}\ndata: ${JSON.stringify({ type: event, ...data })}\n\n`;
  for (const block of groundingSearchBlocks(grounding)) {
    const index = nextIndex();
    if (block.type === 'server_tool_use') {
      events.push(
        sse('content_block_start', {
          index,
          content_block: { ...block, input: {} },
        }),
        sse('content_block_delta', {
          index,
          delta: {
            type: 'input_json_delta',
            partial_json: JSON.stringify(block.input),
          },
        })
      );
    } else {
      events.push(sse('content_block_start', { index, content_block: block }));
    }
    events.push(sse('content_block_stop', { index }));
  }
  return events;
}
