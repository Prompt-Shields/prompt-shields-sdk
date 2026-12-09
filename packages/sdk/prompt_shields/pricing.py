"""Token-to-USD cost estimation per (vendor, model).

Pricing tiers are point-in-time snapshots and update over time. The SDK
ships sensible defaults, built from the bundled model catalog
(`prompt_shields.catalog`, catalog v1); customers can override by passing a
custom `pricing_table` to ShieldsClient at construction.

Returns USD as a Decimal-compatible float. Returns None when the model is
unknown — the collector treats None cost as "unmetered" rather than zero.

Cached input and cache writes are priced separately when their counts are
given. `tokens_in` is the total prompt size *including* cached and
cache-write tokens (the SDK's provider adapters normalise to this), so only
the remainder is charged at the full input rate. Reasoning/thinking tokens
are already inside `tokens_out` and are charged at the output rate.

A pricing-table entry is `(input_per_1k, output_per_1k)` or, to override the
vendor defaults below, `(input_per_1k, output_per_1k, cached_input_per_1k)`,
`(..., cached_input_per_1k, cache_write_per_1k)` or
`(..., cache_write_per_1k, cache_write_1h_per_1k)`.

Further pricing dimensions (#71):
- `service_tier`: a model's own tier rates from the catalog
  (`SERVICE_TIER_PRICING`: batch, flex, priority and fast input / output /
  cache read; `LONG_CONTEXT_TIER_PRICING` inside a long-context band) win; otherwise batch and flex traffic is discounted by
  `SERVICE_TIER_MULTIPLIER`. A tier with no known price (e.g. OpenAI
  `priority` on a model the catalog has no priority rates for, `scale`,
  Anthropic fast mode on a model with no fast rates) returns None rather
  than a wrong standard-rate number. Anthropic reports fast mode as
  `usage.speed == "fast"`; the adapters record it as service tier "fast".
- 1-hour cache writes (`tokens_cache_write_1h`, a subset of
  `tokens_cache_write`) at their own rate.
- Long-context bands (`LONG_CONTEXT_PRICING`): prompts above a threshold
  (200k for Claude Sonnet 4 / 4.5 and Gemini 2.5 Pro, 272k for GPT-5.4) are
  priced at the band's rates, through vendor fallbacks too (Claude on
  Vertex AI and Bedrock). Applies to the default table only.
- Audio tokens (`tokens_audio_in` / `tokens_audio_out`, subsets of
  `tokens_in` / `tokens_out`) at `AUDIO_PRICING` rates. Audio tokens on a model
  with no audio rate return None.
- Per-request tool fees (`web_search_requests`), not discounted by tier.
- A cost the provider reports (OpenRouter `usage.cost`) is preferred over
  the table by `usage_cost` and recorded as `cost_source="provider_reported"`.
- Non-token units (`usage_units` + `usage_unit_type`, as the gateway emits
  them): OCR pages, speech characters, transcription seconds, rerank search
  units, and generated images by quality and size. See `estimate_unit_cost`.
- Claude on Google Vertex AI and Amazon Bedrock (#388): priced at Anthropic
  list prices through `PRICING_VENDOR_FALLBACK` (the platform's model ids
  normalised by `claude_pricing_candidates`), plus the catalog's
  `REGIONAL_ENDPOINT_PREMIUM` when the call's `endpoint_scope` is
  "regional".
"""

import math
import re

from prompt_shields import catalog as _catalog

# Cache rates as a multiple of the input rate, when a table entry does not
# give its own. OpenAI: cached input at 50% (gpt-4o / o1 families). Anthropic:
# cache reads at 10%, 5-minute cache writes at 125%. Google: Gemini 1.5
# context-cache reads at 25%. Vendors not listed bill cache tokens at the
# full input rate.
CACHE_READ_MULTIPLIER: dict[str, float] = {
    "openai": 0.5,
    "anthropic": 0.1,
    "google": 0.25,
}
CACHE_WRITE_MULTIPLIER: dict[str, float] = {
    "anthropic": 1.25,
}
# Anthropic 1-hour TTL cache writes are billed at 2x the input rate. Vendors
# not listed bill them at the (5-minute) cache-write rate.
CACHE_WRITE_1H_MULTIPLIER: dict[str, float] = {
    "anthropic": 2.0,
}

