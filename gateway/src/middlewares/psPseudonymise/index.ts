/**
 * PS fork (#350): reversible pseudonymisation of model calls (opt-in).
 *
 * When enabled (central `pseudonymisation` section, else PS_PSEUDONYMISE;
 * see ./config.ts; plus the sections of the team and project the call
 * names, which only add to it: its virtual key's binding, else
 * X-PS-Team / X-PS-Project), each Chat Completions, Anthropic Messages and OpenAI
 * Responses request has the PII values the detector finds replaced by
 * typed placeholders (`⟦EMAIL_1⟧`, see ./core.ts) before anything below
 * this middleware sees it, and the answer has them put back, streamed or
 * not, on its way out. The mapping lives in this request's memory only and
 * is dropped when the response (or stream) ends.
 *
 * Mounted after the router and budgets (src/index.ts): the data policy
 * classifies and routes on the original prompt, never on placeholders, so a
 * pseudonymised call is never routed below the sensitivity of what the
 * caller wrote. Mounted before telemetry, OpenTelemetry, guardrail hooks
 * and the response cache, so none of them (nor the provider) receives an
 * original value: they see the placeholders in the request and in the
 * answer, and cached answers hold placeholders only.
 *
 * Disabled (the default) it calls next() and does nothing else: requests
 * and responses are byte-identical to a gateway without it. Enabled, a
 * request in which nothing is found is also passed through untouched.
 *
 * Also covered: legacy completions (`prompt`, `suffix`; `choices[].text`
 * restored) and embeddings (`input`; the answer is vectors, so nothing is
 * restored and the mapping is dropped before the upstream call).
 *
 * A caller can opt one request in with `X-PS-Pseudonymise: true` while the
 * policy leaves pseudonymisation off (the policy's categories and
 * on_unsupported, if a section sets them, else all categories and
 * `refuse`). The header can only turn it on: `false` never turns off what
 * the policy enables.
 *
 * A central-policy guardrail rule with action `pseudonymise` (#349,
 * psGuardrails) turns it on for one call the same way, for the rule's
 * categories (added to the policy's when that is on too), with
 * on_unsupported `refuse`; psGuardrails redacts instead when it can see
 * the call would be refused.
 *
 * Each call it sees is counted (ps_gateway_pseudonymisation_requests_total,
 * ps_gateway_pseudonymised_entities_total), a pseudonymised call writes a
 * `pii.pseudonymised` security event and a refusal a `payload.rejected`
 * one (reason `pseudonymisation_unsupported`); telemetry and OTel spans
 * carry the count of values replaced. Counts and categories only.
 */
import { Context, Next } from 'hono';
import { isMcpProxyPath } from '../../mcp/paths';
import { credentialScope } from '../policyPull/credentialScope';
import {
  centralPseudonymisation,
  centralPseudonymisationFor,
} from '../policyPull/state';
import { recordPseudonymisation } from '../psSecurityEvents';
import type {
  PseudonymisationRefusal,
  PseudonymisationSource,
} from '../psSecurityEvents/schema';
import {
  optInSettings,
  PseudonymisationSettings,
  pseudonymisationFromEnv,
} from './config';
import {
  GUARDRAIL_PSEUDONYMISE_KEY,
  PSEUDONYMISATION_CACHE_SCOPE_KEY,
  PSEUDONYMISED_KEY,
  PseudonymisedMark,
  UNRESTORED_RESPONSE_KEY,
} from './contextKeys';
import { Pseudonymisation, Surface, hasTokenInput } from './core';
import { restoreSSE } from './stream';

/** Response header: how many distinct values were replaced (a count only). */
export const PSEUDONYMISED_HEADER = 'x-ps-pseudonymised';

/** Request header: a caller's per-request opt-in (`true`, `1`, `yes`, `on`). */
export const PSEUDONYMISE_REQUEST_HEADER = 'x-ps-pseudonymise';

/**
 * The opt-in header's value: `on`, `off`, or `invalid` (refused, so a typo
 * never silently sends the original values); undefined when absent.
 */
export function optInOf(
  raw: string | undefined
): 'on' | 'off' | 'invalid' | undefined {
  if (raw === undefined) return undefined;
  const v = raw.trim().toLowerCase();
  if (['true', '1', 'yes', 'on'].includes(v)) return 'on';
  if (['false', '0', 'no', 'off', ''].includes(v)) return 'off';
  return 'invalid';
}

