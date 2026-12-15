/**
 * PS fork (#350): reversible pseudonymisation, a port of the SDK's
 * packages/sdk/prompt_shields/pseudonymise.py.
 *
 * Each distinct PII value the detector finds (findEntitySpans: email,
 * phone, US SSN, card, IP address, IBAN, Nordic national ID) is replaced by
 * a typed placeholder such as `⟦EMAIL_1⟧`; `restore` puts the values back
 * into the answer. Placeholders are minted exactly as the SDK mints them
 * (same spans, same numbering, same walk order, same tool-argument JSON),
 * so a call pseudonymised by the SDK and one pseudonymised by the gateway
 * carry the same placeholders (schemas/pseudonymisation/vectors.v1.json).
 *
 * The mapping lives only in the Pseudonymisation object, for one request:
 * it is never logged, put on telemetry, cached or sent, `toJSON` /
 * `inspect` show counts only, and `clear()` drops it. No key material is
 * involved because nothing is ever persisted.
 *
 * Restoration only replaces placeholders this object minted. Placeholders
 * the model invents, ones already in the prompt, and look-alikes
 * (`[EMAIL_1]`) are left as they are. Case and spaces inside the brackets
 * are tolerated.
 *
 * Beyond the SDK: OpenAI Responses requests (`instructions`, `input` items,
 * function-call arguments and outputs) and responses (JSON and stream
 * events). The SDK does not pseudonymise Responses calls, so those have no
 * cross-language vectors.
 */
import { findEntitySpans } from '../router/pii';
import { PyJsonError, PyNumber, PyValue, pyDumps, pyLoads } from './pyjson';
import { withAllAnnotationStrings } from '../../utils/annotationText';
import {
  annotationSpan,
  CodePointCounter,
  codePoints,
  dropSpanAnnotations,
  moveAnnotations,
  movedAnnotation,
  OffsetMap,
} from '../../utils/annotationOffsets';

export const OPEN = '⟦'; // ⟦
export const CLOSE = '⟧'; // ⟧

// A placeholder, tolerating case and spaces inside the brackets. Linear:
// the lazy name cannot take digits, so each `⟦` is tried along one run of
// [A-Za-z_\s\d] at most (ReDoS-tested in core.test.ts).
const BODY = String.raw`\s*([A-Za-z][A-Za-z_]*?)_(\d{1,6})\s*`;
const TOKEN = new RegExp(OPEN + BODY + CLOSE, 'g');
// Inside JSON (tool-call arguments) the brackets may also be \u escapes.
const JSON_OPEN = String.raw`(?:${OPEN}|\\u27[eE]6)`;
const JSON_CLOSE = String.raw`(?:${CLOSE}|\\u27[eE]7)`;
const TOKEN_JSON = new RegExp(JSON_OPEN + BODY + JSON_CLOSE, 'g');
// What a placeholder looks like before its closing bracket has arrived.
const PARTIAL = new RegExp(
  String.raw`^(?:${OPEN}\s*(?:[A-Za-z][A-Za-z_]*\d*\s*)?)$`
);
const ESC_PREFIX = String.raw`\\(?:u(?:2(?:7(?:[eE])?)?)?)?`;
const PARTIAL_JSON = new RegExp(
  String.raw`^(?:${ESC_PREFIX}|${JSON_OPEN}\s*(?:[A-Za-z][A-Za-z_]*\d*\s*(?:${ESC_PREFIX})?)?)$`
);
// Longest tail a stream holds back while waiting for a closing bracket.
const MAX_PENDING = 40;
// Nesting deeper than this is not walked (a request body is not that deep).
const MAX_DEPTH = 64;
// PS fork (#73): bounds on moving url_citation offsets (restoreAnnotated).
const MAX_ANNOTATIONS = 256;
export const MAX_PLACEHOLDERS = 100_000;

/** Highest placeholder number: the restore pattern reads at most 6 digits. */
const MAX_NUMBER = 999_999;

type Json = any;
/**
 * Applied to one text. `edits` (PS fork #73), when given, receives the
 * code point ranges it replaced, so annotation offsets over the text can
 * follow (only `replace` fills it).
 */
type TextFn = (s: string, edits?: OffsetMap) => string;

const isObj = (v: unknown): v is Record<string, any> =>
  !!v && typeof v === 'object' && !Array.isArray(v);

/** Counts only, never values. */
export interface PseudonymisationStats {
  /** Distinct values replaced, per category. */
  entities: Record<string, number>;
  /** Placeholders put back. */
  restored: number;
  /** Placeholder-shaped tokens in the answer that were left as they are. */
  unknown: number;
}

/**
 * The request shapes the gateway pseudonymises. `completions` (legacy
 * /v1/completions) and `embeddings` (#350 follow-up) have no SDK
 * counterpart, so no cross-language vectors; embeddings answer with
 * vectors only, so nothing is restored.
 */
export type Surface =
  | 'chat'
  | 'messages'
  | 'responses'
  | 'completions'
  | 'embeddings';

/** The prompt fields of the completions and embeddings surfaces, in walk order. */
export const TEXT_INPUT_FIELDS: Partial<Record<Surface, string[]>> = {
  completions: ['prompt', 'suffix'],
  embeddings: ['input'],
};

