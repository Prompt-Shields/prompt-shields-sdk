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
 * With object isolation (#343, psVirtualKeys/objects.ts), the file is read
 * the same way for every `key`-scoped virtual key, `allowed_models` or not:
 * a line could otherwise reference another key's file or stored response
 * (`previous_response_id`) and the batch would run it with the shared
 * credential.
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

export const DEFAULT_BATCH_INPUT_MAX_BYTES = 200 * 1024 * 1024;
const READ_TIMEOUT_MS = 60_000;
const FILE_ID = /^[A-Za-z0-9._:-]{1,256}$/;
/** The longest input file line read; a longer one refuses the batch (502). */
export const MAX_LINE_BYTES = 10 * 1024 * 1024;

class Unverified extends Error {}

function maxBytes(c: Context): number {
  const raw = (env(c) as Record<string, string | undefined>)
    .PS_VIRTUAL_KEYS_BATCH_INPUT_MAX_BYTES;
  const n = raw === undefined ? NaN : Number(raw);
  return Number.isSafeInteger(n) && n > 0 ? n : DEFAULT_BATCH_INPUT_MAX_BYTES;
}

const denied = (c: Context, message: string) =>
  c.json(
    errorBody(message, 'permission_error', 'virtual_key_model_not_allowed'),
    403
  );

/**
 * A Response refusing the batch, or undefined when every line of its input
 * file names a model in `allowed` (null: any model). `providerOption`
 * carries the pool credential the batch is about to be created with.
 *
 * With `checkRefs` (#343 object isolation), the provider object ids each
 * line's body references (psVirtualKeys/objects.ts collectRefs: files,
 * previous responses, vector stores, ...) are collected and handed to it
 * once the whole file is read; its Response refuses the batch. More than
 * MAX_REFS ids, or a line that is not JSON, refuses it too.
 */
export async function batchInputDenied(
  c: Context,
  providerOption: Options,
  requestBody: unknown,
  allowed: string[] | null,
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
  // The input file itself must be the key's (#343), before it is read:
  // otherwise another key's file would be read, and its lines quoted in
  // the refusal.
  if (checkRefs) {
    const fileDenied = await checkRefs(new Set([fileId]));
    if (fileDenied) return fileDenied;
  }
  const refs = new Set<string>([fileId]);
  // A refusal for allowed_models answers 403 as before; one for references
  // that cannot be checked, 400.
  let unverifiable = false;
  try {
    let line = 0;
    let bad: string | undefined;
    await forEachLine(c, providerOption, fileId, (text) => {
      line++;
      if (!text.trim()) return true;
      let body: any;
      try {
        body = JSON.parse(text)?.body;
      } catch {
        bad = `Line ${line} of the batch input file is not JSON`;
        unverifiable = allowed === null;
        return false;
      }
      if (allowed !== null) {
        const model: unknown = body?.model;
        if (typeof model !== 'string' || !model) {
          bad = `Line ${line} of the batch input file names no model`;
          return false;
        }
        if (!modelAllowed(allowed, model)) {
          bad = `Model "${model.slice(0, 200)}" (line ${line} of the batch input file) is not allowed for this virtual key`;
          return false;
        }
      }
      if (checkRefs) {
        try {
          collectRefs(body, refs);
        } catch (e: any) {
          unverifiable = true;
          bad = `Line ${line} of the batch input file cannot be checked: ${String(e?.message ?? e)}`;
          return false;
        }
      }
      return true;
    });
    if (bad !== undefined)
      return unverifiable
        ? c.json(
            errorBody(
              bad,
              'invalid_request_error',
              'virtual_key_object_refs_unverified'
            ),
            400
          )
        : denied(c, bad);
  } catch (e: any) {
    console.warn(
      `[PS virtual keys] batch input file not verified: ${String(e?.message ?? e).slice(0, 200)}`
    );
    return c.json(
      errorBody(
        'The batch input file could not be read to check it for this virtual key',
        'server_error',
        'virtual_key_batch_input_unverified'
      ),
      502
    );
  }
  return checkRefs ? checkRefs(refs) : undefined;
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
