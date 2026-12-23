"""The tenant uploads the management plane validates, activates, and imports.

A tenant's people upload to tenants/<tenant>/uploads/ of the tenant config bucket under the
tenant's upload identity, encrypted with the tenant's key:

- bundle.json, a JSON object of the bundle's files, each <name>.yaml and its text
- secrets.env, the values of the tenant's own secrets, each key one of secret_upload_keys()

Each upload's Object Created event reaches the management plane's SQS queue through EventBridge.
UploadConsumer starts one TenantUploadWorkflow per uploaded object version. The workflow
validates a bundle with the checks a worker runs and the claims of the other tenants, and only
then writes it under tenants/<tenant>/ as the active bundle with the platform's role, encrypted
with the tenant's key the registry records, which only that tenant's roles decrypt. It writes
each secret the tenant owns to the tenant's Secrets Manager path, and refuses any other key by
name. It then deletes the uploaded version, so none remains under the upload key, and posts the
result, which names keys and never values, to the tenant's channel.

An activated bundle's image_publishing and ticket_sync sections in github.yaml bind the
repositories they opt in to the tenant's CI roles, and the result names the role each repository
binds through or why it is refused.

A bundle whose tickets.yaml has a store section activates with its store and roles set to the
tenant's ticket store that the registry records, the tenant's folder of the platform ticket bucket
and its reader and writer roles, whatever the upload names there.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Protocol

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from services.tenant_admin import TASK_QUEUE, model
    from services.tenant_admin.ci_bindings import CiBindings, OptIns

log = logging.getLogger(__name__)

BUNDLE_UPLOAD = "bundle.json"
SECRETS_UPLOAD = "secrets.env"
UPLOAD_TAG = "tenant-upload=1"
MAX_UPLOAD_BYTES = 1 << 20
_UPLOAD_KEY = re.compile(r"^tenants/([a-z][a-z0-9]{1,15})/uploads/([^/]+)$")
_BUNDLE_FILE = re.compile(r"^[a-z][a-z0-9_]*\.yaml$")
_STEP = timedelta(minutes=10)
_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=10,
    non_retryable_error_types=[model.REFUSED],
)


def upload_key(tenant: str, name: str) -> str:
    return f"tenants/{tenant}/uploads/{name}"


@dataclass
class Upload:
    tenant: str
    name: str
    version_id: str

    @property
    def key(self) -> str:
        return upload_key(self.tenant, self.name)


@dataclass
class UploadResult:
    tenant: str
    name: str
    activated: bool = False
    imported: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    problem: str = ""
    bindings: list[str] = field(default_factory=list)

    def message(self) -> str:
        if self.name == BUNDLE_UPLOAD:
            if self.activated:
                return " ".join(
                    [
                        f"The configuration bundle uploaded for tenant {self.tenant} is active.",
                        *self.bindings,
                    ]
                )
            return (
                f"The configuration bundle uploaded for tenant {self.tenant} was refused, and the "
                f"active bundle is unchanged. {self.problem}"
            )
        lines = []
        if self.imported:
            lines.append(
                f"The secrets.env uploaded for tenant {self.tenant} set {', '.join(self.imported)}."
            )
        if self.refused:
            lines.append(
                f"It refused {', '.join(self.refused)}, which tenant {self.tenant} does not own. "
                "A tenant uploads only its own secrets, never a platform setting."
            )
        if self.problem:
            lines.append(f"The upload for tenant {self.tenant} was refused. {self.problem}")
        return " ".join(lines) or f"The secrets.env uploaded for tenant {self.tenant} set nothing."


class ResultPoster(Protocol):
    async def post(self, tenant: str, text: str) -> None:
        """Post the text to the tenant's channel."""
        ...


class _Refused(Exception):
    """The upload can never be processed as it stands."""


@workflow.defn(name="TenantUploadWorkflow")
class TenantUploadWorkflow:
    """Import or activate one uploaded object version, delete it, and post the result."""

    @workflow.run
    async def run(self, upload: Upload) -> UploadResult:
        try:
            result = await workflow.execute_activity(
                "import_upload",
                upload,
                start_to_close_timeout=_STEP,
                retry_policy=_RETRY,
                result_type=UploadResult,
            )
        except ActivityError:
            result = UploadResult(
                upload.tenant,
                upload.name,
                problem="The platform could not process it. Upload it again.",
            )
        await workflow.execute_activity(
            "delete_upload", upload, start_to_close_timeout=_STEP, retry_policy=_RETRY
        )
        await workflow.execute_activity(
            "post_upload_result", result, start_to_close_timeout=_STEP, retry_policy=_RETRY
        )
        return result


UPLOAD_WORKFLOWS = (TenantUploadWorkflow,)


