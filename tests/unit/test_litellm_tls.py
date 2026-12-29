"""Issuing LiteLLM's certificate, storing it for EKS, and trusting it on the host."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from scripts import config, litellm_tls
from scripts import temporal_certs as certs
from scripts.slack_poster_tls import local_material

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl CLI")

ARNS = {"litellm_tls": "arn:litellm-tls"}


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


def test_the_issued_certificate_is_stored_for_the_cluster_name_clients_use(tmp_path) -> None:
    directory = _ca(tmp_path)
    assert litellm_tls.main(["issue", "--dir", str(directory)]) == 0
    secrets = _Secrets()

    litellm_tls.put(directory, ARNS, secrets)

    secret_id, value = secrets.writes[0]
    assert secret_id == "arn:litellm-tls"
    assert value["certificate"] == (directory / litellm_tls.CERTIFICATE).read_text()
    assert value["private_key"] == (directory / litellm_tls.KEY).read_text()


def test_a_certificate_for_another_name_is_not_stored(tmp_path) -> None:
    directory = _ca(tmp_path)
    certs.issue_server_certificate(
        directory,
        litellm_tls.CERTIFICATE,
        litellm_tls.KEY,
        ["litellm.other.svc.cluster.local"],
        repo_root=Path("/nonexistent-repository"),
    )

    with pytest.raises(certs.CertificateError, match="does not name"):
        litellm_tls.put(directory, ARNS, _Secrets())


def test_put_before_the_apply_refuses_to_write(tmp_path) -> None:
    with pytest.raises(certs.CertificateError, match="no litellm_tls"):
        litellm_tls.put(tmp_path, {}, _Secrets())


def test_a_host_client_verifies_litellm_with_the_local_ca(monkeypatch) -> None:
    monkeypatch.delenv("PLATFORM_IN_CONTAINER", raising=False)
    assert config.litellm_verify() is True

    material = local_material(["litellm"], leaf="litellm")

    verify = config.litellm_verify()
    assert isinstance(verify, str)
    assert Path(verify).read_text() == material.ca
    monkeypatch.setenv("PLATFORM_IN_CONTAINER", "1")
    assert config.litellm_verify() is True
