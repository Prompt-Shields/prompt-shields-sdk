/**
 * PS fork (#343): provider objects are private to the virtual key that
 * created them (see docs/guides/gateway-virtual-keys.mdx, "Files, batches
 * and other provider objects").
 *
 * Virtual keys share pool credentials, and a provider scopes files,
 * batches, stored responses, fine-tuning jobs, vector stores, ... to the
 * provider account, not to our keys: without this, any key on the same
 * credential could list, read, cancel or delete what another key created.
 *
 * With PS_VIRTUAL_KEYS_ENABLED (and unless PS_VIRTUAL_KEYS_OBJECT_ISOLATION
 * is false), for a call made with a virtual key whose `object_scope` is
 * `key` (the default):
 *
 * - Create (POST on a collection, 2xx): the id in the answer is recorded as
 *   the key's (./objectStore.ts, in the collector) before the answer is
 *   returned; a streamed Responses create is held until the id in its first
 *   event is recorded. If the id already belongs to another key the answer
 *   is withheld (409). If the collector cannot record it after retries, the
 *   answer is returned with `x-ps-virtual-key-object: unrecorded` and
 *   nobody but a `pool` key can reach the object (fail closed).
 * - Objects a provider makes for an owned object are recorded too, when an
 *   answer about the owned object names them: a batch's output and error
 *   files, a fine-tuning job's result files and model, an upload's file, a
 *   thread made by POST /threads/runs.
 * - Access by id (retrieve, content, cancel, delete, sub-resources): only
 *   when the key owns the id; otherwise 404 `virtual_key_object_not_found`
 *   (another key's object and an unknown one answer the same).
 * - Lists: items the key does not own are dropped (first_id / last_id
 *   name the first and last remaining items, never another key's id). An
 *   unreadable list is withheld (502).
 * - Ids referenced in the body (input_file_id, file_id(s), training_file,
 *   previous_response_id, vector_store_ids, assistant_id, conversation,
 *   skill_id, `{type: "file_id", id}`, Gemini Files API fileUri, ...;
 *   collectRefs) and a fine-tuned model run (`ft:...` and its checkpoints,
 *   Azure `.ft-`) must be the key's too (404). Any body that looks like
 *   JSON is read as JSON whatever its Content-Type (the handlers do);
 *   Bedrock custom / provisioned ARNs and Vertex AI tuned endpoints too
 *   (./customModels.ts, also in a pass-through `/model/{id}/...` path);
 *   checked again in tryPost on what each target sends (targetRefsDenied),
 *   and on every line of an OpenAI / Azure OpenAI batch input file, whose
 *   own id is checked before it is read (handlers/virtualKeyBatchInput.ts).
 * - S3 / GCS URIs and Gemini file URLs are references wherever they are.
 *   A caller-chosen storage name for an upload (the id on Bedrock and
 *   Vertex AI) is refused (400), so ids cannot be claimed before upload;
 *   so is an `audio/*` body outside `/v1/audio/*`.
 * - A Bedrock or Vertex AI batch writes to a folder of its own
 *   (pinBatchOutput); of a Vertex AI batch's output, only the prediction
 *   file Vertex AI writes there is recorded (./vertexBatchOutput.ts).
 * - Routes that cannot be isolated are refused (403): provider admin APIs
 *   (`organization(s)`), `realtime/*` (sessions and client secrets mint
 *   provider credentials that work without the gateway), every path
 *   under another API version (Gemini `v1beta/...`) but model calls, and
 *   every Vertex AI `projects/...` path but model calls (objectShapes.ts).
 * - Ambiguous paths (encoded `.`, `\` or `/` other than in a batch id or
 *   an encoded storage URI file id, dot segments, `/v1/proxy` anywhere but
 *   the start) on these routes, and encoded `/` or `\` under `projects/`:
 *   400.
 * - The collector unreachable when an owner must be read: 503 (fail closed).
 *
 * A key with `object_scope: pool` (the pool's admin key) skips every check
 * and reaches every object its credentials reach, including objects of
 * unknown owner (made outside the gateway, before ownership was recorded,
 * or by a deleted key); what it creates is still recorded as its own.
 *
 * Covered collections (FAMILIES): files, batches, responses, fine-tuning
 * jobs and checkpoints, stored chat completions, vector stores, assistants,
 * threads, conversations, containers, uploads, evals, videos, Anthropic
 * message batches and skills, and DELETE of a fine-tuned model. Other
 * provider resources reached through the pass-through proxy are not
 * isolated. Ids only: no object content is stored.
 */
import { Context, Next } from 'hono';
import { env } from 'hono/adapter';
import { errorBody } from '../psOidc/identity';
import { virtualKeySettings, VirtualKeySettings } from './resolver';
import {
  BATCH_FILE_PROVIDERS,
  virtualKeyOfContext,
  VirtualKeyContext,
} from './index';
import {
  defaultObjectStore,
  ObjectOwnerStore,
  ObjectRecord,
} from './objectStore';
import { isolationRefused } from './isolationEvents';
import {
  bedrockFoundationMismatch,
  bedrockModelRefs,
  checkpointRecords,
  customModelRef,
  modelValueUnverifiable,
  isCheckpointList,
  MODEL_KEYS,
  pathModelRefs,
  tunedEndpointRecords,
} from './customModels';
import {
  ambiguousQuery,
  encodedStorageFileId,
  pinnedBedrockBatchOutputs,
  publisherModel,
  vertexModelCall,
  vertexOpenApiPath,
  vertexProjectsPath,
} from './objectShapes';
import {
  createdPrefixUuid,
  gcsBatch,
  MARKER_TYPES,
  markersAllow,
  pinVertexBatch,
  vertexBatchMarkers,
  vertexBatchOutputCandidate,
  vertexOutputDir,
} from './vertexBatchOutput';

export const OBJECT_SCOPE_POOL = 'pool';
export const UNRECORDED_HEADER = 'x-ps-virtual-key-object';
/** How much of a streamed Responses create is read to find its id. */
export const STREAM_SCAN_LIMIT = 64 * 1024;
/** Referenced ids one request (or batch input file) may carry. */
export const MAX_REFS = 1000;
const MAX_NODES = 200_000;
const MAX_DEPTH = 64;

interface Family {
  path: string[];
  type: string;
  /** Batches: ids may hold encoded slashes (Bedrock job ARNs). */
  encodedSlashIds?: boolean;
  /** POST on the collection is a model call, not a create. */
  createIsCall?: boolean;
  /** Never created through the gateway: POST on the collection refused. */
  noCreate?: boolean;
  /** Collection sub-paths that are not object ids. */
  notObjects?: string[];
  /** Only these methods address objects (others pass through). */
  methods?: string[];
}

