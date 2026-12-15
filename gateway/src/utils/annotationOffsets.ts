/**
 * PS fork (#73): moving citation offsets after the text under them was
 * edited (an output guardrail redaction, a pseudonymised history message).
 *
 * Annotation offsets count Unicode code points of the text they annotate
 * (`url_citation` / `container_file_citation` `start_index` / `end_index`,
 * nested under `url_citation` on Chat Completions; `file_citation` /
 * `file_path` `index`). An OffsetMap records the edits made to that text,
 * in order, as code point ranges of the original and the code point length
 * of what replaced each; `move` maps an original offset by binary search,
 * so moving K annotations over E edits costs O(K log E) after the one pass
 * over the text that recorded the edits.
 *
 * A span that lies entirely inside one edited range (its text was removed)
 * is dropped. A span that starts or ends inside an edited range is widened
 * to the whole replacement (`inside` 'widen', redaction) or dropped
 * ('drop', restored placeholders), so it never points into the middle of
 * it. An
 * offset that is not a non-negative integer, or past the end of the text
 * when its length is known, is dropped as well, but only when there were
 * edits: an annotation over unedited text is never changed.
 */

const isHigh = (c: number) => c >= 0xd800 && c <= 0xdbff;
const isLow = (c: number) => c >= 0xdc00 && c <= 0xdfff;

/**
 * Code points in `s[from, to)`, as Array.from counts them: a low surrogate
 * right after a high one is part of its pair (not counted), a lone one
 * counts as one. Additive: counting [a, b) and [b, c) gives [a, c), also
 * when b splits a pair (the character before `from` is looked at).
 */
export function codePoints(s: string, from = 0, to = s.length): number {
  let n = 0;
  for (let i = from; i < to; i++) {
    const c = s.charCodeAt(i);
    if (!isLow(c) || i === 0 || !isHigh(s.charCodeAt(i - 1))) n++;
  }
  return n;
}

/**
 * Code points of a text fed in pieces (a pair may be split between two
 * pieces): `add` returns the code points the piece adds.
 */
export class CodePointCounter {
  #lastHigh = false;
  total = 0;
  add(piece: string): number {
    if (!piece) return 0;
    let n = codePoints(piece);
    // a leading low surrogate completing the previous piece's pair
    if (this.#lastHigh && isLow(piece.charCodeAt(0))) n--;
    this.#lastHigh = isHigh(piece.charCodeAt(piece.length - 1));
    this.total += n;
    return n;
  }
}

/** True when `s[i]` is the low half of a pair (cutting at i splits it). */
export const splitsPair = (s: string, i: number): boolean =>
  i > 0 &&
  i < s.length &&
  isLow(s.charCodeAt(i)) &&
  isHigh(s.charCodeAt(i - 1));

export class OffsetMap {
  readonly #starts: number[] = [];
  readonly #ends: number[] = [];
  /** New offset of each edit's start (its replacement begins there). */
  readonly #newStarts: number[] = [];
  /** Cumulative length change after edit i. */
  readonly #shift: number[] = [];

  /** Number of edits recorded. */
  get size(): number {
    return this.#starts.length;
  }

  /**
   * Records that the original code points [start, end) were replaced by
   * `length` code points. Edits must come in order and not overlap; one
   * that does not is refused (false), and the caller should treat the map
   * as unusable.
   */
  add(start: number, end: number, length: number): boolean {
    const n = this.#starts.length;
    const last = n ? this.#ends[n - 1] : 0;
    if (!(start >= last && end >= start && length >= 0)) return false;
    const before = n ? this.#shift[n - 1] : 0;
    this.#starts.push(start);
    this.#ends.push(end);
    this.#newStarts.push(start + before);
    this.#shift.push(before + length - (end - start));
    return true;
  }

