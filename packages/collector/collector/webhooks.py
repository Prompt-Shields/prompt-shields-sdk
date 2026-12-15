"""Partner change webhooks (#103).

Partners can be pushed asset changes instead of polling `/partner/v1/changes`.
A tenant admin subscribes one of the tenant's partner credentials to an
HTTPS endpoint (see `collector.webhook_admin`); the collector then POSTs a
signed JSON event for each asset change.

Events
  asset.created   a new asset was discovered (ingest, OTel ingest)
  asset.changed   discovery sources, confidence, owner, classification or
                  lifecycle state changed (including stale, reactivated and
                  an owner un-retiring), or an owner-retired asset was
                  sighted again (`retired_in_use_at`), or duplicates were
                  merged into the asset (`merged_asset_ids` lists the ids
                  that no longer exist; collector.asset_merge)
  asset.retired   the lifecycle sweep or the owner (an `asset` attestation
                  with state `retired`) retired the asset
  asset.attested  a person recorded an attestation for one of the asset's
                  fields (collector.attestation): field, state, actor type
                  and time. The free-text comment, the attested value and
                  `attested_by` (usually an email) are left out.
  spend.anomaly   the spend anomaly job (collector.spend_anomalies) found a
                  day's spend for a use case or asset far above its EWMA
                  baseline, or (with `team_project`, #347) for a team or
                  project, or (with `per_user`) for an end user, named by
                  the salted user hash. Subscribe with `spend.anomaly`; the partner
                  needs `spend-alerts:read`. The event id is the alert id;
                  the payload is the alert (numbers only), plus the team
                  and project (id, name) and the team's owners (principal
                  id, email, display name, as `spend.team_digest`) for
                  team and project alerts.
  credential.expiring
                  an inference credential (collector.credential_vault)
                  expires within PS_CREDENTIAL_EXPIRY_NOTICE_DAYS (14 and
                  3 days by default); one event per credential and notice
                  day, from the scheduled `credential_vault expiry-check`.
                  Subscribe with `credential.expiring`; the partner needs
                  `credential-alerts:read`. The payload names the
                  credential (id, provider, label, expires_at); never the
                  key, its hint or fingerprint.
  budget.threshold_crossed
                  the budget alert job (collector.budget_alerts) found that
                  a budget's spend for its current window reached a
                  threshold (a budget's warn share or limit, or one of a
                  `budget_alerts` alert's thresholds), from the collector's
                  own usage rollups, so no gateway webhook is needed. Once
                  per budget, subject, threshold and window. Subscribe with
                  `budget.threshold_crossed`; the partner needs
                  `spend-alerts:read`.
  spend.digest    the month's spend per team, project, calling service and
                  cost tag (the showback groups), sent once after the month
                  ends by the same job. Subscribe with `spend.digest`; the
                  partner needs `usage:read` (the showback's scope).
  spend.team_digest
                  the same month's spend of one team, per project and
                  calling service, naming the team's owners (principal id,
                  email, display name) so the receiver can send it to them;
                  one event per team with spend, sent with `spend.digest`.
                  Subscribe with `spend.team_digest`; the partner needs
                  `usage:read`.
  cost.reconciliation_gap
                  the monthly cost reconciliation
                  (collector.cost_reconciliation) flagged a gap between the
                  usage the SDK and gateway reported and the provider's own
                  usage report for one month, provider and model. Sent once
                  each time a row becomes flagged (re-running a month whose
                  row stays flagged sends nothing). Subscribe with
                  `cost.reconciliation_gap`; the partner needs `usage:read`.
                  The payload is the reconciliation row (numbers only); its
                  `id` acknowledges it through the Partner or admin API.
  audit.*         one per row of the tenant's hash-chained admin audit
                  trail (collector.audit_trail), typed `audit.<action>`,
                  e.g. `audit.provider_credential.rotate`. Subscribe with
                  the event type `audit.*`; the partner needs `audit:read`.
                  The event id is the audit row id, and the payload carries
                  seq, prev_hash and row_hash so a SIEM can check the chain.

Flow
  1. Producers (ingest, OTel ingest, lifecycle sweep, attestation) call
     `enqueue_asset_events` (or `enqueue_attestation_event`) in the same
     transaction as the change.
     It writes one `webhook_deliveries` row per matching subscription: an
     outbox, so nothing is sent on the request path.
  2. A worker (`deliver_due`, run by `python -m collector.webhooks deliver`
     or the in-process loop when PS_WEBHOOK_WORKER_INTERVAL_SECONDS > 0)
     claims due rows with SKIP LOCKED, signs and POSTs them, and records
     the result. Failures retry with backoff (RETRY_SCHEDULE_SECONDS) up to
     PS_WEBHOOK_MAX_ATTEMPTS, then the row is `dead` (the dead-letter view).

Security
  - Destinations: https only (PS_WEBHOOK_ALLOW_HTTP for dev). The host is
    resolved and every address must be public; the request is sent to the
    checked address (no second lookup, so no DNS rebinding) with TLS SNI
    and certificate checks against the original host name. Redirects are
    not followed and proxy environment variables are ignored.
  - Signing: `Prompt-Shields-Signature: t=<unix>,v1=<hex>` where v1 is
    HMAC-SHA256(secret, "<t>." + body). Receivers reject stale timestamps
    (SIGNATURE_TOLERANCE_SECONDS) to stop replays; the event id is stable
    across retries for idempotency. During a secret rotation's grace
    period the header carries one v1 per valid secret, newest first;
    receivers accept the request if any v1 matches.
  - Secrets: per subscription, returned once, stored AES-GCM encrypted and
    bound to the row id. Keys come from the PS_WEBHOOK_SECRET_KEYS keyring
    ("kid:key,..."; first entry encrypts) and the token records the key
    id ("v2.<kid>.<data>"). Tokens without a key id ("v1.<data>") were
    written with the legacy PS_WEBHOOK_SECRET_KEY and still decrypt with
    it. Secrets under an older key are re-encrypted with the active key
    when used for a delivery, or all at once by
    `python -m collector.webhooks rekey`. A token whose key id this process
    does not have (a rolling restart that adds a key) is retried with the
    normal backoff rather than dead-lettered; see SecretKeyMissing.
  - Scope: only partners that are active, unexpired and hold the scope
    for the event (EVENT_SCOPES; `registry:read` still covers it through
    the partner_scopes alias) get events, checked at enqueue and again at
    delivery.
    Payloads carry an allowlisted asset summary: no owner email, no prompt
    content, no usage events.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import SplitResult, urlsplit, urlunsplit
from uuid import UUID, uuid4

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from db.models import (
    AIAsset,
    AssetAttestation,
    PartnerCredential,
    WebhookDelivery,
    WebhookSubscription,
)
from sqlalchemy import delete, inspect, or_, select, update
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.ext.asyncio import AsyncSession

from collector import egress, rls, secret_keyring
from collector.config import (
    WEBHOOK_CLAIM_LEASE_SECONDS,
    WEBHOOK_MAX_TIMEOUT_SECONDS,
    settings,
)
from collector.partner_scopes import expand_scopes

logger = logging.getLogger(__name__)

ASSET_CREATED = "asset.created"
ASSET_CHANGED = "asset.changed"
ASSET_RETIRED = "asset.retired"
ASSET_ATTESTED = "asset.attested"
EVENT_TYPES: tuple[str, ...] = (ASSET_CREATED, ASSET_CHANGED, ASSET_RETIRED, ASSET_ATTESTED)
# Subscription event type for every audit event (`audit.<action>`). Not in
# EVENT_TYPES, the default for a new subscription: it needs its own scope.
AUDIT_EVENTS = "audit.*"
AUDIT_PREFIX = "audit."
AUDIT_SCOPE = "audit:read"
# Spend anomaly alerts (#30, collector.spend_anomalies). Like audit.*, not
# a default: it needs its own scope.
SPEND_ANOMALY = "spend.anomaly"
SPEND_ALERTS_SCOPE = "spend-alerts:read"
# Inference credentials nearing expiry (#342, collector.credential_vault).
# Not a default either: it needs its own scope.
CREDENTIAL_EXPIRING = "credential.expiring"
CREDENTIAL_ALERTS_SCOPE = "credential-alerts:read"
# Budget threshold crossings and monthly spend digests (#347,
# collector.budget_alerts). Not defaults either.
BUDGET_THRESHOLD_CROSSED = "budget.threshold_crossed"
SPEND_DIGEST = "spend.digest"
SPEND_DIGEST_SCOPE = "usage:read"
SPEND_TEAM_DIGEST = "spend.team_digest"
# Cost reconciliation gaps (#348, collector.cost_reconciliation). Not a
# default either; the partner needs the scope that lists the rows.
COST_RECONCILIATION_GAP = "cost.reconciliation_gap"
COST_RECONCILIATION_SCOPE = "usage:read"
SUBSCRIBABLE_EVENT_TYPES: tuple[str, ...] = (
    *EVENT_TYPES,
    AUDIT_EVENTS,
    SPEND_ANOMALY,
    CREDENTIAL_EXPIRING,
    COST_RECONCILIATION_GAP,
    BUDGET_THRESHOLD_CROSSED,
    SPEND_DIGEST,
    SPEND_TEAM_DIGEST,
)
EventType = Literal[
    "asset.created",
    "asset.changed",
    "asset.retired",
    "asset.attested",
    "audit.*",
    "spend.anomaly",
    "credential.expiring",
    "cost.reconciliation_gap",
    "budget.threshold_crossed",
    "spend.digest",
    "spend.team_digest",
]

# Scope a partner must hold to receive each event type. Asset events carry
# the same asset data `/partner/v1/changes` returns under `changes:read`;
# an attestation is reported by that feed too (it bumps the asset's
# updated_at and the asset carries its attestation summary), so
# asset.attested needs the same scope. Checked with
# partner_scopes.expand_scopes, so Phase 1 `registry:read` credentials
# qualify through the alias.
EVENT_SCOPES: dict[str, str] = {
    ASSET_CREATED: "changes:read",
    ASSET_CHANGED: "changes:read",
    ASSET_RETIRED: "changes:read",
    ASSET_ATTESTED: "changes:read",
    SPEND_ANOMALY: SPEND_ALERTS_SCOPE,
    CREDENTIAL_EXPIRING: CREDENTIAL_ALERTS_SCOPE,
    COST_RECONCILIATION_GAP: COST_RECONCILIATION_SCOPE,
    BUDGET_THRESHOLD_CROSSED: SPEND_ALERTS_SCOPE,
    SPEND_DIGEST: SPEND_DIGEST_SCOPE,
    SPEND_TEAM_DIGEST: SPEND_DIGEST_SCOPE,
}


def is_audit_event(event_type: str) -> bool:
    return event_type.startswith(AUDIT_PREFIX)


def required_scope(event_type: str) -> str:
    if is_audit_event(event_type):
        return AUDIT_SCOPE
    return EVENT_SCOPES[event_type]


def subscription_wants(subscribed: Iterable[str], event_type: str) -> bool:
    """Whether a subscription's event types cover `event_type`. `audit.*`
    covers every `audit.<action>`."""
    subscribed = list(subscribed)
    if is_audit_event(event_type):
        return AUDIT_EVENTS in subscribed or event_type in subscribed
    return event_type in subscribed


def partner_has_event_scope(partner: PartnerCredential, event_type: str) -> bool:
    return required_scope(event_type) in expand_scopes(partner.scopes)

SIGNATURE_HEADER = "Prompt-Shields-Signature"
EVENT_ID_HEADER = "Prompt-Shields-Event-Id"
EVENT_TYPE_HEADER = "Prompt-Shields-Event-Type"
ATTEMPT_HEADER = "Prompt-Shields-Delivery-Attempt"
SIGNATURE_TOLERANCE_SECONDS = 300

# Delay before attempt n+1, indexed by attempts made so far (last entry repeats).
RETRY_SCHEDULE_SECONDS: tuple[int, ...] = (60, 300, 1800, 7200, 21600, 43200, 86400)
# A claimed delivery is retried after this if the worker dies mid-attempt.
CLAIM_LEASE = timedelta(seconds=WEBHOOK_CLAIM_LEASE_SECONDS)
# Longest overlap a secret rotation may keep the old secret valid for.
MAX_SECRET_GRACE = timedelta(days=7)
MAX_SUBSCRIPTIONS_PER_PARTNER = 10
MAX_URL_LENGTH = 2048
MAX_ERROR_LENGTH = 200

# Asset fields whose change emits asset.changed. last_seen moves on every
# event and is deliberately not one of them. Neither is modality: it only
# ever goes from null to its first value (dedup keeps the first), so watching
# it would fire one asset.changed for every existing asset on its first
# gateway event after the upgrade that added it. It is in the payload.
WATCHED_FIELDS: tuple[str, ...] = (
    "discovery_source",
    "confidence",
    "owner_email",
    "data_classification",
    "lifecycle_state",
    # Set on the first sighting of an owner-retired asset ("retired asset
    # still in use", collector.lifecycle.reactivate).
    "retired_in_use_at",
)

# Asset fields included in event payloads. owner_email (personal data) is
# left out; partners that need it read the asset through the API.
PAYLOAD_FIELDS: tuple[str, ...] = (
    "vendor",
    "model",
    "use_case_name",
    "business_unit",
    "environment",
    "status",
    "data_classification",
    "discovery_source",
    "confidence",
    "lifecycle_state",
    "modality",
)
PAYLOAD_TIMESTAMPS: tuple[str, ...] = (
    "first_seen",
    "last_seen",
    "lifecycle_changed_at",
    "retired_in_use_at",
)


# No usable encryption key: PS_WEBHOOK_SECRET_KEYS and PS_WEBHOOK_SECRET_KEY
# are both unset, a key is too short, or the keyring is malformed. The
# keyring itself is shared (collector.secret_keyring), so this is its error.
WebhooksNotConfigured = secret_keyring.KeyringNotConfigured


class DestinationNotAllowed(ValueError):
    """The webhook URL is malformed or points somewhere it must not."""


# Deliveries treat a missing key (usually a rolling restart that adds one)
# as a retryable failure; see secret_keyring.SecretKeyMissing.
SecretKeyMissing = secret_keyring.SecretKeyMissing


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ──────────────────────────────────────────────────────────────────────
# Secrets: generation and encryption at rest
# ──────────────────────────────────────────────────────────────────────


def generate_signing_secret() -> str:
    return f"whsec_{secrets.token_urlsafe(32)}"


MIN_KEY_LENGTH = secret_keyring.MIN_KEY_LENGTH
_INFO_LEGACY = b"prompt-shields webhook signing secrets v1"
_INFO_KEYRING = b"prompt-shields webhook signing secrets v2"
_derive = secret_keyring.derive
keyring = secret_keyring.keyring


def active_key_id() -> str | None:
    """Key id new secrets are encrypted with; None means the legacy
    PS_WEBHOOK_SECRET_KEY. Raises WebhooksNotConfigured if there is none."""
    ring = keyring()
    if ring:
        return ring[0][0]
    if len(settings.webhook_secret_key) < MIN_KEY_LENGTH:
        raise WebhooksNotConfigured(
            "PS_WEBHOOK_SECRET_KEYS or PS_WEBHOOK_SECRET_KEY (at least "
            f"{MIN_KEY_LENGTH} characters) must be set to use webhooks"
        )
    return None


def _legacy_aead() -> AESGCM:
    if len(settings.webhook_secret_key) < MIN_KEY_LENGTH:
        raise SecretKeyMissing(None)
    return _derive(settings.webhook_secret_key, _INFO_LEGACY)


def encrypt_secret(plaintext: str, subscription_id: UUID) -> str:
    """Encrypt with the active key, bound to the subscription id.

    "v2.<kid>.<data>" with a keyring, else the legacy "v1.<data>".
    Raises WebhooksNotConfigured.
    """
    kid = active_key_id()
    nonce = secrets.token_bytes(12)
    if kid is None:
        ct = _legacy_aead().encrypt(nonce, plaintext.encode(), subscription_id.bytes)
        return "v1." + base64.urlsafe_b64encode(nonce + ct).decode()
    return secret_keyring.seal(plaintext, subscription_id.bytes, _INFO_KEYRING)


token_key_id = secret_keyring.token_key_id


def needs_rekey(token: str) -> bool:
    """True if `token` was not encrypted with the active key.
    Raises WebhooksNotConfigured."""
    active = active_key_id()
    try:
        return token_key_id(token) != active
    except ValueError:
        return False  # unreadable either way; nothing to re-encrypt


def decrypt_secret(token: str, subscription_id: UUID) -> str:
    """Decrypt with the key the token names (the legacy key for "v1.").

    Raises SecretKeyMissing (a ValueError) if the token's key is not
    configured in this process, and ValueError if the token is malformed or
    was not encrypted for this subscription with that key.
    Raises WebhooksNotConfigured if the keyring itself is malformed (so a
    configuration mistake never dead-letters deliveries).
    """
    if token_key_id(token) is not None:
        return secret_keyring.unseal(token, subscription_id.bytes, _INFO_KEYRING)
    aead = _legacy_aead()
    blob = token.rsplit(".", 1)[1]
    try:
        raw = base64.urlsafe_b64decode(blob.encode())
        pt = aead.decrypt(raw[:12], raw[12:], subscription_id.bytes)
    except (InvalidTag, ValueError) as exc:  # binascii.Error is a ValueError
        raise ValueError("secret could not be decrypted") from exc
    return pt.decode()


# ──────────────────────────────────────────────────────────────────────
# Signatures
# ──────────────────────────────────────────────────────────────────────


def _mac(secret: str, body: bytes, timestamp: int) -> str:
    return hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()


def sign_payload(secret: str | Sequence[str], body: bytes, timestamp: int) -> str:
    """Value for the Prompt-Shields-Signature header: one v1 per secret, in
    order (the current secret first, then one still in its grace period)."""
    secret_list = [secret] if isinstance(secret, str) else list(secret)
    v1 = ",".join(f"v1={_mac(s, body, timestamp)}" for s in secret_list)
    return f"t={timestamp},{v1}"


def verify_signature(
    secret: str,
    body: bytes,
    header: str,
    *,
    tolerance: int = SIGNATURE_TOLERANCE_SECONDS,
    now: float | None = None,
) -> bool:
    """Reference receiver check (the docs carry the same logic; a test runs
    the documented samples against this). Accepts the request if any v1 in
    the header matches. A malformed header (missing or non-numeric `t`,
    items without "=", non-ASCII) returns False and never raises."""
    if not isinstance(header, str):
        return False
    timestamp: str | None = None
    signatures: list[str] = []
    for item in header.split(","):
        key, sep, value = item.partition("=")
        if not sep:
            continue
        if key == "t" and timestamp is None:
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    # ASCII digits only, and short enough to stay an ordinary number.
    if (
        timestamp is None
        or not signatures
        or not (timestamp.isascii() and timestamp.isdigit())
        or len(timestamp) > 12
    ):
        return False
    ts = int(timestamp)
    if abs((time.time() if now is None else now) - ts) > tolerance:
        return False
    expected = _mac(secret, body, ts)
    # Compare against every candidate so timing does not reveal which matched.
    matched = False
    for value in signatures:
        matched |= value.isascii() and hmac.compare_digest(expected, value)
    return matched


# ──────────────────────────────────────────────────────────────────────
# Destination checks (SSRF)
# ──────────────────────────────────────────────────────────────────────


def check_url(url: str) -> SplitResult:
    """Syntax checks only. Raises DestinationNotAllowed."""
    if len(url) > MAX_URL_LENGTH:
        raise DestinationNotAllowed("URL is too long")
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError as exc:
        raise DestinationNotAllowed("URL is not valid") from exc
    allowed = ("https", "http") if settings.webhook_allow_http else ("https",)
    if parts.scheme not in allowed:
        raise DestinationNotAllowed("URL must use https")
    if not parts.hostname:
        raise DestinationNotAllowed("URL must include a host")
    if parts.username is not None or parts.password is not None:
        raise DestinationNotAllowed("URL must not contain credentials")
    if parts.fragment:
        raise DestinationNotAllowed("URL must not contain a fragment")
    return parts


def _is_loopback(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for publicly routable unicast addresses only (see
    `collector.egress.ip_is_public`). PS_WEBHOOK_ALLOW_PRIVATE_DESTINATIONS
    admits private networks but never loopback, link-local or cloud
    metadata addresses; loopback has its own dev-only opt-in,
    PS_WEBHOOK_ALLOW_LOOPBACK_DESTINATIONS."""
    if settings.webhook_allow_loopback_destinations and _is_loopback(ip):
        return True
    return egress.ip_is_public(
        ip,
        allow_private=settings.webhook_allow_private_destinations,
        allow_local=False,
    )


