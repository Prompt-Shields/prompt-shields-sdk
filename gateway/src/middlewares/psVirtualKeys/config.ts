/**
 * PS fork (#343): `x-portkey-config` on a call made with a virtual key.
 *
 * A config may route a virtual-key call across targets (fallback,
 * loadbalance, conditional, nested strategies, retries, caching,
 * override_params), as long as nothing in it can move the upstream host or
 * bring its own credentials or hooks. Every node of the config (the root and
 * each target, recursively) is checked; the keys are compared in the
 * camelCase form the gateway reads them in (handlerUtils
 * constructConfigFromRequestHeaders), and in the form they were sent:
 *
 * - refused outright: a custom host or URL (`custom_host`, `url_to_fetch`,
 *   and any key whose name mentions a URL, host or endpoint, such as
 *   `oauth_token_url`, `huggingface_base_url`, `azure_foundry_url`), the
 *   caller's own credentials (`api_key`, `anthropic_api_key`, upstream's
 *   `virtual_key` and its `*_details` settings), and hooks or guardrails
 *   (`before_request_hooks`, `after_request_hooks`, `input_guardrails`,
 *   `output_guardrails`, and their `default_*` forms): a plugin is told the
 *   request, and the virtual key's credentials stay inside the gateway;
 * - allowed as they are: `targets` (each checked), `strategy`, `retry`,
 *   `cache`, `override_params` (the body; the model it sets is checked
 *   against `allowed_models` per target in tryPost), `metadata`,
 *   `forward_headers`, `on_status_codes`, `name`;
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

/** The `api_key` written into a virtual-key config; never sent upstream. */
export const CONFIG_CREDENTIAL_PLACEHOLDER = 'ps-virtual-key-pool-credential';

/** The deepest config nesting accepted (the validator caps targets too). */
const MAX_DEPTH = 8;

const PLAIN_NAME = /^[A-Za-z0-9._-]*$/;
const HOST_LIKE = /(url|host|endpoint)/i;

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
const OPAQUE = new Set([
  'strategy',
  'retry',
  'cache',
  'overrideParams',
  'metadata',
  'onStatusCodes',
  'name',
]);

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
  const reason = checkNode(parsed, providers, 0, 'config');
  if (reason) return { ok: false, reason };
  return { ok: true, config: rewrite(parsed), providers };
}

function checkNode(
  node: Record<string, unknown>,
  providers: string[],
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
    if (ck === 'targets') {
      if (!Array.isArray(value)) return `${where}.targets must be an array`;
      for (let i = 0; i < value.length; i++) {
        const target = value[i];
        if (!isObject(target))
          return `${where}.targets[${i}] must be an object`;
        const r = checkNode(
          target,
          providers,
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
    if (OPAQUE.has(ck)) continue;
    if (
      value === null ||
      typeof value === 'number' ||
      typeof value === 'boolean'
    )
      continue;
    if (typeof value === 'string' && PLAIN_NAME.test(value.trim())) continue;
    return `${where}.${key}: with a virtual key, provider options must be plain names (letters, digits, '.', '_', '-')`;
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
