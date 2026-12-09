/**
 * Unified, provider-backed `GET /v1/models` (#79).
 *
 * The request is proxied to the configured provider's models endpoint (same
 * path as any other `/v1` proxy call), then the list is normalised:
 * - callers that send `anthropic-version` (Anthropic SDKs, Claude Code) get
 *   Anthropic's shape: `{ data: [{ type, id, display_name, created_at }],
 *   has_more, first_id, last_id }`, with `limit` / `after_id` / `before_id`
 *   applied locally when the provider does not paginate natively;
 * - everyone else gets OpenAI's shape: `{ object: 'list', data: [{ id,
 *   object, created, owned_by }] }`.
 *
 * `GET /v1/models/{id}` gets the same treatment for a single model object.
 *
 * Error responses and bodies we cannot recognise pass through untouched.
 *
 * Model catalog: a request that names no provider (no `x-portkey-provider`,
 * no `x-portkey-config`) is answered from the gateway's model catalog
 * (`modelCatalog.json`, generated from `schemas/catalog/source.v1.json` by
 * `scripts/build_catalog.py`) instead of failing validation.
 * `PS_MODELS_SOURCE` picks the source: `auto` (default; catalog only when no
 * provider is named), `catalog` (always; a named provider narrows the list
 * to its models) or `provider` (never; a request without a provider is a
 * 400, as before). Deprecated models (deprecation date passed) are left out,
 * and the Anthropic shape lists chat models only.
 *
 * Virtual keys (#343): with a key that has `allowed_models`, both sources
 * list only the models the key may call, and retrieving any other model is
 * a 404 without calling the provider.
 *
 * OIDC groups (#79): with `PS_OIDC_ENABLED`, the matched policy group's
 * `models` allowlist (PS_OIDC_POLICY or the central `access` section)
 * filters the list and the single-model lookup the same way, on top of any
 * virtual key's `allowed_models`. From the catalog, a group's `providers`
 * allowlist also drops other providers' models (from a provider, a provider
 * the group may not call is already a 403 in tryPost).
 *
 * Prompt Shields addition; not part of upstream Portkey.
 */
import { Context, Next } from 'hono';
import { env } from 'hono/adapter';
import catalogJson from './modelCatalog.json';
import {
  constructConfigFromRequestHeaders,
  tryTargetsRecursively,
} from './handlerUtils';
import { RouterError } from '../errors/RouterError';
import {
  classifyProxyRequest,
  configHasHooks,
  proxyGuardrailsUnsupportedResponse,
} from './proxyGuardrails';
import { virtualKeyOfContext } from '../middlewares/psVirtualKeys';
import { modelAllowed } from '../middlewares/psVirtualKeys/pool';
import { oidcIdentityOf } from '../middlewares/psOidc/identity';
import { modelAllowed as groupModelAllowed } from '../middlewares/psOidc/policy';
import { policyProviderId } from '../middlewares/psServedTarget';

export interface OpenAIModel {
  id: string;
  object: 'model';
  created: number;
  owned_by: string;
}

export interface AnthropicModel {
  type: 'model';
  id: string;
  display_name: string;
  created_at: string;
}

export interface AnthropicModelList {
  data: AnthropicModel[];
  has_more: boolean;
  first_id: string | null;
  last_id: string | null;
}

export interface AnthropicPageParams {
  limit?: string | null;
  after_id?: string | null;
  before_id?: string | null;
}

const DEFAULT_LIMIT = 20;
const MAX_LIMIT = 1000;

interface NormalisedModel {
  id: string;
  created: number; // unix seconds, 0 when unknown
  ownedBy: string;
  displayName: string;
}

function toUnixSeconds(value: unknown): number {
  if (typeof value === 'number' && Number.isFinite(value)) {
    // Treat millisecond timestamps as such.
    return Math.floor(value > 1e12 ? value / 1000 : value);
  }
  if (typeof value === 'string') {
    const ms = Date.parse(value);
    if (!Number.isNaN(ms)) return Math.floor(ms / 1000);
  }
  return 0;
}

