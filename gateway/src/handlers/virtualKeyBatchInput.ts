/**
 * PS fork (#343): a virtual key's `allowed_models` on batch creation for
 * providers whose batch lines each name their model (OpenAI, Azure OpenAI;
 * psVirtualKeys BATCH_FILE_PROVIDERS).
 *
 * Before the batch is created, the input file is read from the provider
 * with the same pool credential the batch will be created with (the file
 * belongs to that credential's account; files never move between
 * accounts, and a provider's file content cannot change once uploaded; the
 * file id is read from the body with the target's override_params applied,
 * as it is sent), one
 * JSONL line at a time, and each line's `body.model` is checked. A line
 * without a model, a line that is not JSON, or a model the key may not call
 * refuses the batch (403 `virtual_key_model_not_allowed`). When the file
 * cannot be read (provider error, timeout, larger than
 * `PS_VIRTUAL_KEYS_BATCH_INPUT_MAX_BYTES`, 200 MiB by default, or a line
 * longer than MAX_LINE_BYTES) the batch is
 * refused too (502 `virtual_key_batch_input_unverified`), without the
 * provider's body. The file content is never kept, logged or forwarded.
 *
 * The same read counts the batch's tokens for a key with a tpd limit
 * (psRateLimit BATCH_TOKEN_CHARGE_KEY), with or without `allowed_models`
 * (batchLineTokens): every line must call the batch's own `endpoint` (400
 * `virtual_key_batch_input_invalid` otherwise); its input is its whole
 * `body` at four characters a token (messages, tools, images, instructions,
 * response_format alike), and on a generative endpoint its output is its
 * largest of max_tokens / max_completion_tokens / max_output_tokens, or else
 * `PS_VIRTUAL_KEYS_BATCH_DEFAULT_OUTPUT_TOKENS` (32768 by default), times
 * `n`. What the key's tpd counter has left is read first: a counter with
 * nothing left refuses the batch before the file is read, and reading
 * stops as soon as the running estimate exceeds it (429). Otherwise the
 * sum is charged before the batch is created. For such a key,
 * batch providers whose input the gateway cannot read (Bedrock's S3,
 * Vertex AI's GCS, Cohere's datasets) are refused (403
 * `virtual_key_batch_tokens_uncountable`; batchTokensUncountable).
 *
 * With object isolation (#343, psVirtualKeys/objects.ts), the file is read
 * the same way for every `key`-scoped virtual key, `allowed_models` or not:
 * a line could otherwise reference another key's file or stored response
 * (`previous_response_id`) and the batch would run it with the shared
 * credential. The input file itself must be the key's before it is read.
 */
import { Context } from 'hono';
import { env } from 'hono/adapter';
import Providers from '../providers';
import { Options } from '../types/requestBody';
import { isSafeUpstreamURL } from '../middlewares/requestValidator';
import { upstreamFetch } from '../utils/fetch';
import { stripPSInternalHeaders } from '../utils/psInternalHeaders';
import { assertProxyURLOrigin } from './services/providerContext';
import { errorBody } from '../middlewares/psOidc/identity';
import { modelAllowed } from '../middlewares/psVirtualKeys/pool';
import { collectRefs } from '../middlewares/psVirtualKeys/objects';
import { BATCH_FILE_PROVIDERS } from '../middlewares/psVirtualKeys';
import {
  BatchTokenCharge,
  batchTokenChargeOf,
} from '../middlewares/psRateLimit';

export const DEFAULT_BATCH_INPUT_MAX_BYTES = 200 * 1024 * 1024;
const READ_TIMEOUT_MS = 60_000;
const FILE_ID = /^[A-Za-z0-9._:-]{1,256}$/;
/** The longest input file line read; a longer one refuses the batch (502). */
export const MAX_LINE_BYTES = 10 * 1024 * 1024;

class Unverified extends Error {}

/** A batch line's output allowance when it sets no max tokens. */
export const DEFAULT_BATCH_OUTPUT_TOKENS = 32_768;

const warned = new Set<string>();