/** The request shape at `path`, if the gateway can pseudonymise it. */
export function surfaceOf(method: string, path: string): Surface | undefined {
  if (method !== 'POST') return undefined;
  switch (path.replace(/\/+$/, '')) {
    case '/v1/chat/completions':
      return 'chat';
    case '/v1/messages':
    case '/v1/messages/count_tokens':
      return 'messages';
    case '/v1/responses':
    case '/v1/responses/input_tokens':
      return 'responses';
    case '/v1/completions':
      return 'completions';
    case '/v1/embeddings':
      return 'embeddings';
    default:
      return undefined;
  }
}

/**
 * True for requests that carry no prompt: reads, deletes, CORS preflight,
 * cancelling a response, feedback (which goes to the collector, not a
 * provider) and MCP proxy traffic (not a model call, #63). Realtime is a
 * GET upgrade that carries prompts, so it is not one.
 */
function carriesNoPrompt(method: string, path: string): boolean {
  if (isMcpProxyPath(path) || path === '/v1/feedback') return true;
  if (/^\/v1\/responses\/[^/]+\/cancel\/?$/.test(path)) return true;
  if (method === 'GET') return !path.startsWith('/v1/realtime');
  return method === 'HEAD' || method === 'OPTIONS' || method === 'DELETE';
}

function refuse(
  c: Context,
  message: string,
  reason: PseudonymisationRefusal,
  source: PseudonymisationSource,
  surface?: Surface
): Response {
  recordPseudonymisation(c, 'refused', { surface, source, reason });
  return c.json(
    {
      error: {
        message: `Pseudonymisation is enabled: ${message}`,
        type: 'invalid_request_error',
        param: null,
        code: 'pseudonymisation_unsupported',
      },
    },
    400
  );
}

const isObj = (v: unknown): v is Record<string, any> =>
  !!v && typeof v === 'object' && !Array.isArray(v);

// Body fields that carry the prompt (what pseudonymiseBody walks).
const PROMPT_FIELDS = [
  'messages',
  'system',
  'prediction',
  'input',
  'instructions',
  'prompt',
  'suffix',
];

/**
 * Every `override_params` (or `overrideParams`) object at any target of
 * the request's inline gateway config (x-portkey-config). They are merged
 * into the upstream body below this middleware.
 */
export function configOverrideParams(
  header: string | undefined
): Record<string, any>[] {
  if (!header) return [];
  let config: unknown;
  try {
    config = JSON.parse(header);
  } catch {
    return []; // not an inline config: the handler rejects or ignores it
  }
  const found: Record<string, any>[] = [];
  const stack: [unknown, number][] = [[config, 0]];
  while (stack.length) {
    const [node, depth] = stack.pop() as [unknown, number];
    if (depth > 32 || !node || typeof node !== 'object') continue;
    if (!Array.isArray(node)) {
      for (const key of ['override_params', 'overrideParams']) {
        const op = (node as Record<string, any>)[key];
        if (isObj(op)) found.push(op);
      }
    }
    for (const v of Object.values(node)) stack.push([v, depth + 1]);
  }
  return found;
}

/**
 * True when the request's gateway config sets prompt fields through
 * `override_params` at any target: those would reach the provider
 * unreplaced.
 */
export function configOverridesPrompt(header: string | undefined): boolean {
  return configOverrideParams(header).some((op) =>
    PROMPT_FIELDS.some((f) => f in op)
  );
}

// Tool types the provider runs itself (Anthropic server tools, Responses
// hosted tools): what they fetch or compute reaches the model without
// passing through the gateway, so it can neither be pseudonymised nor be
// checked for placeholder-shaped text.
const PROVIDER_TOOL_TYPE =
  /^(web_search|web_fetch|code_execution|tool_search_tool|mcp|file_search|code_interpreter)/;

/**
 * The first provider-side tool or MCP server `body` enables (a name for the
 * refusal message), or undefined. Anthropic: `mcp_servers` and server tool
 * types. Responses: hosted tool types (`mcp`, `web_search*`,
 * `file_search`, `code_interpreter`). Chat Completions:
 * `web_search_options`.
 */
export function providerSideTool(body: unknown): string | undefined {
  if (!isObj(body)) return undefined;
  if (Array.isArray(body.mcp_servers) && body.mcp_servers.length)
    return 'mcp_servers';
  if (body.web_search_options != null) return 'web_search_options';
  if (Array.isArray(body.tools))
    for (const tool of body.tools) {
      const type = isObj(tool) ? tool.type : undefined;
      if (typeof type === 'string' && PROVIDER_TOOL_TYPE.test(type))
        return `a ${type} tool`;
    }
  return undefined;
}

