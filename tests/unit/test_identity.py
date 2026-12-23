"""Platform services take a caller's tenant or platform workload from its verified identity."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from services.identity import IdentityRefused, IdentityUnavailable, Principal
from services.identity.aws_web_identity import AwsWebIdentityVerifier
from services.identity.kubernetes import NamespaceRole, ServiceAccountIdentity
from services.identity.local_issuer import LocalIssuer, LocalIssuerVerifier

AUDIENCE = "coordination"
ISSUER = "https://0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0.tokens.sts.global.api.aws"
TENANT_ADMIN_ROLE = "arn:aws:iam::123456789012:role/adp-platform-tenant-admin"
ROLES = {TENANT_ADMIN_ROLE: "tenant-admin"}

ACCOUNTS = {
    NamespaceRole.WORKER: {"activity-worker", "mcp-gateway"},
    NamespaceRole.REVIEW: {"review-worker"},
    NamespaceRole.PLATFORM: {"inbound-webhook"},
}


def _status(
    username: str,
    *,
    audiences: tuple[str, ...] = (AUDIENCE,),
    pod_uid: str | None = "0b6c3f1e-pod",
    authenticated: bool = True,
) -> dict[str, Any]:
    extra = {} if pod_uid is None else {"authentication.kubernetes.io/pod-uid": [pod_uid]}
    return {
        "authenticated": authenticated,
        "audiences": list(audiences),
        "user": {"username": username, "uid": "sa-uid", "extra": extra},
    }


def _service_accounts(status: Mapping[str, Any]) -> ServiceAccountIdentity:
    return ServiceAccountIdentity(lambda token: status, AUDIENCE, ACCOUNTS, ("adp", "beta"))


@pytest.mark.parametrize(
    ("username", "expected"),
    [
        pytest.param(
            "system:serviceaccount:tenant-adp:activity-worker",
            Principal("activity-worker", "adp"),
            id="activity-worker",
        ),
        pytest.param(
            "system:serviceaccount:tenant-adp:mcp-gateway",
            Principal("mcp-gateway", "adp"),
            id="mcp-gateway",
        ),
        pytest.param(
            "system:serviceaccount:tenant-beta-review:review-worker",
            Principal("review-worker", "beta"),
            id="review-worker",
        ),
        pytest.param(
            "system:serviceaccount:agentic-dev-platform:inbound-webhook",
            Principal("inbound-webhook"),
            id="platform-workload",
        ),
    ],
)
def test_a_reviewed_service_account_names_its_tenant_and_workload(username, expected):
    assert _service_accounts(_status(username)).principal("token") == expected


@pytest.mark.parametrize(
    "status",
    [
        pytest.param(
            _status("system:serviceaccount:tenant-adp:activity-worker", audiences=()),
            id="status-lacks-audience",
        ),
        pytest.param(
            _status("system:serviceaccount:tenant-adp:activity-worker", authenticated=False),
            id="not-authenticated",
        ),
        pytest.param(
            _status("system:serviceaccount:tenant-adp:activity-worker", pod_uid=None),
            id="not-bound-to-a-pod",
        ),
        pytest.param(
            _status("system:serviceaccount:tenant-adp:review-worker"), id="account-of-another-role"
        ),
        pytest.param(
            _status("system:serviceaccount:tenant-adp-review:activity-worker"),
            id="worker-account-in-review-namespace",
        ),
        pytest.param(
            _status("system:serviceaccount:tenant-adp-sandbox:activity-worker"),
            id="sandbox-namespace",
        ),
        pytest.param(
            _status("system:serviceaccount:tenant-gamma:activity-worker"), id="tenant-not-served"
        ),
        pytest.param(
            _status("system:serviceaccount:agentic-dev-platform:activity-worker"),
            id="tenant-account-in-platform-namespace",
        ),
        pytest.param(
            _status("system:serviceaccount:tenant-adp:inbound-webhook"),
            id="platform-account-in-tenant-namespace",
        ),
        pytest.param(_status("system:node:worker-1"), id="not-a-service-account"),
    ],
)
def test_a_service_account_the_table_does_not_admit_is_refused(status):
    with pytest.raises(IdentityRefused):
        _service_accounts(status).principal("token")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _int(value: int, size: int) -> str:
    return _b64(value.to_bytes(size, "big"))


class _SigningKey:
    def __init__(self, kid: str, algorithm: str = "RS256") -> None:
        self.kid = kid
        self.algorithm = algorithm
        if algorithm == "RS256":
            self._key: Any = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        else:
            self._key = ec.generate_private_key(ec.SECP384R1())

    def jwk(self) -> dict[str, str]:
        numbers = self._key.public_key().public_numbers()
        if self.algorithm == "RS256":
            return {
                "kty": "RSA",
                "use": "sig",
                "kid": self.kid,
                "n": _int(numbers.n, (numbers.n.bit_length() + 7) // 8),
                "e": _int(numbers.e, 3),
            }
        return {
            "kty": "EC",
            "use": "sig",
            "kid": self.kid,
            "alg": "ES384",
            "crv": "P-384",
            "x": _int(numbers.x, 48),
            "y": _int(numbers.y, 48),
        }

    def sign(self, claims: Mapping[str, Any], *, header: Mapping[str, Any] | None = None) -> str:
        header = header or {"alg": self.algorithm, "typ": "JWT", "kid": self.kid}
        signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
        if self.algorithm == "RS256":
            signature = self._key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        else:
            r, s = decode_dss_signature(
                self._key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA384()))
            )
            signature = r.to_bytes(48, "big") + s.to_bytes(48, "big")
        return f"{signing_input}.{_b64(signature)}"


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": TENANT_ADMIN_ROLE,
        "iat": now,
        "exp": now + 300,
        "jti": "token-1",
        "https://sts.amazonaws.com/": {"aws_account": "123456789012"},
    }
    claims.update(overrides)
    return claims


class _Issuer:
    def __init__(self, *keys: _SigningKey) -> None:
        self.keys = list(keys)
        self.fetches = 0
        self.unreachable = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        if str(request.url) != f"{ISSUER}/.well-known/jwks.json":
            return httpx.Response(404)
        self.fetches += 1
        return httpx.Response(200, json={"keys": [key.jwk() for key in self.keys]})


class _Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def _verifier(issuer: _Issuer, clock: _Clock | None = None) -> AwsWebIdentityVerifier:
    client = httpx.Client(transport=httpx.MockTransport(issuer.handle))
    return AwsWebIdentityVerifier(ISSUER, AUDIENCE, ROLES, client=client, clock=clock or _Clock())


@pytest.mark.parametrize("algorithm", ["RS256", "ES384"])
def test_the_tenant_admin_task_role_is_the_tenant_admin_platform_principal(algorithm):
    key = _SigningKey("key-1", algorithm)

    principal = _verifier(_Issuer(key)).principal(key.sign(_claims()))

    assert principal == Principal("tenant-admin")


def test_a_token_whose_audience_list_names_the_service_is_admitted():
    key = _SigningKey("key-1")

    token = key.sign(_claims(aud=["telemetry", AUDIENCE]))

    assert _verifier(_Issuer(key)).principal(token) == Principal("tenant-admin")


def _forged(published: _SigningKey) -> str:
    return _SigningKey(published.kid).sign(_claims())


def _unsigned(published: _SigningKey) -> str:
    return published.sign(_claims(), header={"alg": "none", "kid": published.kid})


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_forged, id="signed-by-another-key"),
        pytest.param(_unsigned, id="unsigned"),
        pytest.param(lambda key: key.sign(_claims(exp=int(time.time()) - 120)), id="expired"),
        pytest.param(lambda key: key.sign(_claims(aud="telemetry")), id="other-audience"),
        pytest.param(
            lambda key: key.sign(_claims(iss="https://other.tokens.sts.global.api.aws")),
            id="other-issuer",
        ),
        pytest.param(
            lambda key: key.sign(_claims(sub="arn:aws:iam::123456789012:role/adp-tenant-adp")),
            id="role-not-configured",
        ),
        pytest.param(lambda key: key.sign(_claims(exp=None)), id="no-expiry"),
        pytest.param(lambda key: "not-a-token", id="malformed"),
    ],
)
def test_a_web_identity_token_the_service_does_not_admit_is_refused(token):
    key = _SigningKey("key-1")

    with pytest.raises(IdentityRefused):
        _verifier(_Issuer(key)).principal(token(key))


def test_a_rotated_key_is_fetched_once_the_cached_keys_lack_its_id():
    old, new = _SigningKey("key-1"), _SigningKey("key-2", "ES384")
    issuer, clock = _Issuer(old), _Clock()
    verifier = _verifier(issuer, clock)
    verifier.principal(old.sign(_claims()))
    issuer.keys.append(new)

    with pytest.raises(IdentityRefused):
        verifier.principal(new.sign(_claims()))
    clock.now += 61

    assert verifier.principal(new.sign(_claims())) == Principal("tenant-admin")
    assert issuer.fetches == 2


def test_an_unreachable_issuer_makes_the_token_unverifiable():
    key = _SigningKey("key-1")
    issuer = _Issuer(key)
    issuer.unreachable = True

    with pytest.raises(IdentityUnavailable):
        _verifier(issuer).principal(key.sign(_claims()))


LOCAL_KEY = "local-issuer-key-generated-per-install"


def _local_verifier(key: str = LOCAL_KEY) -> LocalIssuerVerifier:
    return LocalIssuerVerifier(key, AUDIENCE, {"tenant-admin"})


def test_a_local_issuer_token_names_its_platform_workload():
    token = LocalIssuer(LOCAL_KEY).token("tenant-admin", AUDIENCE)

    assert _local_verifier().principal(token) == Principal("tenant-admin")


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(
            lambda: LocalIssuer("another-install-key").token("tenant-admin", AUDIENCE),
            id="signed-by-another-key",
        ),
        pytest.param(
            lambda: LocalIssuer(LOCAL_KEY).token("tenant-admin", "telemetry"),
            id="other-audience",
        ),
        pytest.param(
            lambda: LocalIssuer(LOCAL_KEY).token("tenant-admin", AUDIENCE, lifetime_seconds=-120),
            id="expired",
        ),
        pytest.param(
            lambda: LocalIssuer(LOCAL_KEY).token("slack-poster", AUDIENCE),
            id="workload-not-admitted",
        ),
    ],
)
def test_a_local_issuer_token_the_service_does_not_admit_is_refused(token):
    with pytest.raises(IdentityRefused):
        _local_verifier().principal(token())


def test_a_local_issuer_without_a_key_is_refused():
    with pytest.raises(ValueError, match="LOCAL_IDENTITY_ISSUER_KEY"):
        LocalIssuer("")