export const FAMILIES: Family[] = [
  { path: ['files'], type: 'file' },
  { path: ['batches'], type: 'batch', encodedSlashIds: true },
  { path: ['responses'], type: 'response', notObjects: ['input_tokens'] },
  { path: ['fine_tuning', 'jobs'], type: 'fine_tuning.job' },
  {
    path: ['fine_tuning', 'checkpoints'],
    type: 'fine_tuning.checkpoint',
    noCreate: true,
  },
  {
    path: ['chat', 'completions'],
    type: 'chat.completion',
    createIsCall: true,
  },
  { path: ['vector_stores'], type: 'vector_store' },
  { path: ['assistants'], type: 'assistant' },
  { path: ['threads'], type: 'thread' },
  { path: ['conversations'], type: 'conversation' },
  { path: ['containers'], type: 'container' },
  { path: ['uploads'], type: 'upload' },
  { path: ['evals'], type: 'eval' },
  { path: ['videos'], type: 'video' },
  { path: ['messages', 'batches'], type: 'message_batch' },
  { path: ['skills'], type: 'skill' },
  // GET /v1/models/{id} is catalog metadata; DELETE removes a fine-tuned
  // model, recorded as its job's owner's.
  { path: ['models'], type: 'model', methods: ['DELETE'] },
];

/** Provider routes a `key`-scoped virtual key may not use at all. */
export const REFUSED_PREFIXES: string[][] = [
  ['realtime'],
  ['organization'],
  ['organizations'],
  // Gemini's resumable uploads (`/upload/v1beta/files`).
  ['upload'],
];

export type ObjectRoute =
  | { kind: 'none' }
  | { kind: 'invalid' }
  | { kind: 'refuse' }
  | { kind: 'create'; type: string }
  | { kind: 'list'; type: string }
  | { kind: 'access'; type: string; id: string };

const NONE: ObjectRoute = { kind: 'none' };
const INVALID: ObjectRoute = { kind: 'invalid' };
const REFUSE: ObjectRoute = { kind: 'refuse' };

const startsWith = (segs: string[], prefix: string[]) =>
  prefix.every((p, i) => segs[i] === p);

function decodeSegment(s: string): string {
  try {
    return decodeURIComponent(s);
  } catch {
    return '\u0000';
  }
}

/** The model calls allowed under another API version (Gemini). */
const VERSIONED_MODEL_CALL =
  /^[^:]+:(?:generatecontent|streamgeneratecontent|counttokens)$/;

/** An API version segment: v1, v2, v1beta, v1alpha2, ... */
const VERSION = /^v\d+(?:[a-z]+\d*)?$/;

/**
 * Leading version segments skipped: Anthropic's proxy collapses `/v1/v1/`
 * to `/v1/`, so `/v1/v1/files/x` reaches `/files/x`. `other` is set when
 * one of them is not `v1` (Gemini's `v1beta`, ...): those APIs' objects
 * are not isolated, so their object routes are refused.
 */
function stripVersion(raw: string[]): { segs: string[]; other: boolean } {
  let i = 0;
  let other = false;
  for (; i < raw.length; i++) {
    const s = decodeSegment(raw[i]).toLowerCase();
    if (!VERSION.test(s)) break;
    if (s !== 'v1') other = true;
  }
  return { segs: raw.slice(i), other };
}

/**
 * What a request addresses, from its method and raw URL path. Collection
 * names are matched decoded and case-insensitively (a provider or Hono may
 * decode `%65`); ids are compared raw, exactly as recorded.
 */
export function classifyObjectRoute(
  method: string,
  pathname: string
): ObjectRoute {
  const m = method.toUpperCase();
  if (!pathname.startsWith('/v1/')) return NONE;
  // The proxy cuts the first `/v1/proxy` wherever it is
  // (handlers/proxyGuardrails.ts stripProxyEndpointPath).
  const proxyAt = pathname.indexOf('/v1/proxy');
  let rest: string;
  if (proxyAt === -1) rest = pathname.slice(4);
  else if (
    proxyAt === 0 &&
    pathname.startsWith('/v1/proxy/') &&
    pathname.indexOf('/v1/proxy', 1) === -1
  )
    rest = pathname.slice('/v1/proxy/'.length);
  else return INVALID;
  let decoded: string;
  try {
    decoded = decodeURIComponent(rest);
  } catch {
    return INVALID;
  }
  if (decoded.includes('\u0000')) return INVALID;
  // As a server that decodes the path (and takes `\` for `/`) would see it.
  const stripped = stripVersion(decoded.split(/[/\\]/).filter(Boolean));
  const dsegs = stripped.segs;
  if (dsegs.some((s) => s === '.' || s === '..')) return INVALID;
  const lower = dsegs.map((s) => s.toLowerCase());
  if (REFUSED_PREFIXES.some((p) => startsWith(lower, p))) return REFUSE;
  // APIs under another version (Gemini's v1beta: files, cachedContents,
  // fileSearchStores, corpora, tunedModels, ...) keep objects the gateway
  // does not record: only model calls pass, the rest is refused rather
  // than shared.
  if (stripped.other) {
    // Vertex AI's OpenAI-compatible endpoint is also served under
    // `v1beta1` (Meta models); its body must name a publisher model.
    if (lower[0] === 'projects' && lower[4] === 'endpoints') {
      if (/%2f|%5c|\\/i.test(rest)) return INVALID;
      return vertexModelCall(m, lower) ? NONE : REFUSE;
    }
    return m === 'POST' &&
      lower.length === 2 &&
      lower[0] === 'models' &&
      VERSIONED_MODEL_CALL.test(lower[1])
      ? NONE
      : REFUSE;
  }
  // Vertex AI native resources (`projects/{p}/locations/{l}/...`: caches,
  // batch prediction and tuning jobs, RAG corpora, tuned endpoints, ...)
  // are not recorded either: only model calls pass (objectShapes.ts), on a
  // path the provider cannot split differently.
  if (lower[0] === 'projects') {
    if (/%2f|%5c|\\/i.test(rest)) return INVALID;
    return vertexModelCall(m, lower) ? NONE : REFUSE;
  }
  const family = FAMILIES.find((f) => startsWith(lower, f.path));
  if (!family) return NONE;
  if (family.methods && !family.methods.includes(m)) return NONE;
  // On an object route, only the ids are compared, so nothing may make the
  // provider read the path differently from how it is split here.
  const raw = stripVersion(rest.split('/').filter(Boolean)).segs;
  // Bedrock / Vertex AI file ids are encoded storage URIs: only the id
  // segment may hold an encoded `/`, and only as one (objectShapes.ts).
  const slashed = (s: string, i: number) =>
    /%2f/i.test(s) &&
    !(
      family.type === 'file' &&
      i === family.path.length &&
      encodedStorageFileId(s)
    );
  if (
    /%2e|%5c|\\/i.test(rest) ||
    (!family.encodedSlashIds && raw.some(slashed))
  )
    return INVALID;
  if (
    !startsWith(
      raw.map((s) => decodeSegment(s).toLowerCase()),
      family.path
    )
  )
    return INVALID;
  const remainder = raw.slice(family.path.length);
  const lowRem = remainder.map((s) => decodeSegment(s).toLowerCase());
  if (!remainder.length) {
    if (m === 'POST')
      return family.createIsCall
        ? NONE
        : family.noCreate
          ? REFUSE
          : { kind: 'create', type: family.type };
    if (m === 'GET') return { kind: 'list', type: family.type };
    return REFUSE;
  }
  if (remainder.length === 1 && family.notObjects?.includes(lowRem[0]))
    return NONE;
  if (
    family.type === 'thread' &&
    remainder.length === 1 &&
    lowRem[0] === 'runs' &&
    m === 'POST'
  )
    return { kind: 'create', type: 'thread.run' };
  return { kind: 'access', type: family.type, id: remainder[0] };
}