  /** The last edit starting at or before `n` (-1: none). */
  #at(n: number): number {
    let lo = 0;
    let hi = this.#starts.length - 1;
    let k = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (this.#starts[mid] <= n) {
        k = mid;
        lo = mid + 1;
      } else hi = mid - 1;
    }
    return k;
  }

  /**
   * The edited offset of original offset `n`. Inside an edited range, the
   * start of its replacement (`side` 'start') or its end ('end').
   */
  move(n: number, side: 'start' | 'end'): number {
    const k = this.#at(n);
    if (k < 0) return n;
    if (n === this.#starts[k]) return this.#newStarts[k];
    if (n < this.#ends[k])
      return side === 'start'
        ? this.#newStarts[k]
        : this.#ends[k] + this.#shift[k];
    return n + this.#shift[k];
  }

  /** True when `n` is strictly inside an edited range. */
  inside(n: number): boolean {
    const k = this.#at(n);
    return k >= 0 && n > this.#starts[k] && n < this.#ends[k];
  }

  /** True when [a, b] lies within one edited range (its text is gone). */
  covers(a: number, b: number): boolean {
    const k = this.#at(a);
    return k >= 0 && a < this.#ends[k] && b <= this.#ends[k];
  }
}

type Json = any;
const isObj = (v: unknown): v is Record<string, any> =>
  !!v && typeof v === 'object' && !Array.isArray(v);
const isOffset = (v: unknown, total?: number): v is number =>
  Number.isInteger(v) &&
  (v as number) >= 0 &&
  (total === undefined || (v as number) <= total);

/**
 * The object holding an annotation's offsets: the annotation itself
 * (Responses, flat url_citation) or its `url_citation` (Chat Completions).
 */
export function annotationSpan(a: Json): Json {
  if (!isObj(a)) return undefined;
  if (isObj(a.url_citation)) return a.url_citation;
  return 'start_index' in a || 'end_index' in a || 'index' in a ? a : undefined;
}

/**
 * One annotation moved through `map`: a new object (the input is not
 * changed), or null when it must be dropped. Annotations without offsets
 * come back as they are.
 */
export function movedAnnotation(
  a: Json,
  map: OffsetMap,
  total?: number,
  inside: 'widen' | 'drop' = 'widen'
): Json | null {
  const span = annotationSpan(a);
  if (!span || !map.size) return a;
  const bad = (n: number) => inside === 'drop' && map.inside(n);
  const next: Json = { ...span };
  if ('start_index' in span || 'end_index' in span) {
    const from = span.start_index;
    const to = span.end_index;
    if (!isOffset(from, total) || !isOffset(to, total) || from > to)
      return null;
    if (map.covers(from, to) || bad(from) || bad(to)) return null;
    next.start_index = map.move(from, 'start');
    next.end_index = map.move(to, 'end');
  }
  if ('index' in span) {
    if (!isOffset(span.index, total) || bad(span.index)) return null;
    next.index = map.move(span.index, 'start');
  }
  return span === a ? next : { ...a, url_citation: next };
}

/**
 * `annotations` moved through `map` in place (dropped ones removed);
 * true when anything changed. Not an array, or no edits: unchanged.
 */
export function moveAnnotations(
  annotations: unknown,
  map: OffsetMap,
  total?: number,
  inside: 'widen' | 'drop' = 'widen'
): boolean {
  if (!Array.isArray(annotations) || !annotations.length || !map.size)
    return false;
  let changed = false;
  let w = 0;
  for (let r = 0; r < annotations.length; r++) {
    const a = annotations[r];
    const moved = movedAnnotation(a, map, total, inside);
    if (moved === null) {
      changed = true;
      continue;
    }
    if (moved !== a) changed = true;
    annotations[w++] = moved;
  }
  annotations.length = w;
  return changed;
}

/** `annotations` without the ones that carry offsets (in place). */
export function dropSpanAnnotations(annotations: unknown): boolean {
  if (!Array.isArray(annotations)) return false;
  const before = annotations.length;
  let w = 0;
  for (const a of annotations) if (!annotationSpan(a)) annotations[w++] = a;
  annotations.length = w;
  return w !== before;
}

/**
 * The OffsetMap of replacing the UTF-16 ranges `edits` (sorted, disjoint)
 * of `text` with strings of the given code point lengths, and the text's
 * length in code points. One pass over the text.
 */
export function editMap(
  text: string,
  edits: Iterable<{ start: number; end: number; length: number }>
): { map: OffsetMap; total: number } {
  const map = new OffsetMap();
  let pos = 0;
  let cp = 0;
  for (const e of edits) {
    if (e.start < pos || e.end < e.start || e.end > text.length) break;
    cp += codePoints(text, pos, e.start);
    const len = codePoints(text, e.start, e.end);
    map.add(cp, cp + len, e.length);
    cp += len;
    pos = e.end;
  }
  return { map, total: cp + codePoints(text, pos) };
}
