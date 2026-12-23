"""The sandbox transfer store encrypts each object it writes, and each object a presigned URL
writes, with the tenant's own key."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
from botocore.config import Config
from services.orchestration.sandbox_transfer import TransferStore
from tests.support import hermetic_settings

TENANT_KEY = "arn:aws:kms:us-east-1:111111111111:key/tenant-adp"
SSE = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": TENANT_KEY}


class _FakeS3:
    def __init__(self) -> None:
        self.puts: list[dict] = []
        self.uploads: list[tuple[str, str, str, dict | None]] = []

    def put_object(self, **kwargs: object) -> dict:
        self.puts.append(kwargs)
        return {}

    def upload_file(self, path: str, bucket: str, key: str, ExtraArgs=None) -> None:  # noqa: N803
        self.uploads.append((path, bucket, key, ExtraArgs))


def _settings(key: str = ""):
    settings = hermetic_settings(sandbox_transfer_bucket="transfer", tenant="adp")
    return settings.model_copy(update={"tenant_kms_key_arn": key}) if key else settings


def _signing_client():
    return boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="AKIAEXAMPLE",
        aws_secret_access_key="secret",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def test_the_worker_writes_job_objects_with_the_tenant_key(tmp_path: Path):
    client = _FakeS3()
    store = TransferStore(_settings(TENANT_KEY), client)
    archive = tmp_path / "job.tar"
    archive.write_bytes(b"job")

    store.put("tenants/adp/run/job/job.tar", b"job")
    store.put_file("tenants/adp/run/job/job.tar", archive)

    assert {k: client.puts[0][k] for k in SSE} == SSE
    assert client.uploads[0][3] == SSE


def test_a_worker_without_a_tenant_key_leaves_encryption_to_the_bucket(tmp_path: Path):
    client = _FakeS3()
    store = TransferStore(_settings(), client)
    archive = tmp_path / "job.tar"
    archive.write_bytes(b"job")

    store.put("tenants/adp/run/job/job.tar", b"job")
    store.put_file("tenants/adp/run/job/job.tar", archive)

    assert "SSEKMSKeyId" not in client.puts[0]
    assert client.uploads[0][3] is None
    assert store.kms_key_id == ""


def test_a_presigned_result_upload_signs_the_tenant_key_headers():
    store = TransferStore(_settings(TENANT_KEY), _signing_client())

    put = parse_qs(urlsplit(store.url("put_object", "tenants/adp/run/job/result.tar")).query)
    get = parse_qs(urlsplit(store.url("get_object", "tenants/adp/run/job/job.tar")).query)

    assert put["X-Amz-SignedHeaders"] == [
        "host;x-amz-server-side-encryption;x-amz-server-side-encryption-aws-kms-key-id"
    ]
    assert get["X-Amz-SignedHeaders"] == ["host"]
    assert store.kms_key_id == TENANT_KEY


def test_the_transfer_urls_name_the_bucket_host_on_aws_and_the_path_on_an_endpoint(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("AWS_USE_FIPS_ENDPOINT", "true")
    aws = _settings().model_copy(update={"sandbox_transfer_region": "us-east-1"})
    minio = aws.model_copy(update={"sandbox_transfer_endpoint_url": "http://minio:9000"})

    on_aws = urlsplit(TransferStore(aws).url("get_object", "tenants/adp/job.tar"))
    on_minio = urlsplit(TransferStore(minio).url("get_object", "tenants/adp/job.tar"))

    assert (on_aws.netloc, on_aws.path) == (
        "transfer.s3-fips.us-east-1.amazonaws.com",
        "/tenants/adp/job.tar",
    )
    assert (on_minio.netloc, on_minio.path) == ("minio:9000", "/transfer/tenants/adp/job.tar")