// ── Ids referenced in request bodies ─────────────────────────────────

/** Body keys whose string values (or string arrays) name provider objects. */
export const REF_KEYS = new Set([
  'file_id',
  'file_ids',
  'input_file_id',
  'training_file',
  'validation_file',
  'previous_response_id',
  'response_id',
  'assistant_id',
  'thread_id',
  'vector_store_id',
  'vector_store_ids',
  'conversation',
  'conversation_id',
  'container',
  'container_id',
  'batch_id',
  // Anthropic skills in a container (`container.skills[].skill_id`);
  // Anthropic's prebuilt skills (PREBUILT_SKILLS) are not objects of a key.
  'skill_id',
  // Gemini / Vertex AI caches, file search stores and RAG corpora: never
  // recorded, so a key-scoped key cannot use them (fail closed).
  'cached_content',
  'cachedContent',
  'fileSearchStoreNames',
  'file_search_store_names',
  'ragCorpus',
  'rag_corpus',
  'ragCorpora',
  'rag_corpora',
]);
const PREBUILT_SKILLS = new Set(['pptx', 'xlsx', 'docx', 'pdf']);
/** Gemini file references (`fileData.fileUri`): a Files API URL. */
const FILE_URI_KEYS = new Set(['file_uri', 'fileUri']);
const GEMINI_FILE_URI = /^https:\/\/generativelanguage\.googleapis\.com\//i;
/**
 * A storage location used as a reference wherever it appears (Bedrock
 * `file_url` -> s3Location, Vertex AI / Gemini `image_url.url` ->
 * fileUri, ...), as sent or URL-encoded: an S3 or GCS URI, or a Gemini
 * Files API URL. Bedrock and Vertex AI file ids are these URIs, encoded.
 */
