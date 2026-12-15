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
 *   a SageMaker (Bedrock Marketplace) endpoint, ... Only Bedrock
 *   `foundation-model/`, `inference-profile/`,
 *   `application-inference-profile/` and prompt routers (BASE_ARN) are
 *   base models; they only route to foundation models.
 * - Vertex AI endpoints (`endpoints.<id>` on the unified routes,
 *   `projects/.../endpoints/<id>`), compared as `vertex:endpoints/<id>`
 *   (vertexEndpointRef), and Vertex AI resource names other than a
 *   publisher model (`projects/.../models/<id>`, a tuned model).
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

/** Bedrock ARNs that only route to foundation models. */
const BASE_ARN =
  /^arn:aws(?:-[a-z]+)*:bedrock:[a-z0-9-]+:(?:\d{12})?:(?:foundation-model|inference-profile|application-inference-profile|default-prompt-router|prompt-router)\/[A-Za-z0-9._:@-]+$/;
/** An ARN anywhere in the value (`arn:` at the start or after a separator). */
const ANY_ARN = /(?:^|[^a-z0-9])arn:/i;
/** A Vertex AI endpoint: `endpoints.<id>` or `.../endpoints/<id>`. */
const VERTEX_ENDPOINT = /^endpoints\.(.+)$|(?:^|\/)endpoints\/([^/:?#]+)/i;
/** A Vertex AI publisher model resource name (a base model). */
const PUBLISHER_MODEL =
  /^(?:projects\/[^/]+\/locations\/[^/]+\/)?publishers\/[^/]+\/models\/[^/]+$/i;
const CKPT = /:ckpt-step-\d+$/i;

/** The id a Vertex AI endpoint is recorded and compared as. */
export const vertexEndpointRef = (id: string) => `vertex:endpoints/${id}`;

/**
 * The owned-object id a model value names, or undefined for a base model.
 * See the module doc for what counts as a custom model.
 */
export function customModelRef(model: string): string | undefined {
  const sent = model.trim();
  const dec = fullyDecoded(sent).trim();
  if (!dec) return undefined;
  if (/^ft:/i.test(dec)) return dec.replace(CKPT, '');
  if (/\.ft-[0-9a-z]+/i.test(dec)) return dec.replace(CKPT, '');
  const endpoint = VERTEX_ENDPOINT.exec(dec);
  if (endpoint) return vertexEndpointRef(endpoint[1] ?? endpoint[2]);
  if (ANY_ARN.test(dec)) return BASE_ARN.test(dec) ? undefined : sent;
  if (/^projects\//i.test(dec) && !PUBLISHER_MODEL.test(dec)) return sent;
  return undefined;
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
]);

const BEDROCK_MODEL_PATH =
  /(?:^|\/)model\/(.+)\/(?:invoke|invoke-with-response-stream|converse|converse-stream|count-tokens)\/?$/i;

/**
 * Custom models named in a pass-through path (Bedrock
 * `/model/{modelId}/invoke`, ...). A path holding an ARN in any other
 * place is a reference that is never recorded (refused).
 */
export function pathModelRefs(pathname: string): string[] {
  let rest = pathname;
  if (rest.startsWith('/v1/proxy/')) rest = rest.slice('/v1/proxy/'.length);
  else if (rest.startsWith('/v1/')) rest = rest.slice('/v1/'.length);
  else return [];
  const dec = fullyDecoded(rest);
  const m = BEDROCK_MODEL_PATH.exec(dec);
  if (m) {
    const ref = customModelRef(m[1]);
    return ref ? [ref] : [];
  }
  return ANY_ARN.test(dec) ? [dec] : [];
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
 * belongs to. Items naming another job are skipped.
 */
export function checkpointRecords(body: any, jobId: string): ObjectRecord[] {
  if (!body || !Array.isArray(body.data)) return [];
  const out: ObjectRecord[] = [];
  for (const ck of body.data) {
    if (!ck || typeof ck !== 'object') continue;
    const job = ck.fine_tuning_job_id;
    if (job !== undefined && job !== jobId) continue;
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
