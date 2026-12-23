"""Sign and verify the short-lived tokens of the local stack's platform workloads.

A Compose service has neither a projected service account token nor an IAM role, so it presents a
token the local issuer signs with HMAC-SHA256 under LOCAL_IDENTITY_ISSUER_KEY. Each install
generates that key into the local platform settings, which no tenant namespace, pod, or process
receives, so every holder of the key is a platform workload. The subject names the workload.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable, Collection

from services.identity import IdentityRefused, Principal
from services.identity.jws import b64url_encode, check_claims, parse

LOCAL_ISSUER = "agentic-dev-platform-local"
ISSUER_KEY_SETTING = "LOCAL_IDENTITY_ISSUER_KEY"
ALGORITHM = "HS256"
TOKEN_LIFETIME_SECONDS = 300


def _signing_key(key: str) -> bytes:
    if not key:
        raise ValueError(f"the local issuer needs {ISSUER_KEY_SETTING}")
    return key.encode("utf-8")


class LocalIssuer:
    def __init__(self, key: str, *, clock: Callable[[], float] = time.time) -> None:
        self._key = _signing_key(key)
        self._clock = clock

    def token(
        self, workload: str, audience: str, *, lifetime_seconds: int = TOKEN_LIFETIME_SECONDS
    ) -> str:
        issued = int(self._clock())
        header = {"alg": ALGORITHM, "typ": "JWT"}
        claims = {
            "iss": LOCAL_ISSUER,
            "sub": workload,
            "aud": audience,
            "iat": issued,
            "exp": issued + lifetime_seconds,
        }
        signing_input = ".".join(
            b64url_encode(json.dumps(part, separators=(",", ":")).encode())
            for part in (header, claims)
        )
        signature = hmac.new(self._key, signing_input.encode("ascii"), hashlib.sha256).digest()
        return f"{signing_input}.{b64url_encode(signature)}"


class LocalIssuerVerifier:
    """Name the platform workload of a local issuer token for the service's audience."""

    def __init__(
        self,
        key: str,
        audience: str,
        workloads: Collection[str],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._key = _signing_key(key)
        self._audience = audience
        self._workloads = frozenset(workloads)
        self._clock = clock

    def principal(self, token: str) -> Principal:
        parsed = parse(token)
        if parsed.header.get("alg") != ALGORITHM:
            raise IdentityRefused("the token's algorithm is not the local issuer's")
        expected = hmac.new(self._key, parsed.signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, parsed.signature):
            raise IdentityRefused("the token's signature does not verify")
        claims = parsed.claims
        check_claims(claims, issuer=LOCAL_ISSUER, audience=self._audience, now=self._clock())
        workload = claims.get("sub")
        if not isinstance(workload, str) or workload not in self._workloads:
            raise IdentityRefused("the token's workload is not one the service admits")
        return Principal(workload)
