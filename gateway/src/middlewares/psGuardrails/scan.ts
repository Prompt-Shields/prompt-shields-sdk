/**
 * PS fork (#349): applying guardrail rules to text.
 *
 * `prepareStage` picks the detectors a stage's rules need; `evaluate` runs
 * them and gives each finding the strictest matching rule it is not
 * exempt from (governingRule: `allow` exceptions, then deny > redact >
 * pseudonymise > log); `redact` replaces the redact hits with placeholders. The Tally
 * counts hits per rule and category for security events and telemetry,
 * never the matched text.
 */
import { piiPlaceholder } from '../router/pii';
import {
  ACTION_RANK,
  ActingAction,
  GuardrailRule,
  GuardrailStageName,
  levelsOf,
  PII_CONTEXT_CATEGORIES,
} from './config';
import { detect, DetectorSelection, Finding } from './detectors';
import {
  codePoints,
  editMap,
  moveAnnotations,
} from '../../utils/annotationOffsets';

export interface StageRules {
  stage: GuardrailStageName;
  rules: GuardrailRule[];
  sel: DetectorSelection;
}

export interface Hit extends Finding {
  rule: GuardrailRule;
  action: ActingAction;
}

export function prepareStage(
  stage: GuardrailStageName,
  rules: GuardrailRule[]
): StageRules | undefined {
  // Only exceptions: nothing can act, so nothing needs detecting.
  if (!rules.some((r) => r.action !== 'allow')) return undefined;
  const context = PII_CONTEXT_CATEGORIES as readonly string[];
  const sel: DetectorSelection = {
    pii: false,
    piiContext: false,
    secrets: false,
    injection: false,
  };
  for (const r of rules) {
    if (r.action === 'allow') continue;
    if (r.check === 'pii') {
      for (const c of r.categories)
        if (context.includes(c)) sel.piiContext = true;
        else sel.pii = true;
    } else sel[r.check] = true;
  }
  return { stage, rules, sel };
}

/**
 * The rule that governs a finding of `check` / `category` among `rules`
 * (already filtered to the stage and model), or undefined when none does.
 *
 * Precedence: an `allow` rule that matches exempts the finding from the
 * other rules of its own policy levels (GuardrailRule.levels; a rule that
 * came from several levels is exempt only where each of them allows it);
 * the strictest of the matching rules it is not exempt from wins (deny >
 * redact > pseudonymise > log). A finding every matching rule is exempt
 * from (or that only `allow` rules match) is let through and not reported.
 */
export function governingRule(
  rules: GuardrailRule[],
  check: string,
  category: string
): GuardrailRule | undefined {
  const matching = rules.filter(
    (r) => r.check === check && r.categories.has(category)
  );
  const allowed = new Set(
    matching.filter((r) => r.action === 'allow').flatMap(levelsOf)
  );
  let best: GuardrailRule | undefined;
  for (const r of matching)
    if (
      r.action !== 'allow' &&
      !levelsOf(r).every((l) => allowed.has(l)) &&
      (!best || ACTION_RANK[r.action] > ACTION_RANK[best.action])
    )
      best = r;
  return best;
}

/** Findings in `text` with the rule that governs each (none: dropped). */
export function evaluate(text: string, stage: StageRules): Hit[] {
  const hits: Hit[] = [];
  for (const f of detect(text, stage.sel)) {
    const best = governingRule(stage.rules, f.check, f.category);
    if (best)
      hits.push({ ...f, rule: best, action: best.action as ActingAction });
  }
  return hits;
}

/** Placeholder for a redacted finding: `[EMAIL]`, `[OPENAI_KEY]`, ... */
export const placeholder = (category: string) => piiPlaceholder(category);

/** The redact hits as sorted, disjoint spans (the first category kept). */
export function redactSpans(
  hits: Hit[]
): { start: number; end: number; category: string }[] {
  const spans = hits
    .filter((h) => h.action === 'redact' && h.start !== undefined)
    .map((h) => ({ start: h.start!, end: h.end!, category: h.category }))
    .sort((a, b) => a.start - b.start || b.end - a.end);
  const merged: typeof spans = [];
  for (const s of spans) {
    const last = merged[merged.length - 1];
    if (last && s.start < last.end) last.end = Math.max(last.end, s.end);
    else merged.push({ ...s });
  }
  return merged;
}

/** `text` with every redact hit replaced by its placeholder. */
export function redact(text: string, hits: Hit[]): string {
  const spans = redactSpans(hits);
  if (!spans.length) return text;
  let out = '';
  let pos = 0;
  for (const { start, end, category } of spans) {
    out += text.slice(pos, start) + placeholder(category);
    pos = end;
  }
  return out + text.slice(pos);
}

/**
 * PS fork (#73): the text keys whose string carries `annotations` beside
 * it (Chat Completions `message.content` / `delta.content`, Responses
 * `output_text` parts' `text`), so redacting it moves their offsets.
 */
export const annotatedTextKey = (
  parent: unknown,
  key: string
): parent is { annotations: unknown[] } =>
  !!parent &&
  typeof parent === 'object' &&
  Array.isArray((parent as any).annotations) &&
  // one text per annotations list: `text` when there is one, else `content`
  key === (typeof (parent as any).text === 'string' ? 'text' : 'content');

