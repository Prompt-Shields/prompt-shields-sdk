/**
 * The Quick Start in docs/sdks/typescript.mdx, run verbatim.
 *
 * The code block is read out of the docs page, not copied here, so editing
 * the docs re-runs the new text. It is
 *  1. type-checked as a user would compile it, with `@prompt-shields/partner`
 *     resolving to this package's src/index.ts, and
 *  2. executed unchanged (top-level `await` included) against a mock of the
 *     API built from docs/openapi.yaml: each request must be a documented
 *     operation with documented query parameters and enum values, and the
 *     answer is that operation's documented response example.
 */
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import * as ts from 'typescript';
import { parse } from 'yaml';
import * as partner from '../src';

const ROOT = path.resolve(__dirname, '../../..');
const DOC_PATH = path.join(ROOT, 'docs/sdks/typescript.mdx');
const SPEC_PATH = path.join(ROOT, 'docs/openapi.yaml');
const PKG = JSON.parse(fs.readFileSync(path.resolve(__dirname, '../package.json'), 'utf8'));

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Json = any;
const spec: Json = parse(fs.readFileSync(SPEC_PATH, 'utf8'));

/** The first ```typescript block under the "## Quick Start" heading. */
function extractQuickStart(mdx: string): string {
  const section = mdx.split(/^## Quick Start[ \t]*$/m)[1];
  if (section === undefined) throw new Error('docs page has no "## Quick Start" heading');
  const body = section.split(/^## /m)[0];
  const m = body.match(/^```(?:typescript|ts)[ \t]*\n([\s\S]*?)^```[ \t]*$/m);
  if (!m) throw new Error('Quick Start section has no ```typescript block');
  return m[1];
}

const QUICK_START = extractQuickStart(fs.readFileSync(DOC_PATH, 'utf8'));

// ── a mock of the API from docs/openapi.yaml ────────────────────────────

function deref(node: Json): Json {
  let n = node;
  while (n && typeof n === 'object' && typeof n.$ref === 'string') {
    n = n.$ref
      .replace(/^#\//, '')
      .split('/')
      .reduce((acc: Json, key: string) => acc[key], spec);
  }
  return n;
}

/** A value built from each property's `example`, for schemas without one. */
function exampleFromSchema(schema: Json): Json {
  const s = deref(schema);
  if (s.example !== undefined) return s.example;
  if (s.type === 'object' || s.properties) {
    return Object.fromEntries(
      Object.entries(s.properties ?? {}).map(([k, v]) => [k, exampleFromSchema(v)]),
    );
  }
  if (s.type === 'array') return [exampleFromSchema(s.items)];
  if (s.enum) return s.enum[0];
  return { string: 'x', integer: 1, number: 1, boolean: true }[s.type as string] ?? null;
}

function responseExample(op: Json): Json {
  const content = deref(op.responses['200'] ?? op.responses['201']).content['application/json'];
  return content.example ?? exampleFromSchema(content.schema);
}

interface Seen {
  method: string;
  path: string;
  query: Record<string, string>;
  authorization: string | undefined;
  form?: Record<string, string>;
}

/** A fetch that answers documented operations with their documented example. */
function specFetch(seen: Seen[]) {
  return async (input: unknown, init: RequestInit = {}): Promise<Response> => {
    const url = new URL(String(input));
    const method = (init.method ?? 'GET').toLowerCase();
    expect(spec.servers.map((s: Json) => s.url)).toContain(url.origin);

    const op = spec.paths[url.pathname]?.[method];
    if (!op) throw new Error(`not in docs/openapi.yaml: ${method.toUpperCase()} ${url.pathname}`);

    const params = (op.parameters ?? []).map(deref).filter((p: Json) => p.in === 'query');
    const query = Object.fromEntries(url.searchParams);
    for (const [name, value] of Object.entries(query)) {
      const p = params.find((q: Json) => q.name === name);
      if (!p) throw new Error(`${url.pathname}: query parameter ${name} is not documented`);
      if (p.schema?.enum) expect(p.schema.enum).toContain(value);
    }
    for (const p of params.filter((q: Json) => q.required)) expect(query).toHaveProperty(p.name);

    const headers = new Headers(init.headers);
    const entry: Seen = {
      method: method.toUpperCase(),
      path: url.pathname,
      query,
      authorization: headers.get('authorization') ?? undefined,
    };
    if (op.requestBody?.content?.['application/x-www-form-urlencoded']) {
      entry.form = Object.fromEntries(new URLSearchParams(String(init.body)));
      const schema = op.requestBody.content['application/x-www-form-urlencoded'].schema;
      for (const name of schema.required ?? []) expect(entry.form).toHaveProperty(name);
    }
    seen.push(entry);

    return new Response(JSON.stringify(responseExample(op)), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    });
  };
}

// ── tests ───────────────────────────────────────────────────────────────

describe('docs/sdks/typescript.mdx Quick Start, verbatim', () => {
  afterEach(() => jest.restoreAllMocks());

  it('imports this package by its published name', () => {
    expect(QUICK_START).toContain(`from '${PKG.name}'`);
  });

  it('type-checks against src/', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'partner-quickstart-'));
    try {
      const file = path.join(dir, 'quickstart.ts');
      fs.writeFileSync(file, QUICK_START);
      const program = ts.createProgram([file], {
        target: ts.ScriptTarget.ES2022,
        module: ts.ModuleKind.ES2022,
        moduleResolution: ts.ModuleResolutionKind.Node10,
        lib: ['lib.es2022.d.ts', 'lib.dom.d.ts'],
        types: ['node'],
        typeRoots: [path.resolve(__dirname, '../node_modules/@types')],
        strict: true,
        noEmit: true,
        skipLibCheck: true,
        baseUrl: dir,
        paths: { [PKG.name]: [path.resolve(__dirname, '../src/index.ts')] },
      });
      const diagnostics = ts.getPreEmitDiagnostics(program).map((d) =>
        ts.flattenDiagnosticMessageText(d.messageText, '\n'),
      );
      expect(diagnostics).toEqual([]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('runs against the documented API', async () => {
    const seen: Seen[] = [];
    jest.spyOn(globalThis, 'fetch').mockImplementation(specFetch(seen) as typeof fetch);
    const logs: string[] = [];
    const log = (...args: unknown[]) => logs.push(args.join(' '));

    // The block as written: only the module format changes (ES import to
    // require), and it runs in an async function so top-level await works.
    const js = ts.transpileModule(QUICK_START, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
    }).outputText;
    const requireShim = (name: string) => {
      if (name === PKG.name) return partner;
      throw new Error(`Quick Start imports ${name}`);
    };
    const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
    await new AsyncFunction('exports', 'require', 'console', js)({}, requireShim, { log });

    // OAuth client credentials, then both calls with the issued token.
    const token = exampleFromSchema(spec.components.schemas.TokenResponse).access_token;
    expect(seen.map((s) => `${s.method} ${s.path}`)).toEqual([
      'POST /oauth/token',
      'GET /partner/v1/assets',
      'GET /partner/v1/changes',
    ]);
    expect(seen[0].form).toEqual({
      grant_type: 'client_credentials',
      client_id: 'ps-partner-ardoq-abc123',
      client_secret: 'sk-partner-secret-xyz789',
    });
    expect(seen[0].authorization).toBeUndefined();
    expect(seen[1].authorization).toBe(`Bearer ${token}`);
    expect(seen[2].authorization).toBe(`Bearer ${token}`);
    expect(seen[1].query).toEqual({ business_unit: 'HR', confidence: 'high' });
    expect(seen[2].query).toEqual({ since: '2026-03-25T10:00:00Z' });

    // What the docs say it prints, for the documented response examples.
    const assets = responseExample(spec.paths['/partner/v1/assets'].get).data;
    const changes = responseExample(spec.paths['/partner/v1/changes'].get).data;
    expect(assets.length).toBeGreaterThan(0);
    expect(changes.length).toBeGreaterThan(0);
    expect(logs).toEqual([
      ...assets.map((a: Json) => `${a.vendor}/${a.model} - ${a.use_case_name}`),
      ...changes.map((c: Json) => `${c.change_type}: ${c.asset.use_case_name}`),
    ]);
  });

  it('extractQuickStart fails loudly when the section moves', () => {
    expect(() => extractQuickStart('# Title\n')).toThrow('Quick Start');
    expect(() => extractQuickStart('## Quick Start\n\ntext\n\n## Next\n```ts\nx\n```\n')).toThrow(
      'typescript block',
    );
  });
});
