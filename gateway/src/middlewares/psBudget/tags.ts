/**
 * Cost tags for `tag:<key>` budgets (#347), read from X-PS-Tags exactly as
 * the collector stores them (collector/cost_attribution.py `parse_tags`)
 * and as the SDK reads `ps_metadata.tags`, so a tag budget counts the spend
 * the showback reports for that tag. Pinned for all three by
 * schemas/budget/vectors/tags.json.
 */

export const TAG_SCOPE_PREFIX = 'tag:';
export const MAX_TAGS = 20;
export const MAX_TAGS_HEADER_LENGTH = 4096;
const TAG_KEY_RE = /^[a-z0-9][a-z0-9_.:/-]{0,62}$/;
const TAG_VALUE_RE = /^[A-Za-z0-9_.:/@+ -]{1,128}$/;
const RESERVED_TAG_PREFIX = 'ps:';

/** The cost tag key of a valid `tag:<key>` scope, else undefined. */
export function tagScopeKey(scope: unknown): string | undefined {
  if (typeof scope !== 'string' || !scope.startsWith(TAG_SCOPE_PREFIX))
    return undefined;
  const key = scope.slice(TAG_SCOPE_PREFIX.length);
  if (!TAG_KEY_RE.test(key) || key.startsWith(RESERVED_TAG_PREFIX))
    return undefined;
  return key;
}

function pairs(value: unknown): Array<[unknown, unknown]> {
  let items: unknown = value;
  if (typeof items === 'string') {
    // The collector measures the header in code points.
    if ([...items].length > MAX_TAGS_HEADER_LENGTH) return [];
    items = items.split(',');
  }
  if (Array.isArray(items)) {
    const out: Array<[unknown, unknown]> = [];
    for (const item of items) {
      if (typeof item !== 'string') continue;
      const at = item.indexOf('=');
      if (at < 0) continue;
      out.push([item.slice(0, at), item.slice(at + 1)]);
    }
    return out;
  }
  if (items && typeof items === 'object') return Object.entries(items);
  return [];
}

/**
 * Valid cost tags as {key: value}: keys trimmed and lower-cased, values
 * trimmed; invalid pairs and `ps:` keys dropped one by one; a repeated key
 * keeps its first value; at most MAX_TAGS. Undefined when none is valid.
 */
export function parseTags(value: unknown): Record<string, string> | undefined {
  const tags: Record<string, string> = {};
  let n = 0;
  for (const [rawKey, rawValue] of pairs(value)) {
    if (typeof rawKey !== 'string' || typeof rawValue !== 'string') continue;
    const key = rawKey.trim().toLowerCase();
    const val = rawValue.trim();
    if (
      !TAG_KEY_RE.test(key) ||
      key.startsWith(RESERVED_TAG_PREFIX) ||
      !TAG_VALUE_RE.test(val) ||
      Object.prototype.hasOwnProperty.call(tags, key)
    )
      continue;
    tags[key] = val;
    if (++n === MAX_TAGS) break;
  }
  return n ? tags : undefined;
}
