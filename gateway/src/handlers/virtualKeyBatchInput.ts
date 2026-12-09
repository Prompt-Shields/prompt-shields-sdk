/**
 * PS fork (#343): a virtual key's `allowed_models` on batch creation for
 * providers whose batch lines each name their model (OpenAI, Azure OpenAI;
 * psVirtualKeys BATCH_FILE_PROVIDERS).
 *
 * Before the batch is created, the input file is read from the provider
 * with the same pool credential the batch will be created with (the file
 * belongs to that credential's account; files never move between
 * accounts, and a provider's file content cannot change once uploaded), one
 * JSONL line at a time, and each line's `body.model` is checked. A line
 * without a model, a line that is not JSON, or a model the key may not call
 * refuses the batch (403 `virtual_key_model_not_allowed`). When the file
 * cannot be read (provider error, timeout, larger than
 * `PS_VIRTUAL_KEYS_BATCH_INPUT_MAX_BYTES`, 200 MiB by default) the batch is
 * refused too (502 `virtual_key_batch_input_unverified`), without the
 * provider's body. The file content is never kept, logged or forwarded.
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

export const DEFAULT_BATCH_INPUT_MAX_BYTES = 200 * 1024 * 1024;
const READ_TIMEOUT_MS = 60_000;
const FILE_ID = /^[A-Za-z0-9._:-]{1,256}$/;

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
 * file names a model in `allowed`. `providerOption` carries the pool
 * credential the batch is about to be created with.
 */
export async function batchInputDenied(
  c: Context,
  providerOption: Options,
  requestBody: unknown,
  allowed: string[]
): Promise<Response | undefined> {
  const fileId = (requestBody as any)?.input_file_id;
  if (typeof fileId !== 'string' || !FILE_ID.test(fileId))
    return c.json(
      errorBody(
        'input_file_id must name an uploaded file',
        'invalid_request_error',
        'virtual_key_batch_input_invalid'
      ),
      400
    );
  try {
    let line = 0;
    let bad: string | undefined;
    await forEachLine(c, providerOption, fileId, (text) => {
      line++;
      if (!text.trim()) return true;
      let model: unknown;
      try {
        model = JSON.parse(text)?.body?.model;
      } catch {
        bad = `Line ${line} of the batch input file is not JSON`;
        return false;
      }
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
    return bad === undefined ? undefined : denied(c, bad);
  } catch (e: any) {
    console.warn(
      `[PS virtual keys] batch input file not verified: ${String(e?.message ?? e).slice(0, 200)}`
    );
    return c.json(
      errorBody(
        "The batch input file could not be read to check it against the virtual key's allowed_models",
        'server_error',
        'virtual_key_batch_input_unverified'
      ),
      502
    );
  }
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
  let pending = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > limit)
        throw new Unverified(`input file larger than ${limit} bytes`);
      pending += decoder.decode(value, { stream: true });
      let nl: number;
      while ((nl = pending.indexOf('\n')) >= 0) {
        const line = pending.slice(0, nl);
        pending = pending.slice(nl + 1);
        if (!visit(line)) return;
      }
    }
    pending += decoder.decode();
    if (pending) visit(pending);
  } finally {
    void reader.cancel().catch(() => undefined);
  }
}