/**
 * Extracts a provider-neutral model list from a provider response, or `null`
 * when the body is not a recognisable models list.
 */
export function extractModels(body: unknown): NormalisedModel[] | null {
  if (!body || typeof body !== 'object') return null;
  const b = body as Record<string, unknown>;
  const raw = Array.isArray(b.data)
    ? b.data
    : Array.isArray(b.models)
      ? b.models
      : null;
  if (!raw) return null;

  const models: NormalisedModel[] = [];
  for (const entry of raw) {
    const model = extractModel(entry);
    if (model) models.push(model);
  }
  return models;
}

/**
 * Extracts one provider-neutral model from a single model object (OpenAI,
 * Anthropic or Gemini style), or `null` when it has no usable id.
 */
export function extractModel(entry: unknown): NormalisedModel | null {
  if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return null;
  const e = entry as Record<string, unknown>;
  const id =
    typeof e.id === 'string'
      ? e.id
      : typeof e.name === 'string'
        ? e.name
        : null;
  if (!id) return null;
  return {
    id,
    created: toUnixSeconds(e.created ?? e.created_at),
    ownedBy: typeof e.owned_by === 'string' ? e.owned_by : '',
    displayName:
      typeof e.display_name === 'string'
        ? e.display_name
        : typeof e.displayName === 'string'
          ? e.displayName
          : id,
  };
}

export function isAnthropicModelList(body: unknown): boolean {
  if (!body || typeof body !== 'object') return false;
  const b = body as Record<string, unknown>;
  return (
    Array.isArray(b.data) &&
    'has_more' in b &&
    b.data.every((m: any) => m && typeof m === 'object' && m.type === 'model')
  );
}

export function toOpenAIModel(m: NormalisedModel): OpenAIModel {
  return {
    id: m.id,
    object: 'model',
    created: m.created,
    owned_by: m.ownedBy || 'system',
  };
}

export function toAnthropicModel(m: NormalisedModel): AnthropicModel {
  return {
    type: 'model',
    id: m.id,
    display_name: m.displayName,
    created_at: new Date(m.created * 1000).toISOString(),
  };
}

export function toOpenAIModelList(models: NormalisedModel[]): {
  object: 'list';
  data: OpenAIModel[];
} {
  return { object: 'list', data: models.map(toOpenAIModel) };
}

function parseLimit(limit?: string | null): number {
  const n = Number(limit);
  if (!limit || !Number.isInteger(n) || n < 1) return DEFAULT_LIMIT;
  return Math.min(n, MAX_LIMIT);
}

export function toAnthropicModelList(
  models: NormalisedModel[],
  page: AnthropicPageParams = {}
): AnthropicModelList {
  const limit = parseLimit(page.limit);
  let start = 0;
  let end = models.length;
  if (page.after_id) {
    const i = models.findIndex((m) => m.id === page.after_id);
    start = i === -1 ? models.length : i + 1;
  } else if (page.before_id) {
    const i = models.findIndex((m) => m.id === page.before_id);
    end = i === -1 ? 0 : i;
    start = Math.max(0, end - limit);
  }
  const slice = page.before_id
    ? models.slice(start, end)
    : models.slice(start, start + limit);
  const hasMore = page.before_id ? start > 0 : start + limit < models.length;

  const data: AnthropicModel[] = slice.map(toAnthropicModel);
  return {
    data,
    has_more: hasMore,
    first_id: data.length ? data[0].id : null,
    last_id: data.length ? data[data.length - 1].id : null,
  };
}

export function wantsAnthropicShape(headers: Headers): boolean {
  return !!headers.get('anthropic-version');
}

// ---------------------------------------------------------------------------
// Model catalog source
// ---------------------------------------------------------------------------

export interface CatalogModel {
  id: string;
  /** Catalog provider id (route-policy id, e.g. `mistral`, not `mistral-ai`). */
  provider: string;
  mode: string;
  maxInputTokens?: number;
  maxOutputTokens?: number;
  /** ISO date (YYYY-MM-DD) after which the model is no longer listed. */
  deprecationDate?: string;
}