/** A positive safe integer setting, else the default (logged once). */
function positiveSetting(c: Context, name: string, fallback: number): number {
  const raw = (env(c) as Record<string, string | undefined>)[name];
  if (raw === undefined || raw === '') return fallback;
  const n = Number(raw);
  if (Number.isSafeInteger(n) && n > 0) return n;
  if (!warned.has(`${name}=${raw}`)) {
    warned.add(`${name}=${raw}`);
    console.warn(
      `[PS virtual keys] ${name} is not a positive integer up to ${Number.MAX_SAFE_INTEGER}; using ${fallback}`
    );
  }
  return fallback;
}

const maxBytes = (c: Context) =>
  positiveSetting(
    c,
    'PS_VIRTUAL_KEYS_BATCH_INPUT_MAX_BYTES',
    DEFAULT_BATCH_INPUT_MAX_BYTES
  );

const denied = (c: Context, message: string) =>
  c.json(
    errorBody(message, 'permission_error', 'virtual_key_model_not_allowed'),
    403
  );

/**
 * The batch's tokens to charge on a create by a virtual key with a tpd
 * limit (psRateLimit sets the charge), or undefined.
 */
export function batchTokenCharge(
  c: Context,
  fn: string
): BatchTokenCharge | undefined {
  return fn === 'createBatch' ? batchTokenChargeOf(c) : undefined;
}

/**
 * A 403 for a batch create whose tokens must be counted (batchTokenCharge)
 * on a provider whose input file the gateway cannot read, else undefined.
 */
export function batchTokensUncountable(
  c: Context,
  provider: string | undefined,
  fn: string
): Response | undefined {
  if (!batchTokenCharge(c, fn)) return undefined;
  if (BATCH_FILE_PROVIDERS.has((provider ?? '').toLowerCase()))
    return undefined;
  return c.json(
    errorBody(
      "This virtual key has a tokens-per-day limit, and this provider's batch input cannot be read to count its tokens",
      'permission_error',
      'virtual_key_batch_tokens_uncountable'
    ),
    403
  );
}

const ENDPOINT = /^\/[A-Za-z0-9._\/-]{1,200}$/;
/** Batch endpoints whose calls return no generated tokens. */
const NON_GENERATIVE = new Set(['/v1/embeddings', '/v1/moderations']);

/** A batch endpoint or line url as `/v1/...` (Azure omits /v1), or undefined. */
export function batchEndpoint(url: unknown): string | undefined {
  if (typeof url !== 'string') return undefined;
  const path = url.split('?')[0];
  if (!ENDPOINT.test(path) || path.includes('..')) return undefined;
  return path.startsWith('/v1/') ? path : `/v1${path}`;
}

const safeCount = (v: unknown) =>
  typeof v === 'number' && Number.isSafeInteger(v) && v >= 0 ? v : undefined;

/**
 * The estimated tokens of one batch input line calling `endpoint`
 * (batchEndpoint form): its whole body at four characters a token, plus,
 * on a generative endpoint, its output allowance (max tokens, else
 * `defaultOutput`) times `n`.
 */
export function batchLineTokens(
  line: any,
  endpoint: string,
  defaultOutput: number = DEFAULT_BATCH_OUTPUT_TOKENS
): number {
  const body = line?.body ?? {};
  const input = Math.ceil(JSON.stringify(body).length / 4);
  if (NON_GENERATIVE.has(endpoint)) return input;
  // The largest one set: a provider may honour any of them.
  const set = [
    body?.max_tokens,
    body?.max_completion_tokens,
    body?.max_output_tokens,
  ]
    .map(safeCount)
    .filter((n): n is number => n !== undefined);
  const max = set.length ? Math.max(...set) : undefined;
  const n = Math.max(1, safeCount(body?.n) ?? 1);
  return input + (max ?? defaultOutput) * n;
}

/**
 * A Response refusing the batch, or undefined when every line of its input
 * file names a model in `allowed` (null: any model) and, with `charge`, the
 * batch's estimated tokens were charged. `providerOption` carries the pool
 * credential the batch is about to be created with.
 *
 * With `checkRefs` (#343 object isolation), the input file must be the
 * key's before it is read, and the provider object ids each line's body
 * references (psVirtualKeys/objects.ts collectRefs: files, previous
 * responses, vector stores, fine-tuned models, ...) are collected and
 * handed to it once the whole file is read, before anything is charged;
 * its Response refuses the batch. More than MAX_REFS ids, or a line that
 * is not JSON, refuses it too (400).
 */
