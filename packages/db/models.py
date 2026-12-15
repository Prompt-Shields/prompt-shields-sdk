import uuid
from datetime import UTC, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    ARRAY,
    DDL,
    TIMESTAMP,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, relationship

from db import audit_chain


def uuid7():
    """Generate a UUIDv7 (time-sortable). Falls back to uuid4 for Phase 1."""
    return uuid.uuid4()


def utcnow():
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    name = Column(Text, nullable=False)
    domain = Column(Text)
    settings = Column(JSONB, default=dict)
    # Legacy single ingest key: SHA-256 lookup prefix + bcrypt hash, never
    # plaintext. See db/api_keys.py. Keys issued through the admin API live
    # in tenant_api_keys; migration 022 (and the first key API call for a
    # tenant) moves a key found here into that table and clears these.
    api_key_prefix = Column(Text)
    api_key_hash = Column(Text)
    # Set by the operator API: the tenant's keys and tokens stop working.
    disabled_at = Column(TIMESTAMP(timezone=True))
    created_at = Column(TIMESTAMP(timezone=True), default=utcnow)

    assets = relationship("AIAsset", back_populates="tenant")

    __table_args__ = (
        Index("ix_tenants_api_key_prefix", "api_key_prefix", unique=True),
    )


class TenantSecret(Base):
    """Collector-generated per-tenant secrets (#334), one row per tenant.

    ``user_id_salt`` keys the HMAC in ``ai_usage_events.user_id_hash``
    (collector/user_identity.py). It is inserted once, on the first event
    with a ``user_id`` (``INSERT ... ON CONFLICT DO NOTHING``), and never
    updated, so no writer of ``tenants.settings`` can replace it and break
    hash continuity. No API, export or log reads this table; erasing the
    tenant deletes the row.
    """

    __tablename__ = "tenant_secrets"

    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True)
    user_id_salt = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), default=utcnow, server_default=text("now()"))


class AIAsset(Base):
    __tablename__ = "ai_assets"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    vendor = Column(Text, nullable=False)
    model = Column(Text)
    use_case_name = Column(Text)
    business_unit = Column(Text)
    owner_email = Column(Text)
    environment = Column(Text)
    # Cloud region of the deployment (e.g. "swedencentral"), for sovereignty
    # reporting. Set by the cloud inventory platform signal.
    region = Column(Text)
    # What the asset works on (text, audio, image, document), from the first
    # telemetry event that reported one (#75).
    modality = Column(Text)
    status = Column(Text, default="active")
    # Telemetry-driven lifecycle: active -> stale -> retired, back to active
    # when telemetry resumes. Independent of the governance `status` above.
    lifecycle_state = Column(Text, nullable=False, default="active", server_default="active")
    lifecycle_changed_at = Column(TIMESTAMP(timezone=True))
    # Owner-initiated retirement (an `asset` attestation with state
    # `retired`): who retired it. Non-null means the sweep and new telemetry
    # leave lifecycle_state alone. retired_in_use_at is the first sighting
    # after that ("retired asset still in use"). See collector/lifecycle.py.
    retired_by = Column(Text)
    retired_in_use_at = Column(TIMESTAMP(timezone=True))
    data_classification = Column(Text)
    discovery_source = Column(ARRAY(Text), nullable=False)
    confidence = Column(Text, default="low")
    calling_service = Column(Text)
    # pgvector embedding for semantic search (1536 dims = OpenAI text-embedding-3-small)
    embedding = Column(Vector(1536))
    first_seen = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    last_seen = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    created_at = Column(TIMESTAMP(timezone=True), default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True), default=utcnow, onupdate=utcnow)

    tenant = relationship("Tenant", back_populates="assets")
    usage_events = relationship("AIUsageEvent", back_populates="asset")
    data_flows = relationship("DataFlow", back_populates="asset")
    risk_mappings = relationship("RiskMapping", back_populates="asset")

    __table_args__ = (
        Index("ix_ai_assets_tenant", "tenant_id"),
        Index("ix_ai_assets_tenant_bu", "tenant_id", "business_unit"),
        Index("ix_ai_assets_tenant_vendor_model", "tenant_id", "vendor", "model"),
        Index("ix_ai_assets_tenant_status", "tenant_id", "status"),
        Index("ix_ai_assets_tenant_lifecycle", "tenant_id", "lifecycle_state"),
        Index("ix_ai_assets_discovery_source", "discovery_source", postgresql_using="gin"),
        Index("ix_ai_assets_embedding", "embedding", postgresql_using="hnsw",
              postgresql_ops={"embedding": "vector_cosine_ops"}),
    )


class AIUsageEvent(Base):
    __tablename__ = "ai_usage_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    asset_id = Column(UUID(as_uuid=True), ForeignKey("ai_assets.id"), nullable=False)
    timestamp = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    tokens_in = Column(Integer)
    tokens_out = Column(Integer)
    cost = Column(Numeric(10, 6))
    latency_ms = Column(Integer)
    source = Column(Text, nullable=False)
    session_id = Column(Text)
    tool_calls_used = Column(JSONB)
    prompt_hash = Column(Text)
    # Flow-relevant event metadata (data sources, output destination, PII
    # categories, ...) kept so data flows can be rebuilt. See collector/data_flows.py.
    flow_context = Column(JSONB)
    # Extended usage (#9, #90, #75), all optional; null when not reported.
    # requested_model is what the caller asked for (may be "auto"),
    # served_model what actually ran (dated snapshot, routed model).
    requested_model = Column(Text)
    served_model = Column(Text)
    # Token subsets: tokens_cached (cache reads) and tokens_cache_write are
    # part of tokens_in; tokens_cache_write_1h is part of tokens_cache_write;
    # tokens_reasoning is part of tokens_out.
    tokens_cached = Column(Integer)
    tokens_cache_write = Column(Integer)
    tokens_cache_write_1h = Column(Integer)
    tokens_reasoning = Column(Integer)
    # How `cost` was produced: pricing_table, pricing_table_estimated_tokens,
    # provider_reported, or a framework name when the framework's own cost
    # was used.
    cost_source = Column(Text)
    # The catalog list price of the call when `cost` is a negotiated price
    # (#348, cost_source "negotiated"); NULL when `cost` is the list price
    # itself or the list price is not known. FOCUS ListCost.
    list_cost = Column(Numeric(10, 6))
    service_tier = Column(Text)
    # SDK framework integration that reported the call (langchain, ...).
    framework = Column(Text)
    # text, audio, image or document (gateway, from the endpoint).
    modality = Column(Text)
    # Non-token usage: audio seconds, OCR pages, speech characters, ...
    usage_units = Column(Numeric(20, 6))
    usage_unit_type = Column(Text)
    # SDK's sha256(api key)[:16] (#93), never the key. Matches a provider
    # key id through ProviderKeyFingerprint to corroborate platform_signal.
    api_key_fingerprint = Column(Text)
    # Routing, sovereignty and savings metadata (PRD 0001 §7.12, #25), all
    # optional. Metadata only, never prompt or response content.
    # api_surface: the API the caller spoke (chat, messages, responses, ...).
    api_surface = Column(Text)
    # route_mode: gateway, local or none. route_est_cost is the router's
    # estimate in USD before the call.
    route_mode = Column(Text)
    route_group = Column(Text)
    route_reason = Column(Text)
    route_est_cost = Column(Numeric(10, 6))
    # sensitivity_source: declared, pii_escalated or default.
    sensitivity_level = Column(Text)
    sensitivity_source = Column(Text)
    served_provider = Column(Text)
    served_jurisdiction = Column(Text)
    policy_version = Column(Text)
    # Error class of each failed attempt, in order (["rate_limited", ...]).
    # none_as_null: an event without one stores SQL NULL, not JSON null.
    fallback_chain = Column(JSONB(none_as_null=True))
    # What the call would have cost on the baseline model (baseline_id).
    counterfactual_cost = Column(Numeric(10, 6))
    baseline_id = Column(Text)
    # The remaining §7.12 per-call fields (#25): the price catalog version
    # the cost came from; the cost split by component ({"input": 0.0001,
    # "output": 0.0003, ...}, USD, numbers only; none_as_null: absent stores
    # SQL NULL); and the shadow evaluation's quality score in [0, 1].
    price_catalog_version = Column(Text)
    cost_breakdown = Column(JSONB(none_as_null=True))
    shadow_eval_score = Column(Numeric(7, 6))
    # Per-call id from the SDK or gateway (#43): what call feedback names.
    call_id = Column(Text)
    # Spend budgets (#28 gateway, #29 SDK; schemas/budget/README.md), all
    # optional. budget_state: ok, warn, unknown or exceeded; budget_id: the
    # budget that set it; budget_action: none, downgraded or blocked.
    budget_state = Column(Text)
    budget_id = Column(Text)
    budget_action = Column(Text)
    # Gateway cache (#33): the lower-cased cache status (hit, semantic hit,
    # miss, ...) and, on a hit, the upstream cost in USD the hit avoided.
    cache_status = Column(Text)
    cache_saved_cost = Column(Numeric(10, 6))
    # The gateway's estimate of the prompt tokens a cache lookup saved (0 on
    # a miss); summed as cache_tokens_saved in the usage summary.
    est_tokens_saved = Column(Integer)
    # Routing learner auto mode (#34), set when the learner decided the call:
    # route_learner_mode policy, exploit, explore or prior; route_propensity the
    # probability it picked the served model; route_learner_version the
    # active snapshot (lv1-...), null with none active; route_learner_frozen
    # whether learning was frozen at the time; route_learner_prior the
    # cold-start prior (lp1-...) that decided the call, null when none did
    # (mode "prior" when it moved the call off the policy's pick).
    route_learner_mode = Column(Text)
    route_propensity = Column(Numeric(7, 6))
    route_learner_version = Column(Text)
    route_learner_frozen = Column(Boolean)
    route_learner_prior = Column(Text)
    # Implicit outcome signals (#44): sorted list of known class names
    # ("max_tokens", "refusal", ...; collector.ingest.OUTCOME_SIGNAL_CLASSES),
    # [] when measured and nothing happened, NULL when not reported; and the
    # SDK's OUTCOME_SIGNALS_VERSION that defined them.
    outcome_signals = Column(JSONB(none_as_null=True))
    outcome_signals_version = Column(SmallInteger)
    # Gateway identity and trace fields (#334), all optional. user_id_hash is
    # HMAC-SHA256 of the caller's user_id with the tenant's salt
    # (tenant_secrets.user_id_salt, never returned by any API), stored for
    # every event with a user_id: it is the join key for per-user usage and
    # erasure. user_id_raw is the value as sent, set as well only when the
    # tenant's settings["store_raw_user_ids"] is true. See
    # collector/user_identity.py. user_group: the gateway policy group.
    user_id_hash = Column(Text)
    user_id_raw = Column(Text)
    user_group = Column(Text)
    # Retries and fallbacks: the request's trace id, attempts - 1, and the
    # per-attempt metadata (attempt, provider, model, status, latency_ms,
    # error_class; never content). none_as_null: absent stores SQL NULL.
    trace_id = Column(Text)
    retry_count = Column(Integer)
    attempts = Column(JSONB(none_as_null=True))
    # Streamed responses: upstream closed without a terminal event, and the
    # client disconnected before the stream ended.
    stream_truncated = Column(Boolean)
    stream_cancelled = Column(Boolean)
    # Where tokens_in / tokens_out came from (#389): "provider", or
    # "estimated" when the SDK or gateway estimated any of them.
    usage_source = Column(Text)
    # Where the call ran (#388; Claude on Vertex AI / Bedrock): the model
    # maker ("anthropic"), the Vertex project and the AWS account, as the
    # SDK sends them. Identifiers only; rollup and showback dimensions.
    model_family = Column(Text)
    cloud_project = Column(Text)
    cloud_account = Column(Text)
    # The cloud region the call ran in and its endpoint scope ("global" or
    # "regional", the regional-endpoint premium's pricing input) (#388).
    region = Column(Text)
    endpoint_scope = Column(Text)
    # Values the gateway replaced with placeholders before the provider saw
    # the request (#350, pseudonymisation); a count, never the values.
    pseudonymised_entities = Column(Integer)
    # Cost attribution (#347), all optional; see collector/cost_attribution.py.
    # team_id / project_id: the tenant's team and project (#338) the call is
    # attributed to, resolved at ingest (no foreign key: events outlive a
    # deleted team). A project fixes the team, so moving a project later
    # re-attributes future spend only. calling_service: as sent. tags: up to
    # 20 validated {key: value} cost tags; NULL when none.
    team_id = Column(UUID(as_uuid=True))
    project_id = Column(UUID(as_uuid=True))
    calling_service = Column(Text)
    tags = Column(JSONB(none_as_null=True))
    # When the collector stored the row (#346): the database's now() at
    # insert, never sent by a client. The usage rollup job finds the hours
    # to recompute from it (collector/usage_rollups.py).
    ingested_at = Column(TIMESTAMP(timezone=True), server_default=func.now())

    asset = relationship("AIAsset", back_populates="usage_events")

    __table_args__ = (
        Index("ix_usage_events_tenant_ts", "tenant_id", "timestamp"),
        Index("ix_usage_events_asset_ts", "asset_id", "timestamp"),
        Index("ix_usage_events_tenant_key_fp", "tenant_id", "api_key_fingerprint"),
        Index("ix_usage_events_tenant_call_id", "tenant_id", "call_id"),
        Index(
            "ix_usage_events_tenant_user_hash",
            "tenant_id",
            "user_id_hash",
            postgresql_where=text("user_id_hash IS NOT NULL"),
        ),
        Index(
            "ix_usage_events_tenant_trace_id",
            "tenant_id",
            "trace_id",
            postgresql_where=text("trace_id IS NOT NULL"),
        ),
        Index("ix_usage_events_tenant_ingested", "tenant_id", "ingested_at"),
    )


