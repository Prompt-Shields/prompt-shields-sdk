/**
 * PS fork (#343): where a Vertex AI batch made by a `key`-scoped virtual
 * key writes its output, and which of its output files are recorded as the
 * key's (./objects.ts pinBatchOutput and derived; see
 * docs/guides/gateway-virtual-keys.mdx, "Vertex AI batch output").
 *
 * Vertex AI writes a batch's output under `outputConfig.gcsDestination.
 * outputUriPrefix`, in a directory it names
 * (`<prefix>/prediction-<model>-<create time>/`), and the gateway answers
 * with `output_file_id = <that directory>/predictions.jsonl` (chat) or
 * `/000000000000.jsonl` (embeddings). Left to the caller, the prefix could
 * be any bucket the pool credential writes to, and any string Vertex AI
 * accepts there became an id the gateway recorded as the key's; the
 * default (the input file's folder, the bucket root for gateway uploads)
 * is shared by every key. So, for a key-scoped key:
 *
 * - the prefix is pinned to `<input file's folder><uuid>/` (as for Bedrock);
 *   `output_data_config`, and `provider_options` other than
 *   {@link PROVIDER_OPTIONS_ALLOWED}, are refused (400);
 * - the create records, with the batch, marker objects naming the uuid
 *   (vertexBatchMarkers);
 * - only these output files are recorded: `<folder><uuid>/prediction-.../
 *   (predictions|000000000000).jsonl`, with `<folder>` the input file's
 *   folder and `<uuid>` the one recorded for this batch, all of it a
 *   canonical `gs://` URI (canonicalGcsUri). The form without a uuid
 *   (`<folder>prediction-...`, what batches made before the pin wrote) only
 *   for a batch with no pinned marker. The prefix itself (the batch's
 *   `error_file_id`) is a folder: never recorded;
 * - `GET /v1/batches/{id}/output` reads only a directory of that shape.
 */

/** A UUID as crypto.randomUUID() makes it. */
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
/** A GCS bucket name (3-222 characters, dotted names included). */
const BUCKET = /^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$/;
/** The directory Vertex AI makes under the prefix for one job. */
const PREDICTION_DIR = /^prediction-[^/]+$/;
/** The output files the gateway names (google-vertex-ai GoogleToOpenAIBatch). */
export const VERTEX_PREDICTION_FILES = new Set([
  'predictions.jsonl',
  '000000000000.jsonl',
]);

/**
 * `provider_options` keys (compared lower-cased, without `_`) a key-scoped
 * key may pass on a Vertex AI batch. Anything else could name another
 * input or output (`input_config` / `output_config`, which Vertex AI reads
 * like their camelCase forms, BigQuery sources and destinations), another
 * identity (`service_account`) or another model.
 */
export const PROVIDER_OPTIONS_ALLOWED = new Set([
  'labels',
  'modelparameters',
  'dedicatedresources',
  'manualbatchtuningparameters',
  'disablecontainerlogging',
]);

function decoded(s: unknown): string | undefined {
  if (typeof s !== 'string' || !s) return undefined;
  try {
    return decodeURIComponent(s);
  } catch {
    return undefined;
  }
}

/**
 * A `gs://bucket/path` URI that names exactly one object (or, with
 * `folder`, one folder ending in `/`) however it is read: lower-case
 * scheme, a valid bucket name, non-empty path segments other than `.` and
 * `..`, and none of `?`, `#`, `%` (a second encoding), `\`, `*`, another
 * `://`, whitespace or control characters. The provider handlers build
 * `https://storage.googleapis.com/<bucket>/<path>` from these without
 * re-encoding them, so anything looser could name another object.
 */
