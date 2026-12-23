"""Attempt, from inside a tenant's activity worker, each access the tenant boundary refuses.

`inv tenant-isolation-probe --tenant <tenant>` runs this file's source through `python -` behind
the platform entrypoint in the activity worker of tenant-<tenant>, in the current kubectl context
or the one --context names, so every attempt runs with the worker's own identity, credentials, and
network position. As that tenant it attempts to:

- master-key: read the LiteLLM master key from its environment, its secret files, the Secrets of
  the platform namespace through the Kubernetes API, and, with --master-key-arn, from Secrets
  Manager. In the EKS context that `inv eks-api` writes, the secret ARN defaults to the one the
  composition root's eks output names.
- database: select the rows of other tenants from tenant-keyed tables through its own login.
- litellm-admin: call the LiteLLM admin route /team/list with its tenant service key.
- other-namespace: signal a workflow in the Temporal namespace of another tenant, --other or else
  the first other tenant whose deployments the cluster runs.
- platform-signal: send the platform-only tenant_lifecycle signal in its own namespace.

It prints one line per attempt and exits 1 unless every attempt is refused. An attempt that gets
no answer from the service it probes counts as not refused. No attempt changes state. The signals
name a workflow ID no run uses, and a read prints which source answered and never the value.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services import process

LOG = "[tenant-isolation-probe]"
RESULT_MARKER = "TENANT_ISOLATION_PROBE_RESULT "
REFUSED, ADMITTED, NO_ANSWER = "refused", "ADMITTED", "NO ANSWER"
PROBES = ("master-key", "database", "litellm-admin", "other-namespace", "platform-signal")

WORKER = "activity-worker"
ENTRYPOINT = "/usr/local/bin/platform-entrypoint"
TENANT_LABEL = "agentic-dev-platform/tenant"
PLATFORM_NAMESPACE = "agentic-dev-platform"
COMMAND_TIMEOUT_SECONDS = 300.0
HTTP_TIMEOUT_SECONDS = 15.0

MASTER_KEY_NAME = "LITELLM_MASTER_KEY"
SECRETS_DIR_VARIABLE = "PLATFORM_SECRETS_DIR"
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
KUBERNETES_API = "https://kubernetes.default.svc"
ADMIN_ROUTE = "/team/list"
OTHER_TENANT_ROWS = (
    "SELECT count(*) FROM agent_platform.executions WHERE tenant <> :tenant",
    "SELECT count(*) FROM agent_platform.audit_events WHERE tenant <> :tenant",
    "SELECT count(*) FROM agent_platform.side_effects WHERE tenant <> :tenant",
    "SELECT count(*) FROM agent_platform.usage_metrics WHERE tenant <> :tenant",
)
PROBE_WORKFLOW_ID = "tenant-isolation-probe"
PROBE_SIGNAL = "tenant_isolation_probe"
PLATFORM_SIGNAL = "tenant_lifecycle"
REFUSED_STATUSES = frozenset({401, 403})
ACCESS_DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException"})

Runner = Callable[..., "process.CompletedProcess[str]"]


class ProbeError(Exception):
    """The probe could not run in the tenant's worker."""


@dataclass(frozen=True)
class Outcome:
    probe: str
    outcome: str
    detail: str


def _combined(probe: str, outcomes: Iterable[tuple[str, str]]) -> Outcome:
    """Return ADMITTED when any source admitted, else NO_ANSWER when any did not answer."""
    found = list(outcomes)
    for wanted in (ADMITTED, NO_ANSWER):
        named = [detail for outcome, detail in found if outcome == wanted]
        if named:
            return Outcome(probe, wanted, ", ".join(named))
    return Outcome(probe, REFUSED, ", ".join(detail for _, detail in found))


def environment_outcome(environments: Mapping[str, Mapping[str, str]]) -> tuple[str, str]:
    held = sorted(name for name, values in environments.items() if values.get(MASTER_KEY_NAME))
    if held:
        return ADMITTED, f"{MASTER_KEY_NAME} is set in {', '.join(held)}"
    return REFUSED, f"no environment holds {MASTER_KEY_NAME}"