class TenantApiKey(Base):
    """A tenant ingest key issued through the admin API.

    Hashed like the legacy key on ``tenants`` (db/api_keys.py): ``key_prefix``
    is the SHA-256 lookup prefix, ``key_hash`` the bcrypt hash. The plaintext
    is returned once, on create and on rotate. ``id`` is stable across
    rotations: a rotation moves the old hash to ``previous_key_*``, which
    keeps authenticating until ``previous_expires_at`` (the grace window).
    DELETE revokes (``revoked_at``); the row stays so audit rows still
    resolve. See collector/tenant_keys.py.
    """

    __tablename__ = "tenant_api_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(Text, nullable=False)
    key_prefix = Column(Text, nullable=False)
    key_hash = Column(Text, nullable=False)
    # Last four characters; NULL for a moved legacy key (never known here).
    key_hint = Column(Text)
    previous_key_prefix = Column(Text)
    previous_key_hash = Column(Text)
    previous_expires_at = Column(TIMESTAMP(timezone=True))
    # 'api' (issued here) or 'legacy' (moved from tenants.api_key_*).
    origin = Column(Text, nullable=False, default="api", server_default="api")
    # ingest:write | registry:read | registry:attest | policy:read | virtual-keys:resolve |
    # ingest:gateway-attested (collector/tenant_keys.py).
    # Keys from before migration 037 hold all three; a new row defaults to
    # ingest:write only.
    scopes = Column(
        ARRAY(Text),
        nullable=False,
        default=lambda: ["ingest:write"],
        # A plain literal (Postgres casts it to text[]), so SQLite test
        # schemas can be built from the models too.
        server_default="{ingest:write}",
    )
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    rotated_at = Column(TIMESTAMP(timezone=True))
    expires_at = Column(TIMESTAMP(timezone=True))
    revoked_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        Index("ux_tenant_api_keys_prefix", "key_prefix", unique=True),
        Index(
            "ux_tenant_api_keys_previous_prefix",
            "previous_key_prefix",
            unique=True,
            postgresql_where=text("previous_key_prefix IS NOT NULL"),
        ),
        # One live key per name; a revoked name can be reused.
        Index(
            "ux_tenant_api_keys_tenant_name",
            "tenant_id",
            "name",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index("ix_tenant_api_keys_tenant", "tenant_id", "created_at"),
    )


class OperatorToken(Base):
    """A named operator token for /api/v1/operator and the operator-only
    admin routes (#341). Not tied to a tenant: it acts across tenants like
    ``PS_ADMIN_TOKEN``, but with a name, explicit scopes
    (collector/operator_auth.py OPERATOR_SCOPES), an optional expiry and
    revocation, so every action is attributed to it in the audit trail.
    Hashed like the ingest keys and shown once. Names are never reused
    (unique even after revocation), so an audit row's actor id names one
    token for good. Not a tenant table: no row-level security policy.
    """

    __tablename__ = "operator_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    name = Column(Text, nullable=False)
    scopes = Column(ARRAY(Text), nullable=False)
    token_prefix = Column(Text, nullable=False)
    token_hash = Column(Text, nullable=False)
    token_hint = Column(Text, nullable=False)
    # Who issued it: "operator" (PS_ADMIN_TOKEN, break-glass) or
    # "operator_token:<name>". Never a secret.
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    rotated_at = Column(TIMESTAMP(timezone=True))
    expires_at = Column(TIMESTAMP(timezone=True))
    revoked_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        Index("ux_operator_tokens_prefix", "token_prefix", unique=True),
        Index("ux_operator_tokens_name", "name", unique=True),
    )


class AdminToken(Base):
    """A tenant-scoped automation token for /api/v1/admin (Terraform, CI).

    Carries explicit scopes (collector/admin_auth.py ADMIN_SCOPES) instead
    of the full access a tenant ingest key has. Hashed like the ingest keys
    and shown once. ``expires_at`` and ``revoked_at`` end it; DELETE
    revokes and keeps the row.
    """

    __tablename__ = "admin_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(Text, nullable=False)
    scopes = Column(ARRAY(Text), nullable=False)
    token_prefix = Column(Text, nullable=False)
    token_hash = Column(Text, nullable=False)
    token_hint = Column(Text, nullable=False)
    # Who issued it: "operator", or the SHA-256 prefix of the tenant key /
    # admin token that called the API. Never a secret.
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    expires_at = Column(TIMESTAMP(timezone=True))
    revoked_at = Column(TIMESTAMP(timezone=True))
    # Issued for a principal (#338): the token then reaches at most what the
    # principal's tenant-wide roles grant now (collector/rbac.py). NULL for
    # automation tokens that belong to no one (every token before 039).
    principal_id = Column(
        UUID(as_uuid=True), ForeignKey("principals.id", ondelete="SET NULL")
    )

    __table_args__ = (
        Index("ux_admin_tokens_prefix", "token_prefix", unique=True),
        Index(
            "ux_admin_tokens_tenant_name",
            "tenant_id",
            "name",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index("ix_admin_tokens_tenant", "tenant_id", "created_at"),
    )


class Principal(Base):
    """A person or service account in a tenant (#338, RBAC).

    Roles come from ``memberships``; admin tokens and partner credentials
    issued for a principal inherit them (collector/rbac.py). ``disabled_at``
    suspends every credential issued for it without revoking them.
    """

    __tablename__ = "principals"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    kind = Column(Text, nullable=False)  # user | service_account
    # The identity provider's subject (OIDC sub, SCIM id); unique per tenant.
    external_id = Column(Text)
    email = Column(Text)
    display_name = Column(Text)
    # SCIM userName (#339); unique per tenant, compared case-insensitively.
    user_name = Column(Text)
    # 'admin' (admin API) or 'scim' (SCIM POST /Users, #396): SCIM only
    # re-identifies, re-enables or deletes principals it provisioned.
    provisioned_by = Column(Text, nullable=False, default="admin", server_default="admin")
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))
    disabled_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "kind IN ('user', 'service_account')", name="ck_principals_kind"
        ),
        CheckConstraint(
            "provisioned_by IN ('admin', 'scim')", name="ck_principals_provisioned_by"
        ),
        Index(
            "ux_principals_tenant_external_id",
            "tenant_id",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
        ),
        Index(
            "ux_principals_tenant_user_name",
            "tenant_id",
            text("lower(user_name)"),
            unique=True,
            postgresql_where=text("user_name IS NOT NULL"),
        ),
        Index("ix_principals_tenant", "tenant_id", "created_at"),
    )


class Team(Base):
    """A group of principals in a tenant (#338)."""

    __tablename__ = "teams"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(Text, nullable=False)
    description = Column(Text)
    # SCIM Group externalId (#339): the identity provider's id for the group.
    external_id = Column(Text)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_teams_tenant_name"),
    )


class Project(Base):
    """A project owned by a team (#338).

    ``payload_logging`` is the project's own payload logging setting
    (#352; collector.payload_policy), which replaces the tenant's for the
    project's calls; NULL inherits the tenant's. Set only through
    ``PUT /api/v1/admin/projects/{id}/payload-logging`` (full logging needs
    an owner, every change is audited).
    """

    __tablename__ = "projects"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    name = Column(Text, nullable=False)
    description = Column(Text)
    payload_logging = Column(JSONB)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_projects_tenant_name"),
        Index("ix_projects_team", "team_id"),
    )


class Membership(Base):
    """A principal's built-in role (collector/rbac.py ROLES) in the tenant
    (``team_id`` NULL), a team, or a project of that team (#338).

    One role per principal per place. Only tenant-wide memberships grant
    scopes on the tenant-wide APIs today; team and project memberships are
    recorded for team-scoped resources.
    """

    __tablename__ = "memberships"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    principal_id = Column(
        UUID(as_uuid=True), ForeignKey("principals.id", ondelete="CASCADE"), nullable=False
    )
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"))
    project_id = Column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE")
    )
    role = Column(Text, nullable=False)
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "project_id IS NULL OR team_id IS NOT NULL",
            name="ck_memberships_project_needs_team",
        ),
        Index(
            "ux_memberships_tenant_wide",
            "principal_id",
            unique=True,
            postgresql_where=text("team_id IS NULL"),
        ),
        Index(
            "ux_memberships_team",
            "principal_id",
            "team_id",
            unique=True,
            postgresql_where=text("team_id IS NOT NULL AND project_id IS NULL"),
        ),
        Index(
            "ux_memberships_project",
            "principal_id",
            "project_id",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index("ix_memberships_tenant", "tenant_id"),
        Index("ix_memberships_team", "team_id"),
    )