# Service tiers, as a multiplier on every token rate (cache rates included;
# Anthropic documents that batch and caching discounts stack). Standard
# tiers ("default", "standard", "auto", None) cost 1.0 for every vendor. Any
# other tier not listed here is unpriced, so the cost is None. OpenAI
# "priority" is not a flat multiple of standard and needs per-model rates.
STANDARD_SERVICE_TIERS = frozenset({"default", "standard", "auto"})
SERVICE_TIER_MULTIPLIER: dict[str, dict[str, float]] = {
    "openai": {"batch": 0.5, "flex": 0.5},
    "anthropic": {"batch": 0.5},
    "google": {"batch": 0.5},
}

# Per-request server tool fees in USD. Anthropic web search: $10 / 1,000.
WEB_SEARCH_FEE: dict[str, float] = {
    "anthropic": 0.01,
}

# Long-context bands: (threshold, rates). When `tokens_in` (the whole prompt,
# cache reads and writes included) exceeds `threshold`, the whole request is
# priced at `rates` (same tuple layout as DEFAULT_PRICING). Built from the
# catalog's `*_above_200k_tokens` prices, e.g. Gemini 2.5 Pro and Claude
# Sonnet 4 / 4.5 above 200k prompt tokens.
LONG_CONTEXT_PRICING: dict[tuple[str, str], tuple[int, tuple[float, ...]]] = (
    _catalog.long_context_pricing()
)

# Service-tier rates inside a long-context band, as SERVICE_TIER_PRICING
# (catalog `*_above_<N>k_tokens_batches` / `_flex` / `_priority` / `_fast`,
# e.g. GPT-5.4 batch above 272k prompt tokens). A tier the band does not
# price falls back to SERVICE_TIER_MULTIPLIER on the band's rates.
LONG_CONTEXT_TIER_PRICING: dict[tuple[str, str], dict[str, tuple[float, ...]]] = (
    _catalog.long_context_tier_pricing()
)

# Per-model service-tier rates, {(vendor, model): {tier: (input_per_1k,
# output_per_1k[, cached_input_per_1k])}}, from the catalog's `*_batches`,
# `*_flex` and `*_priority` prices (e.g. OpenAI priority processing). When a
# tier has its own rates they replace the standard input / output / cache
# read rates; the rates a tier does not give (cache read, cache writes,
# audio) are the standard ones scaled by tier input / standard input.
# Applies to the default table, at standard context, and to a vendor's own
# models only (not through PRICING_VENDOR_FALLBACK); otherwise the tier is
# priced by SERVICE_TIER_MULTIPLIER.
SERVICE_TIER_PRICING: dict[tuple[str, str], dict[str, tuple[float, ...]]] = (
    _catalog.service_tier_pricing()
)

# Audio token rates (input_per_1k, output_per_1k) in USD, for models that
# bill audio tokens apart from text tokens (catalog `*_audio_token` prices).
AUDIO_PRICING: dict[tuple[str, str], tuple[float, float]] = _catalog.audio_pricing()

# Vendors that resell another vendor's models at its list prices: a missing
# (vendor, model) entry is looked up under the fallback vendor, cache
# multipliers included. Azure OpenAI global standard deployments are billed
# at OpenAI list prices.
#
# Fallbacks chain: a vendor's fallback may have one of its own (Claude on
# Bedrock: the SDK's `aws-bedrock` -> the `bedrock` catalog rows -> Anthropic
# list prices). Claude on Vertex AI and Bedrock is billed at Anthropic list
# prices on the global endpoint; a regional endpoint adds
# REGIONAL_ENDPOINT_PREMIUM.
PRICING_VENDOR_FALLBACK: dict[str, str] = {
    "azure_openai": "openai",
    # The gateway's provider slugs for Azure OpenAI and Mistral La Plateforme.
    "azure-openai": "openai",
    "mistral-ai": "mistral",
    # Claude through the Anthropic SDK's AnthropicVertex / AnthropicBedrock
    # clients (the SDK's vendors) and the gateway's provider slugs.
    "google-vertex-ai": "anthropic",
    "vertex-ai": "anthropic",
    "aws-bedrock": "bedrock",
    "bedrock": "anthropic",
}

# Fraction a regional endpoint costs above the global one, keyed by the
# (vendor, model) the call is priced at (catalog `regional_endpoint_premium`).
# Applied to the token cost of the default table only, for the cloud
# platforms below, and only when the call's `endpoint_scope` is "regional".
REGIONAL_ENDPOINT_PREMIUM: dict[tuple[str, str], float] = (
    _catalog.regional_endpoint_premium()
)
REGIONAL_PREMIUM_VENDORS: tuple[str, ...] = (
    "aws-bedrock", "bedrock", "google-vertex-ai", "vertex-ai",
)
ENDPOINT_SCOPES = ("global", "regional")


