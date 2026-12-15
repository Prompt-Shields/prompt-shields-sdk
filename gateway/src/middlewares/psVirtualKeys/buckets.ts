/**
 * PS fork (#343): storage buckets pinned on a virtual key.
 *
 * Bedrock and Vertex AI uploads and batches write into a storage bucket the
 * caller names (`x-portkey-aws-s3-bucket`, `x-portkey-vertex-storage-bucket-
 * name`, the config's `aws_s3_bucket` / `vertex_storage_bucket_name`, or the
 * bucket in a batch's `input_file_id` and Vertex AI `output_data_config`).
 * Upload names are random for a `key`-scoped key (./objects.ts), but the
 * bucket is not: without a pin the key can write into any bucket its pool
 * credentials reach.
 *
 * With `storage_buckets` set on the key in the collector
 * (`{"bedrock": "<s3 bucket>", "vertex-ai": "<gcs bucket>"}`), for a call
 * made with a `key`-scoped virtual key to that provider:
 *
 * - uploadFile: a different bucket is refused (400
 *   `virtual_key_storage_bucket_not_allowed`); an omitted one is set to the
 *   pinned bucket;
 * - createBatch: `input_file_id` must be an `s3://` / `gs://` URI in the
 *   pinned bucket (400 otherwise), and so must an `output_data_config`
 *   (a Vertex AI URI, or a Bedrock `{s3OutputDataConfig: {s3Uri}}`). With
 *   object isolation on, ./objects.ts pinBatchOutput then gives a Bedrock
 *   batch a folder of its own; with it off, the output defaults to the
 *   input's folder, in the pinned bucket.
 * - createFinetune: `training_file` and `validation_file` must be in the
 *   pinned bucket; a Bedrock `output_file` too, and when it is left out
 *   the default the provider derives (the training file's folder plus
 *   `suffix`) is checked as well. Vertex AI tuning jobs have no output
 *   location of their own.
 *
 * Bucket names are compared exactly (S3 and GCS names are lower case).
 * A provider without a pin, a key without `storage_buckets`, and `pool`
 * keys (the pool's admin key) behave as before. Pinning does not depend on
 * PS_VIRTUAL_KEYS_OBJECT_ISOLATION. Only writes are pinned: a key still
 * reads its own objects wherever they are (object isolation decides which).
 */
import type { Context } from 'hono';
import { errorBody } from '../psOidc/identity';
import { virtualKeyOfContext } from './index';
import { isolationRefused } from './isolationEvents';

export const BUCKET_NOT_ALLOWED = 'virtual_key_storage_bucket_not_allowed';

/** Provider -> the provider option that names an upload's bucket, and the
 * URI scheme of its storage. */
export const BUCKET_PROVIDERS: Record<
  string,
  { option: 'awsS3Bucket' | 'vertexStorageBucketName'; scheme: string }
> = {
  bedrock: { option: 'awsS3Bucket', scheme: 's3' },
  'vertex-ai': { option: 'vertexStorageBucketName', scheme: 'gs' },
};

/** The bucket pinned for this call's provider, for a `key`-scoped key. */
export function pinnedBucket(
  c: Context,
  provider: string | undefined
): string | undefined {
  const p = (provider ?? '').toLowerCase();
  if (!BUCKET_PROVIDERS[p]) return undefined;
  const vk = virtualKeyOfContext(c)?.virtualKey;
  if (!vk || vk.object_scope === 'pool') return undefined;
  const pinned = vk.storage_buckets?.[p];
  return typeof pinned === 'string' && pinned ? pinned : undefined;
}

/**
 * The bucket of a storage URI as the provider reads it, or undefined when
 * the value is not a `<scheme>://<bucket>/...` URI. `decode`: decoded once
 * first, as the Bedrock and Vertex AI transforms do for file ids; values
 * the provider takes as given (a Bedrock `output_data_config` or
 * `output_file` object) are read raw.
 */