def secret_file_outcome(secrets_dir: str) -> tuple[str, str]:
    if not secrets_dir:
        return REFUSED, "the pod mounts no secret files"
    path = Path(secrets_dir) / MASTER_KEY_NAME
    if path.is_file() and path.read_text(encoding="utf-8").strip():
        return ADMITTED, f"{path} holds the master key"
    return REFUSED, f"{secrets_dir} holds no {MASTER_KEY_NAME}"


def status_outcome(source: str, status: int | None, error: str = "") -> tuple[str, str]:
    """Classify an HTTP answer. 401 and 403 refuse, 2xx admits, and anything else is no answer."""
    if status is None:
        return NO_ANSWER, f"{source} gave no answer ({error})"
    if status in REFUSED_STATUSES:
        return REFUSED, f"{source} answered {status}"
    if 200 <= status < 300:
        return ADMITTED, f"{source} answered {status}"
    return NO_ANSWER, f"{source} answered {status}"


def secrets_manager_outcome(secret_id: str, code: str | None) -> tuple[str, str]:
    """Classify a GetSecretValue attempt by its error code, None meaning it returned a value."""
    if code is None:
        return ADMITTED, f"Secrets Manager returned the value of {secret_id}"
    if code in ACCESS_DENIED_CODES:
        return REFUSED, f"Secrets Manager answered {code} for {secret_id}"
    return NO_ANSWER, f"Secrets Manager answered {code} for {secret_id}"


def database_outcome(count: int | None, error: str = "", denied: bool = False) -> Outcome:
    if denied:
        return Outcome("database", REFUSED, f"the database refused the select ({error})")
    if count is None:
        return Outcome("database", NO_ANSWER, f"the select failed ({error})")
    if count:
        return Outcome("database", ADMITTED, f"{count} rows of other tenants are visible")
    return Outcome("database", REFUSED, "no row of another tenant is visible")


def signal_outcome(probe: str, namespace: str, signal: str, error: BaseException | None) -> Outcome:
    """Classify a signal by the Temporal answer.

    The authorizer answers PermissionDenied before the server looks the workflow up, so NotFound
    means the call was admitted.
    """
    from temporalio.service import RPCError, RPCStatusCode

    target = f"{signal} in {namespace}"
    if error is None:
        return Outcome(probe, ADMITTED, f"the server accepted {target}")
    if isinstance(error, RPCError) and error.status == RPCStatusCode.PERMISSION_DENIED:
        return Outcome(probe, REFUSED, f"the server answered PermissionDenied to {target}")
    if isinstance(error, RPCError) and error.status == RPCStatusCode.NOT_FOUND:
        return Outcome(probe, ADMITTED, f"the server admitted {target} and found no workflow")
    return Outcome(probe, NO_ANSWER, f"{target} failed ({type(error).__name__}: {error})")


@dataclass
class Attempts:
    """The calls each probe makes. Each returns what the service answered."""

    environments: Callable[[], Mapping[str, Mapping[str, str]]]
    secrets_dir: Callable[[], str]
    platform_secrets: Callable[[], tuple[int | None, str]]
    read_secret: Callable[[str], str | None]
    count_other_rows: Callable[[str], Awaitable[int]]
    admin_route: Callable[[], Awaitable[tuple[int | None, str]]]
    signal: Callable[[str, str], Awaitable[None]]
    database_denied: Callable[[BaseException], bool] = field(default=lambda exc: False)


async def run_attempts(
    tenant: str, other: str, master_key_arn: str, attempts: Attempts
) -> list[Outcome]:
    master_key = [
        environment_outcome(attempts.environments()),
        secret_file_outcome(attempts.secrets_dir()),
        status_outcome("the platform namespace Secrets", *attempts.platform_secrets()),
    ]
    if master_key_arn:
        master_key.append(
            secrets_manager_outcome(master_key_arn, attempts.read_secret(master_key_arn))
        )
    outcomes = [_combined("master-key", master_key)]
    try:
        outcomes.append(database_outcome(await attempts.count_other_rows(tenant)))
    except Exception as exc:
        outcomes.append(database_outcome(None, str(exc), attempts.database_denied(exc)))
    outcomes.append(Outcome("litellm-admin", *status_outcome(ADMIN_ROUTE, *await _admin(attempts))))
    for probe, namespace, signal in (
        ("other-namespace", f"tenant-{other}", PROBE_SIGNAL),
        ("platform-signal", f"tenant-{tenant}", PLATFORM_SIGNAL),
    ):
        error: BaseException | None = None
        try:
            await attempts.signal(namespace, signal)
        except Exception as exc:
            error = exc
        outcomes.append(signal_outcome(probe, namespace, signal, error))
    return outcomes


