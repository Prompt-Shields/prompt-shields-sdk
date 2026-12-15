/**
 * PS fork (#349): guardrails enforced by the gateway from the central
 * policy's `guardrails` section.
 *
 * They run on every model call whatever the caller sends: they are not
 * part of the Portkey config (`x-portkey-config`, `input_guardrails`), so a
 * caller cannot remove or weaken them; guardrails the caller adds still
 * run on top. Which rules apply: the tenant's, plus those of the team and
 * project the call's credential binds it to (a virtual key's team and
 * project, else the team the tenant's OIDC `access` group maps the
 * caller's identity-provider groups to; policyPull/credentialScope.ts; the
 * caller's headers are then ignored), else that the call names in
 * X-PS-Team / X-PS-Project
 * (policyPull/state.ts centralGuardrails), for the call's models
 * (config.ts rulesFor).
 *
 *   input   JSON request text (messages, prompts, tool arguments, ...):
 *           `deny` refuses the call with 446 before any upstream request;
 *           `redact` replaces the finding with a placeholder (`[EMAIL]`)
 *           in the body every later middleware and the provider see;
 *           `pseudonymise` (PII) leaves it for psPseudonymise (#350),
 *           mounted below, to replace with a typed placeholder the answer
 *           gets back (GUARDRAIL_PSEUDONYMISE_KEY); a request it could not
 *           pseudonymise (endpoint, non-JSON body, provider-side state,
 *           token ids, prompt fields in override_params) is redacted
 *           instead; `log` records it.
 *   output  the response's model text, JSON or streamed (./stream.ts):
 *           `deny` replaces a JSON response with a 446 error (a stream
 *           ends with an SSE error event), `redact` rewrites it, `log`
 *           records it.
 *   `allow` (either stage) is an exception: the finding is let through by
 *           the other rules of the same policy level (tenant, team or
 *           project), never by another level's (config.ts, scan.ts
 *           governingRule).
 *
 * Findings are recorded as security events (rule id, category, count and
 * the policy version, never content). The input's PII categories go to
 * telemetry as `detected_pii_types`, the output's as
 * `detected_output_pii_types` (GUARDRAIL_OUTPUT_PII_KEY: ps-telemetry,
 * mounted below, waits for the output scan before it sends the event).
 *
 * With no guardrails in the central policy this middleware does nothing:
 * it does not read the body or touch the response.
 *
 * A request body is read as JSON whatever its Content-Type says (the
 * handlers parse it that way too, so a missing or wrong header must not
 * skip the input scan). GET responses on /v1 (a stored Responses object,
 * stored chat completions, conversation items) get the output stage.
 *
 * The same output rules also scrub what the gateway keeps or exports of
 * a response (GUARDRAIL_SCRUB_KEY): the cache write-back, OTel content
 * capture and the /log/stream entries, which see the provider's response
 * before this middleware rewrites it.
 *
 * Not inspected (passed through): non-JSON request bodies (multipart
 * uploads, audio), responses that are neither JSON nor SSE (audio,
 * images, JSONL), error responses, JSON responses over MAX_SCAN_BYTES,
 * realtime WebSockets, and the MCP proxy, files, batches (batch input
 * files and outputs) and fine-tuning routes.
 */
import { Context, Next } from 'hono';
import { mapRequestText } from '../router/pii';
import { centralGuardrails, hasCentralGuardrails } from '../policyPull/state';
import { credentialScope } from '../policyPull/credentialScope';
import { markRefused } from '../psPayloadLogging/refused';
import { GUARDRAIL_PSEUDONYMISE_KEY } from '../psPseudonymise/contextKeys';
import { configOverridesPrompt, surfaceOf } from '../psPseudonymise';
import { hasTokenInput } from '../psPseudonymise/core';
import {
  PolicyGuardrailFinding,
  recordPolicyGuardrailFindings,
} from '../psSecurityEvents';
import {
  configModels,
  GuardrailRule,
  GuardrailsSection,
  rulesFor,
} from './config';
import {
  annotatedTextKey,
  evaluate,
  Hit,
  mapOutputText,
  prepareStage,
  redact,
  redactAnnotated,
  StageRules,
  Tally,
} from './scan';
import { guardEventStream } from './stream';
import { GUARDRAIL_SCRUB_KEY, OutputScrub } from './scrub';