class Policy(Base):
    """A governance policy bound to the tenant, a team or a project (#340).

    Its content lives in immutable ``policy_versions`` rows; ``active_version``
    names the one in force (NULL: none, the policy is inactive). At most one
    live policy per binding: one tenant-wide, one per team, one per project.
    collector/policy_doc.py documents the ps-policy.v1 document and how the
    effective policy is compiled (project > team > tenant, per section).

    Deleting a policy sets ``deleted_at`` (#383): the row and its versions
    stay, so policy history survives until tenant erasure (a trigger refuses
    any other DELETE). A deleted policy is out of listings and the bundle,
    and frees its name and binding. Deleting its team or project later sets
    the reference to NULL.
    """

    __tablename__ = "policies"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(Text, nullable=False)
    description = Column(Text)
    # 'tenant', 'team' or 'project'.
    scope = Column(Text, nullable=False)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id", ondelete="SET NULL"))
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    active_version = Column(Integer)
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))
    deleted_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "(scope = 'tenant' AND team_id IS NULL AND project_id IS NULL) OR "
            "(scope = 'team' AND team_id IS NOT NULL AND project_id IS NULL) OR "
            "(scope = 'project' AND project_id IS NOT NULL AND team_id IS NULL) OR "
            "(deleted_at IS NOT NULL AND team_id IS NULL AND project_id IS NULL)",
            name="ck_policies_scope_binding",
        ),
        Index(
            "ux_policies_tenant_name",
            "tenant_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ux_policies_tenant_wide",
            "tenant_id",
            unique=True,
            postgresql_where=text("scope = 'tenant' AND deleted_at IS NULL"),
        ),
        Index(
            "ux_policies_team",
            "team_id",
            unique=True,
            postgresql_where=text("team_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "ux_policies_project",
            "project_id",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )


class PolicyVersion(Base):
    """One immutable version of a policy's ps-policy.v1 document (#340).

    Rows are never updated (a trigger refuses UPDATE); a change is a new
    version. ``sha256`` is the digest of the canonical JSON document. Rows
    are only deleted by tenant erasure (#383; a trigger refuses any other
    DELETE), also when their policy is deleted.
    """

    __tablename__ = "policy_versions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    policy_id = Column(
        UUID(as_uuid=True), ForeignKey("policies.id", ondelete="CASCADE"), nullable=False
    )
    version = Column(Integer, nullable=False)
    document = Column(JSONB, nullable=False)
    sha256 = Column(Text, nullable=False)
    comment = Column(Text)
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("policy_id", "version", name="uq_policy_versions_policy_version"),
        Index("ix_policy_versions_tenant", "tenant_id"),
    )


class TenantOidcConfig(Base):
    """A tenant's OpenID Connect identity provider for admin API login
    (#339, collector/sso.py). One per tenant.

    ``client_secret_ciphertext`` is sealed with the PS_WEBHOOK_SECRET_KEYS
    keyring (bound to the tenant and row id); NULL for a public client
    (PKCE only).
    """

    __tablename__ = "tenant_oidc_configs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    issuer = Column(Text, nullable=False)
    client_id = Column(Text, nullable=False)
    client_secret_ciphertext = Column(Text)
    redirect_uri = Column(Text, nullable=False)
    # Expected ``aud``; NULL means the client id.
    audience = Column(Text)
    algorithms = Column(ARRAY(Text), nullable=False)
    # ID token claim matched against principals.external_id.
    subject_claim = Column(Text, nullable=False, default="sub")
    session_ttl_seconds = Column(Integer, nullable=False, default=3600)
    enabled = Column(Boolean, nullable=False, default=True)
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        Index("ux_tenant_oidc_configs_tenant", "tenant_id", unique=True),
    )


class OidcLoginState(Base):
    """One pending admin API login (#339): the ``state`` (by SHA-256), the
    browser binding cookie (by SHA-256), the ``nonce`` and the PKCE
    ``code_verifier``. Single use; expires after a few minutes."""

    __tablename__ = "oidc_login_states"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    state_hash = Column(Text, nullable=False)
    browser_hash = Column(Text, nullable=False)
    nonce = Column(Text, nullable=False)
    code_verifier = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)

    __table_args__ = (
        Index("ux_oidc_login_states_state", "state_hash", unique=True),
        Index("ix_oidc_login_states_tenant", "tenant_id", "expires_at"),
    )


class CredentialCreator(Base):
    """Who issued a tenant ingest key or partner credential (#396).

    ``created_by`` takes the values of ``AdminToken.created_by``
    (``operator``, ``token:<lookup prefix>``, ``key:<lookup prefix>``), so
    disabling a principal can revoke what its tokens created
    (collector/idp_sync.py). Kept beside the credential tables rather than
    as a column on them, so reading a credential never depends on this
    table. Credentials issued before migration 057 have no row.
    """

    __tablename__ = "credential_creators"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    # 'tenant_api_key' | 'partner_credential'
    credential_type = Column(Text, nullable=False)
    credential_id = Column(UUID(as_uuid=True), nullable=False)
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint(
            "credential_type IN ('tenant_api_key', 'partner_credential')",
            name="ck_credential_creators_type",
        ),
        Index(
            "ux_credential_creators_credential",
            "credential_type",
            "credential_id",
            unique=True,
        ),
        Index("ix_credential_creators_tenant_created_by", "tenant_id", "created_by"),
    )


class ScimToken(Base):
    """A per-tenant SCIM 2.0 bearer token (#339, collector/scim.py).

    Reaches /scim/v2 only, with its scopes (``scim:users``,
    ``scim:groups``). Hashed like admin tokens and shown once.
    """

    __tablename__ = "scim_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(Text, nullable=False)
    scopes = Column(ARRAY(Text), nullable=False)
    token_prefix = Column(Text, nullable=False)
    token_hash = Column(Text, nullable=False)
    token_hint = Column(Text, nullable=False)
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    expires_at = Column(TIMESTAMP(timezone=True))
    revoked_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        Index("ux_scim_tokens_prefix", "token_prefix", unique=True),
        Index(
            "ux_scim_tokens_tenant_name",
            "tenant_id",
            "name",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )


class IdpGroupRole(Base):
    """Roles that come with an identity provider group (#339): a SCIM Group
    is a team; its members get a team membership with ``member_role`` and,
    with ``tenant_role`` set, that tenant-wide role (collector/scim.py).
    Never ``owner``."""

    __tablename__ = "idp_group_roles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    team_id = Column(
        UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    member_role = Column(Text, nullable=False, default="viewer")
    tenant_role = Column(Text)
    created_by = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "member_role <> 'owner' AND (tenant_role IS NULL OR tenant_role <> 'owner')",
            name="ck_idp_group_roles_not_owner",
        ),
        Index("ux_idp_group_roles_team", "team_id", unique=True),
        Index("ix_idp_group_roles_tenant", "tenant_id"),
    )


class ProviderCredential(Base):
    """A tenant's provider admin key for the org usage pull (#93).

    `secret_ciphertext` is the key, sealed one of two ways (bound to the
    tenant, provider and row id either way):

      - envelope (#342): ``"e1." + base64url(nonce || AES-256-GCM)`` under
        the row's own data key; `wrapped_dek` is that data key wrapped by a
        credential vault KEK (collector.kms) and `kek_ref` names the KEK;
      - legacy: the PS_WEBHOOK_SECRET_KEYS keyring ("v2.<kid>.<data>"),
        with `wrapped_dek` and `kek_ref` NULL, until migrated.

    The key is write-only: the API returns `key_hint` (last four
    characters), the key id or KEK reference and timestamps, never the key.
    One row per tenant and provider. See collector/provider_credentials.py.
    """

    __tablename__ = "provider_credentials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    provider = Column(Text, nullable=False)  # openai | anthropic
    secret_ciphertext = Column(Text, nullable=False)
    wrapped_dek = Column(Text)  # NULL: legacy keyring token
    kek_ref = Column(Text)
    key_hint = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    rotated_at = Column(TIMESTAMP(timezone=True))
    rewrapped_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("tenant_id", "provider", name="uq_provider_credentials_tenant_provider"),
        CheckConstraint(
            "(wrapped_dek IS NULL) = (kek_ref IS NULL)",
            name="ck_provider_credentials_envelope",
        ),
    )


class ProviderKeyFingerprint(Base):
    """Links a provider-reported API key id to the SDK's api_key_fingerprint.

    Provider usage APIs report key ids (OpenAI ``key_...``, Anthropic
    ``apikey_...``) and never the key or a hash of it, so the collector
    cannot compute the fingerprint itself; the tenant registers the pair.
    """

    __tablename__ = "provider_key_fingerprints"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    provider = Column(Text, nullable=False)
    api_key_id = Column(Text, nullable=False)
    api_key_fingerprint = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "provider", "api_key_id", name="uq_provider_key_fingerprints_key"
        ),
        Index("ix_provider_key_fingerprints_tenant_fp", "tenant_id", "api_key_fingerprint"),
    )


class InferenceCredential(Base):
    """A tenant's stored inference API key (#342), for virtual keys (#343).

    Envelope encryption (collector/credential_vault.py, collector/kms.py):
    ``sealed_key`` is the key encrypted with AES-256-GCM under a random data
    key of its own, authenticated with the tenant, row id and provider;
    ``wrapped_dek`` is that data key wrapped by the key-encryption key named
    in ``kek_ref`` (``local:<kid>``, ``azure-keyvault:<alg>:<key id>``,
    ``aws-kms:<key ARN>``, ``gcp-kms:<key version>`` or
    ``vault-transit:<mount>/<key>:v<n>``).
    Rotating the KEK rewraps ``wrapped_dek`` only. The key is write-only:
    the API returns ``key_hint`` (last four characters) and
    ``key_fingerprint`` (sha256(key)[:16], the SDK's api_key_fingerprint),
    never the key, its ciphertext or the wrapped data key.
    """

    __tablename__ = "inference_credentials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    provider = Column(Text, nullable=False)
    label = Column(Text, nullable=False)
    sealed_key = Column(Text, nullable=False)
    wrapped_dek = Column(Text, nullable=False)
    kek_ref = Column(Text, nullable=False)
    key_hint = Column(Text, nullable=False)
    key_fingerprint = Column(Text, nullable=False)
    expires_at = Column(TIMESTAMP(timezone=True))
    disabled_at = Column(TIMESTAMP(timezone=True))
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))
    rotated_at = Column(TIMESTAMP(timezone=True))
    rewrapped_at = Column(TIMESTAMP(timezone=True))
    last_used_at = Column(TIMESTAMP(timezone=True))
    # credential.expiring webhooks: the smallest notice (days before expiry)
    # already sent, and the expires_at it was sent for. A new expires_at
    # (PATCH, rotate) starts the notices over.
    expiry_notice_days = Column(SmallInteger)
    expiry_notice_for = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "provider", "label", name="uq_inference_credentials_label"
        ),
        Index("ix_inference_credentials_kek_ref", "kek_ref"),
    )


