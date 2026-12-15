/**
 * PS fork (#73): the strings of Chat Completions / Responses `annotations`
 * that can carry request text upstream: a citation's `title`, `url` and
 * `encrypted_index` (flat, or under `url_citation`). Input guardrails
 * (router/pii.ts) and pseudonymisation (psPseudonymise/core.ts) visit them,
 * so history annotations are scanned and pseudonymised like the content.
 * A changed URL or index no longer verifies (adapters/citationsExtended.ts),
 * so the citation is then dropped rather than sent.
 */

const FIELDS = ['title', 'url', 'encrypted_index'];
/** The fields besides `title` (psPseudonymise/core.ts does titles). */
export const LINK_FIELDS = ['url', 'encrypted_index'];
const MAX_ANNOTATIONS = 1024;

const isObj = (v: unknown): v is Record<string, any> =>
  !!v && typeof v === 'object' && !Array.isArray(v);

/** `fn` on each annotation string, in place; returns how many changed. */
export function mapAnnotationStrings(
  annotations: unknown,
  fn: (text: string) => string,
  fields: readonly string[] = FIELDS
): number {
  if (!Array.isArray(annotations)) return 0;
  let changed = 0;
  for (const a of annotations.slice(0, MAX_ANNOTATIONS)) {
    if (!isObj(a)) continue;
    for (const target of [a, a.url_citation]) {
      if (!isObj(target)) continue;
      for (const f of fields) {
        const v = target[f];
        if (typeof v !== 'string') continue;
        const next = fn(v);
        if (next !== v) {
          target[f] = next;
          changed++;
        }
      }
    }
  }
  return changed;
}

/** mapAnnotationStrings on a copy (the input is not changed). */
export function withAnnotationStrings(
  annotations: unknown,
  fn: (text: string) => string,
  fields: readonly string[] = FIELDS
): unknown {
  if (!Array.isArray(annotations)) return annotations;
  const copy = annotations.map((a) =>
    isObj(a)
      ? {
          ...a,
          ...(isObj(a.url_citation)
            ? { url_citation: { ...a.url_citation } }
            : {}),
        }
      : a
  );
  mapAnnotationStrings(copy, fn, fields);
  return copy;
}