export const MODEL_CATALOG: readonly CatalogModel[] = (
  catalogJson as { models: CatalogModel[] }
).models;
export const MODEL_CATALOG_VERSION: string = (
  catalogJson as { catalogVersion: string }
).catalogVersion;

export type ModelsSource = 'auto' | 'provider' | 'catalog';
const MODELS_SOURCES: readonly ModelsSource[] = ['auto', 'provider', 'catalog'];
let warnedSource: string | undefined;

/** `PS_MODELS_SOURCE`; anything unrecognised is `auto` (logged once). */
export function modelsSource(
  vars: Record<string, unknown> | undefined
): ModelsSource {
  const raw = vars?.PS_MODELS_SOURCE;
  if (raw === undefined || raw === null || raw === '') return 'auto';
  const v = String(raw).trim().toLowerCase();
  if ((MODELS_SOURCES as readonly string[]).includes(v))
    return v as ModelsSource;
  if (warnedSource !== v) {
    warnedSource = v;
    console.warn(
      `[PS models] PS_MODELS_SOURCE=${JSON.stringify(v)} is not one of ${MODELS_SOURCES.join(', ')}; using auto`
    );
  }
  return 'auto';
}

/** Gateway providers whose catalog id is neither theirs nor the route-policy id. */
const CATALOG_PROVIDER_ALIASES: Record<string, string> = {
  'vertex-ai': 'google',
};

/** The catalog provider id of a gateway provider id. */
export function catalogProviderId(gatewayProvider: string): string {
  const id = policyProviderId(gatewayProvider);
  return CATALOG_PROVIDER_ALIASES[id] ?? id;
}

/**
 * The provider a request names: `x-portkey-provider`, else the top-level
 * `provider` of an inline JSON `x-portkey-config`. Undefined otherwise
 * (no routing headers, a saved config id, or a multi-target config).
 */
export function namedProvider(headers: Headers): string | undefined {
  const header = headers.get('x-portkey-provider')?.trim().toLowerCase();
  if (header) return header;
  const config = headers.get('x-portkey-config');
  if (!config) return undefined;
  try {
    const parsed = JSON.parse(config);
    if (parsed && typeof parsed.provider === 'string' && parsed.provider)
      return parsed.provider.trim().toLowerCase();
  } catch {
    // A saved config id, not JSON.
  }
  return undefined;
}

/** True when the request carries provider routing (provider or config). */
export function hasProviderRouting(headers: Headers): boolean {
  return (
    !!headers.get('x-portkey-provider')?.trim() ||
    !!headers.get('x-portkey-config')?.trim()
  );
}

/**
 * A creation time read from a `YYYYMMDD` date in the model id (Anthropic's
 * dated ids such as `claude-sonnet-4-20250514`), else 0: the catalog does
 * not record release dates.
 */
export function createdFromId(id: string): number {
  const m = /(?:^|[^0-9])(20\d{2})(\d{2})(\d{2})(?![0-9])/.exec(id);
  if (!m) return 0;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  if (mo < 1 || mo > 12 || d < 1 || d > 31) return 0;
  const ms = Date.UTC(y, mo - 1, d);
  const back = new Date(ms);
  if (back.getUTCMonth() !== mo - 1 || back.getUTCDate() !== d) return 0;
  return Math.floor(ms / 1000);
}

/**
 * What the caller may see. Every list that is set must allow a model;
 * null or undefined allows everything.
 */
export interface ModelAccess {
  /** Virtual-key `allowed_models` (globs). */
  allowed?: string[] | null;
  /** OIDC policy group `models` (exact names or `prefix*`). */
  groupModels?: string[] | null;
  /** OIDC policy group `providers` (gateway provider ids). */
  groupProviders?: string[] | null;
}