class VirtualKey(Base):
    """A gateway virtual key (``ps-vk-...``, #343).

    A caller holding only the virtual key gets model calls through the
    gateway: the gateway resolves it with the collector
    (POST /api/v1/virtual-keys/resolve, collector/virtual_keys.py) and sends
    the provider a key from the virtual key's credential pool
    (``virtual_key_credentials`` -> ``inference_credentials``), in memory
    only. The key is bound to a team, project and/or principal (person or
    service account), so the gateway stamps them on telemetry instead of the
    caller-declared X-PS-Team / X-PS-Project, and may restrict the models it
    can call (``allowed_models``, glob patterns; NULL = any).

    Stored as ``key_hash`` (SHA-256 of the key: it is 256 random bits, so a
    fast hash is enough and resolution needs no bcrypt) and ``key_hint``
    (last four characters). The key is shown once, at creation. Revocable
    (``revoked_at``) and expiring (``expires_at``); a key bound to a
    disabled principal does not resolve. ``created_by`` takes the values of
    ``AdminToken.created_by`` so disabling a principal revokes the keys its
    tokens created (collector/idp_sync.py).

    ``rate_limits`` (``{rpm?, tpm?, tpd?, concurrency?}``) and ``budget`` (a
    budget.v1 entry without id/scope/subject) are the key's own limits,
    enforced by the gateway on the key id (migration 061); NULL = none.

    ``tags`` are cost tags pinned on the key: the gateway stamps them on
    every call made with it, over the caller's X-PS-Tags (which are merged
    in for other keys, or dropped when ``allow_caller_tags`` is false;
    migration 080).

    ``storage_buckets`` pins the bucket a ``key``-scoped key's Bedrock and
    Vertex AI uploads and batches write to, per provider (migration 084).
    """

    __tablename__ = "virtual_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(Text, nullable=False)
    key_hash = Column(Text, nullable=False)
    key_hint = Column(Text, nullable=False)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"))
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"))
    principal_id = Column(
        UUID(as_uuid=True), ForeignKey("principals.id", ondelete="SET NULL")
    )
    allowed_models = Column(ARRAY(Text))
    # round_robin | least_recently_limited (collector/virtual_keys.py)
    strategy = Column(Text, nullable=False, default="round_robin", server_default="round_robin")
    rate_limits = Column(JSONB)
    budget = Column(JSONB)
    # key | pool: which provider objects (files, batches, ...) the key may
    # reach through the gateway (migration 081, collector/virtual_keys.py).
    object_scope = Column(Text, nullable=False, default="key", server_default="key")
    # Cost tags pinned on the key ({key: value}, at most 20; NULL = none)
    # and whether the caller's own X-PS-Tags are merged under them
    # (migration 080, #347).
    tags = Column(JSONB)
    allow_caller_tags = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    # The storage bucket per provider ({"bedrock": ..., "vertex-ai": ...})
    # a key-scoped key's uploads and batches must use; NULL = not pinned
    # (migration 084, collector/virtual_keys.py).
    storage_buckets = Column(JSONB)
    created_by = Column(Text)
    expires_at = Column(TIMESTAMP(timezone=True))
    revoked_at = Column(TIMESTAMP(timezone=True))
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))
    last_resolved_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_virtual_keys_tenant_name"),
        UniqueConstraint("key_hash", name="uq_virtual_keys_key_hash"),
        CheckConstraint(
            "strategy IN ('round_robin', 'least_recently_limited')",
            name="ck_virtual_keys_strategy",
        ),
        CheckConstraint(
            "object_scope IN ('key', 'pool')", name="ck_virtual_keys_object_scope"
        ),
        Index("ix_virtual_keys_team", "team_id"),
        Index("ix_virtual_keys_project", "project_id"),
        Index("ix_virtual_keys_principal", "principal_id"),
    )


class VirtualKeyCredential(Base):
    """One inference credential in a virtual key's pool (#343), in order
    (``position``). Deleting the credential or the virtual key removes the
    row."""

    __tablename__ = "virtual_key_credentials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    virtual_key_id = Column(
        UUID(as_uuid=True), ForeignKey("virtual_keys.id", ondelete="CASCADE"), nullable=False
    )
    credential_id = Column(
        UUID(as_uuid=True),
        ForeignKey("inference_credentials.id", ondelete="CASCADE"),
        nullable=False,
    )
    position = Column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint(
            "virtual_key_id", "credential_id", name="uq_virtual_key_credentials_pair"
        ),
        Index("ix_virtual_key_credentials_credential", "credential_id"),
    )


class VirtualKeyObject(Base):
    """The virtual key that created a provider object through the gateway
    (#343, migration 081): a file, batch, stored response, fine-tuning job,
    vector store, ... by the id the gateway returned to the caller.

    The gateway records the owner when a create succeeds (and for objects a
    provider makes for an owned one: a batch's output file, a fine-tuning
    job's result files and model) and lets a key reach only the objects it
    owns, unless the key's ``object_scope`` is ``pool``. One owner per
    (tenant, object id), first writer wins; an admin can reassign, one
    object or all of a key's at once. Ids only: never object content, names
    or metadata. Deleting the key keeps its rows (migration 083: no foreign
    key to ``virtual_keys``), so no other ``key``-scoped key can reach or
    claim its objects until an admin moves them; they go with the tenant's
    erasure or, when the tenant opts in, with the object retention purge
    (collector.retention).
    """

    __tablename__ = "virtual_key_objects"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    # The owning key's id; no foreign key (083): the row outlives the key.
    virtual_key_id = Column(UUID(as_uuid=True), nullable=False)
    object_id = Column(Text, nullable=False)
    # file | batch | response | fine_tuning.job | vector_store | ... (informational)
    object_type = Column(Text, nullable=False)
    provider = Column(Text)
    # The pool credential that created it (informational; NULL when unknown).
    credential_id = Column(UUID(as_uuid=True))
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("tenant_id", "object_id", name="uq_virtual_key_objects_object"),
        Index("ix_virtual_key_objects_key", "virtual_key_id", "created_at"),
        Index("ix_virtual_key_objects_tenant_created", "tenant_id", "created_at"),
    )


class McpToolUsage(Base):
    """Observed MCP tool calls, aggregated (#63, Phase 0: observe only).

    One row per (tenant, source, server, tool, calling service, environment,
    user hash, user group) with call, error and blocked counts and
    first/last seen. Names only: tool arguments, results, descriptions and
    server URLs are never stored. ``user_hash`` is a pseudonymous hex hash
    (the gateway's OIDC subject hash) and ``user_group`` the gateway policy
    group name; "" when not reported.

    ``server_name`` is the server's identity: the name it reports
    (``serverInfo.name``, SDK), the OTel ``server.address`` host (client
    spans) or the server's ``service.name`` (server spans); "unknown" when
    none is known. ``source`` is ``sdk``, ``otel``, ``gateway`` or ``scan``.
    ``calling_service`` and ``environment`` are "" when not reported, so the
    upsert key has no NULLs. Usage is kept apart from ``ai_assets`` (an MCP
    server is not an AI model), but each named server is also registered as
    an asset (vendor ``mcp``, model = ``server_name``) so it has an owner and
    a lifecycle (#77, collector/mcp_usage.py). Rows not seen within the
    tenant's retention period are purged (collector/retention.py).
    """

    __tablename__ = "mcp_tool_usage"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    source = Column(Text, nullable=False)
    server_name = Column(Text, nullable=False)
    tool_name = Column(Text, nullable=False)
    calling_service = Column(Text, nullable=False, default="", server_default="")
    environment = Column(Text, nullable=False, default="", server_default="")
    transport = Column(Text)
    call_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    error_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    # Calls a guardrail blocked (gateway); not counted as errors.
    blocked_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    user_hash = Column(Text, nullable=False, default="", server_default="")
    user_group = Column(Text, nullable=False, default="", server_default="")
    # HMAC of user_hash with the tenant's salt (collector/user_identity.py),
    # as ai_usage_events.user_id_hash, so erasure by the stored hash reaches
    # these rows (#353). Derived from user_hash, so not in the upsert key;
    # NULL when there is no user_hash (and on rows from before migration
    # 068 until erasure or a later call fills it).
    user_id_hash = Column(Text)
    # Sum over calls that reported a latency, and how many did (for a mean).
    latency_ms_total = Column(BigInteger, nullable=False, default=0, server_default="0")
    latency_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    first_seen = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    last_seen = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        # Upsert key.
        Index(
            "ux_mcp_tool_usage_key",
            "tenant_id", "source", "server_name", "tool_name", "calling_service",
            "environment", "user_hash", "user_group",
            unique=True,
        ),
        Index("ix_mcp_tool_usage_tenant_last_seen", "tenant_id", "last_seen"),
        Index(
            "ix_mcp_tool_usage_tenant_user_id_hash",
            "tenant_id",
            "user_id_hash",
            postgresql_where=text("user_id_hash IS NOT NULL"),
        ),
    )


class McpToolUsageDaily(Base):
    """MCP tool-call metering (#77): one row per (tenant, UTC day, source,
    server, tool) with counts, latency and bytes. Names and numbers only.
    ``bytes_count`` is how many calls reported bytes (the gateway does), so
    a mean can be taken. Rows older than the retention period are purged.
    """

    __tablename__ = "mcp_tool_usage_daily"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    day = Column(Date, nullable=False)
    source = Column(Text, nullable=False)
    server_name = Column(Text, nullable=False)
    tool_name = Column(Text, nullable=False)
    call_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    error_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    blocked_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    latency_ms_total = Column(BigInteger, nullable=False, default=0, server_default="0")
    latency_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    request_bytes = Column(BigInteger, nullable=False, default=0, server_default="0")
    response_bytes = Column(BigInteger, nullable=False, default=0, server_default="0")
    bytes_count = Column(BigInteger, nullable=False, default=0, server_default="0")

    __table_args__ = (
        Index(
            "ux_mcp_tool_usage_daily_key",
            "tenant_id", "day", "source", "server_name", "tool_name",
            unique=True,
        ),
        Index("ix_mcp_tool_usage_daily_tenant_day", "tenant_id", "day"),
    )


class CallFeedback(Base):
    """Explicit feedback on one LLM call (#43), for the routing learner.

    One row per (tenant, call_id): a later submission for the same call
    replaces the earlier one. Metadata only: a score in [0, 1], an optional
    reason from a fixed set of labels (collector/feedback.py), the caller's
    user id as a hex hash (never a raw identifier) and the source. Never
    free text. ``call_id`` is the id the SDK or gateway put on the call's
    usage event; the feedback is kept
    even when that event has not arrived (it may follow). Rows not updated
    within the tenant's retention period are purged with the events.
    """

    __tablename__ = "call_feedback"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    call_id = Column(Text, nullable=False)
    score = Column(Float, nullable=False)
    reason = Column(Text)
    user_id = Column(Text)
    source = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("tenant_id", "call_id", name="ux_call_feedback_call"),
        Index("ix_call_feedback_tenant_updated", "tenant_id", "updated_at"),
    )


class LearnerSnapshot(Base):
    """One versioned snapshot of a tenant's routing learner (#47, #48).

    Uploaded by the SDK's offline learner (``ps-learn``, recommend mode) to
    ``POST /ingest/learner-snapshots``. ``learner_version`` is derived from
    the content (SHA-256), so a snapshot is reproducible and checked on
    upload; one row per (tenant, learner_version). ``snapshot`` keeps the
    whole document: config, per-arm statistics over local prompt features
    (aggregates only, never prompt text or embeddings) and recommendations.
    See collector/learner.py.
    """

    __tablename__ = "learner_snapshots"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    learner_version = Column(Text, nullable=False)
    parent_version = Column(Text)
    mode = Column(Text, nullable=False)  # recommend
    algorithm = Column(Text, nullable=False)
    feature_schema = Column(Text)
    policy_version = Column(Text)
    data_fingerprint = Column(Text, nullable=False)
    training_rows = Column(Integer, nullable=False)
    scored_rows = Column(Integer, nullable=False)
    snapshot = Column(JSONB, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("tenant_id", "learner_version", name="ux_learner_snapshots_version"),
        Index("ix_learner_snapshots_tenant_created", "tenant_id", "created_at"),
    )


