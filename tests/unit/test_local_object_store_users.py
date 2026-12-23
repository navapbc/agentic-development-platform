"""Each local tenant's MinIO user reaches only the tenant's prefix of the object store buckets."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
SCRIPT = REPOSITORY / "scripts" / "local_object_store_users.sh"
STUB_MC = """#!/bin/sh
printf '%s\\n' "$*" >> "$MC_LOG/calls"
case "$1 $2 $3" in
  "admin policy create") cp "$6" "$MC_LOG/$5.json" ;;
  "admin policy attach") touch "$MC_LOG/attached-$7" ;;
  "admin user info")
    if [ -e "$MC_LOG/attached-$5" ]; then
      printf '{"status":"success","policyName":"tenant-%s-object-store"}\\n' "${5#tenant-}"
    else
      printf '{"status":"success"}\\n'
    fi ;;
esac
"""


def _login(tenant: str, secret: str) -> str:
    return (
        f"EVIDENCE_OBJECT_STORE_ACCESS_KEY=tenant-{tenant}\n"
        f"EVIDENCE_OBJECT_STORE_SECRET_KEY={secret}\n"
        f"SANDBOX_TRANSFER_ACCESS_KEY=tenant-{tenant}\n"
        f'SANDBOX_TRANSFER_SECRET_KEY="{secret}"\n'
    )


def _run(tmp_path: Path, tenants: dict[str, str], evidence_bucket: str = "evidence"):
    directory = tmp_path / "tenants"
    directory.mkdir(exist_ok=True)
    for name, text in tenants.items():
        (directory / f"{name}.env").write_text(text)
        (directory / name).mkdir(exist_ok=True)
    log = tmp_path / "log"
    log.mkdir(exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "mc").write_text(STUB_MC)
    (bin_dir / "mc").chmod(0o755)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "MC_LOG": str(log),
        "TENANTS_DIR": str(directory),
        "WORK_DIR": str(work),
        "MINIO_URL": "http://minio:9000",
        "MINIO_ROOT_USER": "minio",
        "MINIO_ROOT_PASSWORD": "minio-root-password",
        "EVIDENCE_OBJECT_STORE_BUCKET": evidence_bucket,
        "SANDBOX_TRANSFER_BUCKET": "sandbox-transfer",
    }
    result = subprocess.run(
        ["sh", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
    )
    calls = (log / "calls").read_text().splitlines() if (log / "calls").exists() else []
    return result, calls, log


def _grants(policy: dict) -> dict[str, set[str]]:
    grants: dict[str, set[str]] = {}
    for statement in policy["Statement"]:
        assert statement["Effect"] == "Allow" and "Condition" not in statement
        for resource in statement["Resource"]:
            grants.setdefault(resource, set()).update(statement["Action"])
    return grants


def test_each_tenant_user_reaches_only_its_own_prefix_and_a_rerun_changes_nothing(tmp_path):
    tenants = {
        "adp": _login("adp", "adp-secret"),
        "beta": _login("beta", "beta-secret"),
        "tenant.example": _login("example", "change-me-locally"),
    }

    result, calls, log = _run(tmp_path, tenants)
    rerun, again, _ = _run(tmp_path, tenants)

    assert result.returncode == 0, result.stderr
    assert rerun.returncode == 0, rerun.stderr
    assert "alias set platform http://minio:9000 minio minio-root-password" in calls
    for tenant in ("adp", "beta"):
        policy = json.loads((log / f"tenant-{tenant}-object-store.json").read_text())
        assert _grants(policy) == {
            f"arn:aws:s3:::evidence/tenants/{tenant}/*": {
                "s3:GetObject",
                "s3:PutObject",
                "s3:GetObjectRetention",
                "s3:PutObjectRetention",
            },
            "arn:aws:s3:::evidence": {"s3:HeadBucket", "s3:GetBucketObjectLockConfiguration"},
            f"arn:aws:s3:::sandbox-transfer/tenants/{tenant}/*": {
                "s3:GetObject",
                "s3:PutObject",
                "s3:DeleteObject",
                "s3:AbortMultipartUpload",
            },
        }
        assert f"admin user add platform tenant-{tenant} {tenant}-secret" in calls
        attach = f"admin policy attach platform tenant-{tenant}-object-store --user tenant-{tenant}"
        assert calls.count(attach) == 1
        assert again.count(attach) == 1
    assert not [call for call in calls if "example" in call]


def test_without_an_evidence_bucket_a_tenant_user_reaches_only_its_transfer_prefix(tmp_path):
    result, _, log = _run(tmp_path, {"adp": _login("adp", "adp-secret")}, evidence_bucket="")

    assert result.returncode == 0, result.stderr
    policy = json.loads((log / "tenant-adp-object-store.json").read_text())
    assert set(_grants(policy)) == {"arn:aws:s3:::sandbox-transfer/tenants/adp/*"}


@pytest.mark.parametrize(
    ("beta", "reason"),
    [
        (_login("beta", ""), "scripts.local_secrets"),
        (_login("beta", "change-me-locally"), "scripts.local_secrets"),
        (_login("adp", "beta-secret"), "Set it to tenant-beta"),
        (
            _login("beta", "beta-secret").replace(
                "EVIDENCE_OBJECT_STORE_SECRET_KEY=beta-secret", "EVIDENCE_OBJECT_STORE_SECRET_KEY=x"
            ),
            "Set them to one value",
        ),
    ],
)
def test_a_tenant_without_a_login_of_its_own_is_refused_before_any_user_changes(
    tmp_path, beta, reason
):
    result, calls, _ = _run(tmp_path, {"adp": _login("adp", "adp-secret"), "beta": beta})

    assert result.returncode != 0
    assert "config/local/tenants/beta.env" in result.stderr and reason in result.stderr
    assert not [call for call in calls if call.startswith("admin")]
