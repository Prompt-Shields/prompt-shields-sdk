/**
 * PS fork (#73): web citations between Chat Completions and Anthropic
 * Messages, both ways, built on the Responses route's helpers
 * (responses/webSearchOutput.ts, messagesViaResponses/responseTransform.ts).
 *
 * - Chat Completions `message.annotations` (and stream `delta.annotations`)
 *   of type `url_citation` hold the span under `url_citation`
 *   (`{ type, url_citation: { start_index, end_index, url, title } }`); the
 *   Responses API puts the same fields on the annotation itself. These
 *   helpers convert between the two, so the Responses route's mapping to
 *   and from `web_search_result_location` citations applies unchanged.
 * - Google Search grounding (`groundingMetadata` on a choice) gives the
 *   same url_citations as on the Responses route (googleGroundingOutput).
 *
 * `start_index` / `end_index` count Unicode code points of the message
 * content, as on the Responses route. Only a citation's URL and title are
 * copied; Anthropic's `encrypted_index` never reaches a Chat Completions
 * client, and a Messages client gets an empty one.
 */

import {
  MAX_CITATIONS,
  UrlCitation,
  capCitedText,
  isWebUrl,
  anthropicBlockAnnotations,
  codePointLength,
  googleGroundingOutput,
} from './responses/webSearchOutput';

/** A Chat Completions `url_citation` annotation. */
export interface ChatUrlCitation {
  type: 'url_citation';
  url_citation: {
    start_index: number;
    end_index: number;
    url: string;
    title: string;
  };
}

/**
 * Chat Completions annotations as flat url_citations (the Responses shape).
 * Other annotation types and malformed entries are dropped. An annotation
 * already in the flat shape (some OpenAI-compatible providers) is kept.
 * Only http(s) URLs, at most MAX_CITATIONS (the answer is untrusted).
 */
export function flatUrlCitations(annotations: unknown): UrlCitation[] {
  const out: UrlCitation[] = [];
  if (!Array.isArray(annotations)) return out;
  for (const a of annotations) {
    if (out.length >= MAX_CITATIONS) break;
    if (a?.type !== 'url_citation') continue;
    const c =
      a.url_citation && typeof a.url_citation === 'object' ? a.url_citation : a;
    if (
      !isWebUrl(c.url) ||
      !Number.isInteger(c.start_index) ||
      !Number.isInteger(c.end_index)
    ) {
      continue;
    }
    out.push({
      type: 'url_citation',
      start_index: c.start_index,
      end_index: c.end_index,
      url: c.url,
      title: typeof c.title === 'string' ? capCitedText(c.title) : '',
    });
  }
  return out;
}

/** Flat url_citations as Chat Completions annotations. */
export function chatAnnotations(citations: UrlCitation[]): ChatUrlCitation[] {
  return citations.map((c) => ({
    type: 'url_citation',
    url_citation: {
      start_index: c.start_index,
      end_index: c.end_index,
      url: c.url,
      title: c.title,
    },
  }));
}

/**
 * The url_citations of a Chat Completions choice whose content is `text`:
 * the message's (or stream's) `annotations`, else Google Search grounding.
 */
export function choiceUrlCitations(
  annotations: unknown,
  groundingMetadata: unknown,
  text: string
): UrlCitation[] {
  const own = flatUrlCitations(annotations);
  if (own.length) return own;
  return googleGroundingOutput(groundingMetadata, text, false)
    .annotations.filter((a) => isWebUrl(a.url))
    .slice(0, MAX_CITATIONS);
}

/**
 * Chat Completions annotations for Anthropic content blocks: each text
 * block's web_search_result_location citations cover that block's span of
 * the joined text (the message `content`). Other citation types (document
 * citations) have no Chat Completions equivalent and are left out.
 */
export function anthropicChatAnnotations(blocks: unknown): ChatUrlCitation[] {
  const out: UrlCitation[] = [];
  if (!Array.isArray(blocks)) return [];
  let offset = 0;
  for (const block of blocks) {
    if (block?.type !== 'text' || typeof block.text !== 'string') continue;
    const end = offset + codePointLength(block.text);
    for (const a of anthropicBlockAnnotations(block.citations, offset, end)) {
      if (out.length >= MAX_CITATIONS) break;
      out.push(a);
    }
    offset = end;
  }
  return chatAnnotations(out);
}
