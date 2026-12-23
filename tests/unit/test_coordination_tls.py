"""Issuing the coordination service's certificate and storing it for EKS."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from scripts import coordination_tls
from scripts import temporal_certs as certs

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl CLI")

ARNS = {"coordination_tls": "arn:coordination-tls"}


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


def test_the_certificate_for_the_cluster_name_is_stored(tmp_path) -> None:
    directory = _ca(tmp_path)
    issued = coordination_tls.main(["issue", "--dir", str(directory)])
    secrets = _Secrets()

    coordination_tls.put(directory, ARNS, secrets)

    assert issued == 0
    secret_id, value = secrets.writes[0]
    assert secret_id == "arn:coordination-tls"
    assert value["certificate"] == (directory / coordination_tls.CERTIFICATE).read_text()
    assert value["private_key"] == (directory / coordination_tls.KEY).read_text()


def test_a_certificate_without_the_cluster_name_is_not_stored(tmp_path) -> None:
    directory = _ca(tmp_path)
    certs.issue_server_certificate(
        directory,
        coordination_tls.CERTIFICATE,
        coordination_tls.KEY,
        ["coordination.elsewhere.internal"],
        repo_root=Path("/nonexistent-repository"),
    )

    with pytest.raises(certs.CertificateError, match="does not name"):
        coordination_tls.put(directory, ARNS, _Secrets())