def _fallback_chain(vendor: str):
    """`vendor`, then each vendor it falls back to (no cycles)."""
    seen = set()
    while vendor not in seen:
        yield vendor
        seen.add(vendor)
        if vendor not in PRICING_VENDOR_FALLBACK:
            return
        vendor = PRICING_VENDOR_FALLBACK[vendor]


# Claude model ids on the cloud platforms, normalised to Anthropic's:
# Bedrock `us.anthropic.claude-sonnet-4-5-20250929-v1:0` (an optional
# cross-region inference profile prefix, `anthropic.`, a `-vN[:M]` version)
# and Vertex `claude-sonnet-4-5@20250929` (`@` before the snapshot date;
# `@latest` / `@default` aliases are dropped).
_CLAUDE_PROFILE_PREFIX = re.compile(r"^(?:us|us-gov|eu|apac|au|ca|jp|in|global)\.")
_CLAUDE_VERSION_SUFFIX = re.compile(r"-v\d+(?::\d+)?$")
_CLAUDE_AT_DATE = re.compile(r"@(\d{8})$")
_CLAUDE_AT_ALIAS = re.compile(r"@[A-Za-z][A-Za-z0-9_-]*$")
_CLAUDE_DATE = re.compile(r"-\d{8}$")


def normalise_claude_model(model: str | None) -> str | None:
    """Anthropic's id for a Claude model id from Vertex AI or Bedrock, or
    None when `model` is not a Claude id. An inference profile ARN
    (`arn:aws:bedrock:...:inference-profile/us.anthropic.claude-...`) is read
    from its last path segment."""
    if not isinstance(model, str) or not model:
        return None
    name = model.rsplit("/", 1)[-1] if model.startswith("arn:") else model
    name = _CLAUDE_PROFILE_PREFIX.sub("", name)
    name = name.removeprefix("anthropic.")
    if not name.startswith("claude-"):
        return None
    name = _CLAUDE_AT_DATE.sub(r"-\1", name)
    name = _CLAUDE_AT_ALIAS.sub("", name)
    return _CLAUDE_VERSION_SUFFIX.sub("", name)


def claude_pricing_candidates(candidates: list[str]) -> list[str]:
    """`candidates`, then for each Claude id among them: the id without its
    Bedrock inference profile prefix (or ARN), as the platform's own rates
    may key it, then normalised to Anthropic's (`normalise_claude_model`)
    and without its snapshot date, so a Vertex or Bedrock id is priced at
    the Anthropic model's rates when the platform has none of its own."""
    out = [c for c in candidates if isinstance(c, str) and c]
    for name in list(out):
        base = normalise_claude_model(name)
        if base is None:
            continue
        profile = name.rsplit("/", 1)[-1] if name.startswith("arn:") else name
        for extra in (_CLAUDE_PROFILE_PREFIX.sub("", profile), base,
                      _CLAUDE_DATE.sub("", base)):
            if extra not in out:
                out.append(extra)
    return out

# Non-token usage units (#71), named as the gateway's ps-telemetry
# `usageUnits()` emits `usage_unit_type`, plus "images" for image generation.
UNIT_SECONDS = "seconds"
UNIT_CHARACTERS = "characters"
UNIT_PAGES = "pages"
UNIT_SEARCH_UNITS = "search_units"
UNIT_IMAGES = "images"
USAGE_UNIT_TYPES = frozenset(
    {UNIT_SECONDS, UNIT_CHARACTERS, UNIT_PAGES, UNIT_SEARCH_UNITS, UNIT_IMAGES}
)

# USD per unit, keyed (vendor, model, usage_unit_type), built from the
# catalog's per-unit prices (`input_cost_per_second`,
# `input_cost_per_character`, `ocr_cost_per_page`, `input_cost_per_query`).
# Each catalog entry names the vendor page its list price was checked
# against. Models billed by tokens rather than by unit are left out on
# purpose (their unit counts cannot be priced exactly): gpt-4o-transcribe,
# gpt-4o-mini-transcribe and gpt-4o-mini-tts. So are prices that could not
# be confirmed: Mistral OCR 2505 and the moving `mistral-ocr-latest` alias,
# Deepgram (Nova-3 and Aura-2 voice-specific model ids), ElevenLabs text to
# speech (the vendor page and LiteLLM disagree, $0.10 vs $0.18 / 1K
# characters for Multilingual v2 / v3, and Flash / Turbo are not in
# LiteLLM), and DALL-E 2/3 (retired from the OpenAI API on 2026-05-12).
UNIT_PRICING: dict[tuple[str, str, str], float] = _catalog.unit_pricing()