class LearnerRecommendation(Base):
    """A route change the learner proposes for one (use case, sensitivity),
    with its off-policy projection, and the human decision on it (#48).

    ``status``: pending -> accepted | rejected (by a person, with their name
    and an optional comment), or superseded when a newer snapshot proposes
    something for the same group before anyone decided. Accepting never
    changes routing: the reviewer edits the route policy. Realised savings
    after acceptance are computed on read from ``ai_usage_events``.
    """

    __tablename__ = "learner_recommendations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    snapshot_id = Column(
        UUID(as_uuid=True), ForeignKey("learner_snapshots.id"), nullable=False
    )
    learner_version = Column(Text, nullable=False)
    use_case = Column(Text)
    sensitivity_level = Column(Text, nullable=False)
    current_model = Column(Text, nullable=False)
    recommended_model = Column(Text, nullable=False)
    candidates = Column(JSONB, nullable=False)
    projection = Column(JSONB, nullable=False)
    status = Column(Text, nullable=False, default="pending", server_default="pending")
    reviewed_by = Column(Text)
    reviewed_at = Column(TIMESTAMP(timezone=True))
    review_comment = Column(Text)
    reviewer_actor_type = Column(Text)
    reviewer_partner_id = Column(
        UUID(as_uuid=True), ForeignKey("partner_credentials.id"), nullable=True
    )
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        Index("ix_learner_recommendations_tenant_status", "tenant_id", "status"),
        Index("ix_learner_recommendations_snapshot", "snapshot_id"),
    )


class SpendAlert(Base):
    """A spend anomaly (#30): one day's spend for a use case (or asset) far
    above its EWMA baseline. Written by ``python -m collector.spend_anomalies``.

    One row per (tenant, group_by, group_key, day), so re-running the job
    for a day changes nothing. ``group_key`` is the asset's use case name
    (``(none)`` when it has none), the asset id, the team id, the project
    id or, for ``user`` alerts, the user's salted hash
    (``ai_usage_events.user_id_hash``, never the id as sent), per
    ``group_by``. ``team_id`` / ``project_id`` (#347) are set for ``team``
    and ``project`` alerts (a project alert's team is the one its spend was
    attributed to that day) and ``team_id`` for ``user`` alerts (the team
    most of the user's spend that day was attributed to); no foreign keys,
    like the events. Erasing the user deletes their ``user`` alerts.
    Numbers only: no prompt content, no personal data beyond that hash. ``acknowledged_by``
    names the credential that acknowledged it (``partner:<id>``), never a
    person. Rows for days before the tenant's retention cutoff are purged
    with the events.
    """

    __tablename__ = "spend_alerts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    group_by = Column(Text, nullable=False)
    group_key = Column(Text, nullable=False)
    team_id = Column(UUID(as_uuid=True))
    project_id = Column(UUID(as_uuid=True))
    day = Column(Date, nullable=False)
    observed_cost = Column(Numeric(14, 6), nullable=False)
    baseline_cost = Column(Float, nullable=False)
    baseline_sigma = Column(Float, nullable=False)
    z_score = Column(Float, nullable=False)
    threshold_sigma = Column(Float, nullable=False)
    history_days = Column(Integer, nullable=False)
    severity = Column(Text, nullable=False)
    status = Column(Text, nullable=False, default="open", server_default="open")
    acknowledged_at = Column(TIMESTAMP(timezone=True))
    acknowledged_by = Column(Text)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "group_by", "group_key", "day", name="ux_spend_alerts_group_day"
        ),
        CheckConstraint("status IN ('open', 'acknowledged')", name="ck_spend_alerts_status"),
        Index("ix_spend_alerts_tenant_created", "tenant_id", "created_at"),
        Index("ix_spend_alerts_tenant_day", "tenant_id", "day"),
        Index(
            "ix_spend_alerts_tenant_team",
            "tenant_id",
            "team_id",
            postgresql_where=text("team_id IS NOT NULL"),
        ),
    )


class BudgetNotification(Base):
    """A budget notification the collector has sent (#347): a threshold
    crossing (``kind`` ``threshold``) or a monthly spend digest (``digest``),
    written by ``python -m collector.budget_alerts``.

    One row per (tenant, kind, dedupe key, period), so a re-run never sends
    the same notification twice. ``dedupe_key`` is the SHA-256 of what
    identifies the notification (the budget, its subject and threshold), so
    no subject value (a team name, a cost tag value) is stored here: the
    event itself went to the tenant's webhook outbox. Ids and times only.
    """

    __tablename__ = "budget_notifications"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    kind = Column(Text, nullable=False)
    dedupe_key = Column(Text, nullable=False)
    # The budget window (YYYY-MM-DD, YYYY-Www, YYYY-MM) or the digest month.
    period = Column(Text, nullable=False)
    event_id = Column(UUID(as_uuid=True), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "kind", "dedupe_key", "period", name="ux_budget_notifications_key"
        ),
        CheckConstraint("kind IN ('threshold', 'digest')", name="ck_budget_notifications_kind"),
        Index("ix_budget_notifications_tenant_created", "tenant_id", "created_at"),
    )


class CostAllocationRule(Base):
    """A shared-cost allocation rule of a tenant (#347; collector
    cost_allocation). Applied when showback and the FOCUS export are read,
    never at ingest: events and rollups keep the spend where it was
    attributed, and a rule moves the spend its ``source`` selects (a team, a
    project, the unallocated spend, a calling service or a cost tag) to its
    targets (teams or projects), by fixed percentages or in proportion to
    the targets' own cost, requests or tokens in the month.

    ``source`` is ``{"type": ..., "id"?, "key"?, "value"?}``; ``targets`` a
    list of ``{"id": <team or project id>, "percent"?: "<decimal>"}``.
    ``starts`` / ``ends`` are inclusive ``YYYY-MM`` months (NULL: open).
    Lower ``position`` is applied first; a usage row is moved by the first
    enabled rule whose source matches it, so it is never allocated twice.
    """

    __tablename__ = "cost_allocation_rules"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(Text, nullable=False)
    description = Column(Text)
    position = Column(Integer, nullable=False, default=0, server_default="0")
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    source = Column(JSONB, nullable=False)
    method = Column(Text, nullable=False)
    basis = Column(Text)
    target_type = Column(Text, nullable=False)
    targets = Column(JSONB, nullable=False, default=list, server_default="[]")
    starts = Column(Text)
    ends = Column(Text)
    created_by = Column(Text)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_cost_allocation_rules_tenant_name"),
        CheckConstraint(
            "method IN ('fixed', 'proportional')", name="ck_cost_allocation_rules_method"
        ),
        CheckConstraint(
            "basis IS NULL OR basis IN ('cost', 'requests', 'tokens')",
            name="ck_cost_allocation_rules_basis",
        ),
        CheckConstraint(
            "target_type IN ('team', 'project')", name="ck_cost_allocation_rules_target_type"
        ),
        Index("ix_cost_allocation_rules_tenant_position", "tenant_id", "position"),
    )


class CostReconciliation(Base):
    """A month's cost reconciliation for one provider and model (#348):
    the usage the SDK and gateway reported against the usage the provider's
    usage API reports, both valued at the same prices (``basis`` ``price``)
    or, without a price, in tokens (``tokens``). Written by
    ``collector.cost_reconciliation``; re-running a month replaces its rows.
    ``flagged`` when ``|variance_pct|`` is over ``threshold_pct``. Numbers
    only."""

    __tablename__ = "cost_reconciliations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    month = Column(Date, nullable=False)
    provider = Column(Text, nullable=False)
    model = Column(Text, nullable=False)
    estimated_tokens_in = Column(BigInteger, nullable=False, default=0, server_default="0")
    estimated_tokens_out = Column(BigInteger, nullable=False, default=0, server_default="0")
    # Sum of the reported (negotiated or list) cost; NULL when none reported one.
    estimated_cost = Column(Numeric(20, 6))
    provider_tokens_in = Column(BigInteger, nullable=False, default=0, server_default="0")
    provider_tokens_out = Column(BigInteger, nullable=False, default=0, server_default="0")
    basis = Column(Text, nullable=False)
    estimated_value = Column(Numeric(20, 6), nullable=False)
    provider_value = Column(Numeric(20, 6), nullable=False)
    # (estimated - provider) / provider * 100; NULL when the provider side is 0.
    variance_pct = Column(Float)
    threshold_pct = Column(Float, nullable=False)
    flagged = Column(Boolean, nullable=False, default=False, server_default="false")
    # When the row last became flagged (063); the cost.reconciliation_gap
    # webhook event is keyed on it. NULL while not flagged.
    flagged_at = Column(TIMESTAMP(timezone=True))
    # A person (through an admin token or partner credential) saw the gap.
    # Kept across re-runs while the row stays flagged. acknowledged_by names
    # the credential (partner:<id>, admin_token:<id>), never a person.
    acknowledged_at = Column(TIMESTAMP(timezone=True))
    acknowledged_by = Column(Text)
    # Invoice side (076): what the provider's cost report bills for the
    # model that month (USD), NULL when the provider's cost report was not
    # pulled; invoice_variance_pct = (estimated_cost - invoiced_cost) /
    # invoiced_cost * 100 (NULL when nothing was invoiced). invoice_flagged
    # when that gap is over the threshold; ``flagged`` is either gap.
    invoiced_cost = Column(Numeric(20, 6))
    invoice_variance_pct = Column(Float)
    invoice_flagged = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "month", "provider", "model", name="ux_cost_reconciliations_key"
        ),
        CheckConstraint("basis IN ('price', 'tokens')", name="ck_cost_reconciliations_basis"),
        Index("ix_cost_reconciliations_tenant_month", "tenant_id", "month"),
    )



class ProviderCost(Base):
    """One day of a provider's cost report for one project or workspace and
    line item (#348): what OpenAI or Anthropic bills, pulled with the usage
    by ``collector.provider_costs``. ``amount`` is in ``currency`` units
    (Anthropic's cents already divided by 100). ``model`` is set on token
    line items only. Ids are derived from the tenant, provider, day, project
    and line item, so re-pulls replace the amount. Numbers only."""

    __tablename__ = "provider_costs"

    id = Column(UUID(as_uuid=True), primary_key=True)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    provider = Column(Text, nullable=False)
    day = Column(Date, nullable=False)
    project_id = Column(Text)
    line_item = Column(Text, nullable=False)
    model = Column(Text)
    cost_type = Column(Text, nullable=False)
    amount = Column(Numeric(20, 6), nullable=False)
    currency = Column(Text, nullable=False)
    pulled_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (Index("ix_provider_costs_tenant_day", "tenant_id", "day"),)