/** True when a model allowlist (key or group) is set. */
export function restrictsModels(a: ModelAccess): boolean {
  return (
    (a.allowed !== null && a.allowed !== undefined) ||
    (a.groupModels !== null && a.groupModels !== undefined)
  );
}

/**
 * Whether the caller may see model `id`. `catalogProvider` (a catalog
 * provider id) is checked against the group's provider allowlist when
 * given; provider responses leave it out, the provider was already checked.
 */
export function modelVisible(
  a: ModelAccess,
  id: string,
  catalogProvider?: string
): boolean {
  if (!modelAllowed(a.allowed, id)) return false;
  if (a.groupModels && !groupModelAllowed(a.groupModels, id)) return false;
  if (
    catalogProvider !== undefined &&
    a.groupProviders &&
    !a.groupProviders.some((p) => catalogProviderId(p) === catalogProvider)
  )
    return false;
  return true;
}

/** The caller's virtual key and OIDC group allowlists. */
export function modelAccessOf(c: Context): ModelAccess {
  const group = oidcIdentityOf(c)?.group;
  return {
    allowed: allowedModelsOf(c),
    groupModels: group?.models ?? null,
    groupProviders: group?.providers ?? null,
  };
}

const asAccess = (a: ModelAccess | string[] | null): ModelAccess =>
  a === null ? {} : Array.isArray(a) ? { allowed: a } : a;

export interface CatalogQuery extends ModelAccess {
  /** Gateway provider id; narrows the list to that provider's models. */
  provider?: string;
  /** Anthropic shape: chat models only. */
  anthropic: boolean;
  now?: Date;
}

/**
 * The catalog models a request may see, in catalog order, one entry per id
 * (the first provider listing an id owns it when no provider is named).
 */
export function catalogModels(
  q: CatalogQuery,
  catalog: readonly CatalogModel[] = MODEL_CATALOG
): NormalisedModel[] {
  const today = (q.now ?? new Date()).toISOString().slice(0, 10);
  const provider = q.provider ? catalogProviderId(q.provider) : undefined;
  const seen = new Set<string>();
  const out: NormalisedModel[] = [];
  for (const m of catalog) {
    if (provider && m.provider !== provider) continue;
    if (m.deprecationDate && m.deprecationDate <= today) continue;
    if (q.anthropic && m.mode !== 'chat') continue;
    if (!modelVisible(q, m.id, m.provider)) continue;
    if (seen.has(m.id)) continue;
    seen.add(m.id);
    out.push({
      id: m.id,
      created: createdFromId(m.id),
      ownedBy: m.provider,
      displayName: m.id,
    });
  }
  return out;
}

/** The calling virtual key's `allowed_models`, or null (no key, no list). */
export function allowedModelsOf(c: Context): string[] | null {
  return virtualKeyOfContext(c)?.virtualKey.allowed_models ?? null;
}

/** A 404 for an unknown or disallowed model, in the caller's error shape. */
export function modelNotFound(id: string, anthropic: boolean): Response {
  const body = anthropic
    ? {
        type: 'error',
        error: { type: 'not_found_error', message: `model: ${id}` },
      }
    : {
        error: {
          message: `The model '${id}' does not exist or you do not have access to it.`,
          type: 'invalid_request_error',
          param: 'model',
          code: 'model_not_found',
        },
      };
  return new Response(JSON.stringify(body), {
    status: 404,
    headers: {
      'content-type': 'application/json',
      'x-ps-models-source': 'catalog',
    },
  });
}

function catalogJsonResponse(out: unknown): Response {
  return new Response(JSON.stringify(out), {
    status: 200,
    headers: {
      'content-type': 'application/json',
      'x-ps-models-source': 'catalog',
    },
  });
}

function catalogQueryOf(c: Context): CatalogQuery {
  return {
    provider: namedProvider(c.req.raw.headers),
    anthropic: wantsAnthropicShape(c.req.raw.headers),
    ...modelAccessOf(c),
  };
}