# USD per generated image, keyed (vendor, model) then (quality, size), from
# the catalog's `output_cost_per_image_by_quality` (e.g. OpenAI gpt-image-1's
# published per-image equivalents of its image output tokens, used when only
# an image count is known).
IMAGE_PRICING: dict[tuple[str, str], dict[tuple[str, str], float]] = (
    _catalog.image_pricing()
)

# (input_per_1k, output_per_1k[, cached_input_per_1k[, cache_write_per_1k[,
# cache_write_1h_per_1k]]]) in USD, built from the bundled catalog
# (`catalog.json`, generated by scripts/build_catalog.py from
# schemas/catalog/source.v1.json). Override at runtime with `pricing_table`.
# Azure OpenAI is priced via PRICING_VENDOR_FALLBACK (OpenAI list prices).
DEFAULT_PRICING: dict[tuple[str, str], tuple[float, ...]] = _catalog.pricing_table()


def _lookup_rates(
    vendor: str, model: str, pricing_table: dict | None
) -> tuple[str, tuple[float, ...]] | None:
    """`(pricing_vendor, rates)` for a model, or None when it has no price.

    The one place token rates are looked up. `pricing_vendor` differs from
    `vendor` when the rates come from `PRICING_VENDOR_FALLBACK`. A generated
    price catalog (#7/#8) plugs in here.
    """
    table = pricing_table if pricing_table is not None else DEFAULT_PRICING
    for pricing_vendor in _fallback_chain(vendor):
        rates = table.get((pricing_vendor, model))
        if rates is not None:
            return pricing_vendor, rates
    return None


def has_price(vendor: str, model: str | None, pricing_table: dict | None = None) -> bool:
    """True when `(vendor, model)` has token or per-unit prices."""
    if not model:
        return False
    if _lookup_rates(vendor, model, pricing_table) is not None:
        return True
    if pricing_table is not None:
        return any(
            isinstance(key, tuple) and len(key) == 3 and key[:2] == (vendor, model)
            for key in pricing_table
        )
    return (vendor, model) in IMAGE_PRICING or any(
        key[:2] == (vendor, model) for key in UNIT_PRICING
    )


def resolve_pricing_model(
    vendor: str, candidates: list[str], pricing_table: dict | None = None
) -> str | None:
    """The first candidate model id with a price, else the last candidate.

    Adapters list the served model first and the requested model last
    (`ProviderAdapter.pricing_candidates`), so a call is priced at the model
    that actually ran, and at the requested one when the served id has no
    price (an unlisted snapshot).
    """
    for model in candidates:
        if has_price(vendor, model, pricing_table):
            return model
    return candidates[-1] if candidates else None


def _full_rates(
    vendor: str, rates: tuple[float, ...]
) -> tuple[float, float, float, float, float]:
    """`(input, output, cache_read, cache_write, cache_write_1h)` per 1k,
    filling the rates a table entry leaves out from the vendor multipliers."""
    in_rate, out_rate = rates[0], rates[1]
    cached_rate = (
        rates[2] if len(rates) > 2
        else in_rate * CACHE_READ_MULTIPLIER.get(vendor, 1.0)
    )
    write_rate = (
        rates[3] if len(rates) > 3
        else in_rate * CACHE_WRITE_MULTIPLIER.get(vendor, 1.0)
    )
    if len(rates) > 4:
        write_1h_rate = rates[4]
    elif vendor in CACHE_WRITE_1H_MULTIPLIER:
        write_1h_rate = in_rate * CACHE_WRITE_1H_MULTIPLIER[vendor]
    else:
        write_1h_rate = write_rate
    return in_rate, out_rate, cached_rate, write_rate, write_1h_rate


def _tier_multiplier(vendor: str, service_tier: str | None) -> float | None:
    if service_tier is None or service_tier in STANDARD_SERVICE_TIERS:
        return 1.0
    return SERVICE_TIER_MULTIPLIER.get(vendor, {}).get(service_tier)