export { GUARDRAIL_SCRUB_KEY } from './scrub';

/** Context key: the PII categories input guardrails found (sorted). */
export const GUARDRAIL_PII_KEY = 'psGuardrailPii';
/**
 * Context key: an OutputPii, set before the call when output rules apply.
 * Its `done` resolves, once the output has been scanned (the whole stream
 * for SSE), to the PII categories the output rules found (sorted).
 */
export const GUARDRAIL_OUTPUT_PII_KEY = 'psGuardrailOutputPii';
export interface OutputPii {
  done: Promise<string[]>;
}
/** JSON responses larger than this are passed through unscanned. */
export const MAX_SCAN_BYTES = 16 * 1024 * 1024;
/** As Portkey's guardrail denials. */
export const GUARDRAIL_DENIED_STATUS = 446;

const SKIPPED_PREFIXES = [
  '/v1/mcp/',
  '/v1/files',
  '/v1/batches',
  '/v1/fine_tuning',
  '/v1/realtime',
  '/v1/feedback',
];

const inScope = (c: Context) =>
  (c.req.method === 'POST' || c.req.method === 'GET') &&
  c.req.path.startsWith('/v1/') &&
  !SKIPPED_PREFIXES.some((p) => c.req.path.startsWith(p));

/** First non-whitespace byte: a JSON object or array starts the body. */
function looksLikeJson(buf: ArrayBuffer): boolean {
  const bytes = new Uint8Array(buf);
  // Whitespace and a UTF-8 byte order mark may come first.
  const skip = new Set([0x20, 0x09, 0x0a, 0x0d, 0xef, 0xbb, 0xbf]);
  for (let i = 0; i < bytes.length && i < 1024; i++)
    if (!skip.has(bytes[i])) return bytes[i] === 0x7b || bytes[i] === 0x5b;
  return false;
}

/**
 * The request body as JSON, whatever the Content-Type: the handlers call
 * c.req.json() without checking it, so a call without the header (or with
 * a wrong one) must be scanned like any other. Read as bytes, so a body
 * that is not JSON (multipart, audio) reaches the handler unchanged.
 */
async function readJsonBody(c: Context): Promise<any> {
  const type = (c.req.header('content-type') || '').toLowerCase();
  try {
    if (type.startsWith('application/json')) return await c.req.json();
    const buf = await c.req.arrayBuffer();
    if (!buf.byteLength || !looksLikeJson(buf)) return undefined;
    return JSON.parse(new TextDecoder().decode(buf));
  } catch {
    return undefined; // not JSON: the handler rejects it
  }
}

export function deniedBody(stage: 'input' | 'output') {
  return {
    error: {
      message:
        stage === 'input'
          ? 'The request was blocked by a guardrail policy'
          : 'The response was blocked by a guardrail policy',
      type: 'guardrail_violation',
      code: 'ps_guardrail_denied',
    },
  };
}

function findingsOf(tally: Tally): PolicyGuardrailFinding[] {
  return [...tally.entries.values()].map((e) => ({
    stage: e.stage,
    ruleId: e.rule.id,
    check: e.rule.check,
    category: e.category,
    action: e.action,
    count: e.count,
    policyVersion: e.rule.policyVersion,
  }));
}

/**
 * Scans one text with `stage`, tallying hits; returns the redacted text.
 * `pseudonymiseAsRedact`: the request cannot be pseudonymised, so
 * pseudonymise hits are redacted (and recorded as such).
 */