/** `GET /v1/models` from the catalog. */
export function catalogListResponse(c: Context): Response {
  const q = catalogQueryOf(c);
  const models = catalogModels(q);
  return catalogJsonResponse(
    q.anthropic
      ? toAnthropicModelList(models, pageParamsOf(c))
      : toOpenAIModelList(models)
  );
}

/** `GET /v1/models/{id}` from the catalog. */
export function catalogModelResponse(c: Context, id: string): Response {
  const q = catalogQueryOf(c);
  const model = catalogModels(q).find((m) => m.id === id);
  if (!model) return modelNotFound(id, q.anthropic);
  return catalogJsonResponse(
    q.anthropic ? toAnthropicModel(model) : toOpenAIModel(model)
  );
}

function pageParamsOf(c: Context): AnthropicPageParams {
  return {
    limit: c.req.query('limit'),
    after_id: c.req.query('after_id'),
    before_id: c.req.query('before_id'),
  };
}

/**
 * Mounted ahead of `requestValidator` on both models routes: answers from
 * the catalog when `PS_MODELS_SOURCE` is not `provider` and the request
 * names no provider or config (which `requestValidator` would refuse).
 * Everything else goes on to validation and `unifiedModelsHandler` /
 * `unifiedModelHandler`.
 */
export async function catalogModelsGate(
  c: Context,
  next: Next
): Promise<Response | void> {
  if (modelsSource(env(c) as Record<string, unknown>) === 'provider')
    return next();
  if (hasProviderRouting(c.req.raw.headers)) return next();
  const id = c.req.param('id');
  return id ? catalogModelResponse(c, id) : catalogListResponse(c);
}

/**
 * Rewrites a provider models response into the shape the caller expects.
 * Non-2xx responses and unrecognised bodies are returned unchanged.
 */
export async function normaliseModelsResponse(
  res: Response,
  anthropic: boolean,
  page: AnthropicPageParams,
  access: ModelAccess | string[] | null = null
): Promise<Response> {
  const a = asAccess(access);
  const filtered = restrictsModels(a);
  if (!res.ok) return res;
  let body: unknown;
  try {
    body = await res.clone().json();
  } catch {
    return res;
  }

  let out: unknown;
  // A virtual key's allowed_models or an OIDC group's models: drop the
  // models the caller may not call. The upstream request was sent without
  // the caller's cursor (see unifiedModelsHandler), so paging is always done
  // here on the filtered list.
  const keep = (models: NormalisedModel[]) =>
    filtered ? models.filter((m) => modelVisible(a, m.id)) : models;
  if (anthropic) {
    // Provider already paginated in Anthropic's shape (e.g. Anthropic itself).
    if (!filtered && isAnthropicModelList(body)) return res;
    const models = extractModels(body);
    if (!models) return res;
    out = toAnthropicModelList(keep(models), page);
  } else {
    const models = extractModels(body);
    if (!models) return res;
    out = toOpenAIModelList(keep(models));
  }

  return jsonLike(res, out);
}

/**
 * Rewrites a provider's single-model response (`GET /v1/models/{id}`) into
 * the shape the caller expects: Anthropic's model object for
 * `anthropic-version` callers, OpenAI's otherwise. Non-2xx responses and
 * unrecognised bodies are returned unchanged.
 */
export async function normaliseModelResponse(
  res: Response,
  anthropic: boolean
): Promise<Response> {
  if (!res.ok) return res;
  let body: unknown;
  try {
    body = await res.clone().json();
  } catch {
    return res;
  }
  const b = body as Record<string, unknown> | null;
  // Already in the caller's shape (e.g. Anthropic's own model object).
  if (anthropic && b?.type === 'model') return res;
  if (!anthropic && b?.object === 'model') return res;
  const model = extractModel(body);
  if (!model) return res;
  return jsonLike(
    res,
    anthropic ? toAnthropicModel(model) : toOpenAIModel(model)
  );
}