export function canonicalGcsUri(uri: string, folder = false): boolean {
  if (!uri.startsWith('gs://')) return false;
  const rest = uri.slice('gs://'.length);
  // eslint-disable-next-line no-control-regex
  if (/[?#%\\*\s\u0000-\u001f\u007f]|:\/\//.test(rest)) return false;
  const segs = rest.split('/');
  if (folder) {
    if (segs.pop() !== '') return false;
  }
  const [bucket, ...path] = segs;
  if (!BUCKET.test(bucket) || bucket.includes('..')) return false;
  if (!folder && !path.length) return false;
  return path.every((s) => s !== '' && s !== '.' && s !== '..');
}

/** The folder (ending in `/`) of a canonical `gs://` file URI. */
export function gcsFolderOf(fileUri: string): string | undefined {
  if (!canonicalGcsUri(fileUri)) return undefined;
  return fileUri.slice(0, fileUri.lastIndexOf('/') + 1);
}

/** Whether an answer about a batch names `gs://` files (a Vertex AI batch). */
export function gcsBatch(batch: any): boolean {
  if (!batch || typeof batch !== 'object') return false;
  return [batch.input_file_id, batch.output_file_id, batch.error_file_id].some(
    (v) => /^\s*gs:\/\//i.test(decoded(v) ?? '')
  );
}

/**
 * The shape of `outputDir` (a `gs://` directory, no trailing `/`) when it
 * is the directory Vertex AI made for a batch whose input file is
 * `inputUri`: `<input folder><uuid>/prediction-...` (`uuid` set) or, for
 * batches made before the pin, `<input folder>prediction-...` (`uuid`
 * null); canonical. Undefined for anything else.
 */
export function vertexOutputDir(
  inputUri: unknown,
  outputDir: unknown
): { uuid: string | null } | undefined {
  if (typeof inputUri !== 'string' || typeof outputDir !== 'string')
    return undefined;
  const folder = gcsFolderOf(inputUri);
  if (!folder || !canonicalGcsUri(outputDir)) return undefined;
  if (!outputDir.startsWith(folder)) return undefined;
  const rest = outputDir.slice(folder.length).split('/');
  let uuid: string | null = null;
  if (rest.length === 2) {
    uuid = rest.shift() as string;
    if (!UUID.test(uuid)) return undefined;
  }
  return rest.length === 1 && PREDICTION_DIR.test(rest[0])
    ? { uuid }
    : undefined;
}

/** A batch id that can sit in a marker id. */
const BATCH_ID = /^[A-Za-z0-9._-]{1,128}$/;

/**
 * Marker objects recorded with a Vertex AI batch the gateway pinned, as the
 * batch owner's (object ids only; the collector stores nothing else):
 * `pinned` says the batch was made with a pinned folder (so the pre-pin
 * shape is never accepted for it), `prefix` names the folder's uuid (so only
 * that folder is). Undefined for a batch id that cannot be one.
 */
export function vertexBatchMarkers(
  batchId: unknown,
  uuid?: string
): { pinned: string; prefix?: string } | undefined {
  if (typeof batchId !== 'string' || !BATCH_ID.test(batchId)) return undefined;
  return {
    pinned: `ps-vertex-batch-pinned:${batchId}`,
    ...(uuid && UUID.test(uuid)
      ? { prefix: `ps-vertex-batch-output:${batchId}:${uuid}` }
      : {}),
  };
}
export const MARKER_TYPES = {
  pinned: 'batch.output_pinned',
  prefix: 'batch.output_prefix',
};

/**
 * Whether a directory shape is the one recorded for the batch: its uuid's
 * marker owned by `me`, or (no uuid) no pinned marker recorded at all.
 */
export function markersAllow(
  owners: Map<string, string>,
  me: string,
  batchId: unknown,
  shape: { uuid: string | null }
): boolean {
  const m = vertexBatchMarkers(batchId, shape.uuid ?? undefined);
  if (!m) return false;
  if (shape.uuid) return !!m.prefix && owners.get(m.prefix) === me;
  return !owners.has(m.pinned);
}

/**
 * The output file of a Vertex AI batch that may be recorded as its owner's,
 * from an answer about it (input_file_id and output_file_id: encoded
 * `gs://` URIs): output_file_id when it is a prediction file in a directory
 * of vertexOutputDir's shape. Whether that directory is the batch's own is
 * checked against its markers (markersAllow) before it is recorded.
 */
export function vertexBatchOutputCandidate(
  batch: any
): { fileId: string; uuid: string | null } | undefined {
  if (!batch || typeof batch !== 'object') return undefined;
  const input = decoded(batch.input_file_id);
  const output = decoded(batch.output_file_id);
  if (!input || !output || !canonicalGcsUri(output)) return undefined;
  const cut = output.lastIndexOf('/');
  if (!VERTEX_PREDICTION_FILES.has(output.slice(cut + 1))) return undefined;
  const shape = vertexOutputDir(input, output.slice(0, cut));
  if (!shape) return undefined;
  return { fileId: encodeURIComponent(output), uuid: shape.uuid };
}

/**
 * The uuid of the folder a create answer names as its output
 * (output_file_id = the encoded prefix `<input folder><uuid>/`), when it is
 * one of `pinned` (the uuids pinBatchOutput chose for this request).
 */
export function createdPrefixUuid(
  batch: any,
  pinned: readonly string[]
): string | undefined {
  if (!batch || typeof batch !== 'object') return undefined;
  const folder = gcsFolderOf(decoded(batch.input_file_id) ?? '');
  const output = decoded(batch.output_file_id);
  if (!folder || !output) return undefined;
  return pinned.find((u) => output === `${folder}${u}/`);
}

export type VertexPin =
  | { ok: true; body: Record<string, any>; uuid?: string }
  | { ok: false; message: string; code: string };

/** 400 reason for a batch input that is missing or not one string. */
export const INPUT_NOT_STRING =
  'input_file_id must be one file id (a string) with this virtual key';

/**
 * A Vertex AI batch body for a key-scoped key, its output pinned to
 * `<input folder><uuid>/` (module doc), or the reason it is refused.
 */
export function pinVertexBatch(
  body: Record<string, any>,
  overrideParams: Record<string, any> | undefined
): VertexPin {
  if (
    body.output_data_config !== undefined ||
    overrideParams?.output_data_config !== undefined
  )
    return {
      ok: false,
      message:
        'output_data_config cannot be set with this virtual key: each batch writes to a folder of its own',
      code: 'virtual_key_object_name_not_allowed',
    };
  const options = body.provider_options;
  if (options !== undefined) {
    const plain =
      options !== null &&
      typeof options === 'object' &&
      !Array.isArray(options);
    const refused = plain
      ? Object.keys(options).find(
          (k) =>
            !PROVIDER_OPTIONS_ALLOWED.has(k.toLowerCase().replace(/_/g, ''))
        )
      : 'provider_options';
    if (refused !== undefined)
      return {
        ok: false,
        message: `provider_options.${refused.slice(0, 64)} cannot be set on a batch with this virtual key`,
        code: 'virtual_key_object_name_not_allowed',
      };
  }
  // Missing, not a string (an array is stringified by the provider
  // transform), empty or undecodable: refused, never sent unpinned.
  const input = decoded(overrideParams?.input_file_id ?? body.input_file_id);
  if (input === undefined)
    return {
      ok: false,
      message: INPUT_NOT_STRING,
      code: 'virtual_key_object_refs_unverified',
    };
  const folder = gcsFolderOf(input);
  if (!folder)
    return {
      ok: false,
      message:
        'The batch input file is not a plain gs:// object URI, so its output cannot be pinned for this virtual key',
      code: 'virtual_key_object_refs_unverified',
    };
  const uuid = crypto.randomUUID();
  return {
    ok: true,
    body: { ...body, output_data_config: `${folder}${uuid}/` },
    uuid,
  };
}
