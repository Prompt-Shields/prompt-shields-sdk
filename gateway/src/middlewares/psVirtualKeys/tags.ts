/**
 * PS fork (#347): cost tags pinned on a virtual key.
 *
 * An admin can set `tags` on a virtual key (collector/virtual_keys.py,
 * validated with the X-PS-Tags rules). For every call made with the key,
 * psVirtualKeys rewrites X-PS-Tags before anything reads it (psBudget's
 * `tag:<key>` budgets, telemetry, and so the collector's usage events,
 * rollups and showback):
 *
 * - the key's tags come first and always win: a caller tag with the same
 *   key (after the usual trim and lower-casing) is dropped, so a caller can
 *   neither change nor remove a pinned tag;
 * - then the caller's own tags (parsed by ../psBudget/tags.ts exactly as
 *   the collector parses them), when the key allows them
 *   (`allow_caller_tags`, default true), up to MAX_TAGS in all and within
 *   the header length the collector accepts, so the key's tags are never
 *   pushed out;
 * - with `allow_caller_tags: false`, the caller's tags are dropped and only
 *   the key's are sent (none: the header is removed).
 *
 * A key without tags that allows caller tags leaves X-PS-Tags as it is.
 */
import { MAX_TAGS, MAX_TAGS_HEADER_LENGTH, parseTags } from '../psBudget/tags';

export interface TaggedVirtualKey {
  tags: Record<string, string> | null;
  allow_caller_tags: boolean;
}

/**
 * The key's `tags` from the collector: null when none, undefined when
 * malformed (not an object of tags that parseTags keeps unchanged), which
 * fails the resolution closed rather than dropping a pinned tag.
 */
export function parseVirtualKeyTags(
  raw: unknown
): Record<string, string> | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const entries = Object.entries(raw as Record<string, unknown>);
  if (!entries.length) return null;
  if (entries.length > MAX_TAGS) return undefined;
  const parsed = parseTags(raw) ?? {};
  for (const [k, v] of entries)
    if (typeof v !== 'string' || parsed[k] !== v) return undefined;
  return parsed;
}

const pair = (k: string, v: string) => `${k}=${v}`;

/**
 * The X-PS-Tags value to send for a call made with `key`, given the
 * caller's header (module doc); undefined: send none.
 */
export function virtualKeyTagsHeader(
  key: TaggedVirtualKey,
  callerHeader: string | null | undefined
): string | undefined {
  if (!key.tags && key.allow_caller_tags) return callerHeader ?? undefined;
  const out: string[] = [];
  const seen = new Set<string>();
  let length = -1;
  for (const [k, v] of Object.entries(key.tags ?? {})) {
    out.push(pair(k, v));
    seen.add(k);
    length += pair(k, v).length + 1;
  }
  if (key.allow_caller_tags) {
    const caller = parseTags(callerHeader ?? undefined) ?? {};
    for (const [k, v] of Object.entries(caller)) {
      if (out.length >= MAX_TAGS) break;
      if (seen.has(k)) continue;
      const next = length + pair(k, v).length + 1;
      if (next > MAX_TAGS_HEADER_LENGTH) continue;
      out.push(pair(k, v));
      seen.add(k);
      length = next;
    }
  }
  return out.length ? out.join(',') : undefined;
}
