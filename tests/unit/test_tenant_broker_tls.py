"""Issuing the tenant broker's certificate and storing it for EKS."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from scripts import temporal_certs as certs
from scripts import tenant_broker_tls

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl CLI")

ARNS = {"tenant_broker_tls": "arn:tenant-broker-tls"}
LOAD_BALANCER_NAME = "tenant-broker.platform.internal"


class _Secrets:
    def __init__(self) -> None:
        self.writes: list[tuple[str, dict]] = []

    def put_secret_value(self, SecretId: str, SecretString: str) -> None:  # noqa: N803
        self.writes.append((SecretId, json.loads(SecretString)))


def _ca(tmp_path: Path) -> Path:
    directory = tmp_path / "tls"
    certs.generate(
        directory,
        frontend_names=["frontend.temporal.internal"],
        internode_names=["internode.temporal.internal"],
        frontend=False,
        repo_root=Path("/nonexistent-repository"),
    )
    return directory


def test_the_certificate_for_the_cluster_and_load_balancer_names_is_stored(tmp_path) -> None:
    directory = _ca(tmp_path)
    issued = tenant_broker_tls.main(
        ["issue", "--dir", str(directory), "--name", LOAD_BALANCER_NAME]
    )
    secrets = _Secrets()

    tenant_broker_tls.put(directory, LOAD_BALANCER_NAME, ARNS, secrets)

    assert issued == 0
    secret_id, value = secrets.writes[0]
    assert secret_id == "arn:tenant-broker-tls"
    assert value["certificate"] == (directory / tenant_broker_tls.CERTIFICATE).read_text()
    assert value["private_key"] == (directory / tenant_broker_tls.KEY).read_text()


def test_a_certificate_without_the_load_balancer_name_is_not_stored(tmp_path) -> None:
    directory = _ca(tmp_path)
    certs.issue_server_certificate(
        directory,
        tenant_broker_tls.CERTIFICATE,
        tenant_broker_tls.KEY,
        tenant_broker_tls.cluster_names(),
        repo_root=Path("/nonexistent-repository"),
    )

    with pytest.raises(certs.CertificateError, match="does not name"):
        tenant_broker_tls.put(directory, LOAD_BALANCER_NAME, ARNS, _Secrets())
