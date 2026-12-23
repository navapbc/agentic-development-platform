"""The object store a sandbox job's inputs and results pass through.

A builder pod started from a SandboxClaim receives no exec session, so the worker places the job's
inputs in this store and hands the pod a presigned URL to read them and another to write its
result. Each URL covers one object and one method for TRANSFER_URL_SECONDS. Keys sit under the
tenant's prefix, which the bucket policy confines each tenant's workers to, and the bucket expires
every object after a day in case a run dies before it deletes its own.

A tenant worker encrypts every object with its tenant's own key, the objects it writes and the
result a pod writes through its presigned URL, which signs the encryption headers the pod must
send. A worker without a tenant key, as in the local stack, leaves encryption to the bucket.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.config import Settings, get_settings

TRANSFER_URL_SECONDS = 3600


class TransferError(RuntimeError):
    """The transfer store is not configured or refused an operation."""


@dataclass(frozen=True)
class TransferKeys:
    job: str
    result: str


def keys_for(tenant: str, execution_id: str, job: str) -> TransferKeys:
    prefix = f"tenants/{tenant or 'platform'}/{execution_id or 'run'}/{job}"
    return TransferKeys(job=f"{prefix}/job.tar", result=f"{prefix}/result.tar")


class TransferStore:
    def __init__(self, settings: Settings | None = None, client: Any = None) -> None:
        self._settings = settings or get_settings()
        self._client = client

    @property
    def bucket(self) -> str:
        bucket = self._settings.sandbox_transfer_bucket
        if not bucket:
            raise TransferError(
                "SANDBOX_TRANSFER_BUCKET is empty, so no sandbox job can receive its inputs. Set "
                "it to the transfer bucket, MinIO's sandbox-transfer bucket locally."
            )
        return bucket

    def _s3(self) -> Any:
        if self._client is None:
            from botocore.config import Config
            from scripts.aws_clients import s3_client

            s = self._settings
            # MinIO serves the bucket only by path, and the S3 FIPS endpoints only by virtual host.
            style = "path" if s.sandbox_transfer_endpoint_url else "virtual"
            self._client = s3_client(
                region=s.sandbox_transfer_region or s.aws_region,
                endpoint_url=s.sandbox_transfer_endpoint_url,
                access_key=s.sandbox_transfer_access_key,
                secret_key=s.sandbox_transfer_secret_key,
                config=Config(signature_version="s3v4", s3={"addressing_style": style}),
            )
        return self._client

    @property
    def private_endpoint(self) -> bool:
        """Whether the store is a custom endpoint, MinIO locally, whose certificate the platform CA
        issued rather than a public CA."""
        return bool(self._settings.sandbox_transfer_endpoint_url)

    @property
    def kms_key_id(self) -> str:
        return self._settings.tenant_kms_key_arn

    def _encryption(self) -> dict[str, str]:
        key = self.kms_key_id
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": key} if key else {}

    def put(self, key: str, body: bytes) -> None:
        self._s3().put_object(Bucket=self.bucket, Key=key, Body=body, **self._encryption())

    def put_file(self, key: str, path: Path) -> None:
        self._s3().upload_file(str(path), self.bucket, key, ExtraArgs=self._encryption() or None)

    def get(self, key: str) -> bytes | None:
        """Return the object's bytes, or None when the job has not written it."""
        from botocore.exceptions import ClientError

        try:
            return self._s3().get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def delete(self, *keys: str) -> None:
        for key in keys:
            self._s3().delete_object(Bucket=self.bucket, Key=key)

    def url(self, method: str, key: str, seconds: int = TRANSFER_URL_SECONDS) -> str:
        """Return a presigned URL that performs `method`, get_object or put_object, on the key.

        A put_object URL signs the tenant key's encryption headers, which the upload must send.
        """
        encryption = self._encryption() if method == "put_object" else {}
        return self._s3().generate_presigned_url(
            method,
            Params={"Bucket": self.bucket, "Key": key, **encryption},
            ExpiresIn=seconds,
        )