const STORAGE_REF =
  /^(?:(?:s3|gs):\/\/|(?:s3|gs)%3a%2f%2f|https:\/\/generativelanguage\.googleapis\.com\/[^?#]*\/files\/)/i;
/** Decodings isStorageRef tries before giving up (RefsUnverifiable). */
const MAX_DECODES = 8;

/**
 * As sent, or after URL decoding until the value stops changing
 * (`%67s://`, `gs:%2F%2F`, `gs%253A...`): a handler that decodes the value
 * would read a URI. A value that does not decode as sent is not one. One
 * that stops decoding after a first decoding and would read as a storage
 * URI decoded leniently, or one that still changes after MAX_DECODES,
 * cannot be checked (RefsUnverifiable).
 */
/** Up to `n` decodings of `s` that leave a lone `%` as it is. */
function leniently(s: string, n: number): string[] {
  const out: string[] = [];
  for (let i = 0; i < n; i++) {
    const d = s
      .replace(/%(?![0-9a-f]{2})/gi, '%25')
      .replace(/(?:%[0-9a-f]{2})+/gi, (m) => {
        try {
          return decodeURIComponent(m);
        } catch {
          return m.replace(/%([0-9a-f]{2})/gi, (_, h) =>
            parseInt(h, 16) < 0x80 ? String.fromCharCode(parseInt(h, 16)) : _
          );
        }
      })
      .trim();
    if (d === s) break;
    out.push((s = d));
  }
  return out;
}

export function isStorageRef(v: string): boolean {
  let s = v.trim();
  for (let i = 0; i < MAX_DECODES; i++) {
    if (STORAGE_REF.test(s)) return true;
    let d: string;
    try {
      d = decodeURIComponent(s).trim();
    } catch {
      // Not decodable as sent: plain text. Later, unverifiable when a
      // lenient decoding of what is left would read as a storage URI;
      // otherwise plain text with a `%` (`100%25`), not a reference.
      if (
        i > 0 &&
        leniently(s, MAX_DECODES - i).some((x) => STORAGE_REF.test(x))
      )
        throw new RefsUnverifiable(
          'A request value cannot be decoded to check whether it names a storage object'
        );
      return false;
    }
    if (d === s) return false;
    s = d;
  }
  if (STORAGE_REF.test(s)) return true;
  throw new RefsUnverifiable(
    'A request value is encoded too many times to check whether it names a storage object'
  );
}

/** Subtrees that hold caller data or schemas, not references. */
const SKIP_KEYS = new Set([
  'metadata',
  'parameters',
  'input_schema',
  'schema',
  'json_schema',
  'arguments',
]);

export class RefsUnverifiable extends Error {}

/**
 * The provider object ids a JSON body references (REF_KEYS), unique.
 * Throws RefsUnverifiable for more than MAX_REFS, or a body too deep or
 * large to walk (the caller refuses rather than skip a reference).
 */
export function collectRefs(
  body: unknown,
  into: Set<string> = new Set(),
  /** Vertex AI calls: storage URIs under `parameters` (Imagen
   * `parameters.storageUri`, ...) are references too. */
  storageInParameters = false
): Set<string> {
  let nodes = 0;
  const add = (v: unknown) => {
    if (typeof v !== 'string' || !v) return;
    into.add(v);
    if (into.size > MAX_REFS)
      throw new RefsUnverifiable(`more than ${MAX_REFS} referenced objects`);
  };
  const walk = (node: unknown, depth: number, storageOnly = false) => {
    if (++nodes > MAX_NODES || depth > MAX_DEPTH)
      throw new RefsUnverifiable('request body too large to check');
    if (Array.isArray(node)) {
      for (const item of node) walk(item, depth + 1, storageOnly);
      return;
    }
    if (typeof node === 'string') {
      if (isStorageRef(node)) add(node.trim());
      return;
    }
    if (!node || typeof node !== 'object') return;
    const obj = node as Record<string, unknown>;
    if (storageOnly) {
      for (const v of Object.values(obj)) walk(v, depth + 1, true);
      return;
    }
    // A tool call's input (Anthropic tool_use, server_tool_use, ...) is the
    // model's arguments, not a reference.
    const toolUse =
      typeof obj.type === 'string' && obj.type.endsWith('tool_use');
    // `{"type": "file_id", "id": "file-..."}` (eval run data sources, ...).
    if (obj.type === 'file_id') add(obj.id);
    for (const [k, v] of Object.entries(obj)) {
      if (SKIP_KEYS.has(k) || (toolUse && k === 'input')) {
        if (storageInParameters && k === 'parameters') walk(v, depth + 1, true);
        continue;
      }
      // A fine-tuned model (in a call, a batch line, a fine-tuning job's
      // base model, a grader) belongs to the key that trained it.
      // So do custom models (./customModels.ts): Bedrock custom and
      // provisioned ARNs, Vertex AI tuned endpoints, ... A model that is
      // not a string (an array a provider coerces back to its item) cannot
      // be checked: refused.
      if (MODEL_KEYS.has(k)) {
        if (typeof v === 'string') {
          add(customModelRef(v));
          continue;
        }
        if (modelValueUnverifiable(v))
          throw new RefsUnverifiable(
            `"${k}" must be a string to be checked for this virtual key`
          );
      }
      if (FILE_URI_KEYS.has(k) && typeof v === 'string') {
        if (GEMINI_FILE_URI.test(v) || isStorageRef(v)) add(v.trim());
        continue;
      }
      if (
        k === 'skill_id' &&
        typeof v === 'string' &&
        PREBUILT_SKILLS.has(v.toLowerCase())
      )
        continue;
      if (REF_KEYS.has(k)) {
        if (typeof v === 'string') {
          if (!(k === 'container' && v === 'auto')) add(v);
          continue;
        }
        if (Array.isArray(v) && v.every((x) => typeof x === 'string')) {
          v.forEach(add);
          continue;
        }
        if (k === 'conversation' && v && typeof v === 'object')
          add((v as Record<string, unknown>).id);
      }
      walk(v, depth + 1);
    }
  };
  walk(body, 0);
  return into;
}

// ── Settings and context ─────────────────────────────────────────────

export function objectIsolationEnabled(e: Record<string, any> = {}): boolean {
  const v = String(e.PS_VIRTUAL_KEYS_OBJECT_ISOLATION ?? '')
    .trim()
    .toLowerCase();
  return !['false', '0', 'no', 'off'].includes(v);
}

interface Isolation {
  ctx: VirtualKeyContext;
  settings: VirtualKeySettings;
  pool: boolean;
}

function isolationOf(c: Context): Isolation | undefined {
  const ctx = virtualKeyOfContext(c);
  if (!ctx) return undefined;
  const e = env(c) as Record<string, any>;
  if (!objectIsolationEnabled(e)) return undefined;
  const settings = virtualKeySettings(e);
  if (!settings.enabled || settings.error !== undefined) return undefined;
  return {
    ctx,
    settings,
    pool: ctx.virtualKey.object_scope === OBJECT_SCOPE_POOL,
  };
}

/** Whether object isolation applies to this call, with a key-scoped key. */
export function keyScopedIsolation(c: Context): boolean {
  // Provider handlers are also called without a gateway context (tests).
  if (typeof (c as any)?.get !== 'function') return false;
  const iso = isolationOf(c);
  return !!iso && !iso.pool;
}

// Each refusal is also a security event (./isolationEvents.ts).
const refusedRequest = (
  c: Context,
  message: string,
  code: string,
  objectId?: string
) => {
  isolationRefused(c, code, 400, objectId);
  return c.json(errorBody(message, 'invalid_request_error', code), 400);
};

const notFound = (c: Context, message: string, objectId?: string) => {
  isolationRefused(c, 'virtual_key_object_not_found', 404, objectId);
  return c.json(
    errorBody(message, 'invalid_request_error', 'virtual_key_object_not_found'),
    404
  );
};

function unavailable(c: Context, e: unknown): Response {
  console.warn(
    `[PS virtual keys] object ownership unavailable: ${String((e as any)?.message ?? e).slice(0, 200)}`
  );
  // Not c.header(): after next() it would write to the provider's answer.
  return c.json(
    errorBody(
      'Object ownership cannot be checked right now; try again shortly',
      'server_error',
      'virtual_key_ownership_unavailable'
    ),
    503,
    { 'Retry-After': '5' }
  );
}

/**
 * An id that names many objects: a storage prefix (`s3://bucket/folder/`,
 * Bedrock's default batch output folder) or a wildcard. Never recorded
 * and never accepted as a reference: a batch reading a shared folder would
 * read every key's files in it.
 */
export function isPrefixId(id: string): boolean {
  let dec = id;
  try {
    dec = decodeURIComponent(id);
  } catch {
    /* as sent */
  }
  const t = dec.trim();
  return t.endsWith('/') || t.includes('*');
}

/** Lookup candidates for one referenced id: as sent, URL-encoded and
 * decoded (Bedrock and Vertex AI file ids are encoded storage URIs, which
 * a caller may send either way). */
function candidates(id: string): string[] {
  const out = new Set([id]);
  try {
    out.add(encodeURIComponent(id));
  } catch {
    /* lone surrogate: as sent only */
  }
  try {
    const dec = decodeURIComponent(id);
    out.add(dec);
    out.add(encodeURIComponent(dec));
  } catch {
    /* not encoded */
  }
  return [...out];
}

/**
 * A 404 (or 503) unless the key owns every referenced id: each must be
 * recorded as this key's, and none of its candidates another key's.
 */
export async function refsDenied(
  c: Context,
  refs: Iterable<string>,
  store: ObjectOwnerStore = defaultObjectStore
): Promise<Response | undefined> {
  const iso = isolationOf(c);
  if (!iso || iso.pool) return undefined;
  const list = [...refs];
  if (!list.length) return undefined;
  let owners: Map<string, string>;
  try {
    owners = await store.owners(iso.settings, list.flatMap(candidates));
  } catch (e) {
    return unavailable(c, e);
  }
  const me = iso.ctx.virtualKey.id;
  for (const id of list) {
    if (isPrefixId(id))
      return refusedRequest(
        c,
        `Referenced object "${id.slice(0, 200)}" names a folder or pattern, which cannot be used with this virtual key`,
        'virtual_key_object_prefix_not_allowed',
        id
      );
    const found = candidates(id)
      .map((x) => owners.get(x))
      .filter((x): x is string => !!x);
    if (!found.length || found.some((o) => o !== me))
      return notFound(
        c,
        `Referenced object "${id.slice(0, 200)}" was not found for this virtual key`,
        id
      );
  }
  return undefined;
}

/**
 * Whether tryPost must read an OpenAI / Azure OpenAI batch input file to
 * check the ids its lines reference (handlers/virtualKeyBatchInput.ts).
 */
export function batchRefsToCheck(
  c: Context,
  provider: string | undefined,
  fn: string
): boolean {
  if (fn !== 'createBatch') return false;
  const iso = isolationOf(c);
  return (
    !!iso &&
    !iso.pool &&
    BATCH_FILE_PROVIDERS.has((provider ?? '').toLowerCase())
  );
}

// ── Answers ──────────────────────────────────────────────────────────

/** Ids a provider made for an object, named in an answer about it. */
function derived(type: string, o: any, pool = false): ObjectRecord[] {
  if (!o || typeof o !== 'object') return [];
  const out: ObjectRecord[] = [];
  const add = (id: unknown, t: string) => {
    if (typeof id === 'string' && id && !isPrefixId(id))
      out.push({ object_id: id, object_type: t });
  };
  if (type === 'batch' && !pool && gcsBatch(o)) {
    // A Vertex AI batch of a key-scoped key: recorded by vertexBatchFiles,
    // against the batch's markers. A pool key keeps its own outputs below.
  } else if (type === 'batch') {
    add(o.output_file_id, 'file');
    // A Bedrock batch's pinned per-job folder: its exact output files.
    if (typeof o.output_file_id === 'string' && isPrefixId(o.output_file_id))
      pinnedBedrockBatchOutputs(o).forEach((id) => add(id, 'file'));
    add(o.error_file_id, 'file');
  } else if (type === 'fine_tuning.job') {
    if (Array.isArray(o.result_files))
      o.result_files.forEach((f: unknown) => add(f, 'file'));
    add(o.fine_tuned_model, 'model');
    out.push(...tunedEndpointRecords(o));
  } else if (type === 'upload') {
    add(o.file?.id, 'file');
  } else if (type === 'thread.run') {
    add(o.thread_id, 'thread');
  }
  return out;
}

async function readJson(res: Response): Promise<{ ok: boolean; body?: any }> {
  const type = (res.headers.get('content-type') ?? '').toLowerCase();
  if (!type.includes('json')) return { ok: false };
  try {
    return { ok: true, body: JSON.parse(await res.text()) };
  } catch {
    return { ok: false };
  }
}

function replace(
  c: Context,
  res: Response,
  body: BodyInit | null,
  status?: number
) {
  const out = new Response(body, {
    status: status ?? res.status,
    statusText: status ? undefined : res.statusText,
    headers: res.headers,
  });
  out.headers.delete('content-length');
  out.headers.delete('content-encoding');
  // Hono copies the old response's headers (a stale content-length) onto
  // a new one unless it is unset first.
  c.res = undefined as any;
  c.res = out;
}

function respond(c: Context, response: Response) {
  c.res = undefined as any;
  c.res = response;
}

const RESPONSE_ID_IN_STREAM =
  /"response"\s*:\s*\{\s*"id"\s*:\s*"((?:[^"\\]){1,512})"/;

