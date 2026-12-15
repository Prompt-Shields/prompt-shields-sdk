/**
 * PS fork (#343): exact path and id shapes that object isolation
 * (./objects.ts) lets through for a `key`-scoped virtual key. Kept apart
 * from objects.ts so each shape can be read (and reviewed) on its own.
 */

/** Publisher model calls on Vertex AI (`...:<method>`), lower-cased. */
const VERTEX_PUBLISHER_CALL =
  /^[^:]+:(?:generatecontent|streamgeneratecontent|counttokens|rawpredict|streamrawpredict|predict)$/;

/**
 * Whether a native Vertex AI path (`projects/...`, decoded, split and
 * lower-cased, API version already stripped) is a model call a key-scoped
 * key may make. Exactly, and nothing else under `projects/`:
 *
 * - POST `projects/{p}/locations/{l}/publishers/{pub}/models/{m}:{method}`
 *   with method generateContent, streamGenerateContent, countTokens,
 *   rawPredict, streamRawPredict (Claude on Vertex AI) or predict
 *   (embeddings);
 * - POST `projects/{p}/locations/{l}/endpoints/openapi/chat/completions`
 *   (the OpenAI-compatible endpoint; not a tuned `endpoints/{id}`).
 *
 * The body is still checked for references by the caller.
 */
export function vertexModelCall(method: string, lower: string[]): boolean {
  if (method !== 'POST' || lower[0] !== 'projects' || lower[2] !== 'locations')
    return false;
  if (lower.length !== 8 || !lower[1] || !lower[3]) return false;
  if (lower[4] === 'publishers')
    return (
      !!lower[5] &&
      lower[6] === 'models' &&
      VERTEX_PUBLISHER_CALL.test(lower[7])
    );
  return (
    lower[4] === 'endpoints' &&
    lower[5] === 'openapi' &&
    lower[6] === 'chat' &&
    lower[7] === 'completions'
  );
}

/** A file id that is an encoded S3 / GCS URI (Bedrock, Vertex AI files). */
const ENCODED_STORAGE_ID = /^(?:s3|gs)%3a%2f%2f[^%]/i;

/**
 * Whether a raw file id segment may hold encoded slashes: an encoded
 * storage URI (`s3%3A%2F%2Fbucket%2Fkey`), compared raw as recorded. Not
 * one whose decoded key holds `/content` (Bedrock reads a file's content
 * by cutting the first `/content` out of the decoded id, which would name
 * another object) or any `%2e` / `%5c` (refused by the caller anyway).
 */
