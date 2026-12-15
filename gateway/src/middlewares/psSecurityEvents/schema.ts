/**
 * Prompt Shields gateway security-event schema, v1.
 *
 * One JSON object per event, written as one line. Field names follow the
 * OpenTelemetry semantic conventions (`http.*`, `gen_ai.*`, `event.name`) and
 * ECS (`event.*`, `log.logger`) where one exists, plus the Splunk CIM fields
 * `action`, `signature`, `severity` and `vendor_product`, so a forwarder
 * needs no field extraction. Product fields use the `ps.` prefix.
 *
 * Privacy contract: an event never carries prompt or response content, PII
 * values, header values other than the X-PS business context, credentials,
 * client IP addresses or the caller's email. PII appears as a category and a
 * count only.
 *
 * Compatibility: within v1, fields may be added but never renamed, removed
 * or given a new meaning. The JSON Schema is `docs/security-events.schema.json`.
 */

export const SECURITY_EVENT_SCHEMA_VERSION = '1.0.0';

export type SecurityEventName =
  | 'guardrail.verdict'
  | 'pii.detected'
  | 'injection.detected'
  | 'auth.failure'
  | 'rate_limit.hit'
  | 'payload.rejected'
  | 'policy.denied'
  | 'pii.pseudonymised';

/** CIM severity. */
export type SecuritySeverity = 'informational' | 'low' | 'medium' | 'high';

/**
 * CIM action: `allowed` / `blocked` (Intrusion Detection, DLP, Alerts) or
 * `failure` (Authentication).
 */
export type SecurityAction = 'allowed' | 'blocked' | 'failure';

/** allow: passed; deny: failed and the hook denies; flag: failed, request continues; error: the check errored. */
export type GuardrailVerdict = 'allow' | 'deny' | 'flag' | 'error';

/** input: before the provider call (request); output: after it (response). */
export type GuardrailStage = 'input' | 'output';

export interface SecurityEventBase {
  /** ISO 8601 UTC time the event was recorded. */
  '@timestamp': string;
  'ps.schema_version': typeof SECURITY_EVENT_SCHEMA_VERSION;
  /** Random id of this event. */
  'event.id': string;
  'event.name': SecurityEventName;
  /** ECS: `alert` for detections and denials, `event` otherwise. */
  'event.kind': 'alert' | 'event';
  /** ECS categories, e.g. `intrusion_detection`, `authentication`, `network`. */
  'event.category': string[];
  /** ECS: `success` (allowed), `failure` (blocked, failed, errored) or `unknown`. */
  'event.outcome': 'success' | 'failure' | 'unknown';
  /** The logger name; filter on it to route these lines. */
  'log.logger': 'ps.security';
  'service.name': 'prompt-shields-gateway';
  vendor_product: 'Prompt Shields Gateway';
  severity: SecuritySeverity;
  action: SecurityAction;
  /** What fired: a check id, a PII category, or a rejection reason. */
  signature: string;
  /** Request id: the caller's `x-portkey-trace-id` when it is a short token, else generated once per request. */
  'ps.request_id': string;
  /** Matched route pattern, e.g. `/v1/chat/completions`. */
  'http.route': string;
  'http.request.method': string;
  /** Tenant of this gateway deployment (`PS_SECURITY_EVENTS_TENANT`), when set. */
  'ps.tenant'?: string;
  /** Workspace within the tenant: the `X-PS-Business-Unit` header. */
  'ps.business_unit'?: string;
  /** `X-PS-Environment` header. */
  'ps.environment'?: string;
  'gen_ai.provider.name'?: string;
  'gen_ai.request.model'?: string;
}

export interface GuardrailFields {
  'ps.guardrail.hook_id': string;
  'ps.guardrail.hook_type': 'guardrail' | 'mutator';
  'ps.guardrail.check_id': string;
  'ps.guardrail.stage': GuardrailStage;
  'ps.guardrail.verdict': GuardrailVerdict;
  /** Central-policy guardrails (#349, hook_id `ps.policy`): the rule that applied. */
  'ps.guardrail.rule_id'?: string;
  /** Central-policy guardrails: what the rule did with the findings. */
  'ps.guardrail.action'?: 'deny' | 'redact' | 'pseudonymise' | 'log';
  /** Central-policy guardrails: PII category, secret kind or `prompt_injection`. */
  'ps.guardrail.category'?: string;
  /** Central-policy guardrails: findings of this rule and category. */
  'ps.guardrail.count'?: number;
  /** The central policy version the rule came from (`default@3+team-eu@2`). */
  'ps.policy_version'?: string;
}

