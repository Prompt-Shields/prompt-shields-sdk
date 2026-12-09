/**
 * PS fork (#343): `x-portkey-config` on a call made with a virtual key.
 *
 * A config may route a virtual-key call across targets (fallback,
 * loadbalance, conditional, nested strategies, retries, caching, a model
 * per target), as long as nothing in it can move the upstream host, bring
 * credentials or hooks, change what the call does beyond its model, or
 * multiply the provider calls one request makes. Every node of the config
 * (the root and each target, recursively) is checked; the keys are compared
 * in the camelCase form the gateway reads them in (handlerUtils
 * constructConfigFromRequestHeaders), and in the form they were sent:
 *
 * - refused outright: a custom host or URL (`custom_host`, `url_to_fetch`,
 *   and any key whose name mentions a URL, host or endpoint, such as
 *   `oauth_token_url`, `huggingface_base_url`, `azure_foundry_url`);
 *   credentials and authentication options (`api_key`, `anthropic_api_key`,
 *   upstream's `virtual_key` and its `*_details` settings, and any key whose
 *   name mentions a token, secret, access key, password, private key,
 *   service account, role ARN, external id, client id, tenant, auth type or
 *   auth mode, such as `azure_ad_token`, `aws_access_key_id`,
 *   `azure_auth_mode: managed`, `aws_auth_type: serviceRole`): the call
 *   runs on the pool's credentials only; and hooks or guardrails
 *   (`before_request_hooks`, `after_request_hooks`, `input_guardrails`,
 *   `output_guardrails`, and their `default_*` forms);
 * - `override_params` may set `model` only (a string): any other body
 *   override could replace what the gateway checked (a batch's
 *   `input_file_id`, `max_tokens` behind the rate-limit and budget
 *   estimates). The model is checked against `allowed_models` per target in
 *   tryPost, and psRateLimit and psBudget count it (configModels);
 * - fan-out is bounded: at most MAX_TARGETS targets in the whole config,
 *   `retry.attempts` at most MAX_RETRIES, and every `on_status_codes` (on a
 *   node, its `strategy` or its `retry`) lists 4xx/5xx codes only, so a
 *   success is never retried or fallen through (each would be a billed
 *   generation that the per-request limits and budgets count once);
 * - allowed as they are: `strategy` (besides its status codes), `cache`,
 *   `metadata`, `name`, `forward_headers` (header names);
 * - anything else must be a number, a boolean, or a plain name (letters,
 *   digits, `.`, `_`, `-`; the rule header mode applies to `x-portkey-*`
 *   headers, psOidc gatewayKeyAllowed): a name can fill its slot in the
 *   provider's URL template (an Azure resource, a Vertex region) but never
 *   replace the host. Objects and arrays are refused.
 *
 * Every provider the config names must be in the key's pool (else 403
 * before anything is sent); tryPost checks it again per target, with the
 * model each target actually sends, and sends each target with its own
 * provider's pool credentials. Nodes that name a provider and no targets
 * get `api_key` set to a placeholder ({@link CONFIG_CREDENTIAL_PLACEHOLDER}),
 * which the config schema needs and tryPost always replaces: the config the
 * other middlewares and the logs see never holds a provider key.
 */

import { MAX_RETRIES } from '../../globals';

/** The most targets a virtual-key config may hold, nested ones included. */
export const MAX_TARGETS = 10;

/** The `api_key` written into a virtual-key config; never sent upstream. */
export const CONFIG_CREDENTIAL_PLACEHOLDER = 'ps-virtual-key-pool-credential';

/** The deepest config nesting accepted (the validator caps targets too). */
const MAX_DEPTH = 8;

const PLAIN_NAME = /^[A-Za-z0-9._-]*$/;
const HOST_LIKE = /(url|host|endpoint)/i;
const CREDENTIAL_LIKE =
  /(token|secret|access_?key|password|passphrase|private_?key|service_?account|role_?arn|external_?id|client_?id|tenant|auth_?type|auth_?mode|credential)/i;
const MAX_MODEL_LENGTH = 256;

/** camelCase as utils.ts convertKeysToCamelCase converts config keys. */
const camel = (key: string) =>
  key.replace(/(_\w)/g, (match) => match[1].toUpperCase());

const REFUSED = new Map<string, string>([
  ['customHost', 'a custom host'],
  ['urlToFetch', 'a custom host'],
  ['apiKey', 'its own credentials'],
  ['anthropicApiKey', 'its own credentials'],
  ['virtualKey', 'its own credentials'],
  ['virtualKeyDetails', 'its own credentials'],
  ['integrationDetails', 'its own credentials'],
  ['integrationModelDetails', 'its own credentials'],
  ['beforeRequestHooks', 'hooks or guardrails'],
  ['afterRequestHooks', 'hooks or guardrails'],
  ['inputGuardrails', 'hooks or guardrails'],
  ['outputGuardrails', 'hooks or guardrails'],
  ['defaultInputGuardrails', 'hooks or guardrails'],
  ['defaultOutputGuardrails', 'hooks or guardrails'],
  ['inputMutators', 'hooks or guardrails'],
  ['outputMutators', 'hooks or guardrails'],
]);

/** Keys whose values are taken as they are (they cannot reach the URL). */
const OPAQUE = new Set(['cache', 'metadata', 'name']);

export type VirtualKeyConfigResult =
  | {
      ok: true;
      /** The config to send on, with credential placeholders. */
      config: Record<string, unknown>;
      /** The providers the config names (lowercase, in order, unique). */
      providers: string[];
    }
  | { ok: false; reason: string };

const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v);

/**
 * Checks and rewrites a virtual-key call's `x-portkey-config` (module doc).
 * A config that is not inline JSON (a saved config id) is refused.
 */
