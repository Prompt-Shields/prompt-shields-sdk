/**
 * PS fork (#343): custom models a virtual key may only run when it owns
 * them (./objects.ts, `object_scope: key`), recognised by their shape
 * rather than by a list of names:
 *
 * - OpenAI fine-tunes `ft:...` and their checkpoints `ft:...:ckpt-step-N`
 *   (the checkpoint belongs to its fine-tuned model), Azure OpenAI
 *   `<base>.ft-<id>` (and its checkpoints).
 * - Any AWS ARN that is not a base model: Bedrock `custom-model/`,
 *   `provisioned-model/`, `imported-model/`, `custom-model-deployment/`,
 *   `application-inference-profile/` and `prompt-router/` (both made in
 *   the account; which models they route to is not looked up here), a
 *   SageMaker (Bedrock Marketplace) endpoint, ... Only Bedrock
 *   `foundation-model/<id>`, system `inference-profile/<region>.<id>` and
 *   `default-prompt-router/` ARNs are base models (BASE_ARN).
 * - On Bedrock (bedrockModelRef, checked in tryPost where the provider is
 *   known), also any model that is not a foundation model id
 *   (`[<region>.]<vendor>.<model>[:<version>]`, BEDROCK_BASE_ID): a bare
 *   provisioned, imported or custom model id or name. Custom, provisioned
 *   and imported model names cannot hold a `.`, so they never take the
 *   foundation model shape.
 * - Vertex AI endpoints (`endpoints.<id>` on the unified routes,
 *   `projects/{p}/locations/{l}/endpoints/<id>`), compared as
 *   `vertex:endpoints/<id>` (vertexEndpointRef); any other endpoint
 *   spelling, and Vertex AI resource names other than a publisher model
 *   (`projects/.../models/<id>`, a tuned model), as sent.
 *
 * A value under a model key that is not a string (an array, which a
 * provider may coerce back to its only item, or an object) cannot be
 * checked and is refused (modelValueUnverifiable).
 *
 * Recognition is case-insensitive and on the value decoded (up to
 * MAX_DECODE times), so `ARN:...` or `arn%3Aaws%3A...` is a reference
 * too; the reference itself is compared as sent (and URL-decoded or
 * encoded once, objects.ts candidates), so a variant the provider would
 * not resolve to an owned id answers 404 rather than pass.
 *
 * Owned ids come from answers about a fine-tuning job the key created
 * (`fine_tuned_model`, Vertex AI `fine_tuned_endpoint`), its checkpoint
 * list, or an admin assignment (`POST /api/v1/admin/virtual-keys/{id}/
 * objects`): provisioned throughput and deployments made outside the
 * gateway are only reachable once assigned.
 */
import type { ObjectRecord } from './objectStore';
import {
  BEDROCK_PROFILE_PREFIX,
  getBedrockModelWithoutRegion,
} from '../../providers/bedrock/utils';

const MAX_DECODE = 3;

/** The value as a provider that decodes it (once or more) would read it. */
export function fullyDecoded(value: string): string {
  let out = value;
  for (let i = 0; i < MAX_DECODE; i++) {
    let next: string;
    try {
      next = decodeURIComponent(out);
    } catch {
      break;
    }
    if (next === out) break;
    out = next;
  }
  return out;
}

/** Bedrock vendors whose foundation model ids pass as base models. */
export const BEDROCK_VENDORS = [
  'ai21',
  'amazon',
  'anthropic',
  'cohere',
  'deepseek',
  'google',
  'luma',
  'meta',
  'minimax',
  'mistral',
  'moonshot',
  'moonshotai',
  'nvidia',
  'openai',
  'qwen',
  'stability',
  'twelvelabs',
  'writer',
];
/** Cross-region inference profile prefixes (`us.`, `in.`, ...), as the
 * Bedrock provider strips them (BEDROCK_PROFILE_PREFIX), so the two
 * cannot drift apart. Each alternative ends in `\.`. */
