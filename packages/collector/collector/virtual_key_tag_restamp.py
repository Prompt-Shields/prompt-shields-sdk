"""Re-stamp a virtual key's pinned cost tags at ingest (#347).

A virtual key can pin cost tags (collector/virtual_keys.py, migration 080)
and the gateway applies them to X-PS-Tags for every call made with the key
(gateway/src/middlewares/psVirtualKeys/tags.ts). A gateway older than #455
ignores pinned tags, and a gateway's resolution cache keeps a key's old
tags for up to 30 s after an edit, so usage events can arrive with tags
that do not match the key. With this opt-in tenant setting the collector
applies the key's *current* pinned tags again at ingest, with the
gateway's own rule:

* ``allow_caller_tags`` false: the key's tags replace the event's tags
  (none when the key pins none);
* ``allow_caller_tags`` true: the key's tags first, then the event's tags
  whose keys the key does not pin, at most ``MAX_TAGS`` in all and within
  the header length the collector accepts. A key without pinned tags
  leaves the event as it is.

Setting: ``tenants.settings["virtual_key_tag_restamp"]``, a boolean set with
the operator tenant API; off by default. Only events ingested while it is on
are re-stamped. Stored events are never rewritten.

Which key. The event's ``virtual_key_id`` (the gateway reports the key that
served the call) is trusted only when the ingest key that sent the batch
holds ``virtual-keys:resolve``, the gateway's scope (as for payload
logging's credential-bound project, collector/payload_logging.py), and only
for a key of that same tenant. An SDK-only ingest key (``ingest:write``)
cannot name a key; its ids are ignored and counted. A key id the tenant
does not have (deleted, another tenant's, made up) changes nothing. A
revoked or expired key's tags still apply: the call was made while it was
valid. Gateways older than this release do not report ``virtual_key_id``,
so their events cannot be re-stamped.

Recording. Per batch, the ingest route adds to the sending client's
``/telemetry/loss`` row (collector/loss_accounting.py, keyed on the
gateway's client id, so a stale or misconfigured gateway can be found):
``tags:restamped`` (events whose tags changed), ``virtual_key_id:untrusted``
(ids from a key without ``virtual-keys:resolve``) and
``virtual_key_id:unknown`` (ids of no key of the tenant), and counts them in
``ps_collector_virtual_key_tag_restamps_total{outcome}``. An event whose tags
already match is not counted.

Caching. The setting and each key's ``(tags, allow_caller_tags)`` are cached
per process for ``PS_VIRTUAL_KEY_TAG_RESTAMP_CACHE_SECONDS`` (default 30,
the gateways' own resolution cache; 0 disables), unknown ids included, so a
batch costs at most one query for the keys it names that are not cached.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from db.models import Tenant, VirtualKey
from sqlalchemy import select

from collector import cost_attribution as ca
from collector.config import settings

SETTINGS_KEY = "virtual_key_tag_restamp"

# /telemetry/loss keys (loss_accounting "ignored" counts).
RESTAMPED = "tags:restamped"
UNTRUSTED = "virtual_key_id:untrusted"
UNKNOWN = "virtual_key_id:unknown"

_MAX_CACHED = 10_000


@dataclass(frozen=True)
class PinnedTags:
    tags: dict[str, str] | None
    allow_caller_tags: bool


@dataclass
class RestampResult:
    restamped: int = 0
    untrusted: int = 0
    unknown: int = 0

    def loss_counts(self) -> dict[str, int]:
        return {
            k: n
            for k, n in (
                (RESTAMPED, self.restamped),
                (UNTRUSTED, self.untrusted),
                (UNKNOWN, self.unknown),
            )
            if n
        }


class _Event(Protocol):
    virtual_key_id: UUID | None
    tags: dict[str, str] | None


# tenant -> (expires, enabled); (tenant, key) -> (expires, PinnedTags | None)
_setting_cache: dict[UUID, tuple[float, bool]] = {}
_key_cache: dict[tuple[UUID, UUID], tuple[float, PinnedTags | None]] = {}


def settings_errors(value: Any) -> list[str]:
    """Problems with a ``settings.virtual_key_tag_restamp`` value (None
    removes it, which is off)."""
    if value is None or isinstance(value, bool):
        return []
    return [f"settings.{SETTINGS_KEY} must be a boolean"]


def enabled_from(tenant_settings: Mapping[str, Any] | None) -> bool:
    return (tenant_settings or {}).get(SETTINGS_KEY) is True


def invalidate(tenant_id: UUID | None = None) -> None:
    """Drop this process's cached setting and keys for one tenant, or all."""
    if tenant_id is None:
        _setting_cache.clear()
        _key_cache.clear()
        return
    _setting_cache.pop(tenant_id, None)
    for k in [k for k in _key_cache if k[0] == tenant_id]:
        _key_cache.pop(k, None)


