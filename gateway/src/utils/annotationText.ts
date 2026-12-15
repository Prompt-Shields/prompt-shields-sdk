/**
 * PS fork (#73): the strings of Chat Completions / Responses `annotations`
 * and Anthropic text block `citations` on request messages, which targets
 * get as given. Input
 * guardrails (router/pii.ts) and pseudonymisation (psPseudonymise/core.ts,
 * message and content-part annotations) visit every string in them (title,
 * url, encrypted_index and any other field, every annotation), so history
 * annotations are scanned and pseudonymised like the content. A changed URL
 * or index no longer verifies (adapters/citationsExtended.ts), so the
 * citation is then dropped rather than sent.
 */

const MAX_DEPTH = 32;

/**
 * `fn` on every string anywhere in `annotations` (any field; keys are not
 * looked at), in place; returns how many changed. Objects nested deeper
 * than MAX_DEPTH are replaced with null, so nothing goes unscanned.
 * What input guardrails scan: annotations are forwarded as given to
 * OpenAI-compatible targets, so no field of one may go unscanned.
 */
export function mapAllAnnotationStrings(
  annotations: unknown,
  fn: (text: string) => string
): number {
  let changed = 0;
  const walk = (node: unknown, depth: number) => {
    if (!node || typeof node !== 'object') return;
    const isArray = Array.isArray(node);
    const keys: (string | number)[] = isArray
      ? (node as unknown[]).map((_, i) => i)
      : Object.keys(node as object);
    for (const k of keys) {
      const v = (node as any)[k];
      if (typeof v === 'string') {
        const next = fn(v);
        if (next !== v) {
          (node as any)[k] = next;
          changed++;
        }
      } else if (v && typeof v === 'object') {
        // nested deeper than anything a citation needs: dropped, not skipped
        if (depth >= MAX_DEPTH) {
          (node as any)[k] = null;
          changed++;
        } else walk(v, depth + 1);
      }
    }
  };
  if (Array.isArray(annotations)) walk(annotations, 0);
  return changed;
}

/** mapAllAnnotationStrings on a deep copy (the input is not changed). */
export function withAllAnnotationStrings(
  annotations: unknown,
  fn: (text: string) => string
): unknown {
  if (!Array.isArray(annotations)) return annotations;
  let copy: unknown[];
  try {
    copy = structuredClone(annotations);
  } catch {
    return [];
  }
  mapAllAnnotationStrings(copy, fn);
  return copy;
}

/**
 * Every string anywhere in `annotations`, read only (the input is not
 * changed): what requestText scans. An object nested deeper than
 * MAX_DEPTH is given whole, as JSON, so nothing goes unscanned.
 */
export function annotationStrings(annotations: unknown): string[] {
  const out: string[] = [];
  const walk = (node: unknown, depth: number) => {
    if (!node || typeof node !== 'object') return;
    for (const v of Array.isArray(node)
      ? node
      : Object.values(node as object)) {
      if (typeof v === 'string') out.push(v);
      else if (v && typeof v === 'object') {
        if (depth >= MAX_DEPTH) {
          try {
            out.push(JSON.stringify(v));
          } catch {
            out.push(String(v));
          }
        } else walk(v, depth + 1);
      }
    }
  };
  if (Array.isArray(annotations)) walk(annotations, 0);
  return out;
}
