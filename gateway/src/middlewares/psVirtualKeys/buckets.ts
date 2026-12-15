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
 *   pinned bucket (400 otherwise). Bedrock output already follows the input
 *   (./objects.ts pinBatchOutput); a Vertex AI `output_data_config` must be
 *   a `gs://` URI in the pinned bucket.
 *
 * Bucket names are compared exactly (S3 and GCS names are lower case).
 * A provider without a pin, a key without `storage_buckets`, and `pool`
 * keys (the pool's admin key) behave as before. Pinning does not depend on
 * PS_VIRTUAL_KEYS_OBJECT_ISOLATION. Fine-tuning jobs (`training_file`, the
 * output next to it) are not covered.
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
 * The bucket of a storage URI as the provider reads it (decoded once, as
 * the Bedrock and Vertex AI batch transforms do), or undefined when the
 * value is not a `<scheme>://<bucket>/...` URI.
 */
export function bucketOf(value: unknown, scheme: string): string | undefined {
  if (typeof value !== 'string') return undefined;
  let uri: string;
  try {
    uri = decodeURIComponent(value);
  } catch {
    return undefined;
  }
  const m = /^([a-z0-9]+):\/\/([^/?#\s]+)\//i.exec(uri);
  if (!m || m[1].toLowerCase() !== scheme) return undefined;
  return m[2];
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

/**
 * Checks (and fills in) the bucket of an upload or batch against the pin.
 * Returns the provider options to send (with the pinned bucket for an
 * upload), or a 400. Without a pin, `providerOption` as given.
 */
export function storageBucketDenied<T extends Record<string, any>>(
  c: Context,
  fn: string,
  providerOption: T,
  requestBody: unknown
): T | Response {
  if (fn !== 'uploadFile' && fn !== 'createBatch') return providerOption;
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
  // As the request is built: `{...body, ...overrideParams}`.
  const sent = (k: string) => (k in override ? override[k] : body[k]);
  const input = sent('input_file_id');
  if (bucketOf(input, scheme) !== pinned)
    return refused(c, "The batch's input file");
  if (p === 'vertex-ai') {
    const output = sent('output_data_config');
    if (
      output !== undefined &&
      output !== null &&
      output !== '' &&
      bucketOf(output, scheme) !== pinned
    )
      return refused(c, "The batch's output location");
  }
  return providerOption;
}
