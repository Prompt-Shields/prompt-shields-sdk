"""AWS KMS, Google Cloud KMS and HashiCorp Vault Transit KEK providers for
the inference credential vault (#342).

Every provider runs against an in-process fake, so no cloud call is made:

  - ``FakeAwsKms``: a boto3-shaped KMS client (``encrypt`` / ``decrypt``
    keyword arguments and response keys as documented, ``ClientError``-like
    failures), injected through ``client_factory``;
  - ``FakeCloudKms``: the Cloud KMS REST v1 ``:encrypt`` / ``:decrypt`` /
    get-key API on an ``httpx.MockTransport``, with key versions;
  - ``FakeVault``: Vault's ``auth/kubernetes/login`` and Transit
    ``encrypt`` / ``decrypt`` / ``keys`` API on an ``httpx.MockTransport``.

Each fake really encrypts (AES-256-GCM per key version), binds the
caller's context where the real service does, and refuses ciphertexts
made under another key, so the tests catch a provider that skips the
pinning or the context.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from collector import kms
from collector.config import settings
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DEK = b"\x07" * 32
CTX = b"row-context-a"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(settings, "credential_kek_provider", "local")
    kms.reset()
    yield
    kms.reset()


# ──────────────────────────────────────────────────────────────────────
# AWS KMS
# ──────────────────────────────────────────────────────────────────────

ARN = "arn:aws:kms:eu-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"
ARN_OLD = "arn:aws:kms:eu-west-1:111122223333:key/0000abcd-12ab-34cd-56ef-1234567890ab"
ARN_EVIL = "arn:aws:kms:eu-west-1:999999999999:key/1234abcd-12ab-34cd-56ef-1234567890ab"


class FakeClientError(Exception):
    """Shaped like botocore's ClientError: a ``response`` dict with an
    error code, and a message that echoes request data (which the provider
    must not pass on)."""

    def __init__(self, code: str, message: str) -> None:
        self.response = {"Error": {"Code": code, "Message": message}}
        super().__init__(message)


class FakeAwsKms:
    """KMS keyed by ARN. A ciphertext blob is ``arn-index || nonce || ct``;
    the encryption context is authenticated, as in KMS."""

    def __init__(self, *arns: str) -> None:
        self.keys = {arn: AESGCM.generate_key(256) for arn in arns}
        self.order = list(arns)
        self.calls: list[tuple[str, dict]] = []
        self.reply_key_id: str | None = None

    @staticmethod
    def _aad(ctx: dict) -> bytes:
        return json.dumps(ctx, sort_keys=True).encode()

    def encrypt(self, **kw):
        self.calls.append(("encrypt", kw))
        assert set(kw) == {"KeyId", "Plaintext", "EncryptionContext", "EncryptionAlgorithm"}
        assert kw["EncryptionAlgorithm"] == "SYMMETRIC_DEFAULT"
        key = self.keys.get(kw["KeyId"])
        if key is None:
            raise FakeClientError("NotFoundException", f"key {kw['KeyId']} not found")
        nonce = secrets.token_bytes(12)
        ct = AESGCM(key).encrypt(nonce, kw["Plaintext"], self._aad(kw["EncryptionContext"]))
        blob = bytes([self.order.index(kw["KeyId"])]) + nonce + ct
        return {"KeyId": self.reply_key_id or kw["KeyId"], "CiphertextBlob": blob}

    def decrypt(self, **kw):
        self.calls.append(("decrypt", kw))
        blob = kw["CiphertextBlob"]
        made_with = self.order[blob[0]] if blob and blob[0] < len(self.order) else None
        if kw.get("KeyId") != made_with:
            # KMS: "the key ID in the request does not identify the key
            # that was used to encrypt the ciphertext".
            raise FakeClientError("IncorrectKeyException", f"blob {blob!r} key mismatch")
        try:
            pt = AESGCM(self.keys[made_with]).decrypt(
                blob[1:13], blob[13:], self._aad(kw["EncryptionContext"])
            )
        except InvalidTag:
            raise FakeClientError("InvalidCiphertextException", f"bad {blob!r}") from None
        return {"KeyId": self.reply_key_id or made_with, "Plaintext": pt}


def aws_provider(fake: FakeAwsKms, key_arn: str = ARN, **kw) -> kms.AwsKmsProvider:
    endpoints: list[str] = kw.pop("endpoints", [])

    def factory(key, endpoint, timeout):
        endpoints.append(endpoint)
        return fake

    return kms.AwsKmsProvider(key_arn, client_factory=factory, **kw)


async def test_aws_round_trip_pins_key_and_context():
    fake = FakeAwsKms(ARN)
    endpoints: list[str] = []
    provider = aws_provider(fake, endpoints=endpoints)
    assert await provider.current_ref() == f"aws-kms:{ARN}"
    wrapped = await provider.wrap(DEK, CTX)
    assert wrapped.kek_ref == f"aws-kms:{ARN}"
    assert DEK not in wrapped.wrapped
    assert await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, CTX) == DEK
    assert endpoints == ["https://kms.eu-west-1.amazonaws.com"]  # one client, reused
    op, kw = fake.calls[-1]
    assert op == "decrypt" and kw["KeyId"] == ARN
    # The context goes to KMS as a digest, never the raw tenant / row ids.
    assert kw["EncryptionContext"] == {
        "prompt-shields:purpose": "credential-dek",
        "prompt-shields:context": hashlib.sha256(CTX).hexdigest(),
    }
    # Another row's context does not unwrap, and the error carries no data.
    with pytest.raises(kms.KeyProviderError) as err:
        await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, b"row-context-b")
    assert str(err.value) == "aws-kms: decrypt failed (FakeClientError) (InvalidCiphertextException)"


async def test_aws_unwrap_is_pinned_to_configured_keys():
    fake = FakeAwsKms(ARN, ARN_OLD, ARN_EVIL)
    old = await aws_provider(fake, ARN_OLD).wrap(DEK, CTX)
    evil = await aws_provider(fake, ARN_EVIL).wrap(DEK, CTX)
    provider = aws_provider(fake)
    fake.calls.clear()
    # A forged row naming another account's key is refused before any call.
    with pytest.raises(kms.KeyProviderError, match="neither PS_AWS_KMS_KEY_ARN"):
        await provider.unwrap(evil.kek_ref, evil.wrapped, CTX)
    with pytest.raises(kms.KeyProviderError, match="neither"):
        await provider.unwrap(old.kek_ref, old.wrapped, CTX)
    assert fake.calls == []
    # A blob made under the old key, relabelled as the current key: KMS
    # refuses it because KeyId is pinned.
    with pytest.raises(kms.KeyProviderError, match="IncorrectKeyException"):
        await provider.unwrap(f"aws-kms:{ARN}", old.wrapped, CTX)
    # Listing the old key allows its rows to unwrap (a move between keys).
    moving = aws_provider(fake, unwrap_key_arns=(ARN_OLD,))
    assert await moving.unwrap(old.kek_ref, old.wrapped, CTX) == DEK
    for bad in ("aws-kms:alias/foo", "aws-kms:" + ARN.replace("eu-west-1", "cn-north-1")):
        with pytest.raises(kms.KeyProviderError, match="invalid"):
            await provider.unwrap(bad, old.wrapped, CTX)
    # A reply naming another key is refused.
    fake.reply_key_id = ARN_OLD
    with pytest.raises(kms.KeyProviderError, match="another key"):
        await provider.wrap(DEK, CTX)
    # Unconfigured.
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_AWS_KMS_KEY_ARN"):
        await kms.AwsKmsProvider("").wrap(DEK, CTX)
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_AWS_KMS_KEY_ARN"):
        await kms.AwsKmsProvider("").unwrap(old.kek_ref, old.wrapped, CTX)


@pytest.mark.parametrize(
    "arn,endpoint,fips",
    [
        (ARN, "https://kms-fips.eu-west-1.amazonaws.com", True),
        (
            "arn:aws-cn:kms:cn-north-1:111122223333:key/mrk-" + "a" * 32,
            "https://kms.cn-north-1.amazonaws.com.cn",
            False,
        ),
        (
            "arn:aws-us-gov:kms:us-gov-west-1:111122223333:key/" + "b" * 32,
            "https://kms.us-gov-west-1.amazonaws.com",
            False,
        ),
    ],
)
async def test_aws_endpoint_comes_from_the_arn_only(arn, endpoint, fips):
    endpoints: list[str] = []
    provider = aws_provider(FakeAwsKms(arn), arn, endpoints=endpoints, fips=fips)
    await provider.wrap(DEK, CTX)
    assert endpoints == [endpoint]


@pytest.mark.parametrize(
    "value",
    [
        "arn:aws:kms:eu-west-1:111122223333:alias/credential-kek",
        "alias/credential-kek",
        "1234abcd-12ab-34cd-56ef-1234567890ab",
        "arn:aws:kms:cn-north-1:111122223333:key/" + "a" * 32,  # wrong partition
        "arn:aws-cn:kms:eu-west-1:111122223333:key/" + "a" * 32,
        "arn:aws:kms:us-gov-west-1:111122223333:key/" + "a" * 32,
        "arn:aws:kms:eu-west-1.evil.com:111122223333:key/" + "a" * 32,
        "arn:aws:kms:eu-west-1:1111:key/" + "a" * 32,
        ARN + "/x",
        "arn:aws:s3:eu-west-1:111122223333:key/" + "a" * 32,
    ],
)
def test_aws_rejects_aliases_and_foreign_arns(value):
    with pytest.raises(kms.KeyProviderNotConfigured) as err:
        kms.AwsKmsProvider(value)
    assert value not in str(err.value)


def _fake_boto3(monkeypatch, method: str | None):
    made: list[dict] = []

    class Session:
        def get_credentials(self):
            return SimpleNamespace(method=method) if method else None

        def client(self, service, **kw):
            made.append({"service": service, **kw})
            return FakeAwsKms(ARN)

    boto3 = ModuleType("boto3")
    boto3.session = SimpleNamespace(Session=Session)
    botocore = ModuleType("botocore")
    config = ModuleType("botocore.config")
    config.Config = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "botocore", botocore)
    monkeypatch.setitem(sys.modules, "botocore.config", config)
    return made


@pytest.mark.parametrize("method", ["env", "shared-credentials-file", "config-file", None])
async def test_aws_refuses_static_access_keys(monkeypatch, method):
    made = _fake_boto3(monkeypatch, method)
    with pytest.raises(kms.KeyProviderNotConfigured, match="static access keys"):
        await kms.AwsKmsProvider(ARN).wrap(DEK, CTX)
    assert made == []


@pytest.mark.parametrize("method", kms.AWS_AMBIENT_METHODS)
async def test_aws_uses_workload_identity(monkeypatch, method):
    made = _fake_boto3(monkeypatch, method)
    wrapped = await kms.AwsKmsProvider(ARN, timeout=2.0).wrap(DEK, CTX)
    assert wrapped.kek_ref == f"aws-kms:{ARN}"
    (client,) = made
    assert client["service"] == "kms" and client["region_name"] == "eu-west-1"
    # An explicit endpoint, so AWS_ENDPOINT_URL_KMS cannot redirect it.
    assert client["endpoint_url"] == "https://kms.eu-west-1.amazonaws.com"
    assert client["config"]["read_timeout"] == 2.0


async def test_aws_without_boto3_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(kms.KeyProviderNotConfigured, match=r"\[aws-kms\]"):
        await kms.AwsKmsProvider(ARN).wrap(DEK, CTX)


# ──────────────────────────────────────────────────────────────────────
# Google Cloud KMS
# ──────────────────────────────────────────────────────────────────────

GKEY = "projects/ps-kek-test/locations/europe-west1/keyRings/ps/cryptoKeys/credential-kek"
GKEY_OLD = "projects/ps-kek-test/locations/europe-west1/keyRings/ps/cryptoKeys/old-kek"
GKEY_EVIL = "projects/evil-project/locations/europe-west1/keyRings/ps/cryptoKeys/credential-kek"


class FakeCloudKms:
    """Cloud KMS v1 for symmetric keys. A ciphertext is
    ``version (4 bytes) || nonce || AES-GCM(plaintext, aad)``; decrypt is on
    the crypto key and picks the version from the ciphertext, as Cloud KMS
    does, and refuses a ciphertext of another key."""

    def __init__(self, token: str = "gtok-1") -> None:
        self.token = token
        self.keys: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.reply_name: str | None = None

    def add_version(self, key: str) -> int:
        k = self.keys.setdefault(
            key, {"versions": {}, "primary": 0, "tag": secrets.token_bytes(4)}
        )
        n = len(k["versions"]) + 1
        k["versions"][n] = AESGCM.generate_key(256)
        k["primary"] = n
        return n

    @staticmethod
    def _error(status: int, code: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": status, "status": code}})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.scheme == "https" and request.url.host == kms.GCP_KMS_HOST
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return self._error(401, "UNAUTHENTICATED")
        path = request.url.path.removeprefix("/v1/")
        name, _, op = path.partition(":")
        key = self.keys.get(name)
        if key is None:
            return self._error(404, "NOT_FOUND")
        if not op:
            assert request.method == "GET"
            primary = f"{name}/cryptoKeyVersions/{key['primary']}"
            return httpx.Response(200, json={"name": name, "primary": {"name": primary}})
        body = json.loads(request.content)
        aad = base64.b64decode(body.get("additionalAuthenticatedData", ""))
        if op == "encrypt":
            n = key["primary"]
            nonce = secrets.token_bytes(12)
            plaintext = base64.b64decode(body["plaintext"])
            ct = AESGCM(key["versions"][n]).encrypt(nonce, plaintext, aad)
            blob = key["tag"] + n.to_bytes(4, "big") + nonce + ct
            return httpx.Response(
                200,
                json={
                    "name": self.reply_name or f"{name}/cryptoKeyVersions/{n}",
                    "ciphertext": base64.b64encode(blob).decode(),
                },
            )
        assert op == "decrypt"
        blob = base64.b64decode(body["ciphertext"])
        if blob[:4] != key["tag"]:
            return self._error(400, "INVALID_ARGUMENT")
        n = int.from_bytes(blob[4:8], "big")
        version = key["versions"].get(n)
        if version is None:
            return self._error(400, "FAILED_PRECONDITION")
        try:
            pt = AESGCM(version).decrypt(blob[8:20], blob[20:], aad)
        except InvalidTag:
            return self._error(400, "INVALID_ARGUMENT")
        return httpx.Response(200, json={"plaintext": base64.b64encode(pt).decode()})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class TokenSource:
    def __init__(self, token: str = "gtok-1") -> None:
        self.token = token
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.token, 4_000_000_000


def gcp_provider(fake: FakeCloudKms, key: str = GKEY, **kw) -> kms.GcpKmsProvider:
    return kms.GcpKmsProvider(
        key,
        token_source=kw.pop("token_source", TokenSource()),
        transport=fake.transport(),
        **kw,
    )


async def test_gcp_round_trip_with_aad_and_versions():
    fake = FakeCloudKms()
    fake.add_version(GKEY)
    tokens = TokenSource()
    provider = gcp_provider(fake, token_source=tokens)
    assert await provider.current_ref() == f"gcp-kms:{GKEY}/cryptoKeyVersions/1"
    wrapped = await provider.wrap(DEK, CTX)
    assert wrapped.kek_ref == f"gcp-kms:{GKEY}/cryptoKeyVersions/1"
    assert await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, CTX) == DEK
    # The context is additional authenticated data: another row's fails.
    with pytest.raises(kms.KeyProviderError) as err:
        await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, b"row-context-b")
    assert str(err.value) == "gcp-kms: decrypt returned HTTP 400 (INVALID_ARGUMENT)"
    assert tokens.calls == 1  # token cached
    body = json.loads(fake.requests[1].content)
    assert set(body) == {"plaintext", "additionalAuthenticatedData"}
    # Rotation: a new primary version; rewrap target moves, old still opens.
    fake.add_version(GKEY)
    assert await provider.current_ref() == f"gcp-kms:{GKEY}/cryptoKeyVersions/2"
    assert (await provider.wrap(DEK, CTX)).kek_ref.endswith("/cryptoKeyVersions/2")
    assert await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, CTX) == DEK
    assert {r.url.host for r in fake.requests} == {"cloudkms.googleapis.com"}


async def test_gcp_unwrap_is_pinned_and_replies_are_checked():
    fake = FakeCloudKms()
    for key in (GKEY, GKEY_OLD, GKEY_EVIL):
        fake.add_version(key)
    old = await gcp_provider(fake, GKEY_OLD).wrap(DEK, CTX)
    evil = await gcp_provider(fake, GKEY_EVIL).wrap(DEK, CTX)
    provider = gcp_provider(fake)
    fake.requests.clear()
    for ref, wrapped in ((evil.kek_ref, evil.wrapped), (old.kek_ref, old.wrapped)):
        with pytest.raises(kms.KeyProviderError, match="neither PS_GCP_KMS_KEY_NAME"):
            await provider.unwrap(ref, wrapped, CTX)
    assert fake.requests == []
    # Relabelled as the configured key: decrypt runs on the pinned key,
    # which refuses another key's ciphertext.
    with pytest.raises(kms.KeyProviderError, match="HTTP 400"):
        await provider.unwrap(f"gcp-kms:{GKEY}/cryptoKeyVersions/1", old.wrapped, CTX)
    moving = gcp_provider(fake, unwrap_key_names=(GKEY_OLD,))
    assert await moving.unwrap(old.kek_ref, old.wrapped, CTX) == DEK
    for bad in (
        f"gcp-kms:{GKEY}",
        "gcp-kms:projects/../x",
        f"gcp-kms:https://evil/{GKEY}/cryptoKeyVersions/1",
    ):
        with pytest.raises(kms.KeyProviderError, match="invalid"):
            await provider.unwrap(bad, old.wrapped, CTX)
    fake.reply_name = f"{GKEY_EVIL}/cryptoKeyVersions/1"
    with pytest.raises(kms.KeyProviderError, match="another key"):
        await provider.wrap(DEK, CTX)


@pytest.mark.parametrize(
    "value",
    [
        f"{GKEY}/cryptoKeyVersions/1",  # config names the key, not a version
        f"https://cloudkms.googleapis.com/v1/{GKEY}",
        "projects/x/locations/global/keyRings/r/cryptoKeys/k",  # project id too short
        GKEY.replace("keyRings/ps", "keyRings/p s"),
        GKEY + "/",
    ],
)
def test_gcp_rejects_malformed_key_names(value):
    with pytest.raises(kms.KeyProviderNotConfigured):
        kms.GcpKmsProvider(value)


async def test_gcp_drops_token_on_401():
    fake = FakeCloudKms(token="fresh")
    fake.add_version(GKEY)
    tokens = TokenSource("stale")
    provider = gcp_provider(fake, token_source=tokens)
    with pytest.raises(kms.KeyProviderError, match="HTTP 401"):
        await provider.wrap(DEK, CTX)
    tokens.token = "fresh"
    assert (await provider.wrap(DEK, CTX)).kek_ref.startswith("gcp-kms:")
    assert tokens.calls == 2


def _fake_google_auth(monkeypatch, creds_module: str):
    cls = type("Credentials", (), {"__module__": creds_module})
    creds = cls()
    creds.token, creds.expiry = "gtok-1", None
    creds.refresh = lambda request: None
    google = ModuleType("google")
    auth = ModuleType("google.auth")
    auth.default = lambda scopes: (creds, "ps-kek-test")
    transport = ModuleType("google.auth.transport")
    requests_mod = ModuleType("google.auth.transport.requests")
    requests_mod.Request = lambda: None
    google.auth = auth
    for name, mod in (
        ("google", google),
        ("google.auth", auth),
        ("google.auth.transport", transport),
        ("google.auth.transport.requests", requests_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.mark.parametrize("module", ["google.oauth2.service_account", "google.oauth2.credentials"])
async def test_gcp_refuses_key_files_and_user_credentials(monkeypatch, module):
    _fake_google_auth(monkeypatch, module)
    fake = FakeCloudKms()
    fake.add_version(GKEY)
    provider = kms.GcpKmsProvider(GKEY, transport=fake.transport())
    with pytest.raises(kms.KeyProviderNotConfigured, match="key files"):
        await provider.wrap(DEK, CTX)
    assert fake.requests == []


@pytest.mark.parametrize(
    "module", ["google.auth.compute_engine.credentials", "google.auth.identity_pool"]
)
async def test_gcp_uses_ambient_credentials(monkeypatch, module):
    _fake_google_auth(monkeypatch, module)
    fake = FakeCloudKms()
    fake.add_version(GKEY)
    provider = kms.GcpKmsProvider(GKEY, transport=fake.transport())
    assert (await provider.wrap(DEK, CTX)).kek_ref.startswith("gcp-kms:")


async def test_gcp_without_google_auth_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "google.auth", None)
    provider = kms.GcpKmsProvider(GKEY, transport=FakeCloudKms().transport())
    with pytest.raises(kms.KeyProviderNotConfigured, match=r"\[gcp-kms\]"):
        await provider.wrap(DEK, CTX)


# ──────────────────────────────────────────────────────────────────────
# HashiCorp Vault Transit
# ──────────────────────────────────────────────────────────────────────

VAULT = "https://vault.internal.example:8200"
JWT = "eyJhbGciOiJSUzI1NiJ9.service-account.sig"


class FakeVault:
    """Vault with the Kubernetes auth method and a Transit engine."""

    def __init__(self, host: str = "vault.internal.example", role: str = "prompt-shields") -> None:
        self.host = host
        self.role = role
        self.tokens: set[str] = set()
        self.keys: dict[str, list[bytes]] = {}
        self.requests: list[httpx.Request] = []
        self.logins = 0
        self.lease = 3600

    def add_version(self, path: str) -> int:
        self.keys.setdefault(path, []).append(AESGCM.generate_key(256))
        return len(self.keys[path])

    def revoke_all(self) -> None:
        self.tokens.clear()

    @staticmethod
    def _error(status: int, *msgs: str) -> httpx.Response:
        return httpx.Response(status, json={"errors": list(msgs)})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.scheme == "https" and request.url.host == self.host
        assert request.headers.get("X-Vault-Request") == "true"
        path = request.url.path
        if path == "/v1/auth/kubernetes/login":
            body = json.loads(request.content)
            if body != {"role": self.role, "jwt": JWT}:
                return self._error(403, "permission denied")
            self.logins += 1
            token = f"hvs.{secrets.token_hex(8)}"
            self.tokens.add(token)
            return httpx.Response(
                200, json={"auth": {"client_token": token, "lease_duration": self.lease}}
            )
        if request.headers.get("X-Vault-Token") not in self.tokens:
            return self._error(403, "permission denied")
        parts = path.removeprefix("/v1/").split("/")
        mount, op, name = "/".join(parts[:-2]), parts[-2], parts[-1]
        versions = self.keys.get(f"{mount}/{name}")
        if versions is None:
            return self._error(404, f"no key {mount}/{name}")
        if op == "keys":
            return httpx.Response(200, json={"data": {"latest_version": len(versions)}})
        body = json.loads(request.content)
        if op == "encrypt":
            n = len(versions)
            nonce = secrets.token_bytes(12)
            ct = AESGCM(versions[n - 1]).encrypt(nonce, base64.b64decode(body["plaintext"]), None)
            ciphertext = f"vault:v{n}:" + base64.b64encode(nonce + ct).decode()
            return httpx.Response(200, json={"data": {"ciphertext": ciphertext, "key_version": n}})
        assert op == "decrypt"
        _, v, data = body["ciphertext"].split(":", 2)
        raw = base64.b64decode(data)
        try:
            pt = AESGCM(versions[int(v[1:]) - 1]).decrypt(raw[:12], raw[12:], None)
        except (InvalidTag, IndexError):
            # Real Vault echoes request details in errors: never passed on.
            return self._error(400, f"cipher: message authentication failed {body}")
        return httpx.Response(200, json={"data": {"plaintext": base64.b64encode(pt).decode()}})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


@pytest.fixture
def jwt_file(tmp_path):
    path = tmp_path / "token"
    path.write_text(JWT + "\n")
    return str(path)


def vault_provider(fake: FakeVault, jwt_file: str, key: str = "credential-kek", **kw):
    return kms.VaultTransitProvider(
        kw.pop("addr", VAULT),
        key,
        auth_role=kw.pop("auth_role", "prompt-shields"),
        jwt_path=jwt_file,
        transport=fake.transport(),
        **kw,
    )


async def test_vault_round_trip_logs_in_with_the_service_account(jwt_file):
    fake = FakeVault()
    fake.add_version("transit/credential-kek")
    provider = vault_provider(fake, jwt_file)
    assert await provider.current_ref() == "vault-transit:transit/credential-kek:v1"
    wrapped = await provider.wrap(DEK, CTX)
    assert wrapped.kek_ref == "vault-transit:transit/credential-kek:v1"
    assert wrapped.wrapped.startswith(b"vault:v1:")
    assert await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, CTX) == DEK
    assert fake.logins == 1  # token reused
    # Rotation: v2 is the rewrap target, v1 still decrypts.
    fake.add_version("transit/credential-kek")
    assert await provider.current_ref() == "vault-transit:transit/credential-kek:v2"
    assert (await provider.wrap(DEK, CTX)).kek_ref.endswith(":v2")
    assert await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, CTX) == DEK
    # A revoked token: one fresh login, then the call succeeds.
    fake.revoke_all()
    assert await provider.unwrap(wrapped.kek_ref, wrapped.wrapped, CTX) == DEK
    assert fake.logins == 2
    assert {(r.url.host, r.url.port) for r in fake.requests} == {("vault.internal.example", 8200)}


async def test_vault_errors_never_echo_vault_messages(jwt_file):
    fake = FakeVault()
    fake.add_version("transit/credential-kek")
    provider = vault_provider(fake, jwt_file)
    wrapped = await provider.wrap(DEK, CTX)
    tampered = wrapped.wrapped[:-6] + b"AAAA=="
    with pytest.raises(kms.KeyProviderError) as err:
        await provider.unwrap(wrapped.kek_ref, tampered, CTX)
    assert str(err.value) == "vault-transit: decrypt returned HTTP 400"
    # Bad role: login refused, no token.
    with pytest.raises(kms.KeyProviderError, match="login returned HTTP 403"):
        await vault_provider(fake, jwt_file, auth_role="other").wrap(DEK, CTX)


async def test_vault_unwrap_is_pinned(jwt_file):
    fake = FakeVault()
    for key in ("transit/credential-kek", "transit/old-kek", "other/credential-kek"):
        fake.add_version(key)
    old = await vault_provider(fake, jwt_file, "old-kek").wrap(DEK, CTX)
    other = await vault_provider(fake, jwt_file, mount="other").wrap(DEK, CTX)
    provider = vault_provider(fake, jwt_file)
    fake.requests.clear()
    for w in (old, other):
        with pytest.raises(kms.KeyProviderError, match="neither PS_VAULT_TRANSIT_KEY"):
            await provider.unwrap(w.kek_ref, w.wrapped, CTX)
    # The ciphertext's version must match the reference.
    with pytest.raises(kms.KeyProviderError, match="does not match"):
        await provider.unwrap("vault-transit:transit/credential-kek:v2", old.wrapped, CTX)
    for bad in (
        "vault-transit:credential-kek:v1",
        "vault-transit:transit/../sys/credential-kek:v1",
        "vault-transit:https://evil/transit/credential-kek:v1",
        "vault-transit:transit/credential-kek:v0",
    ):
        with pytest.raises(kms.KeyProviderError):
            await provider.unwrap(bad, old.wrapped, CTX)
    assert fake.requests == []
    moving = vault_provider(fake, jwt_file, unwrap_keys=("old-kek",))
    assert await moving.unwrap(old.kek_ref, old.wrapped, CTX) == DEK


@pytest.mark.parametrize(
    "addr",
    [
        "http://vault.internal.example:8200",
        "https://vault.internal.example:8200/v1",
        "https://user:pw@vault.internal.example",
        "https://vault.internal.example?x=1",
        "https://vault.internal.example#f",
        "https://vault.internal.example:99999",
        "https://vault_internal",
        "vault.internal.example",
    ],
)
def test_vault_address_must_be_a_bare_https_origin(addr):
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_VAULT_ADDR"):
        kms.VaultTransitProvider(addr, "credential-kek")


async def test_vault_configuration_errors(jwt_file, tmp_path):
    fake = FakeVault()
    fake.add_version("transit/credential-kek")
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_VAULT_ADDR"):
        await kms.VaultTransitProvider("", "credential-kek").wrap(DEK, CTX)
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_VAULT_TRANSIT_KEY"):
        await kms.VaultTransitProvider(VAULT, "").wrap(DEK, CTX)
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_VAULT_AUTH_ROLE"):
        await vault_provider(fake, jwt_file, auth_role="").wrap(DEK, CTX)
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_VAULT_JWT_PATH"):
        await vault_provider(fake, str(tmp_path / "missing")).wrap(DEK, CTX)
    with pytest.raises(kms.KeyProviderNotConfigured):
        kms.VaultTransitProvider(VAULT, "k", mount="../sys")
    with pytest.raises(kms.KeyProviderNotConfigured):
        kms.VaultTransitProvider(VAULT, "k", namespace="a b")
    assert fake.requests == []


async def test_vault_namespace_header(jwt_file):
    fake = FakeVault()
    fake.add_version("transit/credential-kek")
    await vault_provider(fake, jwt_file, namespace="team-a/").wrap(DEK, CTX)
    assert {r.headers.get("X-Vault-Namespace") for r in fake.requests} == {"team-a"}


# ──────────────────────────────────────────────────────────────────────
# Registry
# ──────────────────────────────────────────────────────────────────────


def test_registry_builds_each_provider_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "credential_kek_provider", "aws-kms")
    monkeypatch.setattr(settings, "aws_kms_key_arn", ARN)
    monkeypatch.setattr(settings, "aws_kms_unwrap_key_arns", f" {ARN_OLD} ,")
    aws = kms.active_provider()
    assert isinstance(aws, kms.AwsKmsProvider) and aws.unwrap_keys[0].arn == ARN_OLD
    assert kms.active_provider() is aws
    assert kms.provider_for_ref(f"aws-kms:{ARN}") is aws

    monkeypatch.setattr(settings, "credential_kek_provider", "gcp-kms")
    monkeypatch.setattr(settings, "gcp_kms_key_name", GKEY)
    assert isinstance(kms.active_provider(), kms.GcpKmsProvider)

    monkeypatch.setattr(settings, "credential_kek_provider", "vault-transit")
    monkeypatch.setattr(settings, "vault_addr", VAULT)
    monkeypatch.setattr(settings, "vault_transit_key", "credential-kek")
    vault = kms.active_provider()
    assert isinstance(vault, kms.VaultTransitProvider) and vault.addr == VAULT
    # A settings change builds a new instance.
    monkeypatch.setattr(settings, "vault_transit_key", "other")
    assert kms.active_provider() is not vault

    monkeypatch.setattr(settings, "credential_kek_provider", "hsm")
    with pytest.raises(kms.KeyProviderNotConfigured, match="vault-transit"):
        kms.active_provider()
    with pytest.raises(kms.KeyProviderError):
        kms.provider_for_ref("hsm:key")


async def test_vault_ca_cert_must_be_readable(jwt_file, tmp_path):
    fake = FakeVault()
    fake.add_version("transit/credential-kek")
    provider = vault_provider(fake, jwt_file, ca_cert=str(tmp_path / "missing.pem"))
    with pytest.raises(kms.KeyProviderNotConfigured, match="PS_VAULT_CA_CERT"):
        await provider.wrap(DEK, CTX)
    assert fake.requests == []


async def test_aws_client_construction_errors_are_wrapped():
    def broken(key, endpoint, timeout):
        raise RuntimeError(f"cannot build client for {endpoint} with secret-ish detail")

    with pytest.raises(kms.KeyProviderError) as err:
        await kms.AwsKmsProvider(ARN, client_factory=broken).wrap(DEK, CTX)
    assert str(err.value) == "aws-kms: could not create a client (RuntimeError)"
