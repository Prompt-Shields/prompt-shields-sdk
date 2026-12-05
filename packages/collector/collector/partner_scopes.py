"""Partner API scopes and rate-limit tiers (#106).

One place that defines what a partner credential may do and how fast.

Scopes
------
Every Partner API route requires exactly one scope from `SCOPES`, checked
with `partner_auth.require_scope(<scope>)`. Access is deny by default: a
credential gets a route only when its stored scopes (after alias
expansion) contain that route's scope. Unknown scope strings grant
nothing.

Phase 1 credentials were issued with ``registry:read`` and reached every
route with it. ``registry:read`` is kept as an alias for the read scopes
it used to cover (`LEGACY_REGISTRY_READ`) so those credentials, and JWTs
already issued for them, keep working unchanged. Scopes added later, such
as ``webhooks:manage``, are not part of the alias: a partner must be
granted them explicitly.

To add a scope, add it to `SCOPES` with a description and guard the route
with ``require_scope("<scope>")``. Do not add it to `LEGACY_REGISTRY_READ`.

Rate-limit tiers
----------------
`RATE_LIMIT_TIERS` maps a tier name to requests per minute. A credential
with a tier uses the tier's limit; one without (every Phase 1 credential)
uses its own ``rate_limit`` column, so nothing changes for them.
"""

from __future__ import annotations

from collections.abc import Iterable

# Scope -> what it grants. Order is the order shown in the admin API.
SCOPES: dict[str, str] = {
    "assets:read": "List and get AI assets, vendors, models and business units",
    "data-flows:read": "Read an asset's data flows",
    "risks:read": "Read an asset's risk mappings and their review history",
    "usage:read": (
        "Read aggregated usage: an asset's usage summary, tenant-wide savings, "
        "sovereign share, the usage time series and the monthly cost "
        "reconciliation, and receive its gaps as `cost.reconciliation_gap` "
        "webhook events"
    ),
    "changes:read": "Read the /changes delta feed",
    "export:read": "Bulk export the registry (JSON or CycloneDX)",
    "webhooks:manage": "Create, list and delete webhook subscriptions",
    "attestations:write": (
        "Record human attestations of asset fields, including retiring an "
        "asset (an `asset` attestation with state `retired`) and un-retiring it"
    ),
    "risks:review": (
        "Confirm or reject an asset's risk mappings (rule-based suggestions "
        "included), with the reviewer's name and comment"
    ),
    "provider-credentials:manage": (
        "Store, rotate and delete provider admin keys (write-only) and "
        "key fingerprint links for the org usage pull"
    ),
    "mcp:read": (
        "Read observed MCP servers and tools (with each server's registry "
        "asset and owner) and their daily tool-call metering"
    ),
    "learner:read": (
        "List routing learner snapshots and their recommendations, with "
        "projected and realised savings"
    ),
    "learner:review": (
        "Accept or reject a routing learner recommendation, with the "
        "reviewer's name and comment"
    ),
    "spend-alerts:read": (
        "List spend anomaly alerts and receive them as `spend.anomaly` "
        "webhook events, and receive `budget.threshold_crossed` events"
    ),
    "spend-alerts:acknowledge": "Acknowledge spend anomaly alerts",
    "credential-alerts:read": (
        "Receive `credential.expiring` webhook events for inference "
        "credentials nearing their expiry (metadata only, never a key)"
    ),
    "usage:reconcile": (
        "Run the monthly cost reconciliation against the provider usage pull "
        "(/cost-reconciliations/run) and acknowledge flagged rows; reading the "
        "results needs usage:read"
    ),
    "usage:export": (
        "Bulk export AI usage cost in the FinOps FOCUS format "
        "(CSV or JSON Lines, per asset, model and provider) and the usage "
        "time series (CSV or JSON Lines)"
    ),
    "audit:read": (
        "Receive the tenant's admin audit trail as `audit.*` webhook events "
        "(credential, scope, webhook, retention, erasure and registry changes), "
        "list it from /audit, or pull it as NDJSON from /siem/audit"
    ),
    "evidence:read": (
        "Pull per-call routing evidence (served provider, model and "
        "jurisdiction, policy version, sensitivity) as NDJSON from /siem/calls"
    ),
    "members:read": "List the tenant's teams and projects (/teams, /projects)",
    "security-events:read": (
        "List the gateway security events stored for the tenant (guardrail "
        "verdicts, PII and injection detections, auth failures, policy "
        "denials, rate limits, payload rejections) from /security-events"
    ),
    "logs:read": (
        "Read a call's logged request and response payload (payload logging, "
        "when the tenant turned it on) from /calls/{call_id}; every read is audited"
    ),
    "traces:read": (
        "List the tenant's agent traces and read one trace's spans (ids, "
        "timings, status, models, tools and token counts; never content) "
        "from /traces"
    ),
}

# What `registry:read` meant in Phase 1: every read route. Frozen on
# purpose; new scopes never join it.
LEGACY_REGISTRY_READ: frozenset[str] = frozenset(
    {
        "assets:read",
        "data-flows:read",
        "risks:read",
        "usage:read",
        "changes:read",
        "export:read",
    }
)

SCOPE_ALIASES: dict[str, frozenset[str]] = {
    "registry:read": LEGACY_REGISTRY_READ,
}

# Scopes the admin API accepts: real scopes plus aliases.
GRANTABLE_SCOPES: frozenset[str] = frozenset(SCOPES) | frozenset(SCOPE_ALIASES)

# Default for a new credential when the admin names no scopes: read-only.
DEFAULT_SCOPES: tuple[str, ...] = tuple(s for s in SCOPES if s in LEGACY_REGISTRY_READ)


def expand_scopes(granted: Iterable[str] | None) -> frozenset[str]:
    """Granted scope strings -> the effective set of real scopes.

    Aliases expand, unknown strings are dropped (deny by default).
    """
    out: set[str] = set()
    for scope in granted or ():
        if scope in SCOPE_ALIASES:
            out |= SCOPE_ALIASES[scope]
        elif scope in SCOPES:
            out.add(scope)
    return frozenset(out)


def unknown_scopes(requested: Iterable[str]) -> list[str]:
    """Requested scopes that cannot be granted, sorted."""
    return sorted(set(requested) - GRANTABLE_SCOPES)


# ──────────────────────────────────────────────────────────────────────
# Rate-limit tiers
# ──────────────────────────────────────────────────────────────────────

# Tier -> requests per minute per credential.
RATE_LIMIT_TIERS: dict[str, int] = {
    "basic": 120,
    "standard": 1000,
    "premium": 5000,
    "enterprise": 20000,
}

DEFAULT_RATE_LIMIT = RATE_LIMIT_TIERS["standard"]


def effective_rate_limit(tier: str | None, rate_limit: int | None) -> int:
    """Requests per minute for a credential.

    A known tier wins; otherwise the credential's own ``rate_limit``
    (custom or Phase 1), then the default.
    """
    if tier and tier in RATE_LIMIT_TIERS:
        return RATE_LIMIT_TIERS[tier]
    return rate_limit or DEFAULT_RATE_LIMIT