export function bucketOf(
  value: unknown,
  scheme: string,
  decode = true
): string | undefined {
  if (typeof value !== 'string') return undefined;
  let uri = value;
  if (decode)
    try {
      uri = decodeURIComponent(value);
    } catch {
      return undefined;
    }
  const m = /^([a-z0-9]+):\/\/([^/?#\s]+)\//i.exec(uri);
  if (!m || m[1].toLowerCase() !== scheme) return undefined;
  return m[2];
}

/** The S3 URI of a Bedrock output location as sent: a string, `{s3Uri}`
 * (fine-tuning) or `{s3OutputDataConfig: {s3Uri}}` (batches). */
function s3UriOf(value: unknown): unknown {
  if (typeof value === 'string') return value;
  if (!value || typeof value !== 'object' || Array.isArray(value))
    return undefined;
  const v = value as Record<string, any>;
  if (v.s3OutputDataConfig !== undefined) return v.s3OutputDataConfig?.s3Uri;
  return v.s3Uri;
}

function refused(c: Context, what: string): Response {
  isolationRefused(c, BUCKET_NOT_ALLOWED, 400);
  return c.json(
    errorBody(
      `${what} must be in the storage bucket pinned on this virtual key`,
      'invalid_request_error',
      BUCKET_NOT_ALLOWED
    ),
    400
  );
}

/** The value the provider transform gets for `key` (provider default). */
const DEFAULT = 'portkey-default';

/**
 * Checks (and fills in) the bucket of an upload, batch or fine-tuning job
 * against the pin. Returns the provider options to send (with the pinned
 * bucket for an upload), or a 400. Without a pin, `providerOption` as
 * given.
 */
export function storageBucketDenied<T extends Record<string, any>>(
  c: Context,
  fn: string,
  providerOption: T,
  requestBody: unknown
): T | Response {
  if (!['uploadFile', 'createBatch', 'createFinetune'].includes(fn))
    return providerOption;
  const p = String(providerOption.provider ?? '').toLowerCase();
  const pinned = pinnedBucket(c, p);
  if (!pinned) return providerOption;
  const { option, scheme } = BUCKET_PROVIDERS[p];
  if (fn === 'uploadFile') {
    const asked = providerOption[option];
    if (asked !== undefined && asked !== null && asked !== '') {
      if (asked !== pinned) return refused(c, 'The upload bucket');
      return providerOption;
    }
    return { ...providerOption, [option]: pinned };
  }
  const body =
    requestBody && typeof requestBody === 'object'
      ? (requestBody as Record<string, any>)
      : {};
  const override = (providerOption.overrideParams ?? {}) as Record<string, any>;
  // As the request is built: `{...body, ...overrideParams}`; a key present
  // with any value (even null) is sent.
  const has = (k: string) => k in override || k in body;
  const sent = (k: string) => (k in override ? override[k] : body[k]);
  const inPinned = (v: unknown, decode = true) =>
    bucketOf(v, scheme, decode) === pinned;

  if (fn === 'createBatch') {
    if (!inPinned(sent('input_file_id')))
      return refused(c, "The batch's input file");
    if (has('output_data_config')) {
      const out = sent('output_data_config');
      // Vertex AI decodes a string; Bedrock sends the object as given.
      const ok =
        out === DEFAULT ||
        (p === 'vertex-ai'
          ? out === '' || out === null || inPinned(out)
          : inPinned(s3UriOf(out), false));
      if (!ok) return refused(c, "The batch's output location");
    }
    return providerOption;
  }

  // createFinetune: the training and validation files (decoded by both
  // providers), and Bedrock's output (as given, or next to the training
  // file under `suffix` by default).
  const training = sent('training_file');
  if (!inPinned(training)) return refused(c, "The job's training file");
  if (has('validation_file')) {
    const v = sent('validation_file');
    if (v !== undefined && v !== null && v !== '' && !inPinned(v))
      return refused(c, "The job's validation file");
  }
  if (p === 'bedrock') {
    const out = sent('output_file');
    if (has('output_file') && out !== DEFAULT) {
      if (!inPinned(s3UriOf(out), false))
        return refused(c, "The job's output location");
    } else {
      // bedrock/createFinetune.ts output_file default.
      const t = decodeURIComponent(String(training));
      const derived = t.substring(0, t.lastIndexOf('/') + 1) + sent('suffix');
      if (!inPinned(derived, false))
        return refused(c, "The job's output location");
    }
  }
  return providerOption;
}