def estimate_cost(
    vendor: str,
    model: str | None,
    tokens_in: int | None,
    tokens_out: int | None,
    pricing_table: dict | None = None,
    tokens_cached: int | None = None,
    tokens_cache_write: int | None = None,
    *,
    tokens_cache_write_1h: int | None = None,
    tokens_audio_in: int | None = None,
    tokens_audio_out: int | None = None,
    web_search_requests: int | None = None,
    service_tier: str | None = None,
    endpoint_scope: str | None = None,
) -> float | None:
    """Estimate USD cost for a single call.

    `endpoint_scope` ("global" or "regional") is where a cloud platform
    served the call: "regional" adds the model's REGIONAL_ENDPOINT_PREMIUM
    for the vendors in REGIONAL_PREMIUM_VENDORS (default table only).

    Returns None when:
    - model is None
    - (vendor, model) not in pricing table
    - either token count is None
    - the service tier, or audio tokens, have no known price
    """
    if model is None or tokens_in is None or tokens_out is None:
        return None

    found = _lookup_rates(vendor, model, pricing_table)
    if found is None:
        return None
    pricing_vendor, rates = found

    long_context = False
    if pricing_table is None:
        band = LONG_CONTEXT_PRICING.get((pricing_vendor, model))
        if band is not None and tokens_in > band[0]:
            rates = band[1]
            long_context = True
    in_rate, out_rate, cached_rate, write_rate, write_1h_rate = _full_rates(
        pricing_vendor, rates
    )

    # A model's own tier rates (inside its long-context band when the prompt
    # is above it) replace the standard ones; what the tier does not price is
    # scaled by tier input / standard input. Else a multiplier.
    tier_rates = None
    if pricing_table is None and pricing_vendor == vendor:
        by_tier = LONG_CONTEXT_TIER_PRICING if long_context else SERVICE_TIER_PRICING
        tier_rates = by_tier.get((vendor, model), {}).get(service_tier)
    scale = 1.0
    if tier_rates is not None:
        tier = 1.0
        scale = tier_rates[0] / in_rate if in_rate else 1.0
        in_rate, out_rate = tier_rates[0], tier_rates[1]
        cached_rate = tier_rates[2] if len(tier_rates) > 2 else cached_rate * scale
        write_rate *= scale
        write_1h_rate *= scale
    else:
        tier = _tier_multiplier(pricing_vendor, service_tier)
        if tier is None:
            return None

    audio_in = tokens_audio_in or 0
    audio_out = tokens_audio_out or 0
    audio_in_rate = audio_out_rate = 0.0
    if audio_in or audio_out:
        audio_rates = AUDIO_PRICING.get((pricing_vendor, model))
        if audio_rates is None:
            return None
        audio_in_rate = audio_rates[0] * scale
        audio_out_rate = audio_rates[1] * scale

    cached = tokens_cached or 0
    cache_write = tokens_cache_write or 0
    write_1h = min(tokens_cache_write_1h or 0, cache_write)
    # Never charge a negative remainder if counts are inconsistent.
    uncached = max(tokens_in - cached - cache_write - audio_in, 0)
    text_out = max(tokens_out - audio_out, 0)
    token_cost = (
        uncached * in_rate
        + cached * cached_rate
        + (cache_write - write_1h) * write_rate
        + write_1h * write_1h_rate
        + audio_in * audio_in_rate
        + text_out * out_rate
        + audio_out * audio_out_rate
    ) / 1000.0
    fees = (web_search_requests or 0) * WEB_SEARCH_FEE.get(pricing_vendor, 0.0)
    regional = 1.0
    if (
        endpoint_scope == "regional"
        and pricing_table is None
        and vendor in REGIONAL_PREMIUM_VENDORS
    ):
        regional = 1.0 + REGIONAL_ENDPOINT_PREMIUM.get((pricing_vendor, model), 0.0)
    return round(token_cost * tier * regional + fees, 6)


def _unit_rate(
    table: dict,
    vendor: str,
    model: str,
    unit_type: str,
    image_quality: str | None,
    image_size: str | None,
) -> float | None:
    """The USD rate for one unit, from a custom table or the defaults.

    A custom table prices units under `(vendor, model, usage_unit_type)`
    keys: a float per unit, or for images a `{(quality, size): usd}` dict.
    """
    if table is not None:
        rate = table.get((vendor, model, unit_type))
    elif unit_type == UNIT_IMAGES:
        rate = IMAGE_PRICING.get((vendor, model))
    else:
        rate = UNIT_PRICING.get((vendor, model, unit_type))
    if isinstance(rate, dict):
        rate = rate.get((image_quality, image_size))
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        return float(rate)
    return None