export function encodedStorageFileId(raw: string): boolean {
  if (!ENCODED_STORAGE_ID.test(raw) || /%2e|%5c|\\/i.test(raw)) return false;
  let dec: string;
  try {
    dec = decodeURIComponent(raw);
  } catch {
    return false;
  }
  if (dec.toLowerCase().includes('/content')) return false;
  // One object however a handler builds its URL from the decoded id: no
  // second encoding, query, fragment, another `scheme://` (the Vertex AI
  // handlers used to drop every `gs://` in an id), empty or dot segments.
  const rest = dec.slice(dec.indexOf('://') + 3);
  // eslint-disable-next-line no-control-regex
  if (/[?#%\\\u0000-\u001f\u007f]|:\/\//.test(rest)) return false;
  // A folder (trailing `/`) stays a well-formed id: never recorded, 404.
  const segs = rest.split('/');
  if (segs.length > 1 && segs[segs.length - 1] === '') segs.pop();
  return segs.every((s) => s !== '' && s !== '.' && s !== '..');
}

/** A UUID as crypto.randomUUID() makes it (pinBatchOutput). */
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
/** A Bedrock model invocation job id (the end of its ARN). */
const BEDROCK_JOB_ID = /^[a-z0-9]{1,64}$/i;
const BEDROCK_JOB_ARN =
  /^arn:aws[a-z-]*:bedrock:[^:/]*:[^:/]*:model-invocation-job\/([^/]+)$/i;

function decoded(s: unknown): string | undefined {
  if (typeof s !== 'string' || !s) return undefined;
  try {
    return decodeURIComponent(s);
  } catch {
    return undefined;
  }
}

/**
 * The exact output files of a Bedrock batch whose output folder is the
 * per-job folder pinBatchOutput gives a key-scoped key's batch
 * (`<input folder><uuid>/`), from an answer about the batch (id = encoded
 * job ARN, input_file_id and output_file_id = encoded S3 URIs).
 *
 * Bedrock writes `<output folder><job id>/<input file name>.out` and
 * `<output folder><job id>/manifest.json.out`; those two ids (encoded, as
 * the files route takes them) are returned, so the batch's owner can read
 * them through `/v1/files/{id}/content`. Nothing is returned for any other
 * output folder (a shared or caller-chosen one), and never the folder
 * itself: it stays a prefix id, unrecorded and refused as a reference.
 */
export function pinnedBedrockBatchOutputs(batch: any): string[] {
  if (!batch || typeof batch !== 'object') return [];
  const arn = decoded(batch.id);
  const input = decoded(batch.input_file_id);
  const output = decoded(batch.output_file_id);
  if (!arn || !input || !output) return [];
  const job = BEDROCK_JOB_ARN.exec(arn)?.[1];
  if (!job || !BEDROCK_JOB_ID.test(job)) return [];
  if (!/^s3:\/\/[^/]+\//.test(input) || input.includes('*')) return [];
  const cut = input.lastIndexOf('/');
  const folder = input.slice(0, cut + 1);
  const name = input.slice(cut + 1);
  if (!name) return [];
  if (!output.startsWith(folder)) return [];
  const pinned = output.slice(folder.length);
  if (!pinned.endsWith('/') || !UUID.test(pinned.slice(0, -1))) return [];
  return [`${name}.out`, 'manifest.json.out'].map((f) =>
    encodeURIComponent(`${output}${job}/${f}`)
  );
}

/**
 * Whether a request's query string could move the object id a provider
 * handler reads: a `/` or `\`, raw or encoded. Handlers have read ids by
 * splitting the whole request URL (query included) on `/`, so
 * `/v1/files/<own id>/content?x=/<other id>/y` named another object than
 * the one checked. Refused on object routes for key-scoped keys.
 */
export function ambiguousQuery(url: string): boolean {
  const at = url.indexOf('?');
  if (at === -1) return false;
  const query = url.slice(at + 1).split('#')[0];
  return /[/\\]|%2f|%5c/i.test(query);
}

function pathSegments(pathname: string): string[] {
  let dec = pathname;
  try {
    dec = decodeURIComponent(pathname);
  } catch {
    /* as sent: the caller refuses it */
  }
  return dec.toLowerCase().split(/[/\\]/).filter(Boolean);
}

/** A request path under Vertex AI `projects/` (a model call, once
 * classifyObjectRoute let it through). */
export const vertexProjectsPath = (pathname: string) =>
  pathSegments(pathname).includes('projects');

/** The Vertex AI OpenAI-compatible endpoint
 * (`projects/{p}/locations/{l}/endpoints/openapi/chat/completions`). */
export function vertexOpenApiPath(pathname: string): boolean {
  const s = pathSegments(pathname);
  const i = s.indexOf('projects');
  return (
    i !== -1 &&
    s.length - i === 8 &&
    s.slice(i + 4).join('/') === 'endpoints/openapi/chat/completions'
  );
}

/**
 * Publishers whose Model-as-a-Service models the OpenAI-compatible
 * endpoint serves: the gateway's own Vertex AI publishers (`google`,
 * `meta`, `mistralai`, `anthropic`; providers/google-vertex-ai) and the
 * other Vertex AI MaaS publishers.
 */
export const VERTEX_PUBLISHERS = new Set([
  'google',
  'meta',
  'mistralai',
  'anthropic',
  'deepseek-ai',
  'qwen',
  'openai',
  'ai21',
  'moonshotai',
  'minimaxai',
  'zai-org',
]);

/**
 * A model the OpenAI-compatible endpoint may run for a key-scoped key:
 * `{publisher}/{model}` with a known publisher (`google/gemini-2.5-flash`,
 * `meta/llama-4-maverick-17b-128e-instruct-maas`), never a resource name
 * (`projects/.../endpoints/{id}`, `models/{id}`: a tuned or self-deployed
 * model on the pool credential).
 */
const PUBLISHER_MODEL = /^([a-z0-9][a-z0-9-]*)\/[A-Za-z0-9][A-Za-z0-9._@-]*$/;
export function publisherModel(model: unknown): boolean {
  if (typeof model !== 'string') return false;
  const m = PUBLISHER_MODEL.exec(model);
  return !!m && VERTEX_PUBLISHERS.has(m[1]);
}