/**
 * Settings in force for this request. `optIn`: the caller opted in with
 * X-PS-Pseudonymise, so a base level that is off counts as on (with its
 * categories and on_unsupported) before the team and project levels are
 * added, and naming a team never narrows the opt-in.
 */
export type SettingsProvider = (
  c: Context,
  optIn?: boolean
) => PseudonymisationSettings | undefined;

/**
 * `provide` overrides where settings come from (tests); by default the
 * central tenant section, else PS_PSEUDONYMISE* from `env` (parsed once
 * here so an invalid local setting fails the start), plus the central
 * sections of the team and project the call names (X-PS-Team /
 * X-PS-Project), added up.
 */
export function psPseudonymise(
  provide?: SettingsProvider,
  env: Record<string, string | undefined> = typeof process !== 'undefined'
    ? process.env
    : {}
) {
  const local = pseudonymisationFromEnv(env);
  const settingsOf: SettingsProvider =
    provide ??
    ((c, optIn) => {
      // A credential's binding decides the team, else the caller's header
      // (which can only add protection), as for guardrails.
      const scope = credentialScope(c);
      const base = centralPseudonymisation() ?? local;
      return centralPseudonymisationFor(
        optIn && !base?.enabled ? optInSettings(base) : base,
        scope ? scope.team : c.req.header('x-ps-team') || undefined,
        scope ? scope.project : c.req.header('x-ps-project') || undefined
      );
    });

  return async (c: Context, next: Next) => {
    const policy = settingsOf(c);
    const header = c.req.header(PSEUDONYMISE_REQUEST_HEADER);
    const fromGuardrail = c.get(GUARDRAIL_PSEUDONYMISE_KEY as any) as
      | string[]
      | undefined;
    // Off and not asked for: nothing else runs (byte-identical).
    if (!policy?.enabled && header === undefined && !fromGuardrail?.length)
      return next();

    const method = c.req.method;
    const path = c.req.path;
    const optIn = optInOf(header);
    const surface = surfaceOf(method, path);
    if (optIn === 'invalid') {
      if (carriesNoPrompt(method, path) && !policy?.enabled) return next();
      if (!carriesNoPrompt(method, path))
        return refuse(
          c,
          `${PSEUDONYMISE_REQUEST_HEADER} must be true or false`,
          'invalid_header',
          'header',
          surface
        );
    }
    let settings: PseudonymisationSettings;
    let source: PseudonymisationSource = 'policy';
    if (optIn === 'on') {
      // The opt-in added to whatever the policy levels turn on.
      const withHeader = settingsOf(c, true);
      settings = withHeader?.enabled
        ? withHeader
        : policy?.enabled
          ? policy
          : optInSettings(policy);
      if (!policy?.enabled) source = 'header';
    } else if (policy?.enabled) settings = policy;
    else if (fromGuardrail?.length) {
      settings = {
        enabled: true,
        categories: fromGuardrail,
        onUnsupported: 'refuse',
      };
    } else return next();
    // A guardrail's categories are pseudonymised whatever else is on
    // (undefined categories already means all of them).
    if (fromGuardrail?.length && settings.categories)
      settings = {
        ...settings,
        categories: [...new Set([...settings.categories, ...fromGuardrail])],
      };

    const strict = settings.onUnsupported === 'refuse';
    const passthrough = () => {
      recordPseudonymisation(c, 'passthrough', { surface, source });
      return next();
    };
    if (!surface) {
      if (carriesNoPrompt(method, path)) return next();
      if (strict)
        return refuse(
          c,
          `${method} ${path} cannot be pseudonymised`,
          'unsupported_endpoint',
          source
        );
      return passthrough();
    }
    // The response cache keeps pseudonymised calls apart from plain ones
    // (and by categories): a (semantic) hit must never hand a plain call's
    // answer, with its values, to a pseudonymised caller, or placeholders
    // to a plain call.
    c.set(
      PSEUDONYMISATION_CACHE_SCOPE_KEY as any,
      settings.categories ? [...settings.categories].sort().join(',') : '*'
    );
    if (strict && configOverridesPrompt(c.req.header('x-portkey-config')))
      return refuse(
        c,
        'override_params in the gateway config cannot set prompt fields (messages, system, input, ...)',
        'config_override',
        source,
        surface
      );
    const contentType = (c.req.header('content-type') || '').toLowerCase();
    if (!contentType.includes('application/json')) {
      if (strict)
        return refuse(
          c,
          'the request body must be JSON',
          'non_json_body',
          source,
          surface
        );
      return passthrough();
    }
    let body: unknown;
    try {
      body = await c.req.json();
    } catch {
      // Not JSON: the handler rejects it, and it reaches no provider.
      return next();
    }
    if (!isObj(body)) return next();
    if (
      surface === 'responses' &&
      strict &&
      (body.previous_response_id != null || body.conversation != null)
    )
      return refuse(
        c,
        'previous_response_id and conversation (provider-side state) are not supported; send the conversation in input',
        'provider_state',
        source,
        surface
      );
    const overrides = configOverrideParams(c.req.header('x-portkey-config'));
    const providerTool = [body, ...overrides]
      .map(providerSideTool)
      .find((t) => t !== undefined);
    if (providerTool && strict)
      return refuse(
        c,
        `${providerTool} runs at the provider, whose fetched or computed content the gateway cannot pseudonymise`,
        'provider_side_tools',
        source,
        surface
      );
    const tokenInput = hasTokenInput(surface, body);
    if (tokenInput && strict)
      return refuse(
        c,
        'token-id prompts and inputs cannot be pseudonymised; send text',
        'token_input',
        source,
        surface
      );

    const pseudo = new Pseudonymisation(settings.categories);
    let replaced: unknown;
    try {
      // Config overrides (tools, response formats ...) are merged into the
      // body later: placeholder-shaped text in them is never minted either.
      pseudo.reserveAll(overrides);
      replaced = pseudo.pseudonymiseBody(surface, body);
    } catch (err) {
      // Fail closed: never forward a body that was meant to be replaced.
      pseudo.clear();
      console.warn(
        '[PS Pseudonymise] refusing the call:',
        (err as Error)?.name
      );
      return refuse(
        c,
        'the request could not be pseudonymised',
        'pseudonymisation_failed',
        source,
        surface
      );
    }
    if (!pseudo.active) {
      // Token ids sent anyway (passthrough): counted as such.
      recordPseudonymisation(c, tokenInput ? 'passthrough' : 'nothing_found', {
        surface,
        source,
      });
      return next();
    }

    const byCategory = pseudo.stats().entities;
    const entities = Object.values(byCategory).reduce((a, b) => a + b, 0);
    recordPseudonymisation(c, 'pseudonymised', {
      surface,
      source,
      entities: byCategory,
    });
    c.set(PSEUDONYMISED_KEY as any, { entities } as PseudonymisedMark);
    // Embeddings answer with vectors: there is nothing to restore, so the
    // mapping is not kept while the provider is called.
    const restoring = surface !== 'embeddings';
    if (!restoring) pseudo.clear();
    const serialized = JSON.stringify(replaced);
    // Every later body read (json(), text(), the raw request) gets the
    // pseudonymised body.
    (c.req as any).bodyCache = { text: Promise.resolve(serialized) };
    const headers = new Headers(c.req.raw.headers);
    headers.delete('content-length');
    c.req.raw = new Request(c.req.raw.url, {
      method,
      headers,
      body: serialized,
      signal: c.req.raw.signal,
    });

    let streaming = false;
    try {
      await next();
      const res = c.res;
      const resType = (res.headers.get('content-type') || '').toLowerCase();
      const encoding = (res.headers.get('content-encoding') || 'identity')
        .trim()
        .toLowerCase();
      if (res.status < 200 || res.status >= 300 || encoding !== 'identity')
        return;
      let out: Response | undefined;
      if (!restoring) {
        if (resType.includes('application/json'))
          out = new Response(res.body, res);
      } else if (resType.includes('text/event-stream') && res.body) {
        streaming = true;
        out = new Response(
          restoreSSE(res.body, pseudo, () => pseudo.clear()),
          res
        );
      } else if (resType.includes('application/json')) {
        let parsed: unknown;
        let text: string;
        try {
          text = await res.clone().text();
          parsed = JSON.parse(text);
        } catch {
          return;
        }
        // For layers above this one that must not see original values
        // (the /log/stream tail): the answer as the provider sent it.
        c.set(UNRESTORED_RESPONSE_KEY as any, text);
        pseudo.restoreResponse(parsed);
        out = new Response(JSON.stringify(parsed), res);
      }
      if (out) {
        out.headers.delete('content-length');
        out.headers.set(PSEUDONYMISED_HEADER, String(entities));
        // Hono copies the old response's headers onto a new one (and with
        // them a stale content-length) unless it is unset first.
        c.res = undefined as any;
        c.res = out;
      }
    } finally {
      if (!streaming) pseudo.clear();
    }
  };
}