/**
 * A streamed Responses create: held until the response id in its first
 * events is recorded (or STREAM_SCAN_LIMIT is read without one), then
 * passed through. `onId` false (another key owns the id) errors the stream.
 */
function recordFromStream(
  res: Response,
  onId: (id: string) => Promise<boolean>
): Response {
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let held: Uint8Array[] = [];
  let text = '';
  let scanning = true;
  const stream = new ReadableStream<Uint8Array>({
    async pull(controller) {
      if (!scanning) {
        const { done, value } = await reader.read();
        if (done) controller.close();
        else controller.enqueue(value);
        return;
      }
      for (;;) {
        const { done, value } = await reader.read();
        if (done) {
          scanning = false;
          held.forEach((b) => controller.enqueue(b));
          held = [];
          controller.close();
          return;
        }
        held.push(value);
        text += decoder.decode(value, { stream: true });
        const m = RESPONSE_ID_IN_STREAM.exec(text);
        if (m || text.length > STREAM_SCAN_LIMIT) {
          scanning = false;
          if (m && !(await onId(m[1]))) {
            held = [];
            void reader.cancel().catch(() => undefined);
            controller.error(new Error('virtual key object conflict'));
            return;
          }
          held.forEach((b) => controller.enqueue(b));
          held = [];
          return;
        }
      }
    },
    cancel(reason) {
      return reader.cancel(reason);
    },
  });
  const out = new Response(stream, res);
  out.headers.delete('content-length');
  return out;
}

/**
 * Records `objects` as the key's. Returns false when one already belongs
 * to another key; throws when the collector cannot record them.
 */
async function recordOwned(
  iso: Isolation,
  store: ObjectOwnerStore,
  objects: ObjectRecord[]
): Promise<boolean> {
  if (!objects.length) return true;
  const served = iso.ctx.servedBy;
  const owners = await store.record(
    iso.settings,
    iso.ctx.virtualKey.id,
    objects.map((o) => ({
      ...o,
      provider: o.provider ?? served?.provider,
      credential_id: o.credential_id ?? served?.id,
    }))
  );
  return objects.every(
    (o) =>
      (owners.get(o.object_id) ?? iso.ctx.virtualKey.id) ===
      iso.ctx.virtualKey.id
  );
}

/** The uuids pinBatchOutput chose for this request's Vertex AI batch. */
const VERTEX_PINS = 'psVirtualKeyVertexBatchPins';

/**
 * Markers recorded with a Vertex AI batch the gateway pinned for a
 * key-scoped key (./vertexBatchOutput.ts vertexBatchMarkers): always the
 * pinned marker, and the folder's uuid when the answer names a folder the
 * gateway chose for this request.
 */
function createdBatchMarkers(
  c: Context,
  iso: Isolation,
  type: string,
  body: any
): ObjectRecord[] {
  if (iso.pool || type !== 'batch') return [];
  const pins = c.get(VERTEX_PINS as never) as string[] | undefined;
  if (!Array.isArray(pins) || !pins.length) return [];
  const m = vertexBatchMarkers(body?.id, createdPrefixUuid(body, pins));
  if (!m) return [];
  return [
    { object_id: m.pinned, object_type: MARKER_TYPES.pinned },
    ...(m.prefix
      ? [{ object_id: m.prefix, object_type: MARKER_TYPES.prefix }]
      : []),
  ];
}

/**
 * For a key-scoped key, the output files of its Vertex AI batches (answers
 * about batches it owns) whose directory is the one recorded for the batch
 * (markersAllow). Throws when the markers cannot be read.
 */
async function vertexBatchFiles(
  iso: Isolation,
  store: ObjectOwnerStore,
  type: string,
  batches: any[]
): Promise<ObjectRecord[]> {
  if (iso.pool || type !== 'batch') return [];
  const found = batches
    .filter((b) => gcsBatch(b))
    .map((b) => ({ b, cand: vertexBatchOutputCandidate(b) }))
    .filter((x) => !!x.cand && !!vertexBatchMarkers(x.b.id));
  if (!found.length) return [];
  const ids = found.flatMap(({ b, cand }) => {
    const m = vertexBatchMarkers(b.id, cand!.uuid ?? undefined)!;
    return m.prefix ? [m.pinned, m.prefix] : [m.pinned];
  });
  const owners = await store.owners(iso.settings, ids);
  const me = iso.ctx.virtualKey.id;
  return found
    .filter(({ b, cand }) =>
      markersAllow(owners, me, b.id, { uuid: cand!.uuid })
    )
    .map(({ cand }) => ({ object_id: cand!.fileId, object_type: 'file' }));
}

