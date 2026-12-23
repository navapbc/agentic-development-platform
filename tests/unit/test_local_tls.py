"""The Compose services' certificates from the local CA and the refusal to start without them."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID
from dotenv import dotenv_values
from scripts import local_tls
from scripts.local_tls import (
    LEAVES,
    host_environment,
    issue,
    missing_certificates,
    plaintext_settings,
)
from scripts.slack_poster_tls import CA_KEY

REPO_ROOT = Path(__file__).resolve().parents[2]
ADDRESS = "host.docker.internal"


def _certificate(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def _names(certificate: x509.Certificate) -> set[str]:
    sans = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return {str(name) for name in sans.get_values_for_type(x509.DNSName)} | {
        str(address) for address in sans.get_values_for_type(x509.IPAddress)
    }


def test_each_service_holds_the_ca_and_its_own_certificates_alone(tmp_path: Path) -> None:
    issue(ADDRESS, directory=tmp_path / "tls", ca_directory=tmp_path / "ca")

    ca = _certificate(tmp_path / "ca" / "ca.pem")
    for leaf in LEAVES:
        directory = tmp_path / "tls" / leaf.service
        certificate = _certificate(directory / f"{leaf.name}.pem")
        key = directory / f"{leaf.name}-key.pem"
        assert certificate.issuer == ca.subject
        assert {leaf.service, "localhost", "127.0.0.1"} <= _names(certificate)
        assert (ADDRESS in _names(certificate)) is leaf.published
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        assert _certificate(directory / "ca.pem") == ca
    held = {path.name for path in (tmp_path / "tls").rglob("*") if path.is_file()}
    assert CA_KEY not in held
    assert sorted(path.name for path in (tmp_path / "tls" / "ca").iterdir()) == ["ca.pem"]


def test_only_the_temporal_internode_certificate_authenticates_a_client(tmp_path: Path) -> None:
    issue(ADDRESS, directory=tmp_path / "tls", ca_directory=tmp_path / "ca")

    def usages(service: str, name: str) -> list[x509.ObjectIdentifier]:
        certificate = _certificate(tmp_path / "tls" / service / f"{name}.pem")
        return list(certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)

    assert ExtendedKeyUsageOID.CLIENT_AUTH in usages("temporal", "internode")
    assert usages("temporal", "frontend") == [ExtendedKeyUsageOID.SERVER_AUTH]


def test_a_second_issue_keeps_the_certificates_and_a_new_address_replaces_the_published_ones(
    tmp_path: Path,
) -> None:
    directories = {"directory": tmp_path / "tls", "ca_directory": tmp_path / "ca"}
    issue(ADDRESS, **directories)
    postgres = tmp_path / "tls" / "postgres" / "postgres.pem"
    redis = tmp_path / "tls" / "redis" / "redis.pem"
    first = postgres.read_bytes(), redis.read_bytes()

    issue(ADDRESS, **directories)
    assert (postgres.read_bytes(), redis.read_bytes()) == first

    issue("172.17.0.1", **directories)
    assert postgres.read_bytes() != first[0]
    assert "172.17.0.1" in _names(_certificate(postgres))
    assert redis.read_bytes() == first[1]


def test_a_missing_or_foreign_certificate_is_named(tmp_path: Path) -> None:
    directories = {"directory": tmp_path / "tls", "ca_directory": tmp_path / "ca"}
    assert missing_certificates(ADDRESS, **directories) == [str(tmp_path / "ca" / "ca.pem")]

    issue(ADDRESS, **directories)
    assert missing_certificates(ADDRESS, **directories) == []

    (tmp_path / "tls" / "minio" / "minio.pem").unlink()
    assert missing_certificates(ADDRESS, **directories) == [
        str(tmp_path / "tls" / "minio" / "minio.pem")
    ]
    assert str(tmp_path / "tls" / "postgres" / "postgres.pem") in missing_certificates(
        "172.17.0.1", **directories
    )


def test_the_example_settings_select_no_plain_connection() -> None:
    example = dotenv_values(REPO_ROOT / "config" / "local" / "platform.env.example")

    assert plaintext_settings(("platform.env", example), {}) == []


def test_a_plain_or_unverified_setting_is_named() -> None:
    platform = {"LANGFUSE_HOST": "http://langfuse-web:3000", "GATE_REGISTRY_TLS_VERIFY": "false"}
    tenant = {"EVIDENCE_OBJECT_STORE_ENDPOINT_URL": "http://minio:9000"}

    assert plaintext_settings(("platform.env", platform), {"adp.env": tenant}) == [
        "platform.env sets LANGFUSE_HOST to an http:// address. Use https://.",
        "platform.env sets GATE_REGISTRY_TLS_VERIFY=false. Set it to true.",
        "adp.env sets EVIDENCE_OBJECT_STORE_ENDPOINT_URL to an http:// address. Use https://.",
        "platform.env needs PGSSLMODE=verify-full.",
        "platform.env needs TEMPORAL_TLS_SERVER_NAME=temporal.",
    ]


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(local_tls, "missing_certificates", lambda address: [])
    monkeypatch.setattr(local_tls, "_settings_files", lambda: (("platform.env", {}), {}))
    monkeypatch.setattr(local_tls, "plaintext_settings", lambda platform, tenants: [])
    return tmp_path


def test_a_plain_rebar_store_endpoint_is_named_with_its_https_address(config_dir: Path) -> None:
    store = config_dir / "rebar-store-aws-config"
    store.write_text(
        "[profile rebar-tickets-reader]\nendpoint_url = http://minio:9000\n\n"
        "[profile rebar-tickets-writer]\nendpoint_url = http://minio:9000\n"
    )

    assert local_tls.problems(ADDRESS) == [
        f"{store} sets endpoint_url to http://minio:9000. Use https://minio:9000."
    ]


def test_an_https_or_missing_rebar_store_endpoint_is_not_named(config_dir: Path) -> None:
    assert local_tls.problems(ADDRESS) == []

    (config_dir / "rebar-store-aws-config").write_text("endpoint_url = https://minio:9000\n")
    assert local_tls.problems(ADDRESS) == []


def test_a_host_command_verifies_against_the_ca_once_it_is_issued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_tls.SYSTEM_ROOTS_SETTING, raising=False)
    directories = {"directory": tmp_path / "tls", "ca_directory": tmp_path / "ca"}
    assert host_environment(tmp_path / "tls") == {}

    issue(ADDRESS, **directories)
    environment = host_environment(tmp_path / "tls")

    ca = str(tmp_path / "tls" / "ca" / "ca.pem")
    assert environment["PGSSLMODE"] == "verify-full"
    assert environment["PGSSLROOTCERT"] == environment["TEMPORAL_TLS_CA"] == ca
    bundle = Path(environment["SSL_CERT_FILE"]).read_text(encoding="utf-8")
    assert bundle.endswith((tmp_path / "ca" / "ca.pem").read_text(encoding="utf-8"))
    assert bundle.count("BEGIN CERTIFICATE") > 1