async def _resolve_host(host: str, port: int) -> list[str]:
    """All addresses `host` resolves to. Patched in tests."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return list(dict.fromkeys(info[4][0] for info in infos))


async def resolve_destination(url: str) -> tuple[SplitResult, str]:
    """Check the URL and resolve its host. Returns the parsed URL and the
    address to connect to. Every resolved address must be allowed, so a
    host with one public and one private record is refused."""
    parts = check_url(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    refused = DestinationNotAllowed("URL must resolve only to public addresses")
    try:
        addresses = await _resolve_host(parts.hostname, port)
    except OSError as exc:
        raise refused from exc
    if not addresses:
        raise refused
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError as exc:
            raise refused from exc
        if not ip_allowed(ip):
            raise refused
    return parts, addresses[0]


def attempt_timeout_seconds() -> float:
    """PS_WEBHOOK_TIMEOUT_SECONDS, capped at WEBHOOK_MAX_TIMEOUT_SECONDS.

    The setting is validated at startup; the cap also covers a value set
    at runtime. A deadline at or above the claim lease would make every
    attempt skip itself (see `_attempt`), so nothing would ever be sent.
    """
    return min(settings.webhook_timeout_seconds, WEBHOOK_MAX_TIMEOUT_SECONDS)


async def post_signed(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """POST `body` to `url` via the checked address. Returns the status code.

    Raises DestinationNotAllowed, or httpx errors for network failures.
    The response body is never read. The whole attempt (resolve, connect,
    send, response headers) is bounded by PS_WEBHOOK_TIMEOUT_SECONDS:
    httpx timeouts apply per operation, so a server trickling its response
    headers could otherwise hold the attempt past the claim lease and get
    the delivery claimed and sent again by another worker.
    """
    try:
        async with asyncio.timeout(attempt_timeout_seconds()):
            return await _post_signed(url, body, headers, transport=transport)
    except TimeoutError as exc:
        raise httpx.TimeoutException("webhook attempt exceeded its deadline") from exc


async def _post_signed(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None,
) -> int:
    parts, address = await resolve_destination(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    host = f"[{address}]" if ":" in address else address
    target = urlunsplit(
        (parts.scheme, f"{host}:{port}", parts.path or "/", parts.query, "")
    )
    timeout = httpx.Timeout(attempt_timeout_seconds())
    async with httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
    ) as client, client.stream(
        "POST",
        target,
        content=body,
        headers={**headers, "Host": parts.netloc},
        extensions={"sni_hostname": parts.hostname},
    ) as resp:
        return resp.status_code


# ──────────────────────────────────────────────────────────────────────
# Producing events (outbox)
# ──────────────────────────────────────────────────────────────────────


def asset_payload(asset: AIAsset) -> dict:
    out: dict = {"id": str(asset.id)}
    for field in PAYLOAD_FIELDS:
        out[field] = getattr(asset, field, None)
    for field in PAYLOAD_TIMESTAMPS:
        value = getattr(asset, field, None)
        out[field] = value.isoformat() if value is not None else None
    # Who retired it (`retired_by`, usually an email) is left out, like
    # owner_email; only whether an owner did.
    out["retired_by_owner"] = getattr(asset, "retired_by", None) is not None
    return out


def changed_fields(asset: AIAsset) -> list[str]:
    """Watched fields with unflushed changes. Call it right after the
    change, before anything flushes the session."""
    try:
        state = inspect(asset)
    except NoInspectionAvailable:
        return []
    return [f for f in WATCHED_FIELDS if state.attrs[f].history.has_changes()]


class AssetChanges:
    """Collects asset events during an ingest batch; one event per asset.

    A created asset that also changes later in the batch is reported once,
    as created. Repeated changes merge their field lists.
    """

    def __init__(self) -> None:
        self._events: dict[int, tuple[str, AIAsset, set[str]]] = {}

    def record(self, asset: AIAsset, is_new: bool) -> None:
        key = id(asset)
        if is_new:
            self._events[key] = (ASSET_CREATED, asset, set())
            return
        fields = changed_fields(asset)
        if not fields:
            return
        event = self._events.setdefault(key, (ASSET_CHANGED, asset, set()))
        event[2].update(fields)

    async def enqueue(self, db: AsyncSession, tenant_id: UUID) -> int:
        events = [
            (etype, asset, sorted(fields) if etype == ASSET_CHANGED else None)
            for etype, asset, fields in self._events.values()
        ]
        self._events.clear()
        return await enqueue_asset_events(db, tenant_id, events)


def _eligible_partner_clause(now: datetime):
    """Active and unexpired. The per-event scope is checked in Python with
    partner_scopes.expand_scopes so aliases resolve in one place."""
    return (
        PartnerCredential.is_active == "true",
        or_(PartnerCredential.expires_at.is_(None), PartnerCredential.expires_at > now),
    )


async def enqueue_asset_events(
    db: AsyncSession,
    tenant_id: UUID,
    events: Iterable[tuple[str, AIAsset, list[str] | None]],
    *,
    now: datetime | None = None,
) -> int:
    """Write outbox rows for `events` (event_type, asset, changed_fields).

    Assets must have ids (flush first). Does not commit: the rows land in
    the caller's transaction with the change itself. Returns the number of
    deliveries queued.
    """
    extra = [
        (etype, asset, {"changed_fields": list(fields or [])} if etype == ASSET_CHANGED else {})
        for etype, asset, fields in events
    ]
    return await _enqueue(db, tenant_id, extra, now or _utcnow())


async def enqueue_asset_merged(
    db: AsyncSession,
    tenant_id: UUID,
    survivor: AIAsset,
    merged_ids: Iterable[UUID],
    fields: Iterable[str] = (),
    *,
    now: datetime | None = None,
) -> int:
    """Queue asset.changed for an asset that duplicates were merged into
    (collector.asset_merge): `changed_fields` as usual plus
    `merged_asset_ids`, the ids that no longer exist. Does not commit."""
    extra = {
        "changed_fields": sorted(fields),
        "merged_asset_ids": [str(i) for i in merged_ids],
    }
    return await _enqueue(db, tenant_id, [(ASSET_CHANGED, survivor, extra)], now or _utcnow())


async def enqueue_attestation_event(
    db: AsyncSession,
    tenant_id: UUID,
    asset: AIAsset,
    attestation: AssetAttestation,
    *,
    now: datetime | None = None,
) -> int:
    """Queue asset.attested for a just-recorded attestation (flushed, so it
    has an id). Does not commit.

    Carries the field, state, actor type and time. Left out: `comment`
    (free text that can name people), `value` (the `owner` field's value is
    the owner's email) and `attested_by` (the person, usually an email);
    partners read those from the attestation history endpoint.
    """
    attested_at = attestation.created_at or now or _utcnow()
    data = {
        "attestation": {
            "id": str(attestation.id),
            "field": attestation.field,
            "state": attestation.state,
            "actor_type": attestation.actor_type,
            "attested_at": attested_at.isoformat(),
        }
    }
    return await _enqueue(db, tenant_id, [(ASSET_ATTESTED, asset, data)], now or attested_at)


async def _enqueue(
    db: AsyncSession,
    tenant_id: UUID,
    events: list[tuple[str, AIAsset, dict]],
    now: datetime,
) -> int:
    """Outbox rows for (event_type, asset, extra data) to every eligible
    subscription of the tenant. `data` is {"asset": ..., **extra}."""
    if not events:
        return 0
    subs = (
        await db.execute(
            select(
                WebhookSubscription.id,
                WebhookSubscription.event_types,
                PartnerCredential.scopes,
            )
            .join(PartnerCredential, PartnerCredential.id == WebhookSubscription.partner_id)
            .where(
                WebhookSubscription.tenant_id == tenant_id,
                WebhookSubscription.is_active.is_(True),
                PartnerCredential.tenant_id == tenant_id,
                *_eligible_partner_clause(now),
            )
        )
    ).all()
    if not subs:
        return 0

    queued = 0
    for event_type, asset, extra in events:
        scope = required_scope(event_type)
        targets = [
            s.id
            for s in subs
            if event_type in s.event_types and scope in expand_scopes(s.scopes)
        ]
        if not targets:
            continue
        event_id = uuid4()
        data: dict = {"asset": asset_payload(asset), **extra}
        payload = {
            "id": str(event_id),
            "type": event_type,
            "created_at": now.isoformat(),
            "tenant_id": str(tenant_id),
            "data": data,
        }
        for sub_id in targets:
            db.add(
                WebhookDelivery(
                    tenant_id=tenant_id,
                    subscription_id=sub_id,
                    event_id=event_id,
                    event_type=event_type,
                    asset_id=asset.id,
                    payload=payload,
                    next_attempt_at=now,
                    created_at=now,
                )
            )
            queued += 1
    return queued


async def enqueue_audit_event(
    db: AsyncSession,
    tenant_id: UUID,
    event_type: str,
    event_id: UUID,
    data: dict,
    created_at: datetime,
) -> int:
    """Queue one `audit.<action>` event (collector.audit_trail) to every
    eligible `audit.*` subscription of the tenant. Does not commit.

    The event id is the audit row's id, so a receiver can de-duplicate
    retries and match the event to the row.
    """
    subs = (
        await db.execute(
            select(
                WebhookSubscription.id,
                WebhookSubscription.event_types,
                PartnerCredential.scopes,
            )
            .join(PartnerCredential, PartnerCredential.id == WebhookSubscription.partner_id)
            .where(
                WebhookSubscription.tenant_id == tenant_id,
                WebhookSubscription.is_active.is_(True),
                PartnerCredential.tenant_id == tenant_id,
                *_eligible_partner_clause(created_at),
            )
        )
    ).all()
    targets = [
        s.id
        for s in subs
        if subscription_wants(s.event_types, event_type)
        and AUDIT_SCOPE in expand_scopes(s.scopes)
    ]
    if not targets:
        return 0
    payload = {
        "id": str(event_id),
        "type": event_type,
        "created_at": created_at.isoformat(),
        "tenant_id": str(tenant_id),
        "data": data,
    }
    for sub_id in targets:
        db.add(
            WebhookDelivery(
                tenant_id=tenant_id,
                subscription_id=sub_id,
                event_id=event_id,
                event_type=event_type,
                asset_id=None,
                payload=payload,
                next_attempt_at=created_at,
                created_at=created_at,
            )
        )
    return len(targets)


async def enqueue_tenant_event(
    db: AsyncSession,
    tenant_id: UUID,
    event_type: str,
    event_id: UUID,
    data: dict,
    created_at: datetime,
) -> int:
    """Queue one event that is not about an asset (``spend.anomaly``,
    ``cost.reconciliation_gap``, ``budget.threshold_crossed``,
    ``spend.digest``, ``spend.team_digest``) to every eligible
    subscription of the tenant that names it and whose partner holds the
    event's scope. Does not commit. Returns the number of deliveries queued.
    """
    subs = (
        await db.execute(
            select(
                WebhookSubscription.id,
                WebhookSubscription.event_types,
                PartnerCredential.scopes,
            )
            .join(PartnerCredential, PartnerCredential.id == WebhookSubscription.partner_id)
            .where(
                WebhookSubscription.tenant_id == tenant_id,
                WebhookSubscription.is_active.is_(True),
                PartnerCredential.tenant_id == tenant_id,
                *_eligible_partner_clause(created_at),
            )
        )
    ).all()
    scope = required_scope(event_type)
    targets = [
        s.id
        for s in subs
        if event_type in s.event_types and scope in expand_scopes(s.scopes)
    ]
    if not targets:
        return 0
    payload = {
        "id": str(event_id),
        "type": event_type,
        "created_at": created_at.isoformat(),
        "tenant_id": str(tenant_id),
        "data": data,
    }
    for sub_id in targets:
        db.add(
            WebhookDelivery(
                tenant_id=tenant_id,
                subscription_id=sub_id,
                event_id=event_id,
                event_type=event_type,
                asset_id=None,
                payload=payload,
                next_attempt_at=created_at,
                created_at=created_at,
            )
        )
    return len(targets)


async def enqueue_credential_expiring_event(
    db: AsyncSession,
    tenant_id: UUID,
    event_id: UUID,
    credential: dict,
    created_at: datetime,
) -> int:
    """Queue one `credential.expiring` event (collector.credential_vault) to
    every eligible subscription of the tenant that names it. Does not
    commit. ``credential`` must hold no key material (the caller builds it
    from metadata only).
    """
    return await enqueue_tenant_event(
        db, tenant_id, CREDENTIAL_EXPIRING, event_id, {"credential": credential}, created_at
    )


async def enqueue_spend_anomaly_event(
    db: AsyncSession,
    tenant_id: UUID,
    alert_id: UUID,
    alert: dict,
    created_at: datetime,
    *,
    context: dict | None = None,
) -> int:
    """Queue one `spend.anomaly` event (collector.spend_anomalies). Does not
    commit. The event id is the alert id, so a receiver can de-duplicate
    retries and acknowledge the alert through the Partner API with it.
    ``context`` adds ``team``, ``project`` and ``owners`` next to ``alert``
    (spend_anomalies.alert_context).
    """
    data = {"alert": alert, **(context or {})}
    return await enqueue_tenant_event(db, tenant_id, SPEND_ANOMALY, alert_id, data, created_at)


async def enqueue_cost_reconciliation_gap_event(
    db: AsyncSession,
    tenant_id: UUID,
    event_id: UUID,
    reconciliation: dict,
    created_at: datetime,
) -> int:
    """Queue one `cost.reconciliation_gap` event
    (collector.cost_reconciliation) to every eligible subscription of the
    tenant that names it. Does not commit. ``event_id`` is stable for one
    flagging of one row (cost_reconciliation.gap_event_id), so retries and
    re-runs de-duplicate; ``data.reconciliation.id`` is the row to
    acknowledge."""
    return await enqueue_tenant_event(
        db,
        tenant_id,
        COST_RECONCILIATION_GAP,
        event_id,
        {"reconciliation": reconciliation},
        created_at,
    )


async def enqueue_lifecycle_events(
    db: AsyncSession, *, changed_at: datetime, tenant_id: UUID | None = None
) -> int:
    """Queue events for assets the lifecycle sweep moved at `changed_at`.

    retired -> asset.retired; stale and reactivated -> asset.changed.
    Does not commit.
    """
    scope = [WebhookSubscription.tenant_id == tenant_id] if tenant_id else []
    any_sub = (
        await db.execute(
            select(WebhookSubscription.id)
            .where(*scope, WebhookSubscription.is_active.is_(True))
            .limit(1)
        )
    ).scalar_one_or_none()
    if any_sub is None:
        return 0

    asset_scope = [AIAsset.tenant_id == tenant_id] if tenant_id else []
    assets = (
        await db.execute(
            select(AIAsset).where(*asset_scope, AIAsset.lifecycle_changed_at == changed_at)
        )
    ).scalars().all()

    by_tenant: dict[UUID, list] = {}
    for asset in assets:
        if asset.lifecycle_state == "retired":
            event = (ASSET_RETIRED, asset, None)
        else:
            event = (ASSET_CHANGED, asset, ["lifecycle_state"])
        by_tenant.setdefault(asset.tenant_id, []).append(event)

    queued = 0
    for tid, events in by_tenant.items():
        queued += await enqueue_asset_events(db, tid, events, now=changed_at)
    return queued


# ──────────────────────────────────────────────────────────────────────
# Delivering
# ──────────────────────────────────────────────────────────────────────


@dataclass
class DeliveryRun:
    claimed: int = 0
    succeeded: int = 0
    retrying: int = 0
    dead: int = 0


def retry_delay(attempts: int) -> timedelta:
    index = min(max(attempts, 1), len(RETRY_SCHEDULE_SECONDS)) - 1
    return timedelta(seconds=RETRY_SCHEDULE_SECONDS[index])


def partner_ineligible_reason(
    partner: PartnerCredential | None,
    now: datetime,
    event_types: Iterable[str] = EVENT_TYPES,
) -> str | None:
    """Why this partner may not receive `event_types`, or None if it may."""
    if partner is None or partner.is_active != "true":
        return "partner credential revoked"
    if partner.expires_at is not None and partner.expires_at <= now:
        return "partner credential expired"
    for event_type in event_types:
        if not partner_has_event_scope(partner, event_type):
            return f"partner credential lacks scope {required_scope(event_type)}"
    return None


def _ineligible(
    sub: WebhookSubscription | None,
    partner: PartnerCredential | None,
    now: datetime,
    event_type: str,
) -> str | None:
    if sub is None or not sub.is_active:
        return "subscription disabled"
    return partner_ineligible_reason(partner, now, (event_type,))


async def _attempt(
    session_factory,
    delivery_id: UUID,
    tenant_id: UUID,
    transport,
    sem: asyncio.Semaphore,
    lease_until: datetime,
) -> str:
    async with sem, session_factory() as db:
        # Row-level security: an attempt only ever touches its own tenant's
        # delivery, subscription and partner credential.
        await rls.set_tenant(db, tenant_id)
        # Not enough lease left to finish within the attempt deadline (e.g.
        # queued behind slow attempts): leave it, the lease expires and the
        # row is claimed again. Sending now could overlap another worker.
        deadline = timedelta(seconds=attempt_timeout_seconds())
        if _utcnow() + deadline >= lease_until:
            return "skipped"
        d = await db.get(WebhookDelivery, delivery_id)
        if d is None or d.status != "pending":
            return "skipped"
        now = _utcnow()
        sub = await db.get(WebhookSubscription, d.subscription_id)
        partner = await db.get(PartnerCredential, sub.partner_id) if sub else None
        reason = _ineligible(sub, partner, now, d.event_type)
        missing_key: SecretKeyMissing | None = None
        if reason is None:
            try:
                secrets_to_sign = signing_secrets(sub, now)
            except SecretKeyMissing as exc:
                missing_key = exc
            except ValueError:
                reason = "signing secret unreadable; rotate the secret"
        if reason is not None:
            d.status = "dead"
            d.last_error = reason
            await db.commit()
            return "dead"
        if missing_key is not None:
            # Most likely a rolling restart: another process already uses a
            # key this one lacks. Count the attempt and back off as for any
            # failure, without sending; a process that has the key (or this
            # one, once restarted) delivers it.
            _log_missing_key(missing_key)
            d.attempts += 1
            d.last_attempt_at = now
            d.last_status_code = None
            d.last_error = _missing_key_error(missing_key)
            outcome = _fail(d)
            if outcome == "dead":
                d.last_error = _missing_key_error(missing_key, final=True)
            await db.commit()
            return outcome

        body = json.dumps(d.payload, separators=(",", ":"), sort_keys=True).encode()
        d.attempts += 1
        d.last_attempt_at = now
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "PromptShields-Webhooks/1",
            SIGNATURE_HEADER: sign_payload(secrets_to_sign, body, int(time.time())),
            EVENT_ID_HEADER: str(d.event_id),
            EVENT_TYPE_HEADER: d.event_type,
            ATTEMPT_HEADER: str(d.attempts),
        }
        status: int | None = None
        try:
            status = await post_signed(sub.url, body, headers, transport=transport)
            error = None if 200 <= status < 300 else f"HTTP {status}"
        except DestinationNotAllowed as exc:
            error = f"destination not allowed: {exc}"
        except httpx.TimeoutException:
            error = "timeout"
        except httpx.HTTPError as exc:
            # Exception type only: messages can echo internal details.
            error = f"network error: {type(exc).__name__}"

        d.last_status_code = status
        d.last_error = error[:MAX_ERROR_LENGTH] if error else None
        if error is None:
            d.status = "succeeded"
            d.delivered_at = _utcnow()
            outcome = "succeeded"
        else:
            outcome = _fail(d)
        # Re-encrypt secrets stored under an older key, and drop an expired
        # previous secret. After the POST so the row lock is held briefly.
        try:
            await refresh_stored_secrets(db, sub, now)
        except ValueError:
            pass  # current secret readable (we just signed); previous skipped
        await db.commit()
        return outcome


def _fail(d: WebhookDelivery) -> str:
    """Schedule a failed attempt's retry, or dead-letter it after the last."""
    if d.attempts >= settings.webhook_max_attempts:
        d.status = "dead"
        return "dead"
    d.next_attempt_at = _utcnow() + retry_delay(d.attempts)
    return "retrying"


# Keys this process already warned about (None: the legacy key), so a
# rollout logs once per key rather than once per delivery.
_missing_keys_logged: set[str | None] = set()


def _missing_key_error(exc: SecretKeyMissing, *, final: bool = False) -> str:
    key = "the legacy key" if exc.key_id is None else f"key id {exc.key_id}"
    if final:
        return (
            f"signing secret uses {key}, not configured on this worker; "
            "gave up after the last attempt (add the key or rotate the secret)"
        )
    return f"signing secret uses {key}, not configured on this worker; will retry"


def _log_missing_key(exc: SecretKeyMissing) -> None:
    if exc.key_id in _missing_keys_logged:
        return
    _missing_keys_logged.add(exc.key_id)
    logger.warning(
        "webhook signing secrets use %s, which this process does not have; "
        "their deliveries are retried with backoff. Add a new key to every "
        "process (after the active key) before making it active.",
        "the legacy PS_WEBHOOK_SECRET_KEY" if exc.key_id is None else f"key id {exc.key_id!r}",
    )


def previous_secret_valid(sub: WebhookSubscription, now: datetime) -> bool:
    """True while a rotation's grace period keeps the old secret signing."""
    return (
        sub.previous_secret_ciphertext is not None
        and sub.previous_secret_expires_at is not None
        and sub.previous_secret_expires_at > now
    )


def signing_secrets(sub: WebhookSubscription, now: datetime) -> list[str]:
    """Secrets to sign a delivery with: the current one, then the previous
    one while its grace period lasts. Raises ValueError if the current one
    is unreadable; an unreadable previous one is skipped."""
    out = [decrypt_secret(sub.secret_ciphertext, sub.id)]
    if previous_secret_valid(sub, now):
        try:
            out.append(decrypt_secret(sub.previous_secret_ciphertext, sub.id))
        except SecretKeyMissing as exc:
            _log_missing_key(exc)
        except ValueError:
            logger.warning("webhook subscription %s: previous secret unreadable", sub.id)
    return out


async def refresh_stored_secrets(
    db: AsyncSession, sub: WebhookSubscription, now: datetime
) -> bool:
    """Re-encrypt `sub`'s secrets that are not under the active key, and
    clear a previous secret whose grace period is over. Does not commit.

    Compare-and-set on the ciphertexts that were read, so a rotation that
    lands in between is never overwritten; `updated_at` is left alone.
    Returns True if the row was updated. Raises ValueError if the current
    secret is unreadable (an unreadable previous secret is left as is).
    """
    values: dict = {}
    if needs_rekey(sub.secret_ciphertext):
        plain = decrypt_secret(sub.secret_ciphertext, sub.id)
        values["secret_ciphertext"] = encrypt_secret(plain, sub.id)
    previous = sub.previous_secret_ciphertext
    if previous is not None:
        if not previous_secret_valid(sub, now):
            values["previous_secret_ciphertext"] = None
            values["previous_secret_expires_at"] = None
        elif needs_rekey(previous):
            try:
                plain = decrypt_secret(previous, sub.id)
            except ValueError:
                pass
            else:
                values["previous_secret_ciphertext"] = encrypt_secret(plain, sub.id)
    if not values:
        return False
    result = await db.execute(
        update(WebhookSubscription)
        .where(
            WebhookSubscription.id == sub.id,
            WebhookSubscription.secret_ciphertext == sub.secret_ciphertext,
            WebhookSubscription.previous_secret_ciphertext.is_not_distinct_from(previous),
        )
        .values(**values, updated_at=WebhookSubscription.updated_at)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def worker_session_factory(session_factory, reason: str = "webhook-worker"):
    """Sessions that bypass row-level security, for the cross-tenant claim,
    purge and rekey listing. The bypass is logged once, when this is called."""
    info = rls.bypass_info(reason)
    return lambda: session_factory(info=info)


async def deliver_due(
    session_factory,
    *,
    limit: int = 50,
    concurrency: int = 8,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
    claim_factory=None,
) -> DeliveryRun:
    """Claim up to `limit` due deliveries and attempt each once.

    The claim spans tenants (``claim_factory``, an RLS bypass; built from
    ``session_factory`` when not given). Each attempt runs as its tenant.
    """
    active_key_id()  # fail fast when no key is set, without burning attempts
    now = now or _utcnow()
    claim_factory = claim_factory or worker_session_factory(session_factory)
    async with claim_factory() as db:
        claimed = (
            await db.execute(
                select(WebhookDelivery.id, WebhookDelivery.tenant_id)
                .where(
                    WebhookDelivery.status == "pending",
                    WebhookDelivery.next_attempt_at <= now,
                )
                .order_by(WebhookDelivery.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        ids = [row.id for row in claimed]
        if ids:
            await db.execute(
                update(WebhookDelivery)
                .where(WebhookDelivery.id.in_(ids))
                .values(next_attempt_at=now + CLAIM_LEASE)
            )
        await db.commit()

    run = DeliveryRun(claimed=len(ids))
    sem = asyncio.Semaphore(concurrency)
    outcomes = await asyncio.gather(
        *(
            _attempt(session_factory, row.id, row.tenant_id, transport, sem, now + CLAIM_LEASE)
            for row in claimed
        ),
        return_exceptions=True,
    )
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            # e.g. the subscription was deleted mid-attempt. The claim lease
            # expires and the row (if it still exists) is retried.
            logger.warning("webhook delivery attempt failed: %r", outcome)
        elif outcome in ("succeeded", "retrying", "dead"):
            setattr(run, outcome, getattr(run, outcome) + 1)
    return run


async def purge_old_deliveries(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Delete succeeded and dead deliveries older than the retention window."""
    cutoff = (now or _utcnow()) - timedelta(days=settings.webhook_delivery_retention_days)
    result = await db.execute(
        delete(WebhookDelivery).where(
            WebhookDelivery.status.in_(("succeeded", "dead")),
            WebhookDelivery.created_at < cutoff,
        )
    )
    await db.commit()
    return result.rowcount or 0


async def clear_expired_previous_secrets(
    session_factory, *, now: datetime | None = None, list_factory=None
) -> int:
    """Drop rotated-out secrets whose grace period is over.

    Deliveries already do this for the subscriptions they use; this covers
    idle ones, so an old secret is not kept at rest much past its grace
    period. Listing the tenants is a logged RLS bypass (``list_factory``);
    each tenant's rows are cleared under that tenant's context.
    `updated_at` is left alone. Returns the number of rows cleared.
    """
    now = now or _utcnow()
    list_factory = list_factory or worker_session_factory(
        session_factory, "webhook-secret-sweep"
    )
    expired = (
        WebhookSubscription.previous_secret_ciphertext.is_not(None),
        or_(
            WebhookSubscription.previous_secret_expires_at.is_(None),
            WebhookSubscription.previous_secret_expires_at <= now,
        ),
    )
    async with list_factory() as db:
        tenant_ids = (
            await db.execute(select(WebhookSubscription.tenant_id).where(*expired).distinct())
        ).scalars().all()

    cleared = 0
    for tenant_id in tenant_ids:
        async with session_factory() as db:
            await rls.set_tenant(db, tenant_id)
            result = await db.execute(
                update(WebhookSubscription)
                .where(WebhookSubscription.tenant_id == tenant_id, *expired)
                .values(
                    previous_secret_ciphertext=None,
                    previous_secret_expires_at=None,
                    updated_at=WebhookSubscription.updated_at,
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            cleared += result.rowcount or 0
    return cleared


async def run_worker(session_factory, interval: float) -> None:
    """Deliver forever, every `interval` seconds. Once an hour, purge old
    deliveries and clear expired rotated-out secrets."""
    last_purge = 0.0
    claim_factory = worker_session_factory(session_factory)
    sweep_factory = worker_session_factory(session_factory, "webhook-secret-sweep")
    while True:
        try:
            await deliver_due(session_factory, claim_factory=claim_factory)
            if time.monotonic() - last_purge > 3600:
                async with claim_factory() as db:
                    await purge_old_deliveries(db)
                await clear_expired_previous_secrets(
                    session_factory, list_factory=sweep_factory
                )
                last_purge = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("webhook delivery run failed")
        await asyncio.sleep(interval)


@dataclass
class RekeyRun:
    checked: int = 0
    rekeyed: int = 0  # re-encrypted, or an expired previous secret dropped
    unchanged: int = 0
    unreadable: int = 0  # current secret cannot be decrypted: rotate it


async def rekey_all(
    session_factory, *, now: datetime | None = None, list_factory=None
) -> RekeyRun:
    """Re-encrypt every subscription secret not under the active key.

    Run after adding a key at the front of PS_WEBHOOK_SECRET_KEYS; once it
    reports no unreadable rows (and `unchanged == checked` on a second run)
    the old key can be removed. Listing the tenants with subscriptions is a
    logged RLS bypass (``list_factory``); each tenant's rows are updated
    under that tenant's context, one transaction per tenant.
    """
    active_key_id()  # WebhooksNotConfigured before touching anything
    now = now or _utcnow()
    list_factory = list_factory or worker_session_factory(session_factory, "webhook-rekey")
    async with list_factory() as db:
        tenant_ids = (
            await db.execute(select(WebhookSubscription.tenant_id).distinct())
        ).scalars().all()

    run = RekeyRun()
    for tenant_id in tenant_ids:
        async with session_factory() as db:
            await rls.set_tenant(db, tenant_id)
            subs = (
                await db.execute(
                    select(WebhookSubscription)
                    .where(WebhookSubscription.tenant_id == tenant_id)
                    .order_by(WebhookSubscription.id)
                )
            ).scalars().all()
            for sub in subs:
                run.checked += 1
                try:
                    decrypt_secret(sub.secret_ciphertext, sub.id)
                    changed = await refresh_stored_secrets(db, sub, now)
                except ValueError:
                    run.unreadable += 1
                    logger.warning("webhook subscription %s: secret unreadable", sub.id)
                    continue
                if changed:
                    run.rekeyed += 1
                else:
                    run.unchanged += 1
            await db.commit()
    return run


# ──────────────────────────────────────────────────────────────────────
# CLI: python -m collector.webhooks deliver|purge|rekey
# ──────────────────────────────────────────────────────────────────────


async def _run_cli(command: str, loop: bool, interval: float) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(settings.database_url)
    try:
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        if command == "purge":
            async with worker_session_factory(factory)() as db:
                print(f"webhook deliveries purged: {await purge_old_deliveries(db)}")
            cleared = await clear_expired_previous_secrets(factory)
            print(f"expired rotated-out secrets cleared: {cleared}")
        elif command == "rekey":
            print(f"webhook secret rekey: {asdict(await rekey_all(factory))}")
        elif loop:
            await run_worker(factory, interval)
        else:
            print(f"webhook delivery run: {asdict(await deliver_due(factory))}")
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m collector.webhooks",
        description=(
            "Deliver queued partner webhooks, purge old delivery rows and "
            "expired rotated-out secrets, or re-encrypt signing secrets with "
            "the active PS_WEBHOOK_SECRET_KEYS key."
        ),
    )
    parser.add_argument("command", choices=("deliver", "purge", "rekey"))
    parser.add_argument("--loop", action="store_true", help="keep delivering")
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args(argv)
    asyncio.run(_run_cli(args.command, args.loop, args.interval))


if __name__ == "__main__":
    main()
