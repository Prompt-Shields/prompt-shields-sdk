from pydantic import field_validator
from pydantic_settings import BaseSettings

# Partner webhooks (#103): a worker claims a delivery for this long, and a
# claim whose worker died is retried after it. One attempt's deadline
# (PS_WEBHOOK_TIMEOUT_SECONDS) must fit well inside it, with room for the
# attempts queued behind it in the same run, or nothing is ever sent.
WEBHOOK_CLAIM_LEASE_SECONDS = 300
WEBHOOK_MAX_TIMEOUT_SECONDS = 60
# Shortest in-process provider usage pull interval (one hour).
PROVIDER_USAGE_MIN_INTERVAL_SECONDS = 3600


def parse_source_thresholds(value: str) -> dict[str, tuple[int, int]]:
    """Parse "source=stale:retire,..." into {source: (stale, retire)}.

    Raises ValueError on a malformed entry, a stale threshold under 1 day or
    a retire threshold not above the stale one.
    """
    out: dict[str, tuple[int, int]] = {}
    for raw in value.split(","):
        entry = raw.strip()
        if not entry:
            continue
        source, sep, days = entry.partition("=")
        stale_s, sep2, retire_s = days.partition(":")
        source = source.strip()
        try:
            if not (sep and sep2 and source):
                raise ValueError
            stale, retire = int(stale_s), int(retire_s)
        except ValueError:
            raise ValueError(
                f"Bad lifecycle threshold {entry!r}; expected source=stale_days:retire_days"
            ) from None
        if stale < 1 or retire <= stale:
            raise ValueError(
                f"Bad lifecycle threshold {entry!r}: stale must be at least 1 "
                "and retire greater than stale"
            )
        out[source] = (stale, retire)
    return out


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://ps_user:ps_local_dev@localhost:5432/prompt_shields"
    # Per-tenant /ingest/events requests per minute; 0 or less disables it.
    rate_limit_per_minute: int = 100
    # Per-tenant /ingest/kong requests per minute, counted apart from the
    # limit above (Kong's http-log sends one request per call unless
    # batching is on); 0 or less disables it.
    kong_rate_limit_per_minute: int = 6000
    # Per-tenant /ingest/mcp requests per minute, counted apart from
    # /ingest/events so MCP telemetry cannot use up the LLM telemetry
    # budget (the SDK batches MCP events); 0 or less disables it.
    mcp_rate_limit_per_minute: int = 600
    # /ingest/feedback (#43): requests per minute per tenant, and per
    # user_id within the tenant (poisoning resistance: one user cannot
    # flood the routing learner). 0 or less disables either.
    feedback_rate_limit_per_minute: int = 600
    feedback_user_rate_limit_per_minute: int = 30
    # /ingest/security-events and /ingest/otel/v1/logs (gateway security
    # events, #353): requests per minute per tenant, counted apart from
    # /ingest/events; 0 or less disables it.
    security_events_rate_limit_per_minute: int = 600
    # Erasure by end user (#353, POST /api/v1/admin/users/erase and DELETE
    # /api/v1/admin/users/{hash}/data): requests per minute per tenant, both
    # routes together. Each request scans and updates several tables in
    # batches, so it is kept low; 0 or less disables it.
    user_erasure_rate_limit_per_minute: int = 30
    # Inference credential vault admin routes (#342,
    # /api/v1/admin/inference-credentials): requests per minute per tenant,
    # every route together; 0 or less disables it.
    inference_credential_rate_limit_per_minute: int = 120
    # Credential writes that call the KEK provider (#342): creating or
    # rotating an inference credential, and storing or rotating a provider
    # admin key (tenant admin and Partner API), per tenant, all together.
    # Each one wraps a data key with Azure Key Vault, AWS KMS, Cloud KMS or
    # Vault Transit, so this keeps one tenant from exhausting the KMS quota
    # or bill shared by all; 0 or less disables it.
    credential_kms_rate_limit_per_minute: int = 30
    # /ingest/otel/v1/traces (OTLP GenAI spans): requests per minute per
    # tenant, counted apart from /ingest/events; 0 or less disables it.
    otel_traces_rate_limit_per_minute: int = 600
    # /ingest/otel/v1/traces also keeps the spans of GenAI traces in
    # trace_spans (#385, GET /partner/v1/traces). False stores usage
    # events and MCP calls only, as before.
    trace_store_enabled: bool = True
    # Seconds a span of a trace with no GenAI span yet is held (pending,
    # not returned by the API) in case the trace's GenAI span arrives in a
    # later OTLP request (collector.traces); 0 drops such spans at once.
    trace_pending_seconds: int = 300
    # Tenant key auth (collector/auth_cache.py). Seconds a key that passed
    # bcrypt is remembered (by an HMAC of the key, never the key), so its
    # next requests skip bcrypt while the stored hash is unchanged; the key
    # row is still read on every request. 0 turns the cache off.
    ingest_key_cache_ttl_seconds: float = 30.0
    ingest_key_cache_max_entries: int = 10000
    # Failed tenant key / admin token authentications per client address per
    # minute before requests with an unknown or not-live key get 429 without
    # a bcrypt check (live keys are never held back). 0 turns it off.
    auth_failure_limit_per_minute: int = 60
    auth_failure_tracked_clients: int = 10000
    # Rows in partner_audit_log older than this are deleted by
    # `python -m collector.audit purge`.
    audit_retention_days: int = 365
    # Rows in audit_events (the hash-chained admin audit trail,
    # collector/audit_trail.py) older than this are removed by
    # `python -m collector.audit_trail purge`, leaving a checkpoint row so
    # the rest still verifies. 0 (the default) keeps them forever.
    audit_event_retention_days: int = 0
    # Asset lifecycle: days without telemetry before an asset is marked
    # stale (PS_ASSET_STALE_AFTER_DAYS) and then retired
    # (PS_ASSET_RETIRE_AFTER_DAYS). See collector/lifecycle.py.
    asset_stale_after_days: int = 30
    asset_retire_after_days: int = 90
    # Per discovery source thresholds, "source=stale:retire,..." (e.g.
    # "code_scan=60:120,sdk=7:30"), applied over the built-in per-source
    # defaults (lifecycle.DEFAULT_SOURCE_THRESHOLDS). Sources in neither use
    # the two settings above. PS_ASSET_LIFECYCLE_SOURCE_THRESHOLDS.
    asset_lifecycle_source_thresholds: str = ""
    # Data retention (#85). A tenant's settings["retention_days"] overrides the
    # default. Nothing is purged until an operator runs the purge (CLI or the
    # /api/v1/operator endpoints).
    retention_days_default: int = 365
    retention_batch_size: int = 5000
    # Logged request/response payloads (#352): days kept unless the tenant's
    # settings["payload_logging"]["retention_days"] says otherwise. Payload
    # logging itself is off until a tenant admin turns it on.
    payload_retention_days_default: int = 30
    # Where logged payload content goes (collector/payload_storage.py):
    # "database" (default; call_payloads.ciphertext), "s3", "gcs" or
    # "azure-blob" (opt-in, optional extras of the same names, workload
    # identity). PS_PAYLOAD_STORAGE_BUCKET is the bucket (S3, GCS) or the
    # container (Azure); objects go under PS_PAYLOAD_STORAGE_PREFIX.
    payload_storage_backend: str = "database"
    payload_storage_bucket: str = ""
    payload_storage_prefix: str = "payloads/"
    payload_storage_timeout_seconds: float = 10.0
    # S3: region, and an endpoint for an S3-compatible store (e.g. MinIO).
    payload_storage_s3_region: str = ""
    payload_storage_s3_endpoint_url: str = ""
    # Azure Blob Storage: https://<account>.blob.core.windows.net
    payload_storage_azure_account_url: str = ""
    # Seconds an unwrapped payload data key (collector/payload_keys.py) is
    # kept in memory, so the KEK provider is not called on every payload.
    # 0 unwraps on every use.
    payload_data_key_cache_seconds: int = 300
    # Operator token for /api/v1/operator/*. Empty disables those endpoints.
    admin_token: str = ""
    # Tenant admin routes (/api/v1/admin/*): refuse tenant ingest keys and
    # accept only scoped admin tokens (PS_ADMIN_REQUIRE_SCOPED_TOKENS). On by
    # default since roles shipped (#338); false restores ingest-key access to
    # every admin route but member management. See collector/admin_auth.py.
    admin_require_scoped_tokens: bool = True
    # Serve FastAPI's /docs, /redoc and /openapi.json
    # (PS_COLLECTOR_API_DOCS_ENABLED). Off by default: they are
    # unauthenticated and list every route, including operator routes.
    # docs/openapi.yaml is the published Partner API spec.
    collector_api_docs_enabled: bool = False
    # Row-level security (#83). The collector always sets the tenant context;
    # with this on it also refuses to start unless RLS is enforced on every
    # tenant table for its database role. See collector/rls.py.
    rls_required: bool = False

    # Semantic search embeddings; see collector/embeddings.py and the README.
    # auto | openai | local | none. auto = openai if OPENAI_API_KEY is set, else none.
    embeddings_backend: str = "auto"
    embeddings_model: str | None = None  # backend default when unset
    embeddings_openai_base_url: str = "https://api.openai.com/v1"
    embeddings_cache_dir: str | None = None  # fastembed model cache (local backend)

    # Partner change webhooks (#103); see collector/webhooks.py.
    # Keys that encrypt subscription signing secrets at rest (AES-GCM).
    # PS_WEBHOOK_SECRET_KEYS is a keyring, "kid:key,kid:key,...": the first
    # entry encrypts, and every entry decrypts what it encrypted. The single
    # PS_WEBHOOK_SECRET_KEY is the legacy key: it decrypts secrets stored
    # before the keyring (no key id) and encrypts while no keyring is set.
    # Neither set disables creating subscriptions and delivering.
    webhook_secret_key: str = ""
    webhook_secret_keys: str = ""

    # Inference credential vault (#342); see collector/kms.py and
    # collector/credential_vault.py. Each credential is encrypted under its
    # own data key, which is wrapped by a key-encryption key (KEK).
    # local | azure-keyvault | aws-kms | gcp-kms | vault-transit. "local"
    # wraps data keys with PS_CREDENTIAL_KEK_KEYS (a "kid:key,..." keyring
    # like PS_WEBHOOK_SECRET_KEYS, but a separate root): development only,
    # not for production.
    credential_kek_provider: str = "local"
    credential_kek_keys: str = ""
    # Provider admin keys (#93, collector/provider_credentials.py) are
    # sealed under the same KEK once one is configured; before that, and
    # for rows stored earlier, under PS_WEBHOOK_SECRET_KEYS. False refuses
    # the keyring for provider admin keys altogether (neither sealing nor
    # opening), so the webhook keyring no longer protects them: recommended
    # after `python -m collector.provider_credentials migrate --all-tenants`.
    # A non-local PS_CREDENTIAL_KEK_PROVIDER that is not usable never falls
    # back to the keyring (503 on store / rotate).
    provider_credentials_allow_keyring: bool = True
    # Azure Key Vault (or Managed HSM) key that wraps data keys:
    # https://<vault>.vault.azure.net/keys/<name>[/<version>] or a
    # sovereign-cloud equivalent. Authenticates with workload identity
    # (AZURE_FEDERATED_TOKEN_FILE) or managed identity; never a secret.
    azure_keyvault_key_id: str = ""
    azure_keyvault_wrap_algorithm: str = "RSA-OAEP-256"
    azure_keyvault_timeout_seconds: float = 5.0
    # Further Key Vault keys (comma-separated key ids, any version) whose
    # stored data keys may still be unwrapped, e.g. the old key while
    # `credential_vault rewrap` moves to a new vault. Unwrap is otherwise
    # pinned to PS_AZURE_KEYVAULT_KEY_ID's vault and key name.
    azure_keyvault_unwrap_key_ids: str = ""
    # AWS KMS (PS_CREDENTIAL_KEK_PROVIDER=aws-kms): a symmetric key's ARN
    # (arn:aws:kms:<region>:<account>:key/<id>, not an alias). Workload
    # identity / ambient role credentials only (IRSA, EKS Pod Identity, ECS
    # task role, instance profile); static access keys are refused.
    aws_kms_key_arn: str = ""
    # Further key ARNs (comma-separated) whose data keys may still be
    # unwrapped, e.g. the old key or a multi-Region replica.
    aws_kms_unwrap_key_arns: str = ""
    # Use the kms-fips.<region> endpoint.
    aws_kms_fips: bool = False
    aws_kms_timeout_seconds: float = 5.0
    # Google Cloud KMS (gcp-kms): projects/<p>/locations/<l>/keyRings/<r>/
    # cryptoKeys/<k>. GKE Workload Identity, the metadata server or workload
    # identity federation; key files are refused.
    gcp_kms_key_name: str = ""
    gcp_kms_unwrap_key_names: str = ""
    gcp_kms_timeout_seconds: float = 5.0
    # HashiCorp Vault / OpenBao Transit (vault-transit): https://<host>[:port]
    # only. Logs in with the pod's service account token through the
    # Kubernetes (or JWT) auth method; a static VAULT_TOKEN is not supported.
    vault_addr: str = ""
    vault_namespace: str = ""
    vault_transit_mount: str = "transit"
    vault_transit_key: str = ""
    # Further <mount>/<key> names (comma-separated, same Vault) whose data
    # keys may still be unwrapped.
    vault_transit_unwrap_keys: str = ""
    vault_auth_mount: str = "kubernetes"
    vault_auth_role: str = ""
    vault_jwt_path: str = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    # PEM bundle to trust for PS_VAULT_ADDR (a private CA). Empty: system CAs.
    vault_ca_cert: str = ""
    vault_timeout_seconds: float = 5.0
    # credential.expiring webhooks: days before an inference credential's
    # expires_at at which a notice goes out (comma-separated, each 1-365).
    # Run by `python -m collector.credential_vault expiry-check --all-tenants`.
    credential_expiry_notice_days: str = "14,3"
    # Virtual keys (#343): how long a credential decrypted for
    # POST /api/v1/virtual-keys/resolve stays in this process's memory, so
    # gateways re-resolving every 30 s do not unwrap (and audit) each key
    # every time. Keyed to the row's ciphertext and data key, so a rotation
    # or rewrap is picked up at once; status (disabled, expired) is checked
    # on every resolve. 0 disables the cache.
    virtual_key_credential_cache_seconds: int = 300
    # Re-stamping a virtual key's pinned cost tags at ingest (#347,
    # collector/virtual_key_tag_restamp.py, opt-in per tenant): how long this
    # process caches the tenant setting and each key's tags. The gateways
    # cache a resolution for 30 s too. 0 disables the cache.
    virtual_key_tag_restamp_cache_seconds: int = 30
    # Virtual key object ownership records (#343): days the retention purge
    # keeps them for tenants without settings["virtual_key_object_retention_days"].
    # 0 (default) keeps them forever. Once a record is purged its owner loses
    # access too: only pool-scoped keys reach an object of unknown owner.
    virtual_key_object_retention_days_default: int = 0
    # Dev/test only: allow http:// targets; private destinations (RFC 1918,
    # ULA, CGNAT; never loopback, link-local or cloud metadata); loopback
    # destinations (127.0.0.0/8, ::1) for a receiver on the same host.
    webhook_allow_http: bool = False
    webhook_allow_private_destinations: bool = False
    webhook_allow_loopback_destinations: bool = False
    # Admin API SSO (#339): let the OIDC identity provider (discovery, JWKS
    # and token endpoints) be on a private network, e.g. an on-premises
    # Keycloak. Loopback, link-local and cloud metadata addresses stay
    # refused either way.
    sso_idp_allow_private_network: bool = False
    # Deadline for one whole delivery attempt, at most
    # WEBHOOK_MAX_TIMEOUT_SECONDS (well under the claim lease).
    webhook_timeout_seconds: float = 10.0
    webhook_max_attempts: int = 8
    # In-process delivery loop interval; 0 disables it (then run
    # `python -m collector.webhooks deliver` from a worker or cron).
    webhook_worker_interval_seconds: float = 0
    webhook_delivery_retention_days: int = 30

    # Provider org usage pull (#93), see collector/provider_usage_admin.py.
    # Seconds between in-process pulls of every tenant with a stored
    # credential or a PS_PROVIDER_ADMIN_KEYS entry; 0 (the default) disables
    # it. Off by default because it calls the providers' admin APIs with
    # tenants' admin keys, which an operator should opt into. Runs that
    # overlap are serialised by an advisory lock (the later one skips), but
    # replicas whose runs do not overlap each pull (idempotently, spending
    # vendor API calls): turn it on in one replica, or run
    # `python -m collector.provider_usage_admin --all-tenants` from cron.
    # 86400 (daily) matches the providers' daily usage buckets; anything
    # under PROVIDER_USAGE_MIN_INTERVAL_SECONDS is refused.
    provider_usage_pull_interval_seconds: float = 0
    # Days each scheduled pull covers. Over 1 so a bucket the provider
    # finalises late, or a missed run, is picked up next time; re-pulled
    # days overwrite the same rows.
    provider_usage_pull_days: int = 3

    # Usage rollups (#346), see collector/usage_rollups.py. Seconds between
    # incremental runs of the hourly and daily rollups in the worker set; 0
    # turns the loop off (then run `python -m collector.usage_rollups
    # refresh --all-tenants` from cron). Replicas that overlap skip a tenant
    # another run holds, so running it in every API replica is safe.
    usage_rollup_interval_seconds: float = 30
    # Days rollup rows are kept, separately from raw events (default about
    # 25 months). Never less than a tenant's raw retention.
    usage_rollup_retention_days: int = 760

    # Kubernetes / replicas. PS_COLLECTOR_RUN_WORKERS=false keeps the
    # background loops above (webhook delivery, provider usage pull) out of
    # the API process even when their intervals are set, so API replicas can
    # scale while one `python -m collector.workers` process (or CronJobs) runs
    # them. Default true: unchanged behaviour.
    collector_run_workers: bool = True
    # GET /readyz runs SELECT 1 with this deadline; 503 when it fails.
    readyz_timeout_seconds: float = 2.0
    # Prometheus metrics at GET /metrics (404 when off). With a token set,
    # the endpoint requires `Authorization: Bearer <token>`.
    collector_metrics_enabled: bool = False
    collector_metrics_token: str = ""
    # Shared store for the Partner API and ingest rate limiters
    # (collector/partner_rate_limit.py), e.g. redis://redis:6379/0. Set it
    # whenever the collector runs more than one worker or replica: without
    # it each process counts on its own, so limits multiply. When Redis is
    # unreachable a request is counted in-process instead (fail open).
    collector_redis_url: str = ""
    # Seconds one Redis call may take before the in-process fallback is used.
    collector_redis_timeout_seconds: float = 0.5
    # Counter key prefix in Redis, so several collectors can share one Redis.
    collector_redis_key_prefix: str = "ps:collector:rl"
    # Seconds a tenant's ingest limit overrides (tenants.settings
    # ["ingest_rate_limits"]) are cached per process.
    tenant_limits_cache_ttl_seconds: float = 30.0

    model_config = {"env_prefix": "PS_"}

    @field_validator("provider_usage_pull_interval_seconds")
    @classmethod
    def _provider_usage_interval(cls, value: float) -> float:
        if value != 0 and value < PROVIDER_USAGE_MIN_INTERVAL_SECONDS:
            raise ValueError(
                "PS_PROVIDER_USAGE_PULL_INTERVAL_SECONDS must be 0 (off) or at "
                f"least {PROVIDER_USAGE_MIN_INTERVAL_SECONDS} (usage is reported "
                "in daily buckets; 86400 is the usual value)"
            )
        return value

    @field_validator("provider_usage_pull_days")
    @classmethod
    def _provider_usage_days(cls, value: int) -> int:
        if not 1 <= value <= 90:
            raise ValueError("PS_PROVIDER_USAGE_PULL_DAYS must be between 1 and 90")
        return value

    @field_validator("asset_lifecycle_source_thresholds")
    @classmethod
    def _valid_source_thresholds(cls, value: str) -> str:
        parse_source_thresholds(value)
        return value

    @field_validator("virtual_key_object_retention_days_default")
    @classmethod
    def _object_retention_days(cls, value: int) -> int:
        # Checked at startup so a bad value cannot fail every tenant's purge.
        if value != 0 and not 1 <= value <= 36500:
            raise ValueError(
                "PS_VIRTUAL_KEY_OBJECT_RETENTION_DAYS_DEFAULT must be 0 (keep forever) "
                "or between 1 and 36500"
            )
        return value

    @field_validator("webhook_timeout_seconds")
    @classmethod
    def _webhook_timeout_within_lease(cls, value: float) -> float:
        if not 0 < value <= WEBHOOK_MAX_TIMEOUT_SECONDS:
            raise ValueError(
                "PS_WEBHOOK_TIMEOUT_SECONDS must be above 0 and at most "
                f"{WEBHOOK_MAX_TIMEOUT_SECONDS} (the delivery claim lease is "
                f"{WEBHOOK_CLAIM_LEASE_SECONDS}s)"
            )
        return value


settings = Settings()
