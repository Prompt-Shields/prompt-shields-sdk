/**
 * The gateway port of the SDK's opt-in PII detector (#351).
 *
 * Parity: schemas/pii-extended/vectors.v1.json is generated from the SDK
 * (benchmarks/pii/gen_extended_vectors.py) and checked by the SDK too
 * (packages/sdk/tests/test_pii_extended_vectors.py).
 * Recall gate: the same opt-in thresholds as the SDK
 * (benchmarks/pii/thresholds.json, `opt_in`).
 *
 * PS_PII_BENCH_REPORT=1 npx jest piiExtended prints recall, precision and
 * latency.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  detectPiiCategoriesExtended,
  GIVEN_NAMES,
  LOWER_TITLES,
  NAME_CUES,
  NAME_LABELS,
  NOT_SURNAMES,
  PARTICLES,
  SIGN_OFFS,
  SIGN_OFFS_STRICT,
  STREET_WORDS_AFTER,
  STREET_WORDS_BEFORE,
  TITLES,
  VOCABULARY,
} from './piiExtended';
import { detectPiiCategories } from './pii';

const ROOT = path.resolve(__dirname, '../../../..');
const BENCH = path.join(ROOT, 'benchmarks/pii');
const VECTORS = JSON.parse(
  fs.readFileSync(
    path.join(ROOT, 'schemas/pii-extended/vectors.v1.json'),
    'utf8'
  )
);

interface Example {
  id: string;
  locale: string;
  text: string;
  labels: string[];
}

const load = (name: string): Example[] =>
  fs
    .readFileSync(path.join(BENCH, name), 'utf8')
    .split('\n')
    .filter((l) => l.trim())
    .map((l) => JSON.parse(l));

const DATASETS: Record<string, Example[]> = {
  'dataset.v1.jsonl': load('dataset.v1.jsonl'),
  'dataset.optin.v1.jsonl': load('dataset.optin.v1.jsonl'),
  'dataset.optin.v2.jsonl': load('dataset.optin.v2.jsonl'),
};
const THRESHOLDS = JSON.parse(
  fs.readFileSync(path.join(BENCH, 'thresholds.json'), 'utf8')
);
const OPTIN_CATEGORIES = [
  'financial_data',
  'health_data',
  'person_name',
  'postal_address',
];
const sorted = (s: Iterable<string>) => [...s].sort();

describe('opt-in PII detector: parity with the SDK', () => {
  test('word lists match the SDK word for word', () => {
    const lex = VECTORS.lexicon;
    expect(sorted(GIVEN_NAMES)).toEqual(lex.given_names);
    expect(sorted(PARTICLES)).toEqual(lex.particles);
    expect(sorted(NOT_SURNAMES)).toEqual(lex.not_surnames);
    expect(sorted(TITLES)).toEqual(lex.titles);
    expect(NAME_CUES).toEqual(lex.name_cues);
    expect(sorted(NAME_LABELS)).toEqual(lex.name_labels);
    expect(sorted(LOWER_TITLES)).toEqual(lex.lower_titles);
    expect(sorted(SIGN_OFFS)).toEqual(lex.sign_offs);
    expect(sorted(SIGN_OFFS_STRICT)).toEqual(lex.sign_offs_strict);
    expect(sorted(STREET_WORDS_AFTER)).toEqual(lex.street_words_after);
    expect(sorted(STREET_WORDS_BEFORE)).toEqual(lex.street_words_before);
    expect(Object.keys(VOCABULARY).sort()).toEqual(Object.keys(lex.vocabulary));
    for (const [cat, v] of Object.entries(VOCABULARY)) {
      expect({
        acronyms: sorted(v.acronyms),
        phrases: sorted(v.phrases),
        stems: sorted(v.stems),
      }).toEqual(lex.vocabulary[cat]);
    }
  });

  const CASES: [string, any][] = VECTORS.cases.map((c: any) => [c.name, c]);
  test.each(CASES)('case %s', (_name, c) => {
    expect(detectPiiCategoriesExtended(c.text, c.options)).toEqual(c.expected);
  });

  test.each(Object.keys(DATASETS))(
    'same output as the SDK on every example of %s',
    (name) => {
      const expected = VECTORS.datasets[name];
      const records = DATASETS[name];
      expect(Object.keys(expected).length).toBe(records.length);
      const diff = records
        .filter(
          (r) =>
            JSON.stringify(detectPiiCategoriesExtended(r.text)) !==
            JSON.stringify(expected[r.id])
        )
        .map((r) => r.id);
      expect(diff).toEqual([]);
    }
  );
});

describe('opt-in PII detector: behaviour', () => {
  test('default detector unchanged; empty input', () => {
    const text = 'Ring Lars Andersson, Storgatan 12.';
    expect(detectPiiCategories(text)).toEqual([]);
    expect(detectPiiCategoriesExtended(text)).toEqual([
      'person_name',
      'postal_address',
    ]);
    expect(detectPiiCategoriesExtended('')).toEqual([]);
    expect(detectPiiCategoriesExtended(undefined)).toEqual([]);
    expect(detectPiiCategoriesExtended(null)).toEqual([]);
  });

  test('a superset of the default categories', () => {
    for (const r of DATASETS['dataset.v1.jsonl']) {
      const ext = new Set(detectPiiCategoriesExtended(r.text));
      for (const c of detectPiiCategories(r.text))
        expect(ext.has(c)).toBe(true);
    }
  });
});

// --- recall gate and measurements -------------------------------------------

interface Counts {
  tp: number;
  fp: number;
  fn: number;
}

function score(records: Example[], only?: string[]): Record<string, Counts> {
  const counts: Record<string, Counts> = {};
  const bump = (key: string, field: keyof Counts) => {
    counts[key] ??= { tp: 0, fp: 0, fn: 0 };
    counts[key][field]++;
  };
  for (const rec of records) {
    let expected = new Set(rec.labels);
    let predicted = new Set(detectPiiCategoriesExtended(rec.text));
    if (only) {
      expected = new Set([...expected].filter((c) => only.includes(c)));
      predicted = new Set([...predicted].filter((c) => only.includes(c)));
    }
    for (const cat of new Set([...expected, ...predicted])) {
      const field: keyof Counts =
        expected.has(cat) && predicted.has(cat)
          ? 'tp'
          : predicted.has(cat)
            ? 'fp'
            : 'fn';
      bump(cat, field);
      bump(`${cat}@${rec.locale}`, field);
    }
  }
  return counts;
}

const recall = (c?: Counts) =>
  c && c.tp + c.fn > 0 ? c.tp / (c.tp + c.fn) : null;
const precision = (c?: Counts) =>
  c && c.tp + c.fp > 0 ? c.tp / (c.tp + c.fp) : null;

function gate(
  counts: Record<string, Counts>,
  minRecall: Record<string, number>
): string[] {
  return Object.entries(minRecall)
    .filter(([key]) => !key.startsWith('_'))
    .filter(([key, min]) => {
      const r = recall(counts[key]);
      return r === null || r + 1e-9 < min;
    })
    .map(([key, min]) => `${key}: recall ${recall(counts[key])} < ${min}`);
}

function report(title: string, counts: Record<string, Counts>): string {
  const rows = Object.keys(counts)
    .filter((k) => !k.includes('@'))
    .sort()
    .map((k) => {
      const c = counts[k];
      return `| ${k} | ${c.tp + c.fn} | ${c.tp} | ${c.fp} | ${c.fn} | ${precision(c)?.toFixed(3) ?? '-'} | ${recall(c)?.toFixed(3) ?? '-'} |`;
    });
  return [
    `### ${title}`,
    '| category | support | TP | FP | FN | precision | recall |',
    '|---|---:|---:|---:|---:|---:|---:|',
    ...rows,
  ].join('\n');
}

describe('opt-in PII detector: recall gate (benchmarks/pii)', () => {
  const v1 = score(DATASETS['dataset.v1.jsonl']);
  const holdout = score(DATASETS['dataset.optin.v1.jsonl'], OPTIN_CATEGORIES);
  const holdout2 = score(DATASETS['dataset.optin.v2.jsonl'], [
    'person_name',
    'postal_address',
  ]);

  if (process.env.PS_PII_BENCH_REPORT) {
    // eslint-disable-next-line no-console
    console.log(
      report('gateway opt-in, dataset.v1', v1) +
        '\n\n' +
        report('gateway opt-in, held-out dataset.optin.v1', holdout) +
        '\n\n' +
        report('gateway opt-in, held-out dataset.optin.v2', holdout2)
    );
  }

  test('dataset.v1: default gate and opt-in gate', () => {
    expect(gate(v1, THRESHOLDS.min_recall)).toEqual([]);
    expect(gate(v1, THRESHOLDS.opt_in.min_recall)).toEqual([]);
  });

  test('held-out set: opt-in gate', () => {
    expect(gate(holdout, THRESHOLDS.opt_in.min_recall_holdout)).toEqual([]);
  });

  test('second held-out set: names and addresses gate, precision >= 0.95', () => {
    expect(gate(holdout2, THRESHOLDS.opt_in.min_recall_holdout_v2)).toEqual([]);
    for (const cat of ['person_name', 'postal_address']) {
      expect(precision(holdout2[cat])).toBeGreaterThanOrEqual(0.95);
    }
  });
});

describe('opt-in PII detector: latency', () => {
  const texts = [
    ...DATASETS['dataset.v1.jsonl'],
    ...DATASETS['dataset.optin.v1.jsonl'],
  ].map((r) => r.text);

  function percentiles(fn: (t: string) => unknown): [number, number] {
    for (const t of texts) fn(t); // warm up
    const ms: number[] = [];
    for (let round = 0; round < 3; round++) {
      for (const t of texts) {
        const s = process.hrtime.bigint();
        fn(t);
        ms.push(Number(process.hrtime.bigint() - s) / 1e6);
      }
    }
    ms.sort((a, b) => a - b);
    return [ms[Math.floor(ms.length * 0.5)], ms[Math.floor(ms.length * 0.95)]];
  }

  test('p95 overhead per benchmark prompt is well under 10 ms', () => {
    const [b50, b95] = percentiles(detectPiiCategories);
    const [e50, e95] = percentiles(detectPiiCategoriesExtended);
    if (process.env.PS_PII_BENCH_REPORT) {
      // eslint-disable-next-line no-console
      console.log(
        `default p50 ${b50.toFixed(3)} ms p95 ${b95.toFixed(3)} ms; ` +
          `opt-in p50 ${e50.toFixed(3)} ms p95 ${e95.toFixed(3)} ms`
      );
    }
    // The issue's budget is 10 ms of overhead; assert a loose bound so a
    // slow CI runner does not flake.
    expect(e95).toBeLessThan(10);
  });

  test('linear on large inputs', () => {
    const prose =
      'The quick brown fox jumps over the lazy dog near the river bank. ';
    const caps = 'Alpha Beta Gamma Delta Anna-Anna-Anna Storgatan ';
    for (const unit of [prose, caps]) {
      const big = unit.repeat(Math.ceil(500_000 / unit.length));
      const s = Date.now();
      detectPiiCategoriesExtended(big);
      expect(Date.now() - s).toBeLessThan(5000);
    }
  });
});