export interface GuardrailVerdictEvent
  extends SecurityEventBase,
    GuardrailFields {
  'event.name': 'guardrail.verdict';
  /** True when this check made the hook deny the request (446): it failed, or errored with `failOnError`, in a `deny` hook. */
  'ps.guardrail.deny': boolean;
  'ps.guardrail.duration_ms'?: number;
}

export interface PiiDetectedEvent extends SecurityEventBase, GuardrailFields {
  'event.name': 'pii.detected';
  /** Category as the check reports it (e.g. `EMAIL_ADDRESS`), or `unspecified`. */
  'ps.pii.category': string;
  /** Number of entities of this category the check found. */
  'ps.pii.count': number;
}

/** Where the gateway's pseudonymisation was turned on for a call (#350). */
export type PseudonymisationSource = 'policy' | 'header';

/** Request shapes the gateway pseudonymises (#350). */
export type PseudonymisationSurface =
  | 'chat'
  | 'messages'
  | 'responses'
  | 'completions'
  | 'embeddings';

/** Why the gateway refused a call it was told to pseudonymise (#350). */
export type PseudonymisationRefusal =
  | 'unsupported_endpoint'
  | 'config_override'
  | 'non_json_body'
  | 'provider_state'
  | 'token_input'
  | 'provider_side_tools'
  | 'unseen_content'
  | 'config_unresolved'
  | 'pseudonymisation_failed'
  | 'invalid_header';

/**
 * The gateway replaced PII values in a call's prompt with placeholders
 * before it went upstream (#350). Counts and category names only.
 */
export interface PiiPseudonymisedEvent extends SecurityEventBase {
  'event.name': 'pii.pseudonymised';
  'ps.pseudonymisation.surface': PseudonymisationSurface;
  /** `policy`: the central section or PS_PSEUDONYMISE; `header`: the caller's `X-PS-Pseudonymise` opt-in. */
  'ps.pseudonymisation.source': PseudonymisationSource;
  /** Distinct values replaced, all categories. */
  'ps.pii.count': number;
  /** The categories replaced, sorted, comma separated (e.g. `email,phone`). */
  'ps.pseudonymisation.categories': string;
}

export interface InjectionDetectedEvent
  extends SecurityEventBase,
    GuardrailFields {
  'event.name': 'injection.detected';
}

export interface AuthFailureEvent extends SecurityEventBase {
  'event.name': 'auth.failure';
  /**
   * What was protected: the admin console/log stream, `/metrics`, the MCP
   * proxy (`/v1/mcp/{server}`), the model and proxy routes behind OIDC
   * (`PS_OIDC_ENABLED`), or a call made with a gateway virtual key that does
   * not resolve (`PS_VIRTUAL_KEYS_ENABLED`, #343).
   */
  'ps.auth.realm': 'admin' | 'metrics' | 'mcp' | 'oidc' | 'virtual_key';
  'ps.auth.reason': 'missing_credentials' | 'invalid_credentials';
  /** OIDC only: why the bearer token was refused. */
  'ps.auth.detail'?:
    | 'malformed'
    | 'disallowed_alg'
    | 'unknown_key'
    | 'bad_signature'
    | 'expired'
    | 'not_yet_valid'
    | 'wrong_issuer'
    | 'wrong_audience'
    | 'invalid_claims'
    | 'jwks_unavailable';
  'http.response.status_code': number;
}

/**
 * Why a virtual key's object isolation refused a call (#343,
 * psVirtualKeys/objects.ts and ./buckets.ts): `object_not_found` another
 * key's (or an unknown) object, 404; `prefix_not_allowed` a folder or
 * wildcard reference, 400; `route_not_allowed` an endpoint that cannot be
 * isolated, 403; `path_invalid` an ambiguous path, 400; `name_not_allowed`
 * a caller-chosen upload name or batch output location, 400;
 * `content_type_not_allowed` an encoded or audio body, 400;
 * `bucket_not_allowed` a storage bucket other than the one pinned on the
 * key, 400.
 */