export async function batchInputDenied(
  c: Context,
  providerOption: Options,
  requestBody: unknown,
  allowed: string[] | null,
  charge?: BatchTokenCharge,
  checkRefs?: (ids: Set<string>) => Promise<Response | undefined>
): Promise<Response | undefined> {
  // What goes upstream: the body with the target's override_params on top
  // (RequestContext.params), so an override cannot swap the file checked.
  const effective: Record<string, unknown> = {
    ...((requestBody as Record<string, unknown>) ?? {}),
    ...(providerOption.overrideParams ?? {}),
  };
  const fileId = effective.input_file_id;
  if (typeof fileId !== 'string' || !FILE_ID.test(fileId))
    return c.json(
      errorBody(
        'input_file_id must name an uploaded file',
        'invalid_request_error',
        'virtual_key_batch_input_invalid'
      ),
      400
    );
  const endpoint = batchEndpoint(effective.endpoint);
  const invalid = (message: string) =>
    c.json(
      errorBody(
        message,
        'invalid_request_error',
        'virtual_key_batch_input_invalid'
      ),
      400
    );
  if (endpoint === undefined)
    return invalid('endpoint must name the API path every batch line calls');
  // The input file itself must be the key's (#343), before it is read:
  // otherwise another key's file would be read, and its lines quoted in
  // the refusal.
  if (checkRefs) {
    const fileDenied = await checkRefs(new Set([fileId]));
    if (fileDenied) return fileDenied;
  }
  const refs = new Set<string>([fileId]);
  // References that cannot be checked refuse the batch with 400.
  let unverifiable: string | undefined;
  // What the key's tpd counter has left (module doc): nothing left refuses
  // the batch before the file is read.
  let allowance = Infinity;
  if (charge) {
    const left = await charge.allowance();
    if (left instanceof Response) return left;
    if (left <= 0) return charge.exceeded();
    allowance = left;
  }
  const defaultOutput = positiveSetting(
    c,
    'PS_VIRTUAL_KEYS_BATCH_DEFAULT_OUTPUT_TOKENS',
    DEFAULT_BATCH_OUTPUT_TOKENS
  );
  let tokens = 0;
  let over = false;
  let badUrl: string | undefined;
  try {
    let line = 0;
    let bad: string | undefined;
    await forEachLine(c, providerOption, fileId, (text) => {
      line++;
      if (!text.trim()) return true;
      let parsed: any;
      try {
        parsed = JSON.parse(text);
      } catch {
        if (checkRefs) {
          unverifiable = `Line ${line} of the batch input file is not JSON`;
          return false;
        }
        if (allowed === null) {
          // Only counting: the provider refuses the line; count its size.
          tokens += Math.ceil(text.length / 4);
          over = tokens > allowance;
          return !over;
        }
        bad = `Line ${line} of the batch input file is not JSON`;
        return false;
      }
      if (batchEndpoint(parsed?.url) !== endpoint) {
        badUrl = `Line ${line} of the batch input file does not call the batch's endpoint`;
        return false;
      }
      tokens += batchLineTokens(parsed, endpoint, defaultOutput);
      if (tokens > allowance) {
        over = true;
        return false;
      }
      if (checkRefs) {
        try {
          collectRefs(parsed?.body, refs);
        } catch (e: any) {
          unverifiable = `Line ${line} of the batch input file cannot be checked: ${String(e?.message ?? e)}`;
          return false;
        }
      }
      if (allowed === null) return true;
      const model: unknown = parsed?.body?.model;
      if (typeof model !== 'string' || !model) {
        bad = `Line ${line} of the batch input file names no model`;
        return false;
      }
      if (!modelAllowed(allowed, model)) {
        bad = `Model "${model.slice(0, 200)}" (line ${line} of the batch input file) is not allowed for this virtual key`;
        return false;
      }
      return true;
    });
    if (badUrl !== undefined) return invalid(badUrl);
    if (unverifiable !== undefined)
      return c.json(
        errorBody(
          unverifiable,
          'invalid_request_error',
          'virtual_key_object_refs_unverified'
        ),
        400
      );
    if (bad !== undefined) return denied(c, bad);
    if (over && charge) return charge.exceeded();
  } catch (e: any) {
    console.warn(
      `[PS virtual keys] batch input file not verified: ${String(e?.message ?? e).slice(0, 200)}`
    );
    return c.json(
      errorBody(
        "The batch input file could not be read to check it against the virtual key's allowed_models or token limits",
        'server_error',
        'virtual_key_batch_input_unverified'
      ),
      502
    );
  }
  // Every referenced object must be the key's before anything is charged.
  if (checkRefs) {
    const refsBlocked = await checkRefs(refs);
    if (refsBlocked) return refsBlocked;
  }
  return charge ? charge.charge(tokens) : undefined;
}