function scanText(
  text: string,
  stage: StageRules,
  tally: Tally,
  pseudonymiseAsRedact = true,
  annotations?: unknown
): string {
  let hits: Hit[] = evaluate(text, stage);
  if (!hits.length) return text;
  if (pseudonymiseAsRedact)
    hits = hits.map((h) =>
      h.action === 'pseudonymise' ? { ...h, action: 'redact' } : h
    );
  for (const h of hits) tally.add(stage.stage, h);
  return annotations === undefined
    ? redact(text, hits)
    : redactAnnotated(text, hits, annotations);
}

/**
 * One model-output string of a response object scanned; PS fork (#73):
 * the url_citation offsets beside it follow the redaction.
 */
const scanOutput = (
  stage: StageRules,
  tally: Tally,
  text: string,
  parent: unknown,
  key: string
) =>
  scanText(
    text,
    stage,
    tally,
    true,
    annotatedTextKey(parent, key) ? parent.annotations : undefined
  );

/**
 * Whether psPseudonymise (mounted below) will pseudonymise this request
 * rather than refuse it (psPseudonymise/index.ts, on_unsupported refuse).
 */
function canPseudonymise(c: Context, body: any): boolean {
  const surface = surfaceOf(c.req.method, c.req.path);
  if (!surface || !body || typeof body !== 'object' || Array.isArray(body))
    return false;
  const type = (c.req.header('content-type') || '').toLowerCase();
  if (!type.includes('application/json')) return false;
  if (configOverridesPrompt(c.req.header('x-portkey-config'))) return false;
  if (
    surface === 'responses' &&
    (body.previous_response_id != null || body.conversation != null)
  )
    return false;
  return !hasTokenInput(surface, body);
}

/** Categories of the stage's pseudonymise rules (sorted). */
const pseudonymiseCategories = (rules: GuardrailRule[]) =>
  [
    ...new Set(
      rules
        .filter((r) => r.action === 'pseudonymise')
        .flatMap((r) => [...r.categories])
    ),
  ].sort();

const replaceResponse = (
  c: Context,
  res: Response,
  body: BodyInit | null,
  rewritten: boolean
) => {
  c.res = new Response(body, {
    status: res.status,
    statusText: res.statusText,
    headers: res.headers,
  });
  if (rewritten) {
    c.res.headers.delete('content-length');
    c.res.headers.delete('content-encoding');
  }
};

/**
 * `guardrails` returns the guardrails for a call's team and project
 * (default: the central policy's); `active` says whether any exist at all,
 * checked first so a gateway without guardrails does no work per call.
 */