def platform_ticket_store(files: Mapping[str, str], store: Any) -> dict[str, str]:
    """Return the bundle files with the store and roles of a tickets.yaml that syncs its store
    naming the ticket store the registry records, the platform ticket bucket at the tenant's
    prefix, the profiles the deploy renders, and the tenant's reader and writer roles. A record
    without a prefix, or a bundle whose tickets.yaml is absent or has no store section, keeps
    the files as they are."""
    import yaml
    from scripts.eks_render import REBAR_PROFILES

    text = files.get("tickets.yaml")
    if text is None or not isinstance(store, Mapping) or not store.get("prefix"):
        return dict(files)
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict) or "store" not in raw:
        return dict(files)
    named = raw["store"] if isinstance(raw["store"], dict) else {}
    raw["store"] = {
        **named,
        "bucket": str(store["bucket"]),
        "prefix": str(store["prefix"]),
        "reader_profile": REBAR_PROFILES["reader"],
        "writer_profile": REBAR_PROFILES["writer"],
    }
    raw["roles"] = {
        "read_only": str(store["reader_role_arn"]),
        "write": str(store["writer_role_arn"]),
    }
    return {**files, "tickets.yaml": yaml.safe_dump(raw, sort_keys=False)}


def secret_values(text: str) -> dict[str, str | None]:
    from dotenv import dotenv_values

    return dict(dotenv_values(stream=io.StringIO(text)))


def secret_upload_keys() -> frozenset[str]:
    """The secrets.env keys an upload may set, the tenant's own credentials and the signing
    secrets of its GitHub and Jira webhooks."""
    from scripts.tenant_registry import DEFAULT_SECRETS, WEBHOOK_SECRETS

    return frozenset(key.upper() for key in (*DEFAULT_SECRETS, *WEBHOOK_SECRETS))


def refused_secret_keys(text: str) -> list[str]:
    """The keys of a secrets.env text an import refuses by name, sorted."""
    allowed = secret_upload_keys()
    return sorted(name.upper() for name in secret_values(text) if name.upper() not in allowed)


class UploadActivities:
    def __init__(
        self,
        *,
        registry: Any,
        settings: Any,
        bucket: str,
        s3: Any,
        secrets: Any,
        poster: ResultPoster,
        ci: CiBindings | None = None,
    ) -> None:
        self._registry = registry
        self._settings = settings
        self._bucket = bucket
        self._s3 = s3
        self._secrets = secrets
        self._poster = poster
        self._ci = ci

    def all(self) -> list[Any]:
        return [self.import_upload, self.delete_upload, self.post_upload_result]

    def _read(self, upload: Upload) -> str:
        from scripts.tenant_registry import error_code

        try:
            answer = self._s3.get_object(
                Bucket=self._bucket, Key=upload.key, VersionId=upload.version_id
            )
        except Exception as exc:
            if error_code(exc) in {"NoSuchKey", "NoSuchVersion"}:
                raise _Refused("It expired before the platform read it. Upload it again.") from exc
            raise
        if int(answer.get("ContentLength", 0)) > MAX_UPLOAD_BYTES:
            raise _Refused(f"It is larger than {MAX_UPLOAD_BYTES} bytes.")
        try:
            return answer["Body"].read().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _Refused("It is not UTF-8 text.") from exc

    def _resources(self, tenant: str) -> tuple[dict[str, Any], dict[str, str]]:
        stored = self._registry.read(tenant)
        if stored is None or stored.record.is_tombstone:
            raise _Refused(f"Tenant {tenant} is not onboarded.")
        return dict(stored.record.resources), dict(stored.record.settings)

    def _import_secrets(self, upload: Upload, text: str) -> UploadResult:
        resources, _ = self._resources(upload.tenant)
        arns = {
            **((resources.get(model.SECRETS) or {}).get("arns") or {}),
            **((resources.get(model.WEBHOOK_SECRETS) or {}).get("arns") or {}),
        }
        allowed = secret_upload_keys()
        result = UploadResult(upload.tenant, upload.name)
        for name, value in secret_values(text).items():
            key = name.upper()
            arn = arns.get(key.lower())
            if key not in allowed or not arn or not value:
                result.refused.append(key)
                continue
            self._secrets.put_secret_value(SecretId=arn, SecretString=value)
            result.imported.append(key)
        result.imported.sort()
        result.refused.sort()
        return result

    def _activate(self, upload: Upload, text: str) -> tuple[UploadResult, OptIns | None]:
        import yaml
        from scripts.tenant_config import apply_tenant_settings, publish, published_removal_problem

        from services.integration.credentials import ConfigError
        from services.integration.image_exceptions import exceptions_setup_problems
        from services.integration.tenant_claims import bundle_claims
        from services.integration.tenant_config import validate_bundle

        result = UploadResult(upload.tenant, upload.name)
        try:
            files = json.loads(text)
        except ValueError as exc:
            raise _Refused("bundle.json is not JSON.") from exc
        if not isinstance(files, dict) or not all(
            isinstance(name, str) and _BUNDLE_FILE.match(name) and isinstance(body, str)
            for name, body in files.items()
        ):
            raise _Refused("bundle.json must map each <name>.yaml file of the bundle to its text.")
        resources, own = self._resources(upload.tenant)
        try:
            files = platform_ticket_store(files, resources.get(model.TICKET_STORE))
        except yaml.YAMLError as exc:
            result.problem = str(exc)
            return result, None
        tenant_key = str((resources.get(model.KMS_KEY) or {}).get("arn") or "")
        settings = apply_tenant_settings(self._settings, own).model_copy(
            update={"tenant": upload.tenant}
        )
        with tempfile.TemporaryDirectory(prefix="tenant-upload-") as staging:
            directory = Path(staging)
            for name, body in files.items():
                (directory / name).write_text(body, encoding="utf-8")
            for warning in exceptions_setup_problems(settings):
                log.warning("%s", warning)
            try:
                validate_bundle(directory, settings)
                opt_ins = self._ci.prepare(files) if self._ci is not None else None
                claims = bundle_claims(
                    {name.removesuffix(".yaml"): body for name, body in files.items()},
                    settings.ticket_backend,
                )
                problem = published_removal_problem(directory, settings, self._bucket, self._s3)
                if problem:
                    raise ConfigError(problem)
                publish(directory, settings, self._bucket, self._s3, claims, kms_key_arn=tenant_key)
            except (ConfigError, yaml.YAMLError) as exc:
                result.problem = str(exc)
                return result, None
        result.activated = True
        return result, opt_ins

    @activity.defn(name="import_upload")
    async def import_upload(self, upload: Upload) -> UploadResult:
        def run() -> tuple[UploadResult, OptIns | None]:
            try:
                text = self._read(upload)
                if upload.name == SECRETS_UPLOAD:
                    return self._import_secrets(upload, text), None
                if upload.name == BUNDLE_UPLOAD:
                    return self._activate(upload, text)
                raise _Refused(f"Upload {BUNDLE_UPLOAD} or {SECRETS_UPLOAD}, not {upload.name}.")
            except _Refused as exc:
                return UploadResult(upload.tenant, upload.name, problem=str(exc)), None

        result, opt_ins = await asyncio.to_thread(run)
        if opt_ins is not None and self._ci is not None:
            result.bindings = await self._ci.reconcile(upload.tenant, opt_ins)
        return result

    @activity.defn(name="delete_upload")
    async def delete_upload(self, upload: Upload) -> None:
        await asyncio.to_thread(
            self._s3.delete_object,
            Bucket=self._bucket,
            Key=upload.key,
            VersionId=upload.version_id,
        )

    @activity.defn(name="post_upload_result")
    async def post_upload_result(self, result: UploadResult) -> None:
        await self._poster.post(result.tenant, result.message())