/**
 * For a key-scoped key, a 404 (503 when ownership cannot be read) unless
 * `outputDir` is the directory recorded for Vertex AI batch `batchId`
 * (google-vertex-ai/getBatchOutput.ts, before any storage request).
 */
export async function vertexBatchOutputDenied(
  c: Context,
  batchId: unknown,
  inputUri: unknown,
  outputDir: unknown,
  store: ObjectOwnerStore = defaultObjectStore
): Promise<Response | undefined> {
  if (typeof (c as any)?.get !== 'function') return undefined;
  const iso = isolationOf(c);
  if (!iso || iso.pool) return undefined;
  const missing = () =>
    notFound(c, 'This batch output cannot be read with this virtual key');
  const shape = vertexOutputDir(inputUri, outputDir);
  const m = shape && vertexBatchMarkers(batchId, shape.uuid ?? undefined);
  if (!shape || !m) return missing();
  let owners: Map<string, string>;
  try {
    owners = await store.owners(
      iso.settings,
      m.prefix ? [m.pinned, m.prefix] : [m.pinned]
    );
  } catch (e) {
    return unavailable(c, e);
  }
  return markersAllow(owners, iso.ctx.virtualKey.id, batchId, shape)
    ? undefined
    : missing();
}

async function afterCreate(
  c: Context,
  iso: Isolation,
  store: ObjectOwnerStore,
  type: string
): Promise<void> {
  const res = c.res;
  if (res.status < 200 || res.status >= 300 || !res.body) return;
  const ctype = (res.headers.get('content-type') ?? '').toLowerCase();
  const conflict = () =>
    c.json(
      errorBody(
        'The provider returned an object that belongs to another virtual key',
        'server_error',
        'virtual_key_object_conflict'
      ),
      409
    );
  if (ctype.includes('text/event-stream')) {
    respond(
      c,
      recordFromStream(res, async (id) => {
        try {
          return (
            (await recordOwned(iso, store, [
              { object_id: id, object_type: type },
            ])) || iso.pool
          );
        } catch (e) {
          console.error(
            `[PS virtual keys] could not record the owner of a ${type} created by virtual key ${iso.ctx.virtualKey.id}: ${String((e as any)?.message ?? e).slice(0, 200)}`
          );
          return true;
        }
      })
    );
    return;
  }
  const { ok, body } = await readJson(res.clone());
  if (!ok || typeof body?.id !== 'string') {
    console.error(
      `[PS virtual keys] a ${type} created by virtual key ${iso.ctx.virtualKey.id} has no id the gateway can read; only pool keys can reach it`
    );
    return;
  }
  const objects = [
    { object_id: body.id, object_type: type },
    ...derived(type, body, iso.pool),
    ...createdBatchMarkers(c, iso, type, body),
  ].filter((o) => !isPrefixId(o.object_id));
  try {
    if (!(await recordOwned(iso, store, objects)) && !iso.pool) {
      void res.body?.cancel().catch(() => undefined);
      respond(c, conflict());
    }
  } catch (e) {
    console.error(
      `[PS virtual keys] could not record the owner of ${type} ${body.id} (virtual key ${iso.ctx.virtualKey.id}): ${String((e as any)?.message ?? e).slice(0, 200)}`
    );
    const text = await res.text();
    replace(c, res, text);
    c.res.headers.set(UNRECORDED_HEADER, 'unrecorded');
  }
}

async function afterAccess(
  c: Context,
  iso: Isolation,
  store: ObjectOwnerStore,
  type: string,
  id: string
): Promise<void> {
  const res = c.res;
  if (res.status < 200 || res.status >= 300) return;
  // A job's checkpoint list names checkpoints of the (owned) job.
  const checkpoints =
    type === 'fine_tuning.job' &&
    isCheckpointList(c.req.method, new URL(c.req.url).pathname);
  if (!checkpoints && !['batch', 'fine_tuning.job', 'upload'].includes(type))
    return;
  const { ok, body } = await readJson(res.clone());
  if (!ok || (!checkpoints && body?.id !== id)) return;
  const more = checkpoints
    ? checkpointRecords(body, id)
    : derived(type, body, iso.pool);
  const vertex =
    !checkpoints && !iso.pool && type === 'batch' && gcsBatch(body);
  if (!more.length && !vertex) return;
  try {
    if (iso.pool) {
      const owner = (await store.owners(iso.settings, [id])).get(id);
      if (owner !== iso.ctx.virtualKey.id) return;
    }
    more.push(...(await vertexBatchFiles(iso, store, type, [body])));
    if (more.length) await recordOwned(iso, store, more);
  } catch (e) {
    console.warn(
      `[PS virtual keys] could not record files of ${type} ${id}: ${String((e as any)?.message ?? e).slice(0, 200)}`
    );
  }
}

async function afterList(
  c: Context,
  iso: Isolation,
  store: ObjectOwnerStore,
  type: string
): Promise<void> {
  const res = c.res;
  if (res.status < 200 || res.status >= 300) return;
  const withheld = () =>
    respond(
      c,
      c.json(
        errorBody(
          'This list cannot be filtered to the objects of this virtual key',
          'server_error',
          'virtual_key_object_list_unverified'
        ),
        502
      )
    );
  const { ok, body } = await readJson(res.clone());
  if (!ok || !body || typeof body !== 'object' || !Array.isArray(body.data)) {
    if (!iso.pool) {
      void res.body?.cancel().catch(() => undefined);
      withheld();
    }
    return;
  }
  const items: any[] = body.data;
  const ids = items
    .map((x) => (x && typeof x.id === 'string' ? x.id : undefined))
    .filter((x): x is string => !!x);
  let owners: Map<string, string>;
  try {
    owners = await store.owners(iso.settings, ids);
  } catch (e) {
    if (!iso.pool) {
      void res.body?.cancel().catch(() => undefined);
      respond(c, unavailable(c, e));
    }
    return;
  }
  const me = iso.ctx.virtualKey.id;
  const mine = items.filter(
    (x) => x && typeof x.id === 'string' && owners.get(x.id) === me
  );
  const more = mine.flatMap((x) => derived(type, x, iso.pool));
  try {
    more.push(...(await vertexBatchFiles(iso, store, type, mine)));
    if (more.length) await recordOwned(iso, store, more);
  } catch (e) {
    console.warn(
      `[PS virtual keys] could not record files listed with ${type}s: ${String((e as any)?.message ?? e).slice(0, 200)}`
    );
  }
  if (iso.pool) return;
  const out = { ...body, data: mine };
  if ('first_id' in body) out.first_id = mine[0]?.id ?? null;
  // Never another key's id, even as a cursor: the last own item (a client
  // paging by it re-reads foreign items, which are filtered again).
  if ('last_id' in body) out.last_id = mine[mine.length - 1]?.id ?? null;
  replace(c, res, JSON.stringify(out));
}