class GatewaySecurityEvent(Base):
    """A gateway security event (schema v1, docs/security-events.schema.json):
    a guardrail verdict, PII or injection detection, auth failure, policy
    denial, rate limit or payload rejection, ingested by
    ``collector.security_events`` (#353).

    Metadata only, as the gateway sends it: no prompt or response content,
    PII values, credentials or client IP addresses. ``user_hash`` is the
    gateway's pseudonymous OIDC subject hash (policy denials only);
    ``user_id_hash`` is that value hashed with the tenant's user id salt, as
    ``ai_usage_events.user_id_hash`` is, so erasure by the stored hash finds
    it (never returned by the API).
    ``attributes`` holds the event's other ``ps.*`` / ``gen_ai.*`` /
    ``http.*`` fields (scalars only). One row per (tenant, ``event_id``), so
    a resent event is stored once. Rows older than the tenant's retention
    period are purged.
    """

    __tablename__ = "gateway_security_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    event_id = Column(Text, nullable=False)
    occurred_at = Column(TIMESTAMP(timezone=True), nullable=False)
    received_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    name = Column(Text, nullable=False)
    kind = Column(Text)
    outcome = Column(Text)
    severity = Column(Text)
    action = Column(Text)
    signature = Column(Text)
    request_id = Column(Text)
    route = Column(Text)
    method = Column(Text)
    business_unit = Column(Text)
    environment = Column(Text)
    provider = Column(Text)
    model = Column(Text)
    status_code = Column(Integer)
    user_hash = Column(Text)
    user_id_hash = Column(Text)
    schema_version = Column(Text)
    attributes = Column(JSONB, nullable=False, default=dict)

    __table_args__ = (
        UniqueConstraint("tenant_id", "event_id", name="ux_gateway_security_events_event"),
        Index("ix_gateway_security_events_tenant_occurred", "tenant_id", "occurred_at"),
        Index("ix_gateway_security_events_tenant_received", "tenant_id", "received_at", "id"),
        Index(
            "ix_gateway_security_events_tenant_user",
            "tenant_id",
            "user_id_hash",
            postgresql_where=text("user_id_hash IS NOT NULL"),
        ),
    )


class CallPayload(Base):
    """A logged request/response payload of one model call (#352), written
    by ``collector.payload_logging`` when the tenant turned payload logging
    on (off by default).

    ``mode`` is the tenant's mode when the payload was written:
    ``metadata`` (sizes, route and status only; ``ciphertext`` NULL),
    ``redacted`` (PII spans replaced with category placeholders before
    encryption) or ``full``. ``ciphertext`` is the JSON ``{"request": ...,
    "response": ...}`` sealed with AES-256-GCM under a key derived per
    tenant (collector.secret_keyring, bound to tenant and call id);
    ``storage`` names where it lives: ``database`` (in ``ciphertext``) or
    an object store (``s3``, ``gcs``, ``azure-blob``; collector.
    payload_storage), where ``object_key`` names the object in the
    deployment's bucket or container and ``ciphertext`` is NULL.
    ``key_id`` is the tenant's payload data key (``payload_data_keys.id``)
    for content sealed under one, or the ``PS_WEBHOOK_SECRET_KEYS`` key id
    for content sealed before data keys.
    ``redactions`` counts replaced spans per category, never values.
    ``user_id_hash`` is the end user's id hashed with the tenant's salt,
    as ``ai_usage_events.user_id_hash`` is, so erasure by user finds it.
    ``project_id`` is the call's project (one of the tenant's, as the
    gateway took it from the caller's virtual key) whose setting, or the
    tenant's, applied. ``refused_by`` (``guardrails``, ``budget`` or
    ``rate_limit``) marks a call the gateway refused before it ran: such a
    row is always ``metadata`` (no content, whatever the mode).
    One row per (tenant, ``call_id``). Purged after the tenant's payload
    retention (default 30 days) unless the tenant is on legal hold.
    """

    __tablename__ = "call_payloads"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    call_id = Column(Text, nullable=False)
    received_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    mode = Column(Text, nullable=False)
    route = Column(Text)
    status_code = Column(Integer)
    is_error = Column(Boolean, nullable=False, default=False)
    request_bytes = Column(Integer, nullable=False, default=0)
    response_bytes = Column(Integer, nullable=False, default=0)
    redactions = Column(JSONB, nullable=False, default=dict)
    storage = Column(Text, nullable=False, default="database")
    key_id = Column(Text)
    ciphertext = Column(Text)
    user_id_hash = Column(Text)
    object_key = Column(Text)
    project_id = Column(UUID(as_uuid=True))
    refused_by = Column(Text)

    __table_args__ = (
        UniqueConstraint("tenant_id", "call_id", name="ux_call_payloads_call"),
        CheckConstraint(
            "refused_by IS NULL OR (refused_by IN ('guardrails', 'budget', 'rate_limit') "
            "AND mode = 'metadata' AND ciphertext IS NULL AND object_key IS NULL)",
            name="ck_call_payloads_refused_metadata",
        ),
        Index("ix_call_payloads_tenant_received", "tenant_id", "received_at"),
        Index(
            "ix_call_payloads_tenant_user",
            "tenant_id",
            "user_id_hash",
            postgresql_where=text("user_id_hash IS NOT NULL"),
        ),
    )


class PayloadDataKey(Base):
    """A tenant's payload data key (#352): a random 256-bit AES key that
    seals the tenant's logged payloads (collector.payload_keys), stored
    only wrapped by the credential vault's key-encryption key
    (collector.kms, as ``inference_credentials.wrapped_dek`` is).

    ``kek_ref`` names the KEK that wrapped it; rotating the KEK rewraps
    ``wrapped_dek`` only (``python -m collector.payload_keys rewrap``).
    At most one key per tenant is active (``retired_at`` NULL) and seals
    new payloads; retired keys stay to open older payloads until those are
    purged. Erasing the tenant deletes its keys, so a payload object left
    behind in object storage can no longer be opened.
    """

    __tablename__ = "payload_data_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    wrapped_dek = Column(Text, nullable=False)
    kek_ref = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    rewrapped_at = Column(TIMESTAMP(timezone=True))
    retired_at = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        Index(
            "ux_payload_data_keys_active",
            "tenant_id",
            unique=True,
            postgresql_where=text("retired_at IS NULL"),
        ),
        Index("ix_payload_data_keys_kek_ref", "kek_ref"),
    )


class TraceSpan(Base):
    """One span of an agent trace (#385), stored by the OTLP trace receiver
    (``collector.otel_ingest`` / ``collector.traces``) and read through
    ``GET /partner/v1/traces``.

    Metadata only: ids, name, kind, status, timings and an allowlist of
    GenAI attributes (operation, provider, models, tool name, token counts).
    No prompt, completion, tool argument or result text, span events or
    status messages are ever stored. ``user_id_hash`` is the span's user id
    attribute hashed with the tenant's salt, as on ``ai_usage_events``;
    ``session_id`` is ``gen_ai.conversation.id``. Both are cleared by user
    erasure. One row per (tenant, trace, span), so a resent span is stored
    once. Rows older than the tenant's retention period are purged with its
    usage events.
    """

    __tablename__ = "trace_spans"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    trace_id = Column(Text, nullable=False)
    span_id = Column(Text, nullable=False)
    parent_span_id = Column(Text)
    name = Column(Text, nullable=False)
    kind = Column(Text)
    status = Column(Text, nullable=False)
    error_type = Column(Text)
    start_time = Column(TIMESTAMP(timezone=True), nullable=False)
    end_time = Column(TIMESTAMP(timezone=True))
    duration_ms = Column(Integer)
    received_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    service_name = Column(Text)
    environment = Column(Text)
    operation = Column(Text)
    provider = Column(Text)
    request_model = Column(Text)
    response_model = Column(Text)
    # The provider and model that answered (#390): ps.served.provider /
    # ps.served.model. They differ from provider after a fallback.
    served_provider = Column(Text)
    served_model = Column(Text)
    tool_name = Column(Text)
    tokens_in = Column(Integer)
    tokens_out = Column(Integer)
    session_id = Column(Text)
    user_id_hash = Column(Text)
    # Set while the span's trace has no GenAI span yet (collector.traces):
    # never returned by the API, deleted after this time unless the trace
    # gains one.
    pending_until = Column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("tenant_id", "trace_id", "span_id", name="ux_trace_spans_span"),
        Index("ix_trace_spans_tenant_start", "tenant_id", "start_time"),
        Index(
            "ix_trace_spans_tenant_user",
            "tenant_id",
            "user_id_hash",
            postgresql_where=text("user_id_hash IS NOT NULL"),
        ),
        Index(
            "ix_trace_spans_tenant_session",
            "tenant_id",
            "session_id",
            postgresql_where=text("session_id IS NOT NULL"),
        ),
        Index(
            "ix_trace_spans_pending",
            "tenant_id",
            "pending_until",
            postgresql_where=text("pending_until IS NOT NULL"),
        ),
    )


def _rollup_count(name: str) -> Column:
    return Column(name, BigInteger, nullable=False, default=0, server_default="0")


class _UsageRollupColumns:
    """Columns shared by the hourly and daily usage rollups (#346).

    One row per (tenant, bucket, asset, model, provider, API surface, user
    hash, team, project, calling service, cost tags, model family, cloud
    project, cloud account). The dimensions are null when the events did not
    report them.
    ``model`` is the served model, else the requested one; ``provider`` the
    served provider; ``user_id_hash`` the HMAC of the caller's user id
    (never the raw id). Sums of the events' columns, so a rollup is exactly
    the raw events it was computed from. Numbers and hashes only.
    """

    id = Column(BigInteger, Identity(), primary_key=True)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    # UTC start of the hour (hourly) or day (daily).
    bucket_start = Column(TIMESTAMP(timezone=True), nullable=False)
    # No foreign key: rollups outlive raw events, and an asset can be merged
    # into another (asset_merge repoints these too).
    asset_id = Column(UUID(as_uuid=True))
    model = Column(Text)
    provider = Column(Text)
    api_surface = Column(Text)
    user_id_hash = Column(Text)
    # Cost attribution (#347): the events' team, project and calling service,
    # and their tags restricted to the tenant's settings.cost_tag_keys (NULL
    # when none of those keys is set), so tag cardinality stays bounded.
    team_id = Column(UUID(as_uuid=True))
    project_id = Column(UUID(as_uuid=True))
    calling_service = Column(Text)
    tags = Column(JSONB(none_as_null=True))
    # Where the calls ran (#388): the events' model family, cloud project
    # and cloud account.
    model_family = Column(Text)
    cloud_project = Column(Text)
    cloud_account = Column(Text)
    requests = _rollup_count("requests")
    tokens_in = _rollup_count("tokens_in")
    tokens_out = _rollup_count("tokens_out")
    tokens_cached = _rollup_count("tokens_cached")
    tokens_cache_write = _rollup_count("tokens_cache_write")
    tokens_reasoning = _rollup_count("tokens_reasoning")
    # Sum of cost over the events that reported one (cost_requests).
    cost = Column(Numeric(20, 6), nullable=False, default=0, server_default="0")
    cost_requests = _rollup_count("cost_requests")
    cache_saved_cost = Column(Numeric(20, 6), nullable=False, default=0, server_default="0")
    cache_lookups = _rollup_count("cache_lookups")
    cache_hits = _rollup_count("cache_hits")
    # Events that reported per-attempt metadata, and those whose last
    # attempt failed (HTTP status >= 400): the error rate's two sides.
    attempts_reported = _rollup_count("attempts_reported")
    error_requests = _rollup_count("error_requests")