def uploads_from_event(body: str, bucket: str) -> list[Upload]:
    """Return the upload an EventBridge Object Created event of the bucket names, if any."""
    try:
        event = json.loads(body)
        detail = event["detail"]
        named_bucket = detail["bucket"]["name"]
        key = detail["object"]["key"]
        version = detail["object"].get("version-id", "")
    except ValueError, KeyError, TypeError:
        return []
    matched = _UPLOAD_KEY.match(key) if isinstance(key, str) else None
    if event.get("detail-type") != "Object Created" or named_bucket != bucket or not matched:
        return []
    if not version:
        return []
    return [Upload(tenant=matched.group(1), name=matched.group(2), version_id=str(version))]


class UploadConsumer:
    """Start one upload workflow per uploaded object version the queue names."""

    def __init__(
        self,
        *,
        sqs: Any,
        queue_url: str,
        temporal: Any,
        bucket: str,
        task_queue: str = TASK_QUEUE,
        wait_seconds: int = 20,
    ) -> None:
        self._sqs = sqs
        self._queue_url = queue_url
        self._temporal = temporal
        self._bucket = bucket
        self._task_queue = task_queue
        self._wait_seconds = wait_seconds

    async def _start(self, upload: Upload) -> str:
        from temporalio.common import WorkflowIDReusePolicy
        from temporalio.exceptions import WorkflowAlreadyStartedError

        workflow_id = f"tenant-{upload.tenant}-upload-{upload.version_id}"
        with contextlib.suppress(WorkflowAlreadyStartedError):
            await self._temporal.start_workflow(
                TenantUploadWorkflow.run,
                upload,
                id=workflow_id,
                task_queue=self._task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        return workflow_id

    async def receive(self) -> list[str]:
        """Receive one batch, start its workflows, and delete each message once started."""
        answer = await asyncio.to_thread(
            self._sqs.receive_message,
            QueueUrl=self._queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=self._wait_seconds,
        )
        started: list[str] = []
        for message in answer.get("Messages") or []:
            uploads = uploads_from_event(message.get("Body", ""), self._bucket)
            if not uploads:
                log.info("tenant-admin ignored queue message %s", message.get("MessageId"))
            for upload in uploads:
                started.append(await self._start(upload))
            await asyncio.to_thread(
                self._sqs.delete_message,
                QueueUrl=self._queue_url,
                ReceiptHandle=message["ReceiptHandle"],
            )
        return started

    async def run(self) -> None:
        while True:
            try:
                await self.receive()
            except Exception:
                log.exception("tenant-admin could not receive tenant uploads")
                await asyncio.sleep(self._wait_seconds)
