/**
 * PS fork (#350): context keys shared with middlewares mounted above
 * psPseudonymise (no imports, so any of them can use it).
 *
 * UNRESTORED_RESPONSE_KEY: the JSON answer's text as the provider sent it
 * (placeholders, before restoring). Layers above psPseudonymise see the
 * restored answer in c.res; the /log/stream tail (log/index.ts) reads this
 * instead, so original values only ever reach the client.
 */
export const UNRESTORED_RESPONSE_KEY = 'psPseudonymiseUnrestored';

/**
 * PSEUDONYMISED_KEY: set on a call whose prompt psPseudonymise replaced
 * values in, to `{ entities }` (distinct values replaced, a count only).
 * ps-telemetry reports it as `pseudonymised_entities`, psOtel as
 * `ps.pseudonymised.entities`.
 */
export const PSEUDONYMISED_KEY = 'psPseudonymised';
export interface PseudonymisedMark {
  entities: number;
}

/**
 * GUARDRAIL_PSEUDONYMISE_KEY (#349): set by psGuardrails, mounted above,
 * when a central-policy guardrail rule with action `pseudonymise` found a
 * value in the prompt: the categories of the call's pseudonymise rules
 * (sorted). psPseudonymise then pseudonymises those categories on this
 * call even when the `pseudonymisation` section leaves it off.
 */
export const GUARDRAIL_PSEUDONYMISE_KEY = 'psGuardrailPseudonymise';

/**
 * PSEUDONYMISATION_CACHE_SCOPE_KEY: set by psPseudonymise on every call it
 * pseudonymises (or would, had it found a value) on a supported surface, to
 * the categories in force (sorted, comma separated; `*` for all). The cache
 * scope (cache/index.ts computeCacheScope) includes it, so pseudonymised
 * and plain calls, and calls with different categories, never share cache
 * entries, exact or semantic.
 */
export const PSEUDONYMISATION_CACHE_SCOPE_KEY = 'psPseudonymisationCacheScope';