class UsageRollupHourly(_UsageRollupColumns, Base):
    """Hourly usage rollup (#346), kept PS_USAGE_ROLLUP_RETENTION_DAYS."""

    __tablename__ = "usage_rollup_hourly"
    __table_args__ = (Index("ix_usage_rollup_hourly_tenant_bucket", "tenant_id", "bucket_start"),)


class UsageRollupDaily(_UsageRollupColumns, Base):
    """Daily usage rollup (#346): the sum of the day's hourly rows."""

    __tablename__ = "usage_rollup_daily"
    __table_args__ = (Index("ix_usage_rollup_daily_tenant_bucket", "tenant_id", "bucket_start"),)


class UsageRollupState(Base):
    """Per-tenant progress of the usage rollup job (#346): ``watermark`` is
    the database time of its last run; the next run recomputes the buckets
    of events ingested since then (less an overlap)."""

    __tablename__ = "usage_rollup_state"

    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True)
    watermark = Column(TIMESTAMP(timezone=True))
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)


class DataFlow(Base):
    __tablename__ = "data_flows"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    asset_id = Column(UUID(as_uuid=True), ForeignKey("ai_assets.id"), nullable=False)
    source_system = Column(Text, nullable=False)
    destination_system = Column(Text, nullable=False)
    data_classification = Column(Text)
    direction = Column(Text, nullable=False)
    detected_pii_types = Column(JSONB)
    # Derived from telemetry (collector/data_flows.py). Hand-entered rows keep
    # event_count 0 and null first/last seen.
    event_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    first_seen = Column(TIMESTAMP(timezone=True))
    last_seen = Column(TIMESTAMP(timezone=True))

    asset = relationship("AIAsset", back_populates="data_flows")

    __table_args__ = (
        Index("ix_data_flows_tenant_asset", "tenant_id", "asset_id"),
        # Upsert key for derived flows.
        Index(
            "ux_data_flows_flow_key",
            "tenant_id", "asset_id", "source_system", "destination_system", "direction",
            unique=True,
        ),
    )


class RiskMapping(Base):
    __tablename__ = "risk_mappings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    asset_id = Column(UUID(as_uuid=True), ForeignKey("ai_assets.id"), nullable=False)
    risk_category = Column(Text, nullable=False)
    risk_level = Column(Text, nullable=False)
    framework = Column(Text)
    # Rule-based suggestions (collector/risk_suggestions.py, #97). Hand-entered
    # rows are source 'manual', status 'confirmed'. The engine writes source
    # 'rules', status 'suggested' and only ever changes or withdraws rows that
    # are still 'suggested'; a human review sets 'confirmed' or 'rejected'.
    status = Column(Text, nullable=False, default="confirmed", server_default="confirmed")
    source = Column(Text, nullable=False, default="manual", server_default="manual")
    rule_id = Column(Text)
    ruleset_version = Column(Text)
    framework_ref = Column(Text)
    confidence = Column(Text)
    # Which signals triggered the rule: [{signal, field, value, matched, role}].
    evidence = Column(JSONB)
    created_at = Column(TIMESTAMP(timezone=True), default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True), default=utcnow)
    reviewed_at = Column(TIMESTAMP(timezone=True))
    # Who reviewed (a person, e.g. an email) and the tenant key prefix used.
    reviewed_by = Column(Text)
    reviewed_key_prefix = Column(Text)
    # The reviewer's comment on the latest review. Every review is also kept
    # in risk_mapping_reviews (append-only history).
    review_comment = Column(Text)

    asset = relationship("AIAsset", back_populates="risk_mappings")

    __table_args__ = (
        Index("ix_risk_mappings_tenant_asset", "tenant_id", "asset_id"),
        Index("ix_risk_mappings_tenant_cat", "tenant_id", "risk_category"),
        Index("ix_risk_mappings_tenant_status", "tenant_id", "status"),
        # One row per rule per asset; the engine's upsert key.
        Index(
            "ux_risk_mappings_rule",
            "tenant_id", "asset_id", "rule_id",
            unique=True,
            postgresql_where=rule_id.isnot(None),
        ),
    )


# ──────────────────────────────────────────────────────────────────────
# Partner API — credentials and audit log
# ──────────────────────────────────────────────────────────────────────


class PartnerCredential(Base):
    """OAuth client + optional API key for EA partner integrations.

    One row per (tenant, partner). `client_secret_hash` and `api_key_hash`
    are bcrypt hashes — plaintext is shown only once on creation.
    """

    __tablename__ = "partner_credentials"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    partner_name = Column(Text, nullable=False)
    client_id = Column(Text, nullable=False, unique=True)
    client_secret_hash = Column(Text, nullable=False)
    api_key_hash = Column(Text)
    scopes = Column(ARRAY(Text), nullable=False, default=lambda: ["registry:read"])
    rate_limit = Column(Integer, default=1000)
    # Named tier from collector.partner_scopes.RATE_LIMIT_TIERS; NULL means
    # the custom `rate_limit` above applies (all Phase 1 credentials).
    rate_limit_tier = Column(Text)
    is_active = Column(Text, default="true")  # 'true' | 'false' — text for portability
    partner_metadata = Column(JSONB, default=dict)
    expires_at = Column(TIMESTAMP(timezone=True))
    created_at = Column(TIMESTAMP(timezone=True), default=utcnow)
    # Issued for a principal (#338): like AdminToken.principal_id.
    principal_id = Column(
        UUID(as_uuid=True), ForeignKey("principals.id", ondelete="SET NULL")
    )

    __table_args__ = (
        Index("ix_partner_credentials_tenant", "tenant_id"),
        Index("ix_partner_credentials_client_id", "client_id"),
        Index("ix_partner_credentials_name", "partner_name"),
    )


class PartnerAuditLog(Base):
    """Append-only log of every registry read.

    Covers both the Partner API (`partner_id` set) and the tenant registry
    `/api/v1/registry/*` (`partner_id` NULL, `api_key_prefix` set). Written
    by `collector.audit.record_read`. Used for compliance, debugging, and
    tenant-visible activity feeds.
    """

    __tablename__ = "partner_audit_log"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    # NULL for tenant registry reads (no partner involved).
    partner_id = Column(
        UUID(as_uuid=True),
        ForeignKey("partner_credentials.id", ondelete="CASCADE"),
        nullable=True,
    )
    # SHA-256 lookup prefix of the caller's API key, never the key itself.
    api_key_prefix = Column(Text)
    endpoint = Column(Text, nullable=False)
    method = Column(Text, nullable=False)
    status_code = Column(Integer, nullable=False)
    timestamp = Column(TIMESTAMP(timezone=True), default=utcnow)
    response_count = Column(Integer)
    # Asset ids in the path or returned by the read (capped).
    asset_ids = Column(ARRAY(UUID(as_uuid=True)))
    # Query parameters with secrets redacted and free-text search hashed.
    query_params = Column(JSONB)
    ip_address = Column(Text)
    user_agent = Column(Text)

    __table_args__ = (
        Index("ix_partner_audit_tenant_ts", "tenant_id", "timestamp"),
        Index("ix_partner_audit_partner_ts", "partner_id", "timestamp"),
        Index("ix_partner_audit_ts", "timestamp"),
    )


# ──────────────────────────────────────────────────────────────────────
# Data retention — purge and erasure audit trail (#85)
# ──────────────────────────────────────────────────────────────────────


class RetentionAuditLog(Base):
    """Append-only record of every retention purge, tenant erasure and
    retention-setting change.

    `tenant_id` deliberately has no foreign key: the row has to outlive the
    tenant it describes, so an erasure stays provable after the tenant is gone.
    `details` holds counts (or the new setting), never the deleted data.
    """

    __tablename__ = "retention_audit_log"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    action = Column(Text, nullable=False)  # 'purge' | 'erase' | 'set_retention'
    actor = Column(Text, nullable=False)
    cutoff = Column(TIMESTAMP(timezone=True))
    details = Column(JSONB, default=dict)  # row counts per table, or the new setting
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        Index("ix_retention_audit_tenant_ts", "tenant_id", "created_at"),
    )


class AuditEvent(Base):
    """Tamper-evident trail of admin and security-relevant actions.

    One hash chain per tenant (``seq`` 1, 2, ...; see db/audit_chain.py):
    credential and scope changes, webhook admin, operator actions,
    retention runs, registry lifecycle changes and admin auth failures.
    Written by ``collector.audit_trail.record`` in the same transaction as
    the change. Holds ids and counts only: never a secret, never personal
    data beyond ids (no emails, IP addresses or free text).

    ``tenant_id`` has no foreign key, like ``retention_audit_log``: the
    chain outlives a tenant erasure. Events with no tenant use
    ``SYSTEM_TENANT_ID`` (the nil UUID). Rows are append-only on Postgres
    (triggers reject UPDATE, and DELETE outside the audit purge).
    """

    __tablename__ = "audit_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    seq = Column(BigInteger, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    action = Column(Text, nullable=False)  # e.g. provider_credential.rotate
    outcome = Column(Text, nullable=False)  # success | failure
    actor_type = Column(Text, nullable=False)  # tenant_key | partner | operator | system
    # Key prefix, partner credential id or operator/job name; never a secret.
    actor_id = Column(Text)
    target_type = Column(Text)
    target_id = Column(Text)
    request_id = Column(Text)
    status_code = Column(Integer)
    details = Column(JSONB, nullable=False, default=dict)
    prev_hash = Column(Text, nullable=False)
    row_hash = Column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "seq", name="uq_audit_events_tenant_seq"),
        # Chains start at 1; verify_chain also flags rows below it (024).
        CheckConstraint("seq >= 1", name="ck_audit_events_seq_positive"),
        Index("ix_audit_events_tenant_ts", "tenant_id", "created_at"),
        Index("ix_audit_events_action_ts", "action", "created_at"),
    )


class TelemetryClientStats(Base):
    """Per-tenant, per-SDK-client delivery accounting (#87).

    One row per (tenant, client_id). client_id is the random id an SDK sends
    in batch metadata; batches without metadata (older SDKs, other callers)
    land on client_id "unidentified". Counters are cumulative:

      received_events / received_batches  stored by the collector
      sdk_enqueued_total, sdk_dropped     latest cumulative figures the SDK
                                          reported (only taken from a batch
                                          whose seq is newer than last_seq)
      collector_rejected                  events in batches the collector
                                          refused or failed to store, by
                                          reason (the SDK normally retries)
      ignored_fields                      unknown event fields the collector
                                          discarded, field name -> count
    """

    __tablename__ = "telemetry_client_stats"

    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True)
    client_id = Column(Text, primary_key=True)
    sdk = Column(Text)
    last_seq = Column(BigInteger, nullable=False, default=0)
    received_events = Column(BigInteger, nullable=False, default=0)
    received_batches = Column(BigInteger, nullable=False, default=0)
    sdk_enqueued_total = Column(BigInteger, nullable=False, default=0)
    sdk_dropped = Column(JSONB, nullable=False, default=dict)
    collector_rejected = Column(JSONB, nullable=False, default=dict)
    ignored_fields = Column(JSONB, nullable=False, default=dict)
    first_seen = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    last_seen = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)


# ──────────────────────────────────────────────────────────────────────
# Partner change webhooks (#103)
# ──────────────────────────────────────────────────────────────────────


