"""Read and check the compact JWS form of a JSON Web Token.

Each verifier checks the signature itself, because each one pins the algorithms and keys it
accepts.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from services.identity import IdentityRefused

CLOCK_SKEW_SECONDS = 30


@dataclass(frozen=True)
class CompactToken:
    header: Mapping[str, Any]
    claims: Mapping[str, Any]
    signing_input: bytes
    signature: bytes


def b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def parse(token: str) -> CompactToken:
    parts = token.split(".")
    if len(parts) != 3:
        raise IdentityRefused("the token is not a signed JSON Web Token")
    try:
        header = json.loads(b64url_decode(parts[0]))
        claims = json.loads(b64url_decode(parts[1]))
        signature = b64url_decode(parts[2])
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    except (ValueError, binascii.Error) as exc:
        raise IdentityRefused("the token is not a signed JSON Web Token") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise IdentityRefused("the token is not a signed JSON Web Token")
    return CompactToken(header, claims, signing_input, signature)


def check_claims(claims: Mapping[str, Any], *, issuer: str, audience: str, now: float) -> None:
    """Refuse a token from another issuer, for another audience, or past its expiry."""
    if claims.get("iss") != issuer:
        raise IdentityRefused("the token is from another issuer")
    audiences = claims.get("aud")
    named = audiences == audience or (isinstance(audiences, list) and audience in audiences)
    if not named:
        raise IdentityRefused("the token is for another audience")
    expiry = claims.get("exp")
    if isinstance(expiry, bool) or not isinstance(expiry, int | float):
        raise IdentityRefused("the token has no expiry")
    if now >= expiry + CLOCK_SKEW_SECONDS:
        raise IdentityRefused("the token has expired")
