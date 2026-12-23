"""Verify an AWS outbound web identity token that an ECS task or Lambda function presents.

A platform caller outside the cluster obtains the token from sts:GetWebIdentityToken for the
service's audience. Its issuer is the account's outbound federation issuer, and its subject is
the ARN of the calling IAM role. The token is admitted only when its signature verifies against
a key the issuer publishes, its issuer and audience are the service's, it has not expired, and
its role is one the service names, which yields that role's platform principal.

The issuer's keys are cached for an hour. A token naming a key the cache lacks fetches the keys
again, at most once a minute, so tokens with made-up key IDs cannot drive a fetch per request.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from services.identity import IdentityRefused, IdentityUnavailable, Principal
from services.identity.jws import b64url_decode, check_claims, parse

JWKS_PATH = "/.well-known/jwks.json"
JWKS_TIMEOUT_SECONDS = 5.0
JWKS_MAX_AGE_SECONDS = 3600.0
JWKS_MIN_REFETCH_SECONDS = 60.0
ES384_COORDINATE_BYTES = 48


@dataclass(frozen=True)
class _Key:
    algorithm: str
    public_key: rsa.RSAPublicKey | ec.EllipticCurvePublicKey

    def verify(self, signature: bytes, signing_input: bytes) -> None:
        if isinstance(self.public_key, rsa.RSAPublicKey):
            self.public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
            return
        if len(signature) != 2 * ES384_COORDINATE_BYTES:
            raise InvalidSignature
        r = int.from_bytes(signature[:ES384_COORDINATE_BYTES], "big")
        s = int.from_bytes(signature[ES384_COORDINATE_BYTES:], "big")
        self.public_key.verify(encode_dss_signature(r, s), signing_input, ec.ECDSA(hashes.SHA384()))


def _integer(value: object) -> int:
    if not isinstance(value, str):
        raise ValueError("a key parameter is not a string")
    return int.from_bytes(b64url_decode(value), "big")


def _key(jwk: Mapping[str, Any]) -> _Key | None:
    """Read one published key, or None for a key this verifier does not use."""
    if jwk.get("use", "sig") != "sig":
        return None
    if jwk.get("kty") == "RSA" and jwk.get("alg", "RS256") == "RS256":
        numbers = rsa.RSAPublicNumbers(_integer(jwk.get("e")), _integer(jwk.get("n")))
        return _Key("RS256", numbers.public_key())
    if jwk.get("kty") == "EC" and jwk.get("crv") == "P-384" and jwk.get("alg", "ES384") == "ES384":
        numbers = ec.EllipticCurvePublicNumbers(
            _integer(jwk.get("x")), _integer(jwk.get("y")), ec.SECP384R1()
        )
        return _Key("ES384", numbers.public_key())
    return None


class AwsWebIdentityVerifier:
    """Name the platform workload whose IAM role presented an outbound web identity token."""

    def __init__(
        self,
        issuer: str,
        audience: str,
        roles: Mapping[str, str],
        *,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """``roles`` maps each admitted IAM role ARN to its platform workload name."""
        self._issuer = issuer.rstrip("/")
        self._audience = audience
        self._roles = dict(roles)
        self._client = client or httpx.Client(timeout=JWKS_TIMEOUT_SECONDS)
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, _Key] = {}
        self._fetched_at: float | None = None

    def principal(self, token: str) -> Principal:
        parsed = parse(token)
        kid = parsed.header.get("kid")
        if not isinstance(kid, str):
            raise IdentityRefused("the token names no signing key")
        key = self._key(kid)
        if key is None:
            raise IdentityRefused("the token's signing key is not one the issuer publishes")
        if parsed.header.get("alg") != key.algorithm:
            raise IdentityRefused("the token's algorithm is not its signing key's")
        try:
            key.verify(parsed.signature, parsed.signing_input)
        except InvalidSignature as exc:
            raise IdentityRefused("the token's signature does not verify") from exc
        claims = parsed.claims
        check_claims(claims, issuer=self._issuer, audience=self._audience, now=self._clock())
        workload = self._roles.get(str(claims.get("sub") or ""))
        if workload is None:
            raise IdentityRefused("the token's role is not one the service admits")
        return Principal(workload)

    def _key(self, kid: str) -> _Key | None:
        with self._lock:
            now = self._clock()
            age = None if self._fetched_at is None else now - self._fetched_at
            stale = age is None or age >= JWKS_MAX_AGE_SECONDS
            may_refetch = age is None or age >= JWKS_MIN_REFETCH_SECONDS
            if stale or (kid not in self._keys and may_refetch):
                self._keys = self._fetch()
                self._fetched_at = now
            return self._keys.get(kid)

    def _fetch(self) -> dict[str, _Key]:
        try:
            response = self._client.get(f"{self._issuer}{JWKS_PATH}")
            response.raise_for_status()
            published = response.json().get("keys")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise IdentityUnavailable(
                f"the issuer's keys could not be fetched: {type(exc).__name__}"
            ) from exc
        if not isinstance(published, list):
            raise IdentityUnavailable("the issuer's key set has no keys")
        keys: dict[str, _Key] = {}
        for jwk in published:
            if not isinstance(jwk, Mapping) or not isinstance(jwk.get("kid"), str):
                continue
            try:
                key = _key(jwk)
            except ValueError:
                continue
            if key is not None:
                keys[jwk["kid"]] = key
        return keys