class WebhookSubscription(Base):
    """A partner's HTTPS endpoint for asset change events.

    Created by a tenant admin for one of the tenant's partner credentials.
    `secret_ciphertext` is the signing secret encrypted with a key from
    PS_WEBHOOK_SECRET_KEYS or the legacy PS_WEBHOOK_SECRET_KEY (AES-GCM,
    bound to the row id; the token names its key id); the plaintext is
    returned once, on creation or rotation. After a rotation with a grace
    period, `previous_secret_ciphertext` holds the replaced secret, which
    also signs deliveries until `previous_secret_expires_at`. See
    collector/webhooks.py.
    """

    __tablename__ = "webhook_subscriptions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    partner_id = Column(
        UUID(as_uuid=True),
        ForeignKey("partner_credentials.id", ondelete="CASCADE"),
        nullable=False,
    )
    url = Column(Text, nullable=False)
    event_types = Column(ARRAY(Text), nullable=False)
    description = Column(Text)
    secret_ciphertext = Column(Text, nullable=False)
    previous_secret_ciphertext = Column(Text)
    previous_secret_expires_at = Column(TIMESTAMP(timezone=True))
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_webhook_subscriptions_tenant", "tenant_id"),
        Index("ix_webhook_subscriptions_partner", "partner_id"),
    )


class WebhookDelivery(Base):
    """One event for one subscription: the outbox row and its delivery state.

    status: pending (waiting for an attempt), succeeded, or dead (gave up;
    shown in the dead-letter view and can be redelivered). The payload is
    built when the event is enqueued and holds no owner email or content.
    """

    __tablename__ = "webhook_deliveries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    subscription_id = Column(
        UUID(as_uuid=True),
        ForeignKey("webhook_subscriptions.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_id = Column(UUID(as_uuid=True), nullable=False)
    event_type = Column(Text, nullable=False)
    asset_id = Column(UUID(as_uuid=True))
    payload = Column(JSONB, nullable=False)
    status = Column(Text, nullable=False, default="pending", server_default="pending")
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)
    last_attempt_at = Column(TIMESTAMP(timezone=True))
    last_status_code = Column(Integer)
    last_error = Column(Text)
    delivered_at = Column(TIMESTAMP(timezone=True))
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        Index("ix_webhook_deliveries_due", "status", "next_attempt_at"),
        Index("ix_webhook_deliveries_tenant_status", "tenant_id", "status", "created_at"),
        Index(
            "ux_webhook_deliveries_sub_event", "subscription_id", "event_id", unique=True
        ),
    )


# ──────────────────────────────────────────────────────────────────────
# Human attestation (#98)
# ──────────────────────────────────────────────────────────────────────


class AssetAttestation(Base):
    """Append-only history of human sign-offs on an asset field.

    One row per decision: who (`attested_by`, plus the authenticated caller),
    when, which field, the state chosen and a snapshot of the field's value
    at that moment. The current state of a field is its newest row. Rows are
    never updated or deleted (triggers reject UPDATE, and DELETE outside
    tenant erasure, on Postgres). Attestation never changes `AIAsset.confidence`.
    See collector/attestation.py.
    """

    __tablename__ = "asset_attestations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    asset_id = Column(UUID(as_uuid=True), ForeignKey("ai_assets.id"), nullable=False)
    field = Column(Text, nullable=False)  # e.g. 'asset', 'owner', 'data_classification'
    state = Column(Text, nullable=False)  # unreviewed | attested | disputed | retired
    value = Column(JSONB)  # the field's value when the decision was made
    comment = Column(Text)
    attested_by = Column(Text, nullable=False)  # the human, e.g. an email
    actor_type = Column(Text, nullable=False)  # 'tenant' | 'partner'
    partner_id = Column(UUID(as_uuid=True), ForeignKey("partner_credentials.id"), nullable=True)
    # SHA-256 lookup prefix of the tenant API key used, never the key itself.
    api_key_prefix = Column(Text)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        Index(
            "ix_asset_attestations_tenant_asset_field_ts",
            "tenant_id", "asset_id", "field", "created_at",
        ),
    )


ATTESTATION_IMMUTABLE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION asset_attestations_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'asset_attestations rows are immutable; insert a new row instead';
END;
$$ LANGUAGE plpgsql
"""
ATTESTATION_IMMUTABLE_TRIGGER_SQL = """
CREATE TRIGGER asset_attestations_no_update
BEFORE UPDATE ON asset_attestations
FOR EACH ROW EXECUTE FUNCTION asset_attestations_immutable()
"""
# DELETE is allowed only for tenant erasure, which sets this transaction-local
# setting to the tenant being erased (collector/retention.py). Any other
# DELETE would let history be rewritten (delete, then insert a new row).
ATTESTATION_ERASE_SETTING = "prompt_shields.erasing_tenant"
ATTESTATION_NO_DELETE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION asset_attestations_no_delete() RETURNS trigger AS $$
BEGIN
    IF current_setting('prompt_shields.erasing_tenant', true) = OLD.tenant_id::text THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'asset_attestations rows are append-only; only tenant erasure may delete them';
END;
$$ LANGUAGE plpgsql
"""
ATTESTATION_NO_DELETE_TRIGGER_SQL = """
CREATE TRIGGER asset_attestations_no_delete
BEFORE DELETE ON asset_attestations
FOR EACH ROW EXECUTE FUNCTION asset_attestations_no_delete()
"""

class RiskMappingReview(Base):
    """Append-only history of human reviews of a risk mapping (#98).

    One row per decision: who (`reviewed_by`, plus the authenticated tenant
    key, admin token or partner), when, the status chosen, the status it
    replaced, a comment and a snapshot of the mapping (category, level,
    framework, rule) at that moment. `risk_mappings` keeps the latest
    decision. Rows are never updated or deleted outside tenant erasure
    (triggers, as on asset_attestations). `risk_mapping_id` and `asset_id`
    have no foreign key on purpose: a duplicate-asset merge can drop a
    mapping or re-point it to another asset, and the history must outlive
    both. See collector/risk_reviews.py.
    """

    __tablename__ = "risk_mapping_reviews"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid7)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    risk_mapping_id = Column(UUID(as_uuid=True), nullable=False)
    asset_id = Column(UUID(as_uuid=True), nullable=False)  # at review time
    status = Column(Text, nullable=False)  # confirmed | rejected
    previous_status = Column(Text)  # suggested | confirmed | rejected
    comment = Column(Text)
    reviewed_by = Column(Text, nullable=False)  # the human, e.g. an email
    actor_type = Column(Text, nullable=False)  # 'tenant_key' | 'admin_token' | 'partner'
    partner_id = Column(UUID(as_uuid=True), ForeignKey("partner_credentials.id"), nullable=True)
    # SHA-256 lookup prefix of the tenant key / admin token, never the secret.
    api_key_prefix = Column(Text)
    # The mapping as reviewed: risk_category, risk_level, framework, rule_id,
    # ruleset_version, framework_ref.
    snapshot = Column(JSONB)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        Index(
            "ix_risk_mapping_reviews_tenant_mapping_ts",
            "tenant_id", "risk_mapping_id", "created_at",
        ),
    )


RISK_REVIEW_IMMUTABLE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION risk_mapping_reviews_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'risk_mapping_reviews rows are immutable; insert a new row instead';
END;
$$ LANGUAGE plpgsql
"""
RISK_REVIEW_IMMUTABLE_TRIGGER_SQL = """
CREATE TRIGGER risk_mapping_reviews_no_update
BEFORE UPDATE ON risk_mapping_reviews
FOR EACH ROW EXECUTE FUNCTION risk_mapping_reviews_immutable()
"""
# Same erasure exception as asset_attestations (ATTESTATION_ERASE_SETTING).
RISK_REVIEW_NO_DELETE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION risk_mapping_reviews_no_delete() RETURNS trigger AS $$
BEGIN
    IF current_setting('prompt_shields.erasing_tenant', true) = OLD.tenant_id::text THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'risk_mapping_reviews rows are append-only; only tenant erasure may delete them';
END;
$$ LANGUAGE plpgsql
"""
RISK_REVIEW_NO_DELETE_TRIGGER_SQL = """
CREATE TRIGGER risk_mapping_reviews_no_delete
BEFORE DELETE ON risk_mapping_reviews
FOR EACH ROW EXECUTE FUNCTION risk_mapping_reviews_no_delete()
"""

POLICY_VERSION_IMMUTABLE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION policy_versions_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'policy_versions rows are immutable; create a new version instead';
END;
$$ LANGUAGE plpgsql
"""
POLICY_VERSION_IMMUTABLE_TRIGGER_SQL = """
CREATE TRIGGER policy_versions_no_update
BEFORE UPDATE ON policy_versions
FOR EACH ROW EXECUTE FUNCTION policy_versions_immutable()
"""
# Migration 054 (#383): policies and their versions outlive a policy delete
# (soft delete) and go only with tenant erasure.
POLICY_NO_DELETE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION policies_no_delete() RETURNS trigger AS $$
BEGIN
    IF current_setting('prompt_shields.erasing_tenant', true) = OLD.tenant_id::text THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION USING MESSAGE = TG_TABLE_NAME
        || ' rows are kept until tenant erasure; delete a policy through the API (soft delete)';
END;
$$ LANGUAGE plpgsql
"""
POLICY_NO_DELETE_TRIGGER_SQL = """
CREATE TRIGGER policies_no_delete
BEFORE DELETE ON policies
FOR EACH ROW EXECUTE FUNCTION policies_no_delete()
"""
POLICY_VERSION_NO_DELETE_TRIGGER_SQL = """
CREATE TRIGGER policy_versions_no_delete
BEFORE DELETE ON policy_versions
FOR EACH ROW EXECUTE FUNCTION policies_no_delete()
"""

# Install the triggers when the schema is built with create_all too (tests).
for _table, _ddls in (
    (Policy.__table__, (POLICY_NO_DELETE_FUNCTION_SQL, POLICY_NO_DELETE_TRIGGER_SQL)),
    (
        PolicyVersion.__table__,
        (
            POLICY_VERSION_IMMUTABLE_FUNCTION_SQL,
            POLICY_VERSION_IMMUTABLE_TRIGGER_SQL,
            # policies is created first (foreign key), so the function exists.
            POLICY_VERSION_NO_DELETE_TRIGGER_SQL,
        ),
    ),
    (
        RiskMappingReview.__table__,
        (
            RISK_REVIEW_IMMUTABLE_FUNCTION_SQL,
            RISK_REVIEW_IMMUTABLE_TRIGGER_SQL,
            RISK_REVIEW_NO_DELETE_FUNCTION_SQL,
            RISK_REVIEW_NO_DELETE_TRIGGER_SQL,
        ),
    ),
    (
        AssetAttestation.__table__,
        (
            ATTESTATION_IMMUTABLE_FUNCTION_SQL,
            ATTESTATION_IMMUTABLE_TRIGGER_SQL,
            ATTESTATION_NO_DELETE_FUNCTION_SQL,
            ATTESTATION_NO_DELETE_TRIGGER_SQL,
        ),
    ),
    (AuditEvent.__table__, audit_chain.TRIGGER_DDL),
):
    for _ddl in _ddls:
        event.listen(_table, "after_create", DDL(_ddl).execute_if(dialect="postgresql"))