export const BEDROCK_REGION_PREFIX = BEDROCK_PROFILE_PREFIX.source
  .replace(/^\^/, '')
  .replace(/^\((?!\?:)/, '(?:');
const FOUNDATION_ID = `(?:${BEDROCK_VENDORS.join('|')})\\.[A-Za-z0-9][A-Za-z0-9._-]*(?::[A-Za-z0-9-]+)*`;
const PROFILE_ID = `${BEDROCK_REGION_PREFIX}${FOUNDATION_ID}`;
/** A Bedrock foundation model id or system inference profile id. */
const BEDROCK_BASE_ID = new RegExp(`^(?:${PROFILE_ID}|${FOUNDATION_ID})$`);
const ARN_HEAD = 'arn:aws(?:-[a-z]+)*:bedrock:[a-z0-9-]+';
/** Bedrock ARNs that only route to foundation models. */
const BASE_ARN = new RegExp(
  `^${ARN_HEAD}:(?::foundation-model/${FOUNDATION_ID}|\\d{12}:inference-profile/${PROFILE_ID}|\\d{12}:default-prompt-router/${FOUNDATION_ID})$`
);
/** An ARN anywhere in the value (`arn:` at the start or after a separator). */
const ANY_ARN = /(?:^|[^a-z0-9])arn:/i;
/** Azure OpenAI fine-tune: `<base>.ft-<id>[:ckpt-step-N]`. */
const AZURE_FT = /^[a-z0-9][a-z0-9._-]*\.ft-[0-9a-z]+(?::ckpt-step-\d+)?$/i;
/** Vertex AI endpoints, as the unified routes and resource names spell them. */
const VERTEX_ENDPOINT_SHORT = /^endpoints\.([A-Za-z0-9_-]+)$/i;
const VERTEX_ENDPOINT_FULL =
  /^projects\/[^/]+\/locations\/[^/]+\/endpoints\/([A-Za-z0-9_-]+)$/i;
const ANY_ENDPOINT = /(?:^|\/)endpoints[./]/i;
/** A Vertex AI publisher model resource name (a base model). */
const PUBLISHER_MODEL =
  /^(?:projects\/[^/]+\/locations\/[^/]+\/)?publishers\/[^/]+\/models\/[^/]+$/i;
const CKPT = /:ckpt-step-\d+$/i;

/** The id a Vertex AI endpoint is recorded and compared as. */
export const vertexEndpointRef = (id: string) => `vertex:endpoints/${id}`;

/** A publisher model resource name, with no empty, `.` or `..` segment. */
function publisherResource(dec: string): boolean {
  if (dec.split('/').some((x) => !x || x === '.' || x === '..')) return false;
  return PUBLISHER_MODEL.test(dec);
}

/**
 * The owned-object id a model value names, or undefined for a base model.
 * See the module doc for what counts as a custom model.
 */
export function customModelRef(model: string): string | undefined {
  const sent = model.trim();
  const dec = fullyDecoded(sent).trim();
  if (!dec) return undefined;
  if (ANY_ARN.test(dec)) return BASE_ARN.test(dec) ? undefined : sent;
  if (/^ft:/i.test(dec)) return dec.replace(CKPT, '');
  if (/\.ft-/i.test(dec))
    return AZURE_FT.test(dec) ? dec.replace(CKPT, '') : sent;
  const endpoint =
    VERTEX_ENDPOINT_SHORT.exec(dec) ?? VERTEX_ENDPOINT_FULL.exec(dec);
  if (endpoint) return vertexEndpointRef(endpoint[1]);
  if (ANY_ENDPOINT.test(dec)) return sent;
  if (/^(?:projects|publishers)\//i.test(dec))
    return publisherResource(dec) ? undefined : sent;
  return undefined;
}

/**
 * On Bedrock: customModelRef, and also any model that is not a
 * foundation model or system inference profile id (as sent; an owned
 * bare id must be assigned under that exact id).
 */
export function bedrockModelRef(model: string): string | undefined {
  const ref = customModelRef(model);
  if (ref) return ref;
  const dec = fullyDecoded(model.trim()).trim();
  if (!dec || BASE_ARN.test(dec) || BEDROCK_BASE_ID.test(dec)) return undefined;
  return model.trim();
}

const SCHEMA_MARKERS = [
  'type',
  '$ref',
  'anyOf',
  'oneOf',
  'allOf',
  'enum',
  'const',
  'properties',
  'items',
  'description',
];

/**
 * A value under a model key (MODEL_KEYS) that cannot be checked: anything
 * but a string or null, except an object that is a JSON schema node (a
 * structured-output schema with a property named `model`).
 */
export function modelValueUnverifiable(v: unknown): boolean {
  if (v === null || v === undefined || typeof v === 'string') return false;
  if (typeof v !== 'object' || Array.isArray(v)) return true;
  return !SCHEMA_MARKERS.some((k) => k in (v as object));
}

/** Body keys (besides `model`) whose value names the model a call runs:
 * Bedrock `modelId` (batch and async invoke), customization base model,
 * ... */
export const MODEL_KEYS = new Set([
  'model',
  'modelId',
  'model_id',
  'modelArn',
  'model_arn',
  'modelIdentifier',
  'baseModelIdentifier',
  'base_model',
  // Bedrock: picks the request and response format for the model; an ARN
  // or a non-foundation id here is checked like the model.
  'foundationModel',
]);

const BEDROCK_MODEL_PATH =
  /(?:^|\/)model\/(.+)\/(?:invoke|invoke-with-response-stream|converse|converse-stream|count-tokens)\/?$/i;

/**
 * Custom models named in a pass-through path (Bedrock
 * `/model/{modelId}/invoke`, ...). A path holding an ARN in any other
 * place is a reference that is never recorded (refused).
 */
export function pathModelRefs(pathname: string, bedrock = false): string[] {
  let rest = pathname;
  if (rest.startsWith('/v1/proxy/')) rest = rest.slice('/v1/proxy/'.length);
  else if (rest.startsWith('/v1/')) rest = rest.slice('/v1/'.length);
  else return [];
  const dec = fullyDecoded(rest);
  const m = BEDROCK_MODEL_PATH.exec(dec);
  if (m) {
    const ref = (bedrock ? bedrockModelRef : customModelRef)(m[1]);
    return ref ? [ref] : [];
  }
  return ANY_ARN.test(dec) ? [dec] : [];
}

const SKIP = new Set([
  'metadata',
  'parameters',
  'input_schema',
  'schema',
  'json_schema',
  'arguments',
]);

/**
 * For a target on Bedrock: the models it sends (MODEL_KEYS strings in the
 * body as sent, the target's models and a pass-through `/model/{id}/...`
 * path) that bedrockModelRef calls references. The body has passed
 * collectRefs already, so it is bounded.
 */
export function bedrockModelRefs(
  sent: unknown,
  models: string[],
  pathname: string
): string[] {
  const out = new Set<string>();
  const add = (v: string) => {
    const r = bedrockModelRef(v);
    if (r) out.add(r);
  };
  const walk = (node: unknown, depth: number) => {
    if (depth > 64 || !node || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      node.forEach((x) => walk(x, depth + 1));
      return;
    }
    for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
      if (SKIP.has(k)) continue;
      if (MODEL_KEYS.has(k) && typeof v === 'string') add(v);
      else walk(v, depth + 1);
    }
  };
  walk(sent, 0);
  models.forEach(add);
  pathModelRefs(pathname, true).forEach((r) => out.add(r));
  return [...out];
}

/**
 * Bedrock: a `foundationModel` that names another model than `model` (a
 * foundation model id). It only picks the request format, but must not
 * disagree with what is run.
 */
export function bedrockFoundationMismatch(
  sent: Record<string, unknown>,
  /** A config target's `foundation_model` (providerOptions), which the
   * provider prefers over the body's. */
  configFoundationModel?: unknown
): boolean {
  const model = sent.model;
  if (typeof model !== 'string') return false;
  const m = fullyDecoded(model.trim());
  // ARNs and bare provisioned / imported ids need it (their format cannot
  // be read from them) and are owner-checked themselves.
  if (!BEDROCK_BASE_ID.test(m)) return false;
  return [sent.foundationModel, configFoundationModel].some(
    (fm) =>
      typeof fm === 'string' &&
      !!fm.trim() &&
      getBedrockModelWithoutRegion(m) !==
        getBedrockModelWithoutRegion(fullyDecoded(fm.trim()))
  );
}

/** Fine-tuning job answers: the Vertex AI endpoint of a tuned model. */
export function tunedEndpointRecords(job: any): ObjectRecord[] {
  const e = job?.fine_tuned_endpoint;
  if (typeof e !== 'string') return [];
  const ref = customModelRef(e);
  return ref ? [{ object_id: ref, object_type: 'model' }] : [];
}

/** `GET .../fine_tuning/jobs/{id}/checkpoints` (as classified). */
export function isCheckpointList(method: string, pathname: string): boolean {
  if (method.toUpperCase() !== 'GET') return false;
  let dec: string;
  try {
    dec = decodeURIComponent(pathname);
  } catch {
    return false;
  }
  return /\/fine_tuning\/jobs\/[^/]+\/checkpoints\/?$/i.test(dec);
}

/**
 * The checkpoints of an owned job: each checkpoint object (`ftckpt_...`),
 * its model (`fine_tuned_model_checkpoint`) and the fine-tuned model it
 * belongs to. Items that do not name this job are skipped.
 */
export function checkpointRecords(body: any, jobId: string): ObjectRecord[] {
  if (!body || !Array.isArray(body.data)) return [];
  const out: ObjectRecord[] = [];
  for (const ck of body.data) {
    if (!ck || typeof ck !== 'object') continue;
    // Only checkpoints that name the owned job.
    if (ck.fine_tuning_job_id !== jobId) continue;
    if (typeof ck.id === 'string' && ck.id)
      out.push({ object_id: ck.id, object_type: 'fine_tuning.checkpoint' });
    const model = ck.fine_tuned_model_checkpoint;
    if (typeof model === 'string' && model) {
      out.push({ object_id: model, object_type: 'model' });
      const base = model.replace(CKPT, '');
      if (base !== model) out.push({ object_id: base, object_type: 'model' });
    }
  }
  return out;
}