/** First non-whitespace byte opens a JSON object or array. */
function looksLikeJson(buf: ArrayBuffer): boolean {
  const bytes = new Uint8Array(buf);
  // Whitespace and a UTF-8 byte order mark may come first.
  const skip = new Set([0x20, 0x09, 0x0a, 0x0d, 0xef, 0xbb, 0xbf]);
  for (let i = 0; i < bytes.length; i++)
    if (!skip.has(bytes[i])) return bytes[i] === 0x7b || bytes[i] === 0x5b;
  return false;
}

/**
 * The request body as the handlers will read it, to find the ids it
 * references. The JSON handlers call c.req.json() whatever the
 * Content-Type, so any body that looks like JSON is parsed as JSON
 * (psGuardrails readJsonBody does the same); one that looks like JSON but
 * does not parse throws RefsUnverifiable (400) rather than pass unchecked.
 * Multipart forms: the fields that name objects. Read through Hono's body
 * cache, so the handler still gets the body.
 */
async function requestJson(c: Context): Promise<unknown> {
  if (!['POST', 'PUT', 'PATCH'].includes(c.req.method.toUpperCase()))
    return undefined;
  const type = (c.req.header('content-type') ?? '')
    .split(';')[0]
    .trim()
    .toLowerCase();
  if (type === 'multipart/form-data') {
    let form: FormData;
    try {
      form = await c.req.formData();
    } catch {
      return undefined; // not a form: the handler refuses it
    }
    // Form fields that name objects (`file_id`, `file_ids[]`,
    // `tool_resources[file_ids][]`, ...): the last name part decides.
    const refs: Record<string, string[]> = {};
    const models: { model: string }[] = [];
    for (const [name, value] of form) {
      if (typeof value !== 'string') continue;
      const last = name.match(/[A-Za-z_]+/g)?.pop() ?? '';
      if (last === 'model') models.push({ model: value });
      else if (REF_KEYS.has(last) || FILE_URI_KEYS.has(last))
        (refs[last] ??= []).push(value);
    }
    return [refs, ...models];
  }
  let buf: ArrayBuffer;
  try {
    buf = await c.req.arrayBuffer();
  } catch {
    return undefined;
  }
  if (!buf.byteLength || !looksLikeJson(buf)) return undefined;
  try {
    return JSON.parse(new TextDecoder().decode(buf));
  } catch {
    throw new RefsUnverifiable(
      'The request body looks like JSON but cannot be parsed to check it'
    );
  }
}

/** The Vertex AI OpenAI-compatible endpoint runs publisher models only
 * for a key-scoped key (objectShapes.ts publisherModel). */
const modelNotAllowed = (c: Context) =>
  c.json(
    errorBody(
      'Only a publisher model ({publisher}/{model}) can be called on this endpoint with this virtual key',
      'permission_error',
      'virtual_key_object_route_not_allowed'
    ),
    403
  );

const refsUnverifiable = (c: Context, e: unknown) =>
  c.json(
    errorBody(
      String((e as any)?.message ?? 'request body cannot be checked'),
      'invalid_request_error',
      'virtual_key_object_refs_unverified'
    ),
    400
  );

/**
 * The ids a target actually sends (the body with its override_params on
 * top, and the models it runs) must be the key's own: checked in tryPost,
 * where allowed_models is, so a config cannot add a reference the
 * middleware did not see. A 404 / 503 / 400, or undefined.
 */
export async function targetRefsDenied(
  c: Context,
  requestBody: unknown,
  overrideParams: Record<string, any> | undefined,
  models: string[],
  store: ObjectOwnerStore = defaultObjectStore,
  /** The target: on Bedrock, models are checked more strictly, and a
   * config's `foundation_model` must agree with the model. */
  target: { provider?: string; foundationModel?: unknown } = {}
): Promise<Response | undefined> {
  const iso = isolationOf(c);
  if (!iso || iso.pool) return undefined;
  if (modelValueUnverifiable(overrideParams?.model))
    return refsUnverifiable(
      c,
      new RefsUnverifiable(
        'override_params.model must be a string to be checked for this virtual key'
      )
    );
  const plain =
    requestBody &&
    typeof requestBody === 'object' &&
    !(requestBody instanceof FormData) &&
    !(requestBody instanceof ReadableStream) &&
    !(requestBody instanceof ArrayBuffer)
      ? (requestBody as Record<string, unknown>)
      : {};
  const pathname = new URL(c.req.url).pathname;
  const sent = { ...plain, ...(overrideParams ?? {}) };
  if (vertexOpenApiPath(pathname) && !publisherModel(sent.model))
    return modelNotAllowed(c);
  let refs: Set<string>;
  try {
    refs = collectRefs(
      [sent, ...models.map((model) => ({ model }))],
      undefined,
      vertexProjectsPath(pathname)
    );
  } catch (e) {
    return refsUnverifiable(c, e);
  }
  const route = classifyObjectRoute(c.req.method, pathname);
  // Bedrock: a bare provisioned / imported / custom model id is a
  // reference too, and foundationModel must agree with the model.
  if ((target.provider ?? '').toLowerCase() === 'bedrock') {
    if (bedrockFoundationMismatch(sent, target.foundationModel))
      return refsUnverifiable(
        c,
        new RefsUnverifiable(
          'foundationModel must name the same model as model for this virtual key'
        )
      );
    bedrockModelRefs(
      sent,
      typeof target.foundationModel === 'string'
        ? [...models, target.foundationModel]
        : models,
      // A path names a model only off object routes (a batch id is an ARN).
      route.kind === 'none' ? pathname : ''
    ).forEach((r) => refs.add(r));
  }
  if (route.kind === 'access') refs.delete(route.id);
  return refsDenied(c, refs, store);
}

/** Headers that let a caller choose an uploaded file's storage name, and
 * so its id (Bedrock `s3://bucket/key`, Vertex AI `gs://bucket/name`). */
export const FILE_NAME_HEADERS = [
  'x-portkey-aws-s3-object-key',
  'x-portkey-provider-file-name',
];

/**
 * For a `key`-scoped key: a 400 for a caller-chosen storage name on a file
 * upload (another key could take a name first, own its id, and read what
 * the rightful owner uploads there; the provider picks a random name
 * instead), or for an `audio/*` body outside `/v1/audio/*` (only audio
 * routes read one).
 */