export class Pseudonymisation {
  #byToken = new Map<string, string>();
  #byValue = new Map<string, string>();
  #counts: Record<string, number> = {};
  #next = new Map<string, number>();
  #reserved = new Set<string>();
  #restored = 0;
  #unknown = 0;
  #wanted?: Set<string>;

  /** `categories` limits which categories are replaced (default: all). */
  constructor(categories?: Iterable<string>) {
    this.#wanted = categories ? new Set(categories) : undefined;
  }

  // --- privacy guards ------------------------------------------------------

  toString(): string {
    return `<Pseudonymisation entities=${this.#byToken.size}>`;
  }

  toJSON(): { entities: number } {
    return { entities: this.#byToken.size };
  }

  [Symbol.for('nodejs.util.inspect.custom')](): string {
    return this.toString();
  }

  /** Drop the mapping. Later restores leave every placeholder as it is. */
  clear(): void {
    this.#byToken.clear();
    this.#byValue.clear();
  }

  /** True when at least one value was replaced (and not cleared). */
  get active(): boolean {
    return this.#byToken.size > 0;
  }

  stats(): PseudonymisationStats {
    return {
      entities: { ...this.#counts },
      restored: this.#restored,
      unknown: this.#unknown,
    };
  }

  // --- pseudonymising --------------------------------------------------------

  /** Placeholder-shaped text in `text` is never minted. */
  reserve = (text: string): string => {
    for (const m of text.matchAll(TOKEN_JSON))
      this.#reserved.add(`${m[1].toUpperCase()}_${parseInt(m[2], 10)}`);
    return text;
  };

  /**
   * Placeholder-shaped text in every string (keys included) of a JSON value,
   * at any depth, is never minted. The whole request body goes through this
   * first: fields sent as they are (tool definitions, response formats,
   * metadata) reach the model too, and an echo of a placeholder there must
   * never be restored to one of this request's values.
   */
  reserveAll(value: unknown): void {
    const stack: unknown[] = [value];
    while (stack.length) {
      const item = stack.pop();
      if (typeof item === 'string') this.reserve(item);
      else if (Array.isArray(item)) for (const v of item) stack.push(v);
      else if (isObj(item))
        for (const [k, v] of Object.entries(item)) stack.push(k, v);
    }
  }

  #token(value: string, category: string): string {
    const known = this.#byValue.get(value);
    if (known !== undefined) return known;
    const kind = category.toUpperCase();
    let n = this.#next.get(kind) ?? 1;
    while (this.#reserved.has(`${kind}_${n}`)) n++;
    // A longer number would never be restored: fail closed (the middleware
    // refuses the call).
    if (n > MAX_NUMBER)
      throw new RangeError(`too many ${kind} placeholders in one request`);
    this.#next.set(kind, n + 1);
    const token = `${OPEN}${kind}_${n}${CLOSE}`;
    this.#byValue.set(value, token);
    this.#byToken.set(`${kind}_${n}`, value);
    this.#counts[category] = (this.#counts[category] ?? 0) + 1;
    return token;
  }

  /** `text` with every detected value replaced by its placeholder. */
  replace = (text: string, edits?: OffsetMap): string => {
    let out = '';
    let last = 0;
    let cp = 0; // code points before `last` (only with `edits`)
    for (const { start, end, category } of findEntitySpans(text)) {
      if (this.#wanted && !this.#wanted.has(category)) continue;
      const token = this.#token(text.slice(start, end), category);
      if (edits) {
        cp += codePoints(text, last, start);
        const length = codePoints(text, start, end);
        edits.add(cp, cp + length, codePoints(token));
        cp += length;
      }
      out += text.slice(last, start) + token;
      last = end;
    }
    return last ? out + text.slice(last) : text;
  };

  /**
   * The SDK's Pseudonymisation(messages, system=, prediction=): `system`
   * first, then `messages`, then `prediction`, each a new value (the input
   * is not changed). Placeholder-shaped text anywhere in them (and in
   * signed thinking blocks, which are never changed) is reserved first.
   */
  pseudonymiseChat(
    messages: Json[] | undefined,
    system?: Json,
    prediction?: Json
  ): { messages: Json[]; system: Json; prediction: Json } {
    const list = Array.isArray(messages) ? messages : [];
    for (const m of list) {
      walkMessage(m, this.reserve);
      for (const signed of signedTexts(m)) this.reserve(signed);
    }
    walkContent(system, this.reserve);
    walkPrediction(prediction, this.reserve);
    // Every other string in them too (server tool results, citations, a
    // message `name` ...), as the SDK does.
    this.reserveAll([list, system, prediction]);
    return {
      system: walkContent(system, this.replace),
      messages: list.map((m) => walkMessage(m, this.replace)),
      prediction: walkPrediction(prediction, this.replace),
    };
  }

  /**
   * A request body for `surface`, pseudonymised (a new object; the input
   * is not changed). Chat Completions: `messages` and `prediction`.
   * Anthropic Messages: `system` and `messages`. Responses: `instructions`,
   * then `input`, then `prompt.variables`. Completions: `prompt`, then
   * `suffix`. Embeddings: `input` (strings, and the `text` of multimodal
   * inputs). Token-id prompts and inputs are kept as they are (see
   * `hasTokenInput`).
   * Placeholder-shaped text anywhere in the body is reserved first.
   */
  pseudonymiseBody(surface: Surface, body: Json): Json {
    if (!isObj(body)) return body;
    this.reserveAll(body);
    const textFields = TEXT_INPUT_FIELDS[surface];
    if (textFields) {
      for (const name of textFields) walkTextInput(body[name], this.reserve);
      const next: Json = { ...body };
      for (const name of textFields)
        if (body[name] !== undefined)
          next[name] = walkTextInput(body[name], this.replace);
      return next;
    }
    if (surface === 'responses') {
      walkResponsesRequest(body, this.reserve);
      return walkResponsesRequest(body, this.replace);
    }
    const anthropic = surface === 'messages';
    const out = this.pseudonymiseChat(
      body.messages,
      anthropic ? body.system : undefined,
      anthropic ? undefined : body.prediction
    );
    const next: Json = { ...body };
    if (Array.isArray(body.messages)) next.messages = out.messages;
    if (anthropic && body.system !== undefined) next.system = out.system;
    if (!anthropic && body.prediction !== undefined)
      next.prediction = out.prediction;
    return next;
  }

  // --- restoring -------------------------------------------------------------

  /**
   * `text` with this request's placeholders replaced by their values.
   * `jsonEscape` escapes each value for use inside a JSON string (tool-call
   * arguments) and also matches `⟦` escaped brackets.
   */
  restore(text: string, jsonEscape = false): string {
    if (!text || (!text.includes(OPEN) && !jsonEscape)) return text;
    return text.replace(
      jsonEscape ? TOKEN_JSON : TOKEN,
      (whole: string, kind: string, n: string) => {
        const value = this.#byToken.get(
          `${kind.toUpperCase()}_${parseInt(n, 10)}`
        );
        if (value === undefined) {
          this.#unknown++;
          return whole;
        }
        this.#restored++;
        return jsonEscape ? JSON.stringify(value).slice(1, -1) : value;
      }
    );
  }

  /** A restorer for one text stream fed in pieces. */
  streamRestorer(jsonEscape = false): StreamRestorer {
    return new StreamRestorer(this, jsonEscape);
  }

  /**
   * A whole (not streamed) response, restored in place and returned. Chat
   * Completions: each choice's `content`, `refusal` and tool-call
   * `arguments` (legacy completions: each choice's `text`). Anthropic Messages: `text` blocks and `tool_use` input.
   * Responses: output messages' text and refusal parts, function-call
   * arguments and custom tool input, and `output_text`. Thinking and
   * reasoning are left as they are.
   */
  restoreResponse(response: Json): Json {
    if (!isObj(response)) return response;
    if (Array.isArray(response.choices)) {
      for (const choice of response.choices) {
        // Legacy completions: the choice's text.
        if (isObj(choice) && typeof choice.text === 'string')
          choice.text = this.restore(choice.text);
        const message = isObj(choice) ? choice.message : undefined;
        if (!isObj(message)) continue;
        // PS fork (#73): url_citation offsets follow the restored content
        if (typeof message.content === 'string')
          message.content = this.restoreAnnotated(
            message.content,
            message.annotations
          );
        else this.restoreAnnotationTitles(message.annotations);
        if (typeof message.refusal === 'string')
          message.refusal = this.restore(message.refusal);
        const fns = (
          Array.isArray(message.tool_calls) ? message.tool_calls : []
        ).map((tc: Json) => (isObj(tc) ? tc.function : undefined));
        fns.push(message.function_call);
        for (const fn of fns)
          if (isObj(fn) && typeof fn.arguments === 'string')
            fn.arguments = this.restore(fn.arguments, true);
      }
      return response;
    }
    if (response.object === 'response' || Array.isArray(response.output)) {
      this.restoreResponsesObject(response);
      return response;
    }
    if (Array.isArray(response.content)) {
      for (const block of response.content) {
        if (!isObj(block)) continue;
        if (block.type === 'text' && typeof block.text === 'string') {
          block.text = this.restore(block.text);
          // PS fork (#73): cited text quotes the (pseudonymised) answer.
          if (Array.isArray(block.citations))
            block.citations.forEach((c: Json) => this.restoreCitation(c));
        } else if (block.type === 'tool_use' && isObj(block.input))
          block.input = jsonValue(block.input, (s) => this.restore(s));
      }
    }
    return response;
  }

  /**
   * PS fork (#73): `text` restored, and the annotations over it (code point
   * offsets: `url_citation` / `container_file_citation` `start_index` /
   * `end_index`, nested under `url_citation` on Chat Completions; the
   * `index` of `file_citation` / `file_path`) moved to match the restored
   * text, and their titles restored (URLs never). Each annotation moves on
   * its own; one with an offset inside a restored placeholder or out of
   * range is removed from `annotations`. One pass over the text, then a
   * binary search per offset (utils/annotationOffsets.ts). Above
   * MAX_ANNOTATIONS annotations or MAX_PLACEHOLDERS placeholders the text
   * is restored and, when that changed it, the annotations with offsets are
   * removed rather than left pointing at the wrong text.
   */
  restoreAnnotated(text: string, annotations: Json): string {
    if (!Array.isArray(annotations) || !annotations.length)
      return this.restore(text);
    this.restoreAnnotationTitles(annotations);
    let count = 0;
    for (const a of annotations) if (annotationSpan(a)) count++;
    if (!count || !text.includes(OPEN)) return this.restore(text);
    const edits = count > MAX_ANNOTATIONS ? null : new OffsetMap();
    const { out, tracked } = this.restoreTracked(
      text,
      edits,
      new CodePointCounter(),
      { left: MAX_PLACEHOLDERS }
    );
    if (!edits || !tracked) {
      if (out !== text) dropSpanAnnotations(annotations);
      return out;
    }
    moveAnnotations(annotations, edits, codePoints(text), 'drop');
    return out;
  }

  /**
   * PS fork (#73): `text` (one piece of a text fed in order: `counter`
   * counts the code points before it) restored, with each restored
   * placeholder recorded in `edits` (code points of the unrestored text).
   * `tracked` is false once the edits would pass `budget.left` (shared by
   * the texts of one response; the text is still fully restored, the edits
   * are then incomplete).
   */
  restoreTracked(
    text: string,
    edits: OffsetMap | null,
    counter: CodePointCounter,
    budget: { left: number }
  ): { out: string; tracked: boolean } {
    if (!text.includes(OPEN)) {
      counter.add(text);
      return { out: text, tracked: true };
    }
    let tracked = true;
    let out = '';
    let last = 0;
    for (const m of text.matchAll(new RegExp(TOKEN.source, 'g'))) {
      const at = m.index as number;
      const before = text.slice(last, at);
      counter.add(before);
      const start = counter.total;
      counter.add(m[0]);
      const value = this.restore(m[0]);
      if (value !== m[0] && edits && tracked) {
        if (budget.left <= 0) tracked = false;
        else {
          budget.left--;
          edits.add(start, counter.total, codePoints(value));
        }
      }
      out += before + value;
      last = at + m[0].length;
    }
    const tail = text.slice(last);
    counter.add(tail);
    return { out: out + tail, tracked };
  }

  /**
   * An Anthropic text citation's `cited_text` (PS fork #73: and titles),
   * restored in place.
   */
  restoreCitation(citation: Json): void {
    if (!isObj(citation)) return;
    for (const name of ['cited_text', 'title', 'document_title'])
      if (typeof citation[name] === 'string')
        citation[name] = this.restore(citation[name]);
  }

  /**
   * PS fork (#73): the titles of annotations (flat, or under
   * `url_citation`), restored in place. URLs are never touched.
   */
  restoreAnnotationTitles(annotations: Json): void {
    if (!Array.isArray(annotations)) return;
    for (const a of annotations) {
      if (!isObj(a)) continue;
      if (typeof a.title === 'string') a.title = this.restore(a.title);
      const nested = a.url_citation;
      if (isObj(nested) && typeof nested.title === 'string')
        nested.title = this.restore(nested.title);
    }
  }

  /** A Responses API `response` object, restored in place. */
  restoreResponsesObject(response: Json): void {
    if (!isObj(response)) return;
    if (Array.isArray(response.output))
      for (const item of response.output) this.restoreResponsesItem(item);
    if (typeof response.output_text === 'string')
      response.output_text = this.restore(response.output_text);
  }

  /** One Responses output item (or content part), restored in place. */
  restoreResponsesItem(item: Json): void {
    if (!isObj(item)) return;
    if (Array.isArray(item.content))
      for (const part of item.content) this.restoreResponsesItem(part);
    if (
      (item.type === 'output_text' || item.type === 'text') &&
      typeof item.text === 'string'
    )
      item.text = this.restoreAnnotated(item.text, item.annotations);
    if (item.type === 'refusal' && typeof item.refusal === 'string')
      item.refusal = this.restore(item.refusal);
    if (item.type === 'function_call' && typeof item.arguments === 'string')
      item.arguments = this.restore(item.arguments, true);
    if (item.type === 'custom_tool_call' && typeof item.input === 'string')
      item.input = this.restore(item.input);
  }
}

/**
 * Restores one text stream fed in pieces (one per content field). `feed`
 * returns what can be emitted now; a tail that could still become a
 * placeholder (up to 40 characters after `⟦`) is held back until it is
 * complete or clearly is not one. `flush` returns the rest at the end.
 */
export class StreamRestorer {
  #pending = '';
  // PS fork (#73): where restored placeholders went (see `track`)
  #edits?: OffsetMap | null;
  #counter?: CodePointCounter;
  #budget?: { left: number };
  constructor(
    private readonly owner: Pseudonymisation,
    private readonly json: boolean
  ) {}

  /**
   * PS fork (#73): record each restored placeholder, in code points of the
   * provider's text, so annotation offsets over this text can follow.
   * `budget` is shared by the stream's restorers; past it, `edits` is null.
   */
  track(budget: { left: number }): OffsetMap {
    this.#edits = new OffsetMap();
    this.#counter = new CodePointCounter();
    this.#budget = budget;
    return this.#edits;
  }

  /** The recorded edits; null once they are incomplete. */
  get edits(): OffsetMap | null | undefined {
    return this.#edits;
  }

  #restore(data: string): string {
    if (this.#edits === undefined || this.json)
      return this.owner.restore(data, this.json);
    const { out, tracked } = this.owner.restoreTracked(
      data,
      this.#edits,
      this.#counter as CodePointCounter,
      this.#budget as { left: number }
    );
    if (!tracked) this.#edits = null;
    return out;
  }

  get pending(): boolean {
    return this.#pending.length > 0;
  }

  feed(text: string | undefined | null): string {
    if (!text) return '';
    let data = this.#pending + text;
    this.#pending = '';
    const partial = this.json ? PARTIAL_JSON : PARTIAL;
    const starts = [data.lastIndexOf(OPEN)];
    if (this.json)
      starts.push(
        data.lastIndexOf('\\u27e6'),
        data.lastIndexOf('\\u27E6'),
        data.lastIndexOf('\\')
      );
    // The earliest start whose tail could still become a placeholder.
    const cuts = starts
      .filter((c) => c !== -1 && data.length - c <= MAX_PENDING)
      .sort((a, b) => a - b);
    for (const cut of cuts) {
      if (partial.test(data.slice(cut))) {
        this.#pending = data.slice(cut);
        data = data.slice(0, cut);
        break;
      }
    }
    return this.#restore(data);
  }

  flush(): string {
    const data = this.#pending;
    this.#pending = '';
    return this.#restore(data);
  }
}

// --- request walkers (the SDK's _walk_* functions) ---------------------------

/**
 * `text` applied to every string, keys included, in a JSON value. Integers
 * are scanned as their digits, as they appear on the wire; one that changes
 * becomes the replaced string. Floats and booleans are kept.
 */
export function jsonValue(value: Json, text: TextFn, depth = 0): Json {
  if (typeof value === 'string') return text(value);
  if (typeof value === 'number') {
    if (!Number.isInteger(value)) return value;
    const digits = BigInt(value).toString();
    const replaced = text(digits);
    return replaced === digits ? value : replaced;
  }
  if (depth >= MAX_DEPTH) return value;
  if (Array.isArray(value))
    return value.map((v) => jsonValue(v, text, depth + 1));
  if (isObj(value)) {
    const out: Record<string, Json> = {};
    for (const [k, v] of Object.entries(value))
      out[text(k)] = jsonValue(v, text, depth + 1);
    return out;
  }
  return value;
}

// jsonValue over the exact parse (pyjson.ts), for arguments strings.
function pyValue(value: PyValue, text: TextFn): PyValue {
  if (typeof value === 'string') return text(value);
  if (value instanceof PyNumber) {
    if (!value.isInt) return value;
    const digits = value.lexeme === '-0' ? '0' : value.lexeme;
    const replaced = text(digits);
    return replaced === digits ? value : replaced;
  }
  if (Array.isArray(value)) return value.map((v) => pyValue(v, text));
  if (value instanceof Map) {
    const out = new Map<string, PyValue>();
    for (const [k, v] of value) out.set(text(k), pyValue(v, text));
    return out;
  }
  return value;
}

/**
 * Tool-call arguments: JSON string values (and keys) when they parse,
 * re-serialised as the SDK's json.dumps does; else the raw text.
 */
export function walkArguments(args: string, text: TextFn): string {
  let parsed: PyValue;
  try {
    parsed = pyLoads(args);
  } catch (err) {
    if (err instanceof PyJsonError) return text(args);
    throw err;
  }
  return pyDumps(pyValue(parsed, text));
}

/**
 * `text` applied to message content: a string or a list of parts. Text and
 * refusal parts, Anthropic tool_result (string or part-list content),
 * tool_use (strings in input), document (text or content source, title,
 * context) and search_result (title, content) parts. Images, audio, files
 * and other parts are kept as they are.
 */
export function walkContent(content: Json, text: TextFn, depth = 0): Json {
  if (typeof content === 'string') return text(content);
  if (!Array.isArray(content) || depth >= MAX_DEPTH) return content;
  return content.map((part) => {
    if (!isObj(part)) return part;
    let p = part;
    if (typeof p.text === 'string')
      p = Array.isArray(p.annotations)
        ? { ...p, ...annotatedText(p.text, p.annotations, text, 'text') }
        : { ...p, text: text(p.text) };
    // PS fork (#73): every other string of a part's citations (URL, index,
    // any field; titles above, offsets kept)
    if (Array.isArray(p.annotations))
      p = { ...p, annotations: withAllAnnotationStrings(p.annotations, text) };
    if (p.type === 'refusal' && typeof p.refusal === 'string')
      p = { ...p, refusal: text(p.refusal) };
    // PS fork (#73): citations quote the answer (and name documents)
    if (Array.isArray(p.citations))
      p = { ...p, citations: p.citations.map((c: Json) => citation(c, text)) };
    if (
      (p.type === 'tool_result' || p.type === 'search_result') &&
      'content' in p
    )
      p = { ...p, content: walkContent(p.content, text, depth + 1) };
    if (p.type === 'document' || p.type === 'search_result')
      for (const name of ['title', 'context'])
        if (typeof p[name] === 'string') p = { ...p, [name]: text(p[name]) };
    if (p.type === 'document' && isObj(p.source))
      p = { ...p, source: walkDocumentSource(p.source, text, depth + 1) };
    if (p.type === 'tool_use' && isObj(p.input))
      p = { ...p, input: jsonValue(p.input, text) };
    return p;
  });
}

/**
 * PS fork (#73): a text and the `annotations` over it (Chat Completions
 * `message.annotations`, Responses `output_text` parts in history), as
 * `{ [key]: text, annotations }`: the text through `text`, each
 * annotation's offsets moved to the new text (dropped when its span was a
 * replaced value, or its offsets do not fit the text), and its title
 * through `text`. New objects; the input is not changed.
 */
function annotatedText(
  value: string,
  annotations: Json[],
  text: TextFn,
  key: string
): Json {
  const edits = new OffsetMap();
  const next = text(value, edits);
  const total = edits.size ? codePoints(value) : undefined;
  const out: Json[] = [];
  for (const a of annotations) {
    const moved = movedAnnotation(a, edits, total);
    if (moved !== null) out.push(annotationTitle(moved, text));
  }
  return { [key]: next, annotations: out };
}

/** PS fork (#73): an annotation's title (flat or under `url_citation`). */
function annotationTitle(a: Json, text: TextFn): Json {
  if (!isObj(a)) return a;
  let out = a;
  if (typeof out.title === 'string') out = { ...out, title: text(out.title) };
  const nested = out.url_citation;
  if (isObj(nested) && typeof nested.title === 'string')
    out = { ...out, url_citation: { ...nested, title: text(nested.title) } };
  return out;
}

/** PS fork (#73): a text block citation's quoted text and titles. */
function citation(c: Json, text: TextFn): Json {
  if (!isObj(c)) return c;
  let out = c;
  for (const name of ['cited_text', 'title', 'document_title'])
    if (typeof out[name] === 'string')
      out = { ...out, [name]: text(out[name]) };
  return out;
}

function walkDocumentSource(source: Json, text: TextFn, depth: number): Json {
  if (source.type === 'text' && typeof source.data === 'string')
    return { ...source, data: text(source.data) };
  if (source.type === 'content' && 'content' in source)
    return { ...source, content: walkContent(source.content, text, depth) };
  return source;
}

/** The text of Anthropic thinking / redacted_thinking blocks (read only). */
function* signedTexts(message: Json): Generator<string> {
  if (!isObj(message) || !Array.isArray(message.content)) return;
  for (const part of message.content) {
    if (!isObj(part)) continue;
    const value =
      part.type === 'thinking'
        ? part.thinking
        : part.type === 'redacted_thinking'
          ? part.data
          : undefined;
    if (typeof value === 'string') yield value;
  }
}

function walkPrediction(prediction: Json, text: TextFn): Json {
  if (isObj(prediction) && 'content' in prediction)
    return { ...prediction, content: walkContent(prediction.content, text) };
  return prediction;
}

/**
 * A copy of one chat message with `text` applied to its content, refusal
 * and assistant tool-call / legacy function_call arguments.
 */
export function walkMessage(message: Json, text: TextFn): Json {
  if (!isObj(message)) return message;
  const out: Json = { ...message };
  // PS fork (#73): Chat Completions annotations over the content.
  if (Array.isArray(out.annotations) && typeof out.content === 'string')
    Object.assign(
      out,
      annotatedText(out.content, out.annotations, text, 'content')
    );
  else {
    if ('content' in out) out.content = walkContent(out.content, text);
    if (Array.isArray(out.annotations))
      out.annotations = out.annotations.map((a: Json) =>
        annotationTitle(a, text)
      );
  }
  if (typeof out.refusal === 'string') out.refusal = text(out.refusal);
  const fc = out.function_call;
  if (isObj(fc) && typeof fc.arguments === 'string')
    out.function_call = { ...fc, arguments: walkArguments(fc.arguments, text) };
  if (Array.isArray(out.tool_calls))
    out.tool_calls = out.tool_calls.map((tc: Json) => {
      const fn = isObj(tc) ? tc.function : undefined;
      if (isObj(fn) && typeof fn.arguments === 'string')
        return {
          ...tc,
          function: { ...fn, arguments: walkArguments(fn.arguments, text) },
        };
      return tc;
    });
  // PS fork (#73): every other string of the citations in history (URL,
  // index, any field; titles above, offsets kept)
  if (Array.isArray(out.annotations))
    out.annotations = withAllAnnotationStrings(out.annotations, text);
  return out;
}

/**
 * A Responses API request with `text` applied: `instructions`, then
 * `input` (a string, or items: messages with string or part-list content,
 * function_call arguments, function_call_output and custom tool output,
 * custom_tool_call input), then reusable-prompt `prompt.variables`.
 */
export function walkResponsesRequest(body: Json, text: TextFn): Json {
  const out: Json = { ...body };
  if (typeof body.instructions === 'string')
    out.instructions = text(body.instructions);
  if (typeof body.input === 'string') out.input = text(body.input);
  else if (Array.isArray(body.input))
    out.input = body.input.map((item: Json) => {
      if (!isObj(item)) return item;
      let it = walkMessage(item, text);
      if (it.type === 'function_call' && typeof it.arguments === 'string')
        it = { ...it, arguments: walkArguments(it.arguments, text) };
      if (
        (it.type === 'function_call_output' ||
          it.type === 'custom_tool_call_output') &&
        'output' in it
      )
        it = { ...it, output: walkContent(it.output, text) };
      if (it.type === 'custom_tool_call' && typeof it.input === 'string')
        it = { ...it, input: text(it.input) };
      return it;
    });
  const vars = isObj(body.prompt) ? body.prompt.variables : undefined;
  if (isObj(vars)) {
    const replaced: Json = {};
    for (const [k, v] of Object.entries(vars))
      replaced[k] = typeof v === 'string' ? text(v) : walkContent([v], text)[0];
    out.prompt = { ...body.prompt, variables: replaced };
  }
  return out;
}

/**
 * A completions `prompt` / `suffix` or embeddings `input` with `text`
 * applied: a string, a list of strings, or (embeddings) multimodal inputs,
 * whose `text`, `image.text` and `video.text` are walked. Token ids
 * (numbers), images and videos are kept as they are.
 */
export function walkTextInput(value: Json, text: TextFn, depth = 0): Json {
  if (typeof value === 'string') return text(value);
  if (depth >= MAX_DEPTH) return value;
  if (Array.isArray(value))
    return value.map((v) => walkTextInput(v, text, depth + 1));
  if (!isObj(value)) return value;
  const out: Json = { ...value };
  if (typeof out.text === 'string') out.text = text(out.text);
  for (const name of ['image', 'video'])
    if (isObj(out[name]) && typeof out[name].text === 'string')
      out[name] = { ...out[name], text: text(out[name].text) };
  return out;
}

/**
 * True when a completions or embeddings request sends token ids (a number,
 * an array of numbers or of arrays of numbers) as its prompt or input: the
 * gateway cannot see the text those tokens spell, so it cannot replace it.
 */
export function hasTokenInput(surface: Surface, body: Json): boolean {
  const fields = TEXT_INPUT_FIELDS[surface];
  if (!fields || !isObj(body)) return false;
  const tokens = (v: Json, depth: number): boolean =>
    typeof v === 'number' ||
    (depth < 2 && Array.isArray(v) && v.some((x) => tokens(x, depth + 1)));
  return fields.some((name) => tokens(body[name], 0));
}

// --- content the pseudonymiser cannot see (#36) -------------------------------

// Part types whose content the provider reads from a file id, a URL or
// base64 data: the gateway never sees their text, so it can neither
// replace it nor reserve placeholder-shaped text in it.
const UNSEEN_PART_TYPES = new Set([
  'file', // Chat Completions: file_id or base64 file_data (PDFs ...)
  'input_file', // Responses: file_id, file_url or base64 file_data
  'input_audio', // Chat Completions / Responses: spoken text, base64
  'container_upload', // Anthropic: a file id for code execution
  'item_reference', // Responses: an input item stored at the provider
]);
// Anthropic document sources the walk reads (others are base64, url, file).
const SEEN_DOCUMENT_SOURCES = new Set(['text', 'content']);
// Document source types named in a refusal (any other is "unsupported":
// the caller's string is never echoed).
const NAMED_DOCUMENT_SOURCES = new Set(['base64', 'url', 'file']);
// Image parts: providers send one whose media type is not an image (a PDF
// as a data: URL, a gs:// URL, mime_type application/pdf ...) as a
// document, so only a part shown to be an image is sent.
const IMAGE_PART_TYPES = new Set(['image_url', 'input_image', 'image']);
// Case-insensitive by explicit ASCII classes (no /i), so the SDK's Python
// regexes match exactly the same strings.
const IMAGE_EXTENSION =
  /\.(?:[pP][nN][gG]|[jJ][pP][eE]?[gG]|[gG][iI][fF]|[wW][eE][bB][pP]|[bB][mM][pP]|[tT][iI][fF][fF]?|[hH][eE][iI][cC]|[hH][eE][iI][fF]|[aA][vV][iI][fF])$/;
const DATA_URL = /^[dD][aA][tT][aA]:/;
const HTTP_URL = /^[hH][tT][tT][pP][sS]?:\/\/[^/?#]*/;

// Raster image types every provider sends as an image. Any other image/*
// (image/pdf, image/txt ...) Bedrock sends as a document of that format.
const RASTER_TYPES = new Set(
  [
    'png',
    'jpeg',
    'jpg',
    'gif',
    'webp',
    'bmp',
    'tiff',
    'heic',
    'heif',
    'avif',
  ].map((t) => `image/${t}`)
);
// A-Z only, so the SDK's Python lowers exactly the same strings.
const asciiLower = (s: string) =>
  s.replace(/[A-Z]/g, (ch) => String.fromCharCode(ch.charCodeAt(0) + 32));

const isImageType = (mime: unknown): boolean =>
  typeof mime === 'string' && RASTER_TYPES.has(asciiLower(mime));

/**
 * True when `url` (with an optional declared media type) is shown to be an
 * image: a data: URL with a raster image type, or an http(s) URL whose
 * path ends in an image extension and that has no query or fragment
 * unless a raster type is declared (a provider could read the extension
 * from the query: `a.png?x=.pdf`). A declared type, when given, must be a
 * raster image type too. gs:// and other URLs, and URLs without an image
 * extension, are not. Kept identical to the SDK's `_url_is_image`.
 */
function urlIsImage(url: unknown, declared?: unknown): boolean {
  if (typeof url !== 'string') return false;
  if (declared != null && !isImageType(declared)) return false;
  if (DATA_URL.test(url)) return isImageType(url.slice(5).split(/[;,]/)[0]);
  const host = HTTP_URL.exec(url);
  if (!host) return false;
  const rest = url.slice(host[0].length);
  if (declared == null && /[?#]/.test(rest)) return false;
  return IMAGE_EXTENSION.test(rest.split(/[?#]/)[0]);
}

/** True when an image part is shown to be an image (see urlIsImage). */
function isImagePart(part: Record<string, any>): boolean {
  if (part.type === 'image_url') {
    const v = part.image_url;
    return isObj(v) ? urlIsImage(v.url, v.mime_type) : urlIsImage(v);
  }
  if (part.type === 'input_image')
    return part.file_id == null && urlIsImage(part.image_url);
  const source = part.source; // Anthropic image
  if (!isObj(source)) return false;
  if (source.type === 'base64') return isImageType(source.media_type);
  if (source.type === 'url') return urlIsImage(source.url, source.media_type);
  return false;
}

/**
 * The first part in `content` (a part list) whose text the gateway cannot
 * see, described for a refusal message, or undefined. Image parts count
 * only when they are not shown to be images (isImagePart); real images are
 * sent (a default the owner may change: docs/guides/pseudonymisation).
 * Nested tool_result / search_result content and `content` document
 * sources are checked too; nesting deeper than MAX_DEPTH counts as unseen.
 * Kept identical to the SDK's `_unseen_part` (refuse.v1.json).
 */
function unseenPart(content: Json, depth: number): string | undefined {
  if (!Array.isArray(content)) return undefined;
  if (depth >= MAX_DEPTH) return 'content nested more than 64 deep';
  for (const part of content) {
    if (!isObj(part)) continue;
    const type = part.type;
    if (typeof type === 'string' && UNSEEN_PART_TYPES.has(type))
      return `a part of type ${type}`;
    if (
      typeof type === 'string' &&
      IMAGE_PART_TYPES.has(type) &&
      !isImagePart(part)
    )
      return `a part of type ${type} not shown to be an image`;
    if (type === 'document') {
      const source = part.source;
      const kind = isObj(source) ? source.type : undefined;
      if (typeof kind !== 'string' || !SEEN_DOCUMENT_SOURCES.has(kind))
        return kind === undefined || kind === null
          ? 'a document with a missing source'
          : typeof kind === 'string' && NAMED_DOCUMENT_SOURCES.has(kind)
            ? `a document with a ${kind} source`
            : 'a document with an unsupported source';
      if (kind === 'content') {
        const found = unseenPart(source.content, depth + 1);
        if (found) return found;
      }
    }
    if (
      (type === 'tool_result' || type === 'search_result') &&
      'content' in part
    ) {
      const found = unseenPart(part.content, depth + 1);
      if (found) return found;
    }
  }
  return undefined;
}

/**
 * A provider-specific request field with prompt text the walk does not
 * read: Cohere RAG `documents` and Vertex AI `cached_content` /
 * `cachedContent` (content held by the provider). Checked on the body and
 * on each config override. Kept identical to the SDK's `_unwalked_field`.
 */
export function unwalkedField(o: Json): string | undefined {
  if (!isObj(o)) return undefined;
  if (o.documents != null) return 'a documents field';
  for (const name of ['cached_content', 'cachedContent'])
    if (o[name] != null) return `a ${name} field`;
  return undefined;
}

/**
 * The first piece of content in a request `body` that the gateway cannot
 * see (a file id, URL or base64 document, file or audio part, or an
 * assistant `audio` reference held by the provider), described for a
 * refusal message, or undefined. Chat and Messages: `messages[].content`,
 * `system` and `prediction.content`; Responses: `input` items, their
 * `content` and tool outputs, and `prompt.variables`. Completions and
 * embeddings carry text, token ids, images or videos only.
 */
export function unseenContent(
  surface: Surface,
  body: Json
): string | undefined {
  if (!isObj(body)) return undefined;
  const field = unwalkedField(body);
  if (field) return field;
  if (surface === 'chat' || surface === 'messages') {
    for (const field of [body.system, body.prediction?.content]) {
      const found = unseenPart(field, 0);
      if (found) return found;
    }
    if (!Array.isArray(body.messages)) return undefined;
    for (const m of body.messages) {
      if (!isObj(m)) continue;
      if (isObj(m.audio) && m.audio.id != null)
        return 'an assistant audio reference';
      const found = unseenPart(m.content, 0);
      if (found) return found;
    }
    return undefined;
  }
  if (surface === 'responses') {
    if (Array.isArray(body.input)) {
      // An item may itself be a part (input_file ...), or carry parts.
      const found = unseenPart(body.input, 0);
      if (found) return found;
      for (const item of body.input) {
        if (!isObj(item)) continue;
        for (const field of [item.content, item.output]) {
          const nested = unseenPart(field, 1);
          if (nested) return nested;
        }
      }
    }
    const vars = isObj(body.prompt) ? body.prompt.variables : undefined;
    if (isObj(vars)) return unseenPart(Object.values(vars), 0);
  }
  return undefined;
}
