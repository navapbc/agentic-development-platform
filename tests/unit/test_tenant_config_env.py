"""Settings files written from the composition root's eks output for tenant config validation."""

from __future__ import annotations

import json

from dotenv import dotenv_values
from scripts import tenant_config_env
from scripts.tenant_registry import TenantRecord

EKS = {
    "platform_environment": {"LOG_LEVEL": "INFO", "REGISTRY_MODE": "aws"},
    "image_settings": {
        "SEMGREP_IMAGE": "123.dkr.ecr.us-east-1.amazonaws.com/semgrep:1@sha256:aa",
        "RUNTIME_IMAGES": json.dumps({"checks-python": "123.dkr.ecr/checks-python:1"}),
        "OSV_SCANNER_IMAGE": "",
    },
}
RECORDS = [
    TenantRecord.from_dict(
        {"name": "adp", "description": "adp", "resources": {"secrets": {"arns": {"x": "arn:s"}}}}
    ),
    TenantRecord.from_dict(
        {"name": "beta", "description": "beta", "settings": {"TICKET_BACKEND": "rebar"}}
    ),
]


def test_the_deployment_settings_round_trip_through_the_written_files(tmp_path):
    tenant_config_env.write(tmp_path, tenant_config_env.settings_files(EKS, RECORDS))

    platform = dotenv_values(tmp_path / "platform.env")
    assert platform["REGISTRY_MODE"] == "aws"
    assert platform["SEMGREP_IMAGE"] == EKS["image_settings"]["SEMGREP_IMAGE"]
    assert json.loads(platform["RUNTIME_IMAGES"] or "") == {
        "checks-python": "123.dkr.ecr/checks-python:1"
    }
    assert "OSV_SCANNER_IMAGE" not in platform
    assert dotenv_values(tmp_path / "tenants" / "beta.env") == {"TICKET_BACKEND": "rebar"}
    assert dotenv_values(tmp_path / "tenants" / "adp.env") == {}
    assert "arn:s" not in "".join(p.read_text() for p in tmp_path.rglob("*.env"))


def test_a_value_holding_a_single_quote_survives_the_dotenv_round_trip(tmp_path):
    line = tenant_config_env.env_line("NOTE", "it's here")
    (tmp_path / "x.env").write_text(line + "\n")

    assert dotenv_values(tmp_path / "x.env") == {"NOTE": "it's here"}
