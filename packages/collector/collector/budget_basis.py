"""Budget alerts and spend digests on allocated spend (#347), opt-in per tenant.

By default the collector's budget alert job (collector.budget_alerts)
counts spend as it was *attributed* at ingest. A tenant whose operator sets
``settings.budget_spend_basis: "allocated"`` has its team and project
budgets, and the team and project parts of its digests, evaluated on spend
*after* its shared-cost allocation rules (collector.cost_allocation), the
same numbers showback and the FOCUS export show with ``allocation=apply``.
The rules are applied here exactly as there: this module only calls
``cost_allocation.allocate_showback`` and ``cost_attribution.showback``.

Which budgets (`allocated_dimension`):

* ``team`` and ``project`` scopes in the tenant policy (``budgets`` and
  ``budget_alerts`` sections), and the ``global`` scope of a team's or a
  project's own policy (that team's or project's whole spend);
* with ``window: month`` and a ``limit_usd`` only. Allocation rules work on
  UTC months (their ``starts`` / ``ends`` and proportional ratios are
  per month), so a day or ISO-week window, which can straddle two months,
  is not allocated; allocation moves cost, not tokens, so token limits are
  not either;
* every other scope (``service``, ``model``, ``tag:<key>``, ``user`` ...) and
  every scope inside a team or project policy other than ``global`` stays on
  attributed spend: rules move spend between teams or projects only.

Each event says which basis it used (``basis``). The gateway's and the SDK's
own real-time budget checks are not affected: they count spend as
attributed on their own counters, since allocation needs the month's
rollups.

Month to date, a proportional rule's ratios are those of the month so far,
so a team's allocated spend can go down as well as up during the month.
A threshold that has fired is never sent again and never withdrawn: the
dedupe key (budget, subject, threshold, limit, window) does not include
the basis, so editing allocation rules, or switching the basis mid-month,
does not re-fire a threshold already reported. A new crossing after an
edit is reported as usual. Finished months are never re-evaluated: a digest
is sent once, with the rules as they were then; showback with
``allocation=apply`` is the live view of a restated month.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from collector import cost_allocation, cost_attribution

SETTINGS_KEY = "budget_spend_basis"
ATTRIBUTED = "attributed"
ALLOCATED = "allocated"
BASES = (ATTRIBUTED, ALLOCATED)
ALLOCATED_DIMENSIONS = ("team", "project")


def settings_errors(value: Any) -> list[str]:
    """Problems with a ``settings.budget_spend_basis`` value (None clears it)."""
    if value is None or value in BASES:
        return []
    return [f"settings.{SETTINGS_KEY} must be one of {list(BASES)}"]


def basis_for(tenant_settings: Mapping[str, Any] | None) -> str:
    """The tenant's basis; anything but ``allocated`` is ``attributed``."""
    value = (tenant_settings or {}).get(SETTINGS_KEY) if isinstance(tenant_settings, Mapping) else None
    return ALLOCATED if value == ALLOCATED else ATTRIBUTED


def allocated_dimension(rule: Any) -> str | None:
    """``team`` or ``project`` when a budget_alerts rule is evaluated on
    allocated spend (see the module docstring), else None."""
    if rule.window != "month" or rule.unit != "usd":
        return None
    if rule.level == "tenant" and rule.dimension in ALLOCATED_DIMENSIONS:
        return rule.dimension
    if rule.level in ALLOCATED_DIMENSIONS and rule.dimension == "global":
        return rule.level
    return None


class AllocatedSpend:
    """Allocated spend per team or project for one tenant run, memoised per
    (dimension, window)."""

    def __init__(
        self,
        db: AsyncSession,
        tenant_id: UUID,
        rules: Sequence[cost_allocation.Rule],
        tenant_settings: Mapping[str, Any] | None,
    ) -> None:
        self.db = db
        self.tenant_id = tenant_id
        self.rules = rules
        self.tag_keys = cost_attribution.rollup_tag_keys(tenant_settings)
        self._memo: dict[tuple, dict[str, tuple[Decimal, int]]] = {}

    @classmethod
    async def load(
        cls, db: AsyncSession, tenant_id: UUID, tenant_settings: Mapping[str, Any] | None
    ) -> AllocatedSpend | None:
        """None unless the tenant's basis is ``allocated``."""
        if basis_for(tenant_settings) != ALLOCATED:
            return None
        return cls(db, tenant_id, await cost_allocation.load_rules(db, tenant_id), tenant_settings)

    async def by(self, dimension: str, start, end) -> dict[str, tuple[Decimal, int]]:
        """{team or project id: (cost USD after the rules, attributed input
        + output tokens)} for the month [start, end)."""
        key = (dimension, start, end)
        if key not in self._memo:
            alloc = await cost_allocation.allocate_showback(
                self.db,
                self.tenant_id,
                self.rules,
                dimension=dimension,
                start=start,
                end=end,
                tag_keys=self.tag_keys,
            )
            self._memo[key] = {
                k: (cost_allocation.from_micro(g["cost"]), g["tokens_in"] + g["tokens_out"])
                for k, g in alloc.groups.items()
                if k is not None
            }
        return self._memo[key]

    async def for_rule(
        self, rule: Any, dimension: str, start, end, global_subject: str
    ) -> dict[str, tuple[Decimal, int]]:
        """What ``budget_alerts.spend_by`` returns for ``rule``, allocated."""
        spend = await self.by(dimension, start, end)
        if rule.level == "tenant":
            return spend
        return {global_subject: spend.get(rule.level_id, (Decimal(0), 0))}


# ──────────────────────────────────────────────────────────────────────
# Digests
# ──────────────────────────────────────────────────────────────────────


async def digest_rules(
    db: AsyncSession, tenant_id: UUID, tenant_settings: Mapping[str, Any] | None
) -> list[cost_allocation.Rule] | None:
    """The allocation rules to pass to ``cost_attribution.showback`` for a
    digest's team and project groups: None (attributed) unless the tenant's
    basis is ``allocated``; then the enabled rules (possibly none, which
    still labels the groups as allocated)."""
    if basis_for(tenant_settings) != ALLOCATED:
        return None
    return await cost_allocation.load_rules(db, tenant_id)


def label_group(capped: dict, body: Mapping[str, Any], allocated: bool) -> dict:
    """A digest group (``capped``, from the showback ``body``) with its
    ``basis``, and the showback's ``allocation`` (which rules applied) when
    allocated."""
    out = {**capped, "basis": ALLOCATED if allocated else ATTRIBUTED}
    if allocated and "allocation" in body:
        out["allocation"] = body["allocation"]
    return out


def team_allocated(entry: Mapping[str, Any]) -> dict:
    """The allocated amounts of a team's entry in the allocated team showback."""
    return {
        k: entry.get(k)
        for k in ("cost_usd", "cost_cents", "allocated_in_usd", "allocated_out_usd")
    }