def _ttl() -> int:
    return max(0, int(settings.virtual_key_tag_restamp_cache_seconds))


def _put(cache: dict, key, value, now: float) -> None:
    ttl = _ttl()
    if ttl <= 0:
        return
    if len(cache) >= _MAX_CACHED:
        cache.clear()
    cache[key] = (now + ttl, value)


async def _enabled(db, tenant_id: UUID, now: float) -> bool:
    hit = _setting_cache.get(tenant_id)
    if hit is not None and hit[0] > now:
        return hit[1]
    row = (
        await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
    ).first()
    found = enabled_from(row[0] if row is not None else None)
    _put(_setting_cache, tenant_id, found, now)
    return found


async def _pinned(
    db, tenant_id: UUID, ids: Iterable[UUID], now: float
) -> dict[UUID, PinnedTags | None]:
    out: dict[UUID, PinnedTags | None] = {}
    missing: list[UUID] = []
    for key_id in ids:
        hit = _key_cache.get((tenant_id, key_id))
        if hit is not None and hit[0] > now:
            out[key_id] = hit[1]
        else:
            missing.append(key_id)
    if missing:
        rows = (
            await db.execute(
                select(
                    VirtualKey.id, VirtualKey.tags, VirtualKey.allow_caller_tags
                ).where(VirtualKey.tenant_id == tenant_id, VirtualKey.id.in_(missing))
            )
        ).all()
        found = {
            r.id: PinnedTags(
                # Stored by validate_tags, so parse_tags keeps them unchanged;
                # parsing again guards against a row edited by hand.
                tags=ca.parse_tags(r.tags) if r.tags else None,
                allow_caller_tags=r.allow_caller_tags is not False,
            )
            for r in rows
        }
        for key_id in missing:
            out[key_id] = found.get(key_id)
            _put(_key_cache, (tenant_id, key_id), out[key_id], now)
    return out


def expected_tags(
    pinned: PinnedTags, event_tags: Mapping[str, str] | None
) -> dict[str, str] | None:
    """The tags a call made with the key should carry, given the event's:
    the gateway's rule (psVirtualKeys/tags.ts ``virtualKeyTagsHeader``)."""
    if not pinned.tags and pinned.allow_caller_tags:
        return dict(event_tags) if event_tags else None
    out: dict[str, str] = dict(pinned.tags or {})
    length = sum(len(k) + len(v) + 1 for k, v in out.items()) + len(out) - 1
    if pinned.allow_caller_tags:
        for k, v in (event_tags or {}).items():
            if len(out) >= ca.MAX_TAGS:
                break
            if k in out:
                continue
            nxt = length + len(k) + len(v) + 2
            if nxt > ca.MAX_TAGS_HEADER_LENGTH:
                continue
            out[k] = v
            length = nxt
    return out or None


async def restamp(
    db, tenant_id: UUID, events: list[_Event], *, trusted: bool
) -> RestampResult:
    """Re-stamp ``events``' tags in place from their virtual keys' current
    pinned tags when the tenant's setting is on (module doc). ``trusted``:
    the ingest key holds ``virtual-keys:resolve``. Reads nothing when no
    event names a key."""
    result = RestampResult()
    named = [e for e in events if e.virtual_key_id is not None]
    if not named:
        return result
    now = time.monotonic()
    if not await _enabled(db, tenant_id, now):
        return result
    if not trusted:
        result.untrusted = len(named)
        return result
    pinned = await _pinned(
        db, tenant_id, dict.fromkeys(e.virtual_key_id for e in named), now
    )
    for event in named:
        key = pinned.get(event.virtual_key_id)
        if key is None:
            result.unknown += 1
            continue
        want = expected_tags(key, event.tags)
        if (want or None) != (event.tags or None):
            event.tags = want
            result.restamped += 1
    return result