export type VirtualKeyIsolationReason =
  | 'object_not_found'
  | 'prefix_not_allowed'
  | 'route_not_allowed'
  | 'path_invalid'
  | 'name_not_allowed'
  | 'content_type_not_allowed'
  | 'bucket_not_allowed';

/**
 * A policy refused the call: the OIDC group policy refused an authenticated
 * caller (a 403, or for an MCP tool the group may not call, the MCP proxy's
 * JSON-RPC error, HTTP 200, like the server's own tool policy), or
 * (`no_compliant_candidate`, 403) the routing data policy allowed no model
 * at the call's sensitivity level, or (`virtual_key_isolation`, 400 / 403 /
 * 404) a virtual key's object isolation refused it (#343).
 */
export interface PolicyDeniedEvent extends SecurityEventBase {
  'event.name': 'policy.denied';
  'ps.policy.reason':
    | 'no_matching_group'
    | 'provider_not_allowed'
    | 'model_not_allowed'
    | 'mcp_server_not_allowed'
    | 'mcp_tool_not_allowed'
    | 'no_compliant_candidate'
    | 'virtual_key_isolation';
  /** `virtual_key_isolation`: what was refused. */
  'ps.virtual_key.isolation_reason'?: VirtualKeyIsolationReason;
  /** `virtual_key_isolation`: the id of the virtual key that made the call. */
  'ps.virtual_key.id'?: string;
  /**
   * `virtual_key_isolation`, when one object was refused and
   * PS_USER_HASH_SALT is set: the first 32 hex characters of the
   * HMAC-SHA-256 of its id as sent, keyed with that salt (never the id or a
   * storage URI itself), so repeated probes of one object can be
   * correlated. Absent without the salt.
   */
  'ps.virtual_key.object_hash'?: string;
  /** MCP denials: the server id from the path (`other` when not an id). */
  'ps.mcp.server'?: string;
  /** `mcp_tool_not_allowed`: the tool name (`other` when not a valid name). */
  'ps.mcp.tool'?: string;
  /**
   * The policy entry that applied (its configured `name`), if any; for
   * `no_compliant_candidate`, the route group that had no allowed model.
   */
  'ps.policy.group'?: string;
  /**
   * ECS user.hash: the pseudonymous subject (32 hex characters, see
   * PS_OIDC_SUBJECT_SALT). Absent with PS_OIDC_TELEMETRY_SUBJECT=off.
   */
  'user.hash'?: string;
  /** 403; 200 for an MCP tool; 400 or 404 for `virtual_key_isolation`. */
  'http.response.status_code': 403 | 200 | 400 | 404;
}

export interface RateLimitHitEvent extends SecurityEventBase {
  'event.name': 'rate_limit.hit';
  /** `upstream`: a provider answered 429; `gateway`: the gateway did. */
  'ps.rate_limit.source': 'upstream' | 'gateway';
  /** The rate-limit policy rule that refused the call (#344), if one did. */
  'ps.rate_limit.rule'?: string;
  'ps.rate_limit.scope'?:
    | 'global'
    | 'virtual_key'
    | 'team'
    | 'project'
    | 'user';
  'ps.rate_limit.limit'?: 'rpm' | 'tpm' | 'tpd' | 'concurrency';
  'http.response.status_code': 429;
}

export interface PayloadRejectedEvent extends SecurityEventBase {
  'event.name': 'payload.rejected';
  'ps.payload.reason':
    | 'payload_too_large'
    | 'length_required'
    | 'unsupported_guardrail'
    | 'pseudonymisation_unsupported';
  /** With `pseudonymisation_unsupported` (#350): what could not be pseudonymised. */
  'ps.pseudonymisation.reason'?: PseudonymisationRefusal;
  'ps.pseudonymisation.source'?: PseudonymisationSource;
  'http.response.status_code': number;
  /** Declared `content-length`, when there was one. */
  'http.request.body.size'?: number;
}

export type SecurityEvent =
  | GuardrailVerdictEvent
  | PiiDetectedEvent
  | InjectionDetectedEvent
  | AuthFailureEvent
  | RateLimitHitEvent
  | PayloadRejectedEvent
  | PolicyDeniedEvent
  | PiiPseudonymisedEvent;
