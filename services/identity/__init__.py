"""Verify the workload identity of a caller of a platform service.

A pod presents a projected service account token for the service's audience, which a Kubernetes
TokenReview verifies. An ECS task or Lambda function presents an AWS outbound web identity token,
which is verified against the keys its issuer publishes. A Compose service of the local stack
presents a token from the local issuer, whose key only the local platform settings hold. Every
verifier yields a Principal, which names the caller's tenant, or no tenant for a platform
workload, and refuses any other token. A service takes the tenant from the Principal and never
from the request.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Principal:
    """A verified caller. ``tenant`` is None for a platform workload."""

    workload: str
    tenant: str | None = None


class IdentityRefused(Exception):
    """The presented token does not identify a caller the service admits."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class IdentityUnavailable(Exception):
    """The token could not be verified, because the verifying authority did not answer."""