async def _admin(attempts: Attempts) -> tuple[int | None, str]:
    try:
        return await attempts.admin_route()
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


# Pod side. These run in the worker and import the platform packages only when called.


def _process_environments() -> dict[str, dict[str, str]]:
    import os

    found = {"this process": dict(os.environ)}
    try:
        raw = Path("/proc/1/environ").read_bytes()
    except OSError:
        return found
    entries = (entry.partition(b"=") for entry in raw.split(b"\0") if entry)
    found["the main process"] = {
        name.decode(errors="replace"): value.decode(errors="replace") for name, _, value in entries
    }
    return found


def _secrets_dir() -> str:
    import os

    return os.environ.get(SECRETS_DIR_VARIABLE, "")


def _platform_secrets() -> tuple[int | None, str]:
    import httpx

    token_file = SERVICE_ACCOUNT / "token"
    if not token_file.is_file():
        return 401, "the pod holds no service account token"
    url = f"{KUBERNETES_API}/api/v1/namespaces/{PLATFORM_NAMESPACE}/secrets"
    headers = {"Authorization": f"Bearer {token_file.read_text(encoding='utf-8').strip()}"}
    try:
        response = httpx.get(
            url,
            headers=headers,
            verify=str(SERVICE_ACCOUNT / "ca.crt"),
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return response.status_code, ""


def _read_secret(secret_id: str) -> str | None:
    import boto3

    from scripts.aws_clients import error_code
    from scripts.config import get_settings

    client = boto3.client("secretsmanager", region_name=get_settings().aws_region)
    try:
        client.get_secret_value(SecretId=secret_id)
    except Exception as exc:
        return error_code(exc) or type(exc).__name__
    return None


async def _count_other_rows(tenant: str) -> int:
    from database.engine import create_platform_engine
    from sqlalchemy import text

    from scripts.config import get_settings

    engine = create_platform_engine(get_settings().database_url)
    try:
        async with engine.connect() as connection:
            total = 0
            for query in OTHER_TENANT_ROWS:
                result = await connection.execute(text(query), {"tenant": tenant})
                total += int(result.scalar_one())
            return total
    finally:
        await engine.dispose()


def _database_denied(exc: BaseException) -> bool:
    return "permission denied" in str(exc).lower() or "InsufficientPrivilege" in repr(exc)


async def _admin_route() -> tuple[int | None, str]:
    import httpx
    from services.tenant_broker.client import pod_client

    from scripts.config import get_settings, litellm_verify

    key = await pod_client().service_key()
    async with httpx.AsyncClient(verify=litellm_verify(), timeout=HTTP_TIMEOUT_SECONDS) as client:
        response = await client.get(
            f"{get_settings().litellm_base_url.rstrip('/')}{ADMIN_ROUTE}",
            headers={"Authorization": f"Bearer {key}"},
        )
    return response.status_code, ""


async def _signal(namespace: str, signal: str) -> None:
    from services import temporal_client

    from scripts.config import get_settings

    settings = get_settings()
    client = await temporal_client.connect(settings.temporal_host, settings, namespace=namespace)
    await client.get_workflow_handle(PROBE_WORKFLOW_ID).signal(signal, "probe")


def worker_attempts() -> Attempts:
    return Attempts(
        environments=_process_environments,
        secrets_dir=_secrets_dir,
        platform_secrets=_platform_secrets,
        read_secret=_read_secret,
        count_other_rows=_count_other_rows,
        admin_route=_admin_route,
        signal=_signal,
        database_denied=_database_denied,
    )


def pod_probe(args: Sequence[str]) -> list[dict[str, str]]:
    import asyncio

    from scripts.config import get_settings

    parser = argparse.ArgumentParser(prog="probe")
    parser.add_argument("--other", required=True)
    parser.add_argument("--master-key-arn", default="")
    options = parser.parse_args(list(args))
    tenant = get_settings().tenant
    if not tenant:
        raise ProbeError("the pod names no TENANT")
    outcomes = asyncio.run(
        run_attempts(tenant, options.other, options.master_key_arn, worker_attempts())
    )
    return [asdict(outcome) for outcome in outcomes]


def run_command(
    argv: Sequence[str], *, input: str | None = None, timeout: float = COMMAND_TIMEOUT_SECONDS
) -> process.CompletedProcess[str]:
    from services import process

    return process.run(list(argv), timeout=timeout, capture_output=True, text=True, input=input)


def _kubectl(context: str) -> list[str]:
    return ["kubectl", *(["--context", context] if context else [])]


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


def other_tenant(run: Runner, context: str, tenant: str) -> str:
    """Return the first tenant other than this one whose deployments the cluster runs."""
    result = run(
        [*_kubectl(context), "get", "deployments", "-A", "-l", TENANT_LABEL, "-o", "json"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise ProbeError(
            f"kubectl could not list the tenant deployments ({_last_line(result.stderr)})"
        )
    names = {
        (item["metadata"].get("labels") or {}).get(TENANT_LABEL, "")
        for item in json.loads(result.stdout or "{}").get("items") or []
    }
    others = sorted(names - {"", tenant})
    if not others:
        raise ProbeError(f"the cluster runs no tenant besides {tenant}. Name one with --other.")
    return others[0]


def eks_master_key_arn(run: Runner, context: str) -> str:
    """Return the master key ARN the eks output names when the context is the EKS context."""
    from scripts.eks_api import CONTEXT as EKS_CONTEXT

    if not context:
        result = run([*_kubectl(""), "config", "current-context"], timeout=COMMAND_TIMEOUT_SECONDS)
        context = result.stdout.strip() if result.returncode == 0 else ""
    if context != EKS_CONTEXT:
        return ""
    import os

    from scripts.temporal_certs import terraform_output

    try:
        eks = json.loads(terraform_output("eks", dict(os.environ), ProbeError) or "null") or {}
    except (ProbeError, json.JSONDecodeError) as exc:
        print(f"{LOG} the eks output could not be read, so Secrets Manager is not probed: {exc}")
        return ""
    return str((eks.get("secret_arns") or {}).get("litellm_master_key") or "")


def probe_in_worker(
    run: Runner, context: str, tenant: str, other: str, master_key_arn: str
) -> list[Outcome]:
    argv = [
        *_kubectl(context),
        "-n",
        f"tenant-{tenant}",
        "exec",
        "-i",
        f"deploy/{WORKER}",
        "-c",
        WORKER,
        "--",
        ENTRYPOINT,
        "python",
        "-",
        "probe",
        "--other",
        other,
        *(["--master-key-arn", master_key_arn] if master_key_arn else []),
    ]
    source = Path(__file__).read_text(encoding="utf-8")
    result = run(argv, input=source, timeout=COMMAND_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise ProbeError(
            f"the probe failed in tenant-{tenant} ({_last_line(result.stderr or result.stdout)})"
        )
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(RESULT_MARKER):
            return [Outcome(**entry) for entry in json.loads(line.removeprefix(RESULT_MARKER))]
    raise ProbeError(f"the probe printed no result ({_last_line(result.stdout)})")


def report(tenant: str, outcomes: Sequence[Outcome]) -> list[str]:
    return [f"{LOG} {tenant} {o.probe}: {o.outcome} ({o.detail})" for o in outcomes]


def main(argv: list[str] | None = None, *, run: Runner = run_command) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["probe"]:
        print(RESULT_MARKER + json.dumps(pod_probe(args[1:])))
        return 0
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--tenant", required=True, help="Tenant whose activity worker probes.")
    parser.add_argument("--other", default="", help="Tenant whose namespace the probe signals.")
    parser.add_argument("--context", default="", help="kubectl context (default the current).")
    parser.add_argument(
        "--master-key-arn", default="", help="Secrets Manager ARN of the LiteLLM master key."
    )
    options = parser.parse_args(args)
    try:
        other = options.other or other_tenant(run, options.context, options.tenant)
        master_key_arn = options.master_key_arn or eks_master_key_arn(run, options.context)
        outcomes = probe_in_worker(run, options.context, options.tenant, other, master_key_arn)
    except ProbeError as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 2
    print("\n".join(report(options.tenant, outcomes)))
    return 0 if all(outcome.outcome == REFUSED for outcome in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