/** A JSON response with `res`'s status and headers and a new body. */
function jsonLike(res: Response, out: unknown): Response {
  const headers = new Headers(res.headers);
  headers.delete('content-length');
  headers.delete('content-encoding');
  headers.set('content-type', 'application/json');
  return new Response(JSON.stringify(out), { status: res.status, headers });
}

/**
 * Proxies the request to the configured provider's models endpoint. Routing
 * errors become a JSON 400, anything else a JSON 500.
 */
async function proxyModelsRequest(c: Context): Promise<Response> {
  try {
    // Same upstream call proxyHandler makes for a GET, but always with an
    // empty params object: proxyHandler leaves the body undefined when the
    // caller sends no content-type (as SDK GETs often do), which tryPost
    // cannot handle.
    const requestHeaders = Object.fromEntries(c.req.raw.headers);
    const config = constructConfigFromRequestHeaders(requestHeaders);
    // Same up-front guardrail gate as proxyHandler (the /v1 catch-all): a
    // lookup the hooks cannot classify (e.g. an id with slashes) is refused
    // before any target, so a fallback order cannot reach an upstream first.
    if (configHasHooks(config)) {
      const decision = classifyProxyRequest(c, 'GET', {}, requestHeaders);
      if (decision.kind === 'unsupported') {
        return proxyGuardrailsUnsupportedResponse(decision.reason, c);
      }
    }
    return await tryTargetsRecursively(
      c,
      config,
      {},
      requestHeaders,
      'proxy',
      'GET',
      'config'
    );
  } catch (err: any) {
    const isRouterError = err instanceof RouterError;
    return new Response(
      JSON.stringify({
        status: 'failure',
        message: isRouterError ? err.message : `Proxy error: ${err.message}`,
      }),
      {
        status: isRouterError ? 400 : 500,
        headers: { 'content-type': 'application/json' },
      }
    );
  }
}

/**
 * Larger than any provider's model list. Sent upstream in place of the
 * caller's `limit` when a model allowlist (virtual key or OIDC group)
 * filters the list, so
 * the gateway pages over the whole filtered list (only when the caller sent
 * `limit`, i.e. the provider already accepted that parameter).
 */
export const FILTERED_UPSTREAM_LIMIT = '1000';

/**
 * With a filter, the provider is asked for its whole list: `after_id` /
 * `before_id` are removed (the cursor is applied locally after filtering)
 * and `limit`, when sent, is raised to FILTERED_UPSTREAM_LIMIT.
 */
function requestFullUpstreamList(c: Context): void {
  const url = new URL(c.req.url);
  const params = url.searchParams;
  if (
    !params.has('after_id') &&
    !params.has('before_id') &&
    !params.has('limit')
  )
    return;
  params.delete('after_id');
  params.delete('before_id');
  if (params.has('limit')) params.set('limit', FILTERED_UPSTREAM_LIMIT);
  c.req.raw = new Request(url.toString(), c.req.raw);
}

export async function unifiedModelsHandler(c: Context): Promise<Response> {
  if (modelsSource(env(c) as Record<string, unknown>) === 'catalog')
    return catalogListResponse(c);
  const page = pageParamsOf(c);
  const access = modelAccessOf(c);
  if (restrictsModels(access)) requestFullUpstreamList(c);
  const res = await proxyModelsRequest(c);
  return normaliseModelsResponse(
    res,
    wantsAnthropicShape(c.req.raw.headers),
    page,
    access
  );
}

/** `GET /v1/models/{id}`: one model, in the caller's shape. */
export async function unifiedModelHandler(c: Context): Promise<Response> {
  const id = c.req.param('id') ?? '';
  if (modelsSource(env(c) as Record<string, unknown>) === 'catalog')
    return catalogModelResponse(c, id);
  const anthropic = wantsAnthropicShape(c.req.raw.headers);
  // A model the virtual key or OIDC group may not call does not exist for
  // its holder; the provider is not asked.
  if (!modelVisible(modelAccessOf(c), id)) return modelNotFound(id, anthropic);
  const res = await proxyModelsRequest(c);
  return normaliseModelResponse(res, anthropic);
}