function uploadOrAudioRefused(
  c: Context,
  route: ObjectRoute
): Response | undefined {
  const named = FILE_NAME_HEADERS.find((h) => c.req.header(h));
  if (named && route.kind === 'create' && route.type === 'file')
    return refusedRequest(
      c,
      `${named} cannot be used with this virtual key: the provider names uploaded files`,
      'virtual_key_object_name_not_allowed'
    );
  const encoding = (c.req.header('content-encoding') ?? '')
    .trim()
    .toLowerCase();
  if (encoding && encoding !== 'identity')
    return refusedRequest(
      c,
      'An encoded request body cannot be checked for this virtual key',
      'virtual_key_object_content_type_not_allowed'
    );
  const type = (c.req.header('content-type') ?? '').trim().toLowerCase();
  // requestValidator accepts any type starting with `audio`.
  if (type.startsWith('audio')) {
    const path = new URL(c.req.url).pathname.toLowerCase();
    const rest = path.startsWith('/v1/proxy/')
      ? path.slice('/v1/proxy/'.length)
      : path.slice('/v1/'.length);
    if (!/^(?:v1\/)*audio\//.test(rest))
      return refusedRequest(
        c,
        'An audio body can only be sent to /v1/audio routes with this virtual key',
        'virtual_key_object_content_type_not_allowed'
      );
  }
  return undefined;
}

/**
 * For a `key`-scoped key, a 400 when a target sets the storage name of an
 * uploaded file (config `aws_s3_object_key` / `filename`), as for the
 * headers (uploadOrAudioRefused).
 */
export function uploadNameDenied(
  c: Context,
  fn: string,
  providerOption: Record<string, any>
): Response | undefined {
  if (fn !== 'uploadFile') return undefined;
  const iso = isolationOf(c);
  if (!iso || iso.pool) return undefined;
  if (providerOption.awsS3ObjectKey || providerOption.filename)
    return refusedRequest(
      c,
      'A file name cannot be chosen for an upload with this virtual key: the provider names uploaded files',
      'virtual_key_object_name_not_allowed'
    );
  return undefined;
}

/**
 * A Bedrock or Vertex AI batch created by a `key`-scoped key writes its
 * output under a folder of its own (`<input folder><uuid>/`) instead of the
 * input file's folder, which every upload to the bucket shares. A
 * caller-chosen output location is refused (400), and so are Vertex AI
 * `provider_options` that could name another one (./vertexBatchOutput.ts).
 * Returns the body to send, or a Response.
 */
export function pinBatchOutput(
  c: Context,
  fn: string,
  providerOption: Record<string, any>,
  requestBody: unknown
): unknown | Response {
  const provider = providerOption.provider;
  if (
    fn !== 'createBatch' ||
    (provider !== 'bedrock' && provider !== 'vertex-ai')
  )
    return requestBody;
  const iso = isolationOf(c);
  if (!iso || iso.pool) return requestBody;
  const body = (requestBody ?? {}) as Record<string, any>;
  if (provider === 'vertex-ai') {
    const pin = pinVertexBatch(body, providerOption.overrideParams);
    if (!pin.ok) return refusedRequest(c, pin.message, pin.code);
    if (pin.uuid && typeof (c as any).set === 'function') {
      const pins = (c.get(VERTEX_PINS as never) as string[] | undefined) ?? [];
      c.set(VERTEX_PINS as never, [...pins, pin.uuid] as never);
    }
    return pin.body;
  }
  if (
    body.output_data_config !== undefined ||
    providerOption.overrideParams?.output_data_config !== undefined
  )
    return refusedRequest(
      c,
      'output_data_config cannot be set with this virtual key: each batch writes to a folder of its own',
      'virtual_key_object_name_not_allowed'
    );
  const input =
    providerOption.overrideParams?.input_file_id ?? body.input_file_id;
  // Missing, not a string (an array is stringified by the transform),
  // empty or undecodable: refused, never sent unpinned.
  let uri: string | undefined;
  try {
    uri =
      typeof input === 'string' && input
        ? decodeURIComponent(input)
        : undefined;
  } catch {
    uri = undefined;
  }
  if (!uri)
    return refusedRequest(
      c,
      'input_file_id must be one file id (a string) with this virtual key',
      'virtual_key_object_refs_unverified'
    );
  const folder = uri.split('/').slice(0, -1).join('/') + '/';
  const kms = providerOption.awsServerSideEncryptionKMSKeyId;
  return {
    ...body,
    output_data_config: {
      s3OutputDataConfig: {
        s3Uri: `${folder}${crypto.randomUUID()}/`,
        ...(kms && { s3EncryptionKeyId: kms }),
      },
    },
  };
}

/**
 * The middleware (mounted right after psVirtualKeys). Calls without a
 * virtual key, or with isolation off, pass through untouched.
 */
export function psVirtualKeyObjects(
  store: ObjectOwnerStore = defaultObjectStore
) {
  return async (c: Context, next: Next) => {
    const iso = isolationOf(c);
    if (!iso) return next();
    const route = classifyObjectRoute(
      c.req.method,
      new URL(c.req.url).pathname
    );
    if (!iso.pool) {
      const refused = uploadOrAudioRefused(c, route);
      if (refused) return refused;
      if (
        route.kind === 'invalid' ||
        (['create', 'list', 'access'].includes(route.kind) &&
          ambiguousQuery(c.req.url))
      ) {
        isolationRefused(c, 'virtual_key_object_path_invalid', 400);
        return c.json(
          errorBody(
            'This path cannot be used with a virtual key',
            'invalid_request_error',
            'virtual_key_object_path_invalid'
          ),
          400
        );
      }
      if (route.kind === 'refuse') {
        isolationRefused(c, 'virtual_key_object_route_not_allowed', 403);
        return c.json(
          errorBody(
            'This endpoint cannot be used with this virtual key',
            'permission_error',
            'virtual_key_object_route_not_allowed'
          ),
          403
        );
      }
      // A file upload's body is a stream the files handler sends as is.
      if (!(route.kind === 'create' && route.type === 'file')) {
        const pathname = new URL(c.req.url).pathname;
        let refs: Set<string>;
        let body: unknown;
        try {
          body = await requestJson(c);
          refs = collectRefs(body, undefined, vertexProjectsPath(pathname));
        } catch (e) {
          return refsUnverifiable(c, e);
        }
        if (
          vertexOpenApiPath(pathname) &&
          !publisherModel((body as Record<string, unknown> | undefined)?.model)
        )
          return modelNotAllowed(c);
        if (route.kind === 'access') refs.delete(route.id);
        // A custom model in a pass-through path (Bedrock /model/{id}/...).
        if (route.kind === 'none')
          for (const r of pathModelRefs(new URL(c.req.url).pathname))
            refs.add(r);
        const denied = await refsDenied(c, refs, store);
        if (denied) return denied;
      }
      if (route.kind === 'access') {
        let owner: string | undefined;
        try {
          owner = (await store.owners(iso.settings, [route.id])).get(route.id);
        } catch (e) {
          return unavailable(c, e);
        }
        if (owner !== iso.ctx.virtualKey.id)
          return notFound(c, 'No such object for this virtual key', route.id);
      }
    }
    await next();
    if (route.kind === 'create') await afterCreate(c, iso, store, route.type);
    else if (route.kind === 'list') await afterList(c, iso, store, route.type);
    else if (route.kind === 'access')
      await afterAccess(c, iso, store, route.type, route.id);
  };
}