def estimate_unit_cost(
    vendor: str,
    model: str | None,
    usage_units: float | None,
    usage_unit_type: str | None,
    pricing_table: dict | None = None,
    *,
    image_quality: str | None = None,
    image_size: str | None = None,
    service_tier: str | None = None,
) -> float | None:
    """Estimate USD cost of a call billed by non-token units.

    `usage_unit_type` is one of `USAGE_UNIT_TYPES`: "seconds" (speech to
    text), "characters" (text to speech), "pages" (OCR), "search_units"
    (rerank) or "images" (image generation, priced by `image_quality` and
    `image_size`, e.g. "medium" and "1024x1024"). Units are priced as
    reported, without rounding.

    Returns None when the model, unit count or unit type is missing, the
    (vendor, model, unit type) has no price, or the service tier is not a
    standard one.
    """
    if model is None or usage_unit_type is None:
        return None
    if (
        not isinstance(usage_units, (int, float))
        or isinstance(usage_units, bool)
        or not math.isfinite(usage_units)
        or usage_units < 0
    ):
        return None

    rate = None
    for pricing_vendor in _fallback_chain(vendor):
        rate = _unit_rate(
            pricing_table, pricing_vendor, model, usage_unit_type, image_quality,
            image_size,
        )
        if rate is not None:
            break
    if rate is None:
        return None

    # Unit prices are standard-tier list prices; a batch or flex discount on
    # them is not known, so any other tier is unpriced.
    if service_tier is not None and service_tier not in STANDARD_SERVICE_TIERS:
        return None
    return round(usage_units * rate, 6)


# Adapter fields, besides tokens_in/out, that estimate_cost prices.
PRICING_DIMENSIONS = (
    "tokens_cached",
    "tokens_cache_write",
    "tokens_cache_write_1h",
    "tokens_audio_in",
    "tokens_audio_out",
    "web_search_requests",
    "service_tier",
    "endpoint_scope",
)


def usage_cost(
    vendor: str,
    model: str | None,
    fields: dict,
    pricing_table: dict | None = None,
) -> float | None:
    """Cost of one call from adapter fields.

    A cost the provider reported (`provider_cost`, e.g. OpenRouter
    `usage.cost`) wins over the pricing table, even for unknown models.
    A call with `usage_units` and `usage_unit_type` is priced per unit when
    its (vendor, model, unit type) has a price, else from its tokens.
    """
    provider_cost = fields.get("provider_cost")
    if provider_cost is not None:
        return round(float(provider_cost), 6)
    if fields.get("usage_unit_type") is not None:
        unit_cost = estimate_unit_cost(
            vendor,
            model,
            fields.get("usage_units"),
            fields.get("usage_unit_type"),
            pricing_table,
            image_quality=fields.get("image_quality"),
            image_size=fields.get("image_size"),
            service_tier=fields.get("service_tier"),
        )
        if unit_cost is not None:
            return unit_cost
    return estimate_cost(
        vendor,
        model,
        fields.get("tokens_in"),
        fields.get("tokens_out"),
        pricing_table,
        **{key: fields.get(key) for key in PRICING_DIMENSIONS},
    )


USAGE_DETAIL_FIELDS = (
    "tokens_cached",
    "tokens_cache_write",
    "tokens_cache_write_1h",
    "tokens_reasoning",
    "tokens_audio_in",
    "tokens_audio_out",
    "web_search_requests",
    "service_tier",
    "endpoint_scope",
    "usage_units",
    "usage_unit_type",
)

# `cost_source` values: how the event's `cost` was produced.
COST_SOURCE_PRICING_TABLE = "pricing_table"
COST_SOURCE_PRICING_TABLE_ESTIMATED_TOKENS = "pricing_table_estimated_tokens"
COST_SOURCE_PROVIDER_REPORTED = "provider_reported"


def add_usage_detail_fields(event: dict, adapter_fields: dict) -> None:
    """Copy cached/reasoning counts onto `event` and set `cost_source`.

    Detail counts are only added when the provider reported them. When
    `cost` is None (unknown model or tokens), `cost_source` is omitted.
    """
    for key in USAGE_DETAIL_FIELDS:
        value = adapter_fields.get(key)
        if value is not None:
            event[key] = value
    if event.get("cost") is not None:
        if adapter_fields.get("provider_cost") is not None:
            event["cost_source"] = COST_SOURCE_PROVIDER_REPORTED
            return
        event["cost_source"] = (
            COST_SOURCE_PRICING_TABLE_ESTIMATED_TOKENS
            if adapter_fields.get("tokens_estimated")
            else COST_SOURCE_PRICING_TABLE
        )