export function virtualKeyConfig(raw: string): VirtualKeyConfigResult {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { ok: false, reason: 'the config must be inline JSON' };
  }
  if (!isObject(parsed))
    return { ok: false, reason: 'the config must be a JSON object' };
  const providers: string[] = [];
  const count = { targets: 0 };
  const reason = checkNode(parsed, providers, count, 0, 'config');
  if (reason) return { ok: false, reason };
  return { ok: true, config: rewrite(parsed), providers };
}

/** Why `codes` is not a list of 4xx/5xx status codes, or undefined. */
function statusCodesProblem(codes: unknown, where: string): string | undefined {
  if (
    !Array.isArray(codes) ||
    codes.some((n) => !Number.isInteger(n) || n < 400 || n > 599)
  )
    return `${where} must list 4xx/5xx status codes only`;
  return undefined;
}

function checkStrategy(value: unknown, where: string): string | undefined {
  if (!isObject(value)) return `${where} must be an object`;
  for (const [key, v] of Object.entries(value))
    if (camel(key) === 'onStatusCodes') {
      const r = statusCodesProblem(v, `${where}.${key}`);
      if (r) return r;
    }
  return undefined;
}

function checkRetry(value: unknown, where: string): string | undefined {
  if (!isObject(value)) return `${where} must be an object`;
  for (const [key, v] of Object.entries(value)) {
    const ck = camel(key);
    if (ck === 'attempts') {
      if (
        !Number.isInteger(v) ||
        (v as number) < 0 ||
        (v as number) > MAX_RETRIES
      )
        return `${where}.${key} must be an integer from 0 to ${MAX_RETRIES}`;
    } else if (ck === 'onStatusCodes') {
      const r = statusCodesProblem(v, `${where}.${key}`);
      if (r) return r;
    } else if (ck === 'useRetryAfterHeader') {
      if (typeof v !== 'boolean') return `${where}.${key} must be a boolean`;
    } else return `${where}.${key} is not allowed with a virtual key`;
  }
  return undefined;
}

function checkOverrideParams(
  value: unknown,
  where: string
): string | undefined {
  if (!isObject(value)) return `${where} must be an object`;
  for (const [key, v] of Object.entries(value)) {
    if (key !== 'model')
      return `${where}.${key}: with a virtual key, override_params may set model only`;
    if (typeof v !== 'string' || !v || v.length > MAX_MODEL_LENGTH)
      return `${where}.model must be a model name`;
  }
  return undefined;
}

function checkNode(
  node: Record<string, unknown>,
  providers: string[],
  count: { targets: number },
  depth: number,
  where: string
): string | undefined {
  if (depth > MAX_DEPTH) return `${where} is nested too deeply`;
  for (const [key, value] of Object.entries(node)) {
    const ck = camel(key);
    const refused = REFUSED.get(ck);
    if (refused)
      return `${where}.${key}: a virtual key cannot carry ${refused}`;
    if (HOST_LIKE.test(key) || HOST_LIKE.test(ck))
      return `${where}.${key}: a virtual key cannot carry a custom host`;
    if (CREDENTIAL_LIKE.test(key) || CREDENTIAL_LIKE.test(ck))
      return `${where}.${key}: a virtual key cannot carry its own credentials`;
    if (ck === 'targets') {
      if (!Array.isArray(value)) return `${where}.targets must be an array`;
      count.targets += value.length;
      if (count.targets > MAX_TARGETS)
        return `a config used with a virtual key may hold at most ${MAX_TARGETS} targets`;
      for (let i = 0; i < value.length; i++) {
        const target = value[i];
        if (!isObject(target))
          return `${where}.targets[${i}] must be an object`;
        const r = checkNode(
          target,
          providers,
          count,
          depth + 1,
          `${where}.targets[${i}]`
        );
        if (r) return r;
      }
      continue;
    }
    if (ck === 'provider') {
      if (typeof value !== 'string' || !PLAIN_NAME.test(value.trim()))
        return `${where}.provider must be a provider name`;
      const p = value.trim().toLowerCase();
      if (p && !providers.includes(p)) providers.push(p);
      continue;
    }
    if (ck === 'forwardHeaders') {
      if (
        !Array.isArray(value) ||
        value.some((h) => typeof h !== 'string' || !PLAIN_NAME.test(h))
      )
        return `${where}.${key} must list header names`;
      continue;
    }
    let r: string | undefined;
    if (ck === 'strategy') r = checkStrategy(value, `${where}.${key}`);
    else if (ck === 'retry') r = checkRetry(value, `${where}.${key}`);
    else if (ck === 'overrideParams')
      r = checkOverrideParams(value, `${where}.${key}`);
    else if (ck === 'onStatusCodes')
      r = statusCodesProblem(value, `${where}.${key}`);
    else if (OPAQUE.has(ck)) continue;
    else if (
      value === null ||
      typeof value === 'number' ||
      typeof value === 'boolean' ||
      (typeof value === 'string' && PLAIN_NAME.test(value.trim()))
    )
      continue;
    else
      r = `${where}.${key}: with a virtual key, provider options must be plain names (letters, digits, '.', '_', '-')`;
    if (r) return r;
  }
  return undefined;
}

/** A copy with `api_key` placeholders on the nodes that name a provider. */
function rewrite(node: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = { ...node };
  const targetsKey = Object.keys(out).find((k) => camel(k) === 'targets');
  if (targetsKey && Array.isArray(out[targetsKey])) {
    out[targetsKey] = (out[targetsKey] as Record<string, unknown>[]).map(
      rewrite
    );
  } else if (Object.keys(out).some((k) => camel(k) === 'provider')) {
    out.api_key = CONFIG_CREDENTIAL_PLACEHOLDER;
  }
  return out;
}