/** Streams the file's content line by line until `visit` returns false. */
async function forEachLine(
  c: Context,
  providerOption: Options,
  fileId: string,
  visit: (line: string) => boolean
): Promise<void> {
  const provider = providerOption.provider ?? '';
  const apiConfig = Providers[provider]?.api;
  if (!apiConfig) throw new Unverified(`unknown provider ${provider}`);
  const gatewayRequestURL = new URL(
    `/v1/files/${encodeURIComponent(fileId)}/content`,
    c.req.url
  ).toString();
  const baseUrl = await apiConfig.getBaseURL({
    providerOptions: providerOption,
    fn: 'retrieveFileContent',
    c,
    gatewayRequestURL,
  });
  const endpoint = apiConfig.getEndpoint({
    c,
    providerOptions: providerOption,
    fn: 'retrieveFileContent',
    gatewayRequestBodyJSON: {},
    gatewayRequestURL,
  });
  const url = `${baseUrl}${endpoint}`;
  if (!baseUrl || !isSafeUpstreamURL(url, c))
    throw new Unverified('unsafe upstream URL');
  assertProxyURLOrigin(url, baseUrl, 'Invalid upstream URL');
  const headers = await apiConfig.headers({
    c,
    providerOptions: providerOption,
    fn: 'retrieveFileContent',
    transformedRequestUrl: url,
    transformedRequestBody: {},
  });
  delete headers['Content-Type'];
  delete headers['content-type'];
  const response = await upstreamFetch(url, {
    method: 'GET',
    headers: stripPSInternalHeaders(headers),
    signal: AbortSignal.timeout(READ_TIMEOUT_MS),
  });
  if (!response.ok || !response.body) {
    void response.body?.cancel().catch(() => undefined);
    throw new Unverified(`provider answered ${response.status}`);
  }
  const limit = maxBytes(c);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let total = 0;
  // The unterminated tail is kept as chunks and joined once per line, and
  // only new text is searched for a newline, so reading stays linear in the
  // file size; a line longer than MAX_LINE_BYTES refuses the batch.
  let tail: string[] = [];
  let tailLength = 0;
  const line = (end: string) => {
    const text = tail.length ? tail.join('') + end : end;
    tail = [];
    tailLength = 0;
    return text;
  };
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > limit)
        throw new Unverified(`input file larger than ${limit} bytes`);
      const text = decoder.decode(value, { stream: true });
      let start = 0;
      let nl: number;
      while ((nl = text.indexOf('\n', start)) >= 0) {
        if (!visit(line(text.slice(start, nl)))) return;
        start = nl + 1;
      }
      if (start < text.length) {
        tail.push(text.slice(start));
        tailLength += text.length - start;
        // UTF-16 length bounds the line's size well enough for a cap.
        if (tailLength > MAX_LINE_BYTES)
          throw new Unverified(
            `input file line longer than ${MAX_LINE_BYTES} characters`
          );
      }
    }
    const last = line(decoder.decode());
    if (last) visit(last);
  } finally {
    void reader.cancel().catch(() => undefined);
  }
}