export function psGuardrails(
  guardrails: (
    team?: string,
    project?: string
  ) => GuardrailsSection | undefined = centralGuardrails,
  active: () => boolean = hasCentralGuardrails
) {
  return async (c: Context, next: Next) => {
    if (!active() || !inScope(c)) return next();
    // A credential's binding decides the team, never the caller's header.
    const scope = credentialScope(c);
    const set = scope
      ? guardrails(scope.team, scope.project)
      : guardrails(
          c.req.header('x-ps-team') || undefined,
          c.req.header('x-ps-project') || undefined
        );
    // Only `allow` exceptions: nothing to enforce.
    if (!set || !set.rules.some((r) => r.action !== 'allow')) return next();

    const tally = new Tally();
    let body: any;
    let model: string | undefined;
    if (c.req.method === 'POST') {
      body = await readJsonBody(c);
      if (body && typeof body.model === 'string') model = body.model;
    }
    const models = [model, ...configModels(c.req.header('x-portkey-config'))];
    let reportOutput: ((pii: string[]) => void) | undefined;
    let recorded = false;
    const record = () => {
      if (recorded) return;
      recorded = true;
      recordPolicyGuardrailFindings(c, findingsOf(tally), {
        provider: c.req.header('x-portkey-provider') || undefined,
        model,
      });
      reportOutput?.(tally.piiCategories('output'));
    };

    // Input.
    const input = prepareStage('input', rulesFor(set.rules, 'input', models));
    if (input && body && typeof body === 'object') {
      const pseudoCats = pseudonymiseCategories(input.rules);
      const pseudonymise = !!pseudoCats.length && canPseudonymise(c, body);
      const changed = mapRequestText(body, (t) =>
        scanText(t, input, tally, !pseudonymise)
      );
      if (tally.denied) {
        record();
        // Payload logging records the refusal, never the denied input.
        markRefused(c, 'guardrails');
        return c.json(deniedBody('input'), GUARDRAIL_DENIED_STATUS as any);
      }
      // json() re-reads the cache on every call: point it at the redacted body.
      if (changed) (c.req as any).bodyCache = { json: Promise.resolve(body) };
      if (
        pseudonymise &&
        [...tally.entries.values()].some(
          (e) => e.stage === 'input' && e.action === 'pseudonymise'
        )
      )
        c.set(GUARDRAIL_PSEUDONYMISE_KEY as any, pseudoCats);
    }
    const pii = tally.piiCategories('input');
    if (pii.length) c.set(GUARDRAIL_PII_KEY as any, pii);

    const outputStage = () =>
      prepareStage(
        'output',
        rulesFor(set.rules, 'output', [
          ...models,
          c.get('psRoute')?.servedModel,
        ])
      );
    if (
      set.rules.some((r) => r.action !== 'allow' && r.stages.includes('output'))
    ) {
      const scrub: OutputScrub = (obj) => {
        const stage = outputStage();
        if (!stage || !obj || typeof obj !== 'object') return false;
        const scratch = new Tally();
        mapOutputText(obj, (_p, t, parent, key) =>
          scanOutput(stage, scratch, t, parent, key)
        );
        return !!scratch.denied;
      };
      c.set(GUARDRAIL_SCRUB_KEY as any, scrub);
      const outputPii: OutputPii = {
        done: new Promise<string[]>((resolve) => (reportOutput = resolve)),
      };
      c.set(GUARDRAIL_OUTPUT_PII_KEY as any, outputPii);
    }

    try {
      await next();
    } catch (err) {
      record();
      throw err;
    }

    // Output.
    const output = outputStage();
    const res = c.res;
    if (!output || !res || !res.ok || !res.body) return record();
    const type = res.headers.get('content-type') || '';

    if (type.includes('text/event-stream')) {
      const guarded = guardEventStream(res.body, {
        stage: output,
        windowChars: set.streamWindowChars,
        tally,
        onEnd: record,
      });
      replaceResponse(c, res, guarded, true);
      return;
    }

    if (!type.includes('json')) return record();
    const declared = Number(res.headers.get('content-length'));
    if (Number.isFinite(declared) && declared > MAX_SCAN_BYTES) return record();
    let text: string;
    try {
      text = await res.text();
    } catch {
      return record();
    }
    let obj: any;
    try {
      obj = text.length <= MAX_SCAN_BYTES ? JSON.parse(text) : undefined;
    } catch {
      obj = undefined;
    }
    if (!obj || typeof obj !== 'object') {
      replaceResponse(c, res, text, false);
      return record();
    }
    let changed = false;
    mapOutputText(obj, (_p, t, parent, key) => {
      const next = scanOutput(output, tally, t, parent, key);
      if (next !== t) changed = true;
      return next;
    });
    record();
    if (tally.denied) {
      c.res = new Response(JSON.stringify(deniedBody('output')), {
        status: GUARDRAIL_DENIED_STATUS,
        headers: { 'content-type': 'application/json' },
      });
      c.res.headers.delete('content-length');
      c.res.headers.delete('content-encoding');
      return;
    }
    replaceResponse(c, res, changed ? JSON.stringify(obj) : text, changed);
  };
}
