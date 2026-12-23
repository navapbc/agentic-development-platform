"""The kubeconfig the local Temporal server reviews pods' service account tokens with."""

from __future__ import annotations

import stat

from scripts import temporal_kubeconfig


def test_the_kubeconfig_reaches_the_api_server_through_the_compose_address_under_its_name() -> None:
    config = temporal_kubeconfig.compose_kubeconfig(
        server="https://kubernetes.docker.internal:6443",
        ca_data="Q0EK",
        token="reviewer-token",
        compose_address="host.docker.internal",
    )

    [cluster] = config["clusters"]
    assert cluster["cluster"] == {
        "server": "https://host.docker.internal:6443",
        "certificate-authority-data": "Q0EK",
        "tls-server-name": "kubernetes.docker.internal",
    }
    [user] = config["users"]
    assert user["user"] == {"token": "reviewer-token"}
    [context] = config["contexts"]
    assert config["current-context"] == context["name"]
    assert context["context"] == {"cluster": cluster["name"], "user": user["name"]}


def test_an_api_server_named_by_address_is_verified_under_localhost() -> None:
    config = temporal_kubeconfig.compose_kubeconfig(
        server="https://127.0.0.1:6443",
        ca_data="Q0EK",
        token="reviewer-token",
        compose_address="host.docker.internal",
    )

    assert config["clusters"][0]["cluster"]["tls-server-name"] == "localhost"


def test_the_kubeconfig_is_written_readable_by_its_owner_only(tmp_path) -> None:
    path = tmp_path / "temporal-token-review" / "kubeconfig"

    temporal_kubeconfig.write_kubeconfig({"apiVersion": "v1"}, path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "apiVersion: v1" in path.read_text(encoding="utf-8")