/**
 * `redact(text, hits)`, and (PS fork #73) the code point offsets of
 * `annotations` over `text` moved in place to match the redacted text:
 * a citation whose span was redacted away is dropped, one that starts or
 * ends inside a redaction is widened to the placeholder. One pass over the
 * text, then a binary search per offset.
 */
export function redactAnnotated(
  text: string,
  hits: Hit[],
  annotations: unknown
): string {
  const spans = redactSpans(hits);
  if (!spans.length) return text;
  if (Array.isArray(annotations) && annotations.length) {
    const { map, total } = editMap(
      text,
      spans.map((s) => ({
        start: s.start,
        end: s.end,
        length: codePoints(placeholder(s.category)),
      }))
    );
    moveAnnotations(annotations, map, total);
  }
  return redact(text, hits);
}

export interface TallyEntry {
  stage: GuardrailStageName;
  rule: GuardrailRule;
  category: string;
  action: ActingAction;
  count: number;
}

/** Hits per stage, rule and category; bounded by the rules' categories. */
export class Tally {
  readonly entries = new Map<string, TallyEntry>();
  denied?: TallyEntry;

  add(stage: GuardrailStageName, hit: Hit, n = 1): TallyEntry {
    const key = `${stage}|${hit.rule.key}|${hit.category}`;
    let e = this.entries.get(key);
    if (!e) {
      e = {
        stage,
        rule: hit.rule,
        category: hit.category,
        action: hit.action,
        count: 0,
      };
      this.entries.set(key, e);
    }
    e.count += n;
    if (hit.action === 'deny' && !this.denied) this.denied = e;
    return e;
  }

  /** PII categories found, sorted (for telemetry's detected_pii_types). */
  piiCategories(stage?: GuardrailStageName): string[] {
    const out = new Set<string>();
    for (const e of this.entries.values())
      if (e.rule.check === 'pii' && (!stage || e.stage === stage))
        out.add(e.category);
    return [...out].sort();
  }
}

// Response keys whose string values are model output: chat `content`,
// Anthropic / Gemini / Bedrock `text`, Responses `output_text`, tool-call
// `arguments` (and tool `input` objects), refusals and reasoning text.
// PS fork (#73): a citation's quoted text and titles repeat the answer or
// the cited page (Anthropic `citations` / `citations_delta`, url_citation).
const OUTPUT_TEXT_KEYS = new Set([
  'cited_text',
  'title',
  'document_title',
  'content',
  'text',
  'output_text',
  'arguments',
  'refusal',
  'reasoning_content',
  'thinking',
  'transcript',
  'partial_json',
]);
const OUTPUT_ARG_KEYS = new Set(['input', 'arguments', 'args']);
const OUTPUT_SKIP_KEYS = new Set([
  'b64_json',
  'data',
  'audio',
  'image_url',
  'url',
  'logprobs',
  'usage',
  'embedding',
  'signature',
]);

/**
 * Calls `visit(path, text, parent, key)` on every model-output string of a
 * response object (or SSE event), storing what it returns in place
 * (`parent[key]` is the string). `path` names
 * the string's position (`choices.0.delta.content`): an array element that
 * is an object with a numeric `index` (streamed choices and tool calls)
 * is named by that index rather than its position, so the deltas of one
 * choice share a path across SSE events.
 */
export function mapOutputText(
  node: unknown,
  visit: (path: string, text: string, parent: any, key: string) => string
): void {
  const walk = (
    n: unknown,
    path: string,
    key: string,
    all: boolean,
    depth: number
  ) => {
    if (depth > 32 || n == null || typeof n !== 'object') return;
    const isArray = Array.isArray(n);
    const entries: [string | number, unknown][] = isArray
      ? (n as unknown[]).map((v, i) => [i, v])
      : Object.entries(n as Record<string, unknown>);
    for (const [k, v] of entries) {
      const childKey = isArray ? key : (k as string);
      // `data` holds base64 when it is a string (audio, inline images) but
      // the items of a list response (stored completions, conversation
      // items) when it is an array or object.
      if (
        !isArray &&
        OUTPUT_SKIP_KEYS.has(childKey) &&
        !(childKey === 'data' && v && typeof v === 'object')
      )
        continue;
      const step =
        isArray &&
        v &&
        typeof v === 'object' &&
        typeof (v as any).index === 'number'
          ? (v as any).index
          : k;
      const p = path ? `${path}.${step}` : String(step);
      if (typeof v === 'string') {
        if (all || OUTPUT_TEXT_KEYS.has(childKey)) {
          const next = visit(p, v, n, childKey);
          if (next !== v) (n as any)[k] = next;
        }
      } else {
        const args =
          !isArray &&
          OUTPUT_ARG_KEYS.has(childKey) &&
          typeof v === 'object' &&
          !Array.isArray(v);
        walk(v, p, childKey, all || args, depth + 1);
      }
    }
  };
  walk(node, '', '', false, 0);
}
