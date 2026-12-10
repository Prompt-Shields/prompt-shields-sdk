/**
 * PS fork (#348): budget estimates at the tenant's negotiated prices.
 *
 * psBudget reserves an estimate before the call and compares it with a
 * downgrade budget's ceiling. When the central policy has a `prices`
 * section (./../policyPull/prices.ts), the estimate is repriced exactly as
 * telemetry reprices the actual cost (`withCost`, which the settle step
 * already uses) and as the collector reprices it at ingest
 * (collector/prices.py): the same override matching (provider, exact model
 * before `*`, valid_from inclusive, valid_to exclusive, Bedrock profile ids
 * matching their base model), per-1k rates in USD after `usd_per_unit`, or
 * a multiplier on the list estimate. The usage is the estimate's own
 * tokens (input estimate plus the output cap), with no cache tokens or
 * service tier, so rates apply to every input token.
 *
 * Without a central policy, or with no override for the model, the list
 * estimate is returned unchanged.
 */
import { negotiatedCost } from '../policyPull/prices';
import { centralPriceBook } from '../policyPull/state';
import { pricingCandidates, withBedrockBaseModels } from '../psPricing';

/** Cost source the list estimate stands for (a multiplier applies to it). */
const LIST_SOURCE = 'pricing_table';

/**
 * The negotiated estimate of a call of `tokensIn` / `tokensOut` tokens on
 * `vendor`, matched at the served model, then the served id without its
 * version date, then the requested model (as telemetry matches), at `at`
 * (ms). `listEstimate` is the list-price estimate (undefined when the call
 * has no list price: per-1k rates still price it, a multiplier cannot).
 * Returns `listEstimate` (or `fallback` when that is undefined) when no
 * override applies.
 */
export function negotiatedEstimate(
  vendor: string,
  requested: string | undefined,
  served: string | undefined,
  tokensIn: number,
  tokensOut: number,
  listEstimate: number | undefined,
  at: number,
  fallback = 0
): number {
  const models = withBedrockBaseModels(
    vendor,
    pricingCandidates(requested, served)
  );
  const negotiated = models.length
    ? negotiatedCost(
        centralPriceBook(),
        vendor,
        models,
        { tokens_in: tokensIn, tokens_out: tokensOut },
        listEstimate,
        listEstimate === undefined ? undefined : LIST_SOURCE,
        at
      )
    : null;
  if (negotiated !== null && Number.isFinite(negotiated)) return negotiated;
  return listEstimate ?? fallback;
}
