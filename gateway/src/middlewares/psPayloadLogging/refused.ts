/**
 * PS fork (#352): marks a call the gateway refused before it ran, so
 * payload logging can record it as a metadata-only row (never its content;
 * ./index.ts psPayloadLogging). Called where guardrails (input deny),
 * budgets and rate limits answer for the call instead of the provider.
 * No imports, so those middlewares can use it without a cycle.
 */

export const REFUSALS = ['guardrails', 'budget', 'rate_limit'] as const;
export type Refusal = (typeof REFUSALS)[number];

export const PAYLOAD_REFUSED_KEY = 'psPayloadRefused';

/** Records why the call was refused (the first refusal wins). Never throws. */
export function markRefused(
  c: { get: (k: any) => unknown; set: (k: any, v: unknown) => void },
  refusal: Refusal
): void {
  try {
    if (!c.get(PAYLOAD_REFUSED_KEY)) c.set(PAYLOAD_REFUSED_KEY, refusal);
  } catch {
    /* fail-open */
  }
}

/** The call's refusal, if it was refused before it ran. */
export function refusalOf(c: {
  get: (k: any) => unknown;
}): Refusal | undefined {
  try {
    const v = c.get(PAYLOAD_REFUSED_KEY);
    return (REFUSALS as readonly unknown[]).includes(v)
      ? (v as Refusal)
      : undefined;
  } catch {
    return undefined;
  }
}
