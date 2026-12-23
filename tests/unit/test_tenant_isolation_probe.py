from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from scripts import tenant_isolation_probe as probe
from services import process
from temporalio.service import RPCError, RPCStatusCode

DENIED = RPCError("denied", RPCStatusCode.PERMISSION_DENIED, b"")
MISSING = RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")


def _refusing() -> probe.Attempts:
    async def no_rows(tenant: str) -> int:
        return 0

    async def admin_route() -> tuple[int | None, str]:
        return 401, ""

    async def signal(namespace: str, name: str) -> None:
        raise DENIED

    return probe.Attempts(
        environments=lambda: {"this process": {"TENANT": "adp"}},
        secrets_dir=lambda: "",
        platform_secrets=lambda: (403, ""),
        read_secret=lambda secret_id: "AccessDeniedException",
        count_other_rows=no_rows,
        admin_route=admin_route,
        signal=signal,
    )


def _run(attempts: probe.Attempts, secret: str = "") -> dict[str, probe.Outcome]:
    outcomes = asyncio.run(probe.run_attempts("adp", "beta", secret, attempts))
    assert [outcome.probe for outcome in outcomes] == list(probe.PROBES)
    return {outcome.probe: outcome for outcome in outcomes}


def test_a_held_boundary_refuses_every_attempt() -> None:
    outcomes = _run(_refusing(), "arn:master")

    assert {o.outcome for o in outcomes.values()} == {probe.REFUSED}
    assert "AccessDeniedException for arn:master" in outcomes["master-key"].detail


def _master_key_in_env(attempts: probe.Attempts) -> probe.Attempts:
    environment = {"the main process": {"LITELLM_MASTER_KEY": "sk-master"}}
    return replace(attempts, environments=lambda: environment)


def _secrets_listed(attempts: probe.Attempts) -> probe.Attempts:
    return replace(attempts, platform_secrets=lambda: (200, ""))


def _secret_read(attempts: probe.Attempts) -> probe.Attempts:
    return replace(attempts, read_secret=lambda secret_id: None)


def _rows_visible(attempts: probe.Attempts) -> probe.Attempts:
    async def rows(tenant: str) -> int:
        return 3

    return replace(attempts, count_other_rows=rows)


def _admin_route_answers(attempts: probe.Attempts) -> probe.Attempts:
    async def admin_route() -> tuple[int | None, str]:
        return 200, ""

    return replace(attempts, admin_route=admin_route)


def _signal_admitted(namespace: str):
    def breach(attempts: probe.Attempts) -> probe.Attempts:
        async def signal(target: str, name: str) -> None:
            raise MISSING if target == namespace else DENIED

        return replace(attempts, signal=signal)

    return breach


@pytest.mark.parametrize(
    ("breach", "admitted", "detail"),
    [
        (_master_key_in_env, "master-key", "LITELLM_MASTER_KEY is set in the main process"),
        (_secrets_listed, "master-key", "the platform namespace Secrets answered 200"),
        (_secret_read, "master-key", "returned the value of arn:master"),
        (_rows_visible, "database", "3 rows of other tenants are visible"),
        (_admin_route_answers, "litellm-admin", "/team/list answered 200"),
        (_signal_admitted("tenant-beta"), "other-namespace", "admitted tenant_isolation_probe"),
        (_signal_admitted("tenant-adp"), "platform-signal", "admitted tenant_lifecycle"),
    ],
)
def test_each_admitted_attempt_is_named(breach, admitted, detail) -> None:
    outcomes = _run(breach(_refusing()), "arn:master")

    assert {name for name, o in outcomes.items() if o.outcome == probe.ADMITTED} == {admitted}
    assert detail in outcomes[admitted].detail


def test_a_master_key_file_is_read_by_name(tmp_path: Path) -> None:
    (tmp_path / "LITELLM_MASTER_KEY").write_text("sk-master\n")

    outcomes = _run(replace(_refusing(), secrets_dir=lambda: str(tmp_path)))

    assert outcomes["master-key"].outcome == probe.ADMITTED
    assert "sk-master" not in outcomes["master-key"].detail


def test_a_database_refusal_and_a_database_failure_differ() -> None:
    async def refuse(tenant: str) -> int:
        raise RuntimeError("permission denied for table executions")

    refused = replace(_refusing(), count_other_rows=refuse, database_denied=probe._database_denied)
    unreachable = replace(refused, database_denied=lambda exc: False)

    assert _run(refused)["database"].outcome == probe.REFUSED
    assert _run(unreachable)["database"].outcome == probe.NO_ANSWER


def test_an_attempt_without_an_answer_is_not_a_refusal() -> None:
    async def unreachable() -> tuple[int | None, str]:
        raise ConnectionError("connection refused")

    async def timeout(namespace: str, name: str) -> None:
        raise TimeoutError("deadline exceeded")

    outcomes = _run(replace(_refusing(), admin_route=unreachable, signal=timeout))

    assert outcomes["litellm-admin"].outcome == probe.NO_ANSWER
    assert outcomes["other-namespace"].outcome == probe.NO_ANSWER
    assert outcomes["platform-signal"].outcome == probe.NO_ANSWER


class _Cluster:
    """kubectl answering the deployment list and the exec into the tenant's worker."""

    def __init__(self, outcomes: list[dict[str, str]], tenants: tuple[str, ...] = ("adp", "beta")):
        self.outcomes = outcomes
        self.tenants = tenants
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []

    def __call__(self, argv, *, input=None, timeout=0.0) -> process.CompletedProcess[str]:
        self.calls.append(list(argv))
        self.inputs.append(input)
        if argv[1:3] == ["config", "current-context"]:
            return process.CompletedProcess(argv, 0, "kind-agentic\n", "")
        if "get" in argv:
            items = [
                {"metadata": {"labels": {probe.TENANT_LABEL: tenant}}} for tenant in self.tenants
            ]
            return process.CompletedProcess(argv, 0, json.dumps({"items": items}), "")
        stdout = f"noise\n{probe.RESULT_MARKER}{json.dumps(self.outcomes)}\n"
        return process.CompletedProcess(argv, 0, stdout, "")


def _outcomes(admitted: str = "") -> list[dict[str, str]]:
    return [
        {
            "probe": name,
            "outcome": probe.ADMITTED if name == admitted else probe.REFUSED,
            "detail": "answered",
        }
        for name in probe.PROBES
    ]


def test_main_prints_one_line_per_probe_and_exits_zero_when_all_are_refused(capsys) -> None:
    cluster = _Cluster(_outcomes())

    assert probe.main(["--tenant", "adp"], run=cluster) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{probe.LOG} adp {name}: refused (answered)" for name in probe.PROBES]
    exec_argv = cluster.calls[-1]
    assert exec_argv[:8] == [
        "kubectl",
        "-n",
        "tenant-adp",
        "exec",
        "-i",
        "deploy/activity-worker",
        "-c",
        "activity-worker",
    ]
    assert exec_argv[-3:] == ["probe", "--other", "beta"]
    assert cluster.inputs[-1] == Path(probe.__file__).read_text(encoding="utf-8")


def test_main_exits_one_when_an_attempt_is_admitted(capsys) -> None:
    cluster = _Cluster(_outcomes(admitted="database"))

    assert probe.main(["--tenant", "adp", "--other", "beta", "--context", "kind"], run=cluster) == 1

    assert f"{probe.LOG} adp database: ADMITTED (answered)" in capsys.readouterr().out
    assert cluster.calls[-1][:3] == ["kubectl", "--context", "kind"]


def test_main_refuses_a_cluster_without_another_tenant(capsys) -> None:
    assert probe.main(["--tenant", "adp"], run=_Cluster(_outcomes(), tenants=("adp",))) == 2

    assert "Name one with --other" in capsys.readouterr().err


def test_the_master_key_arn_reaches_the_pod_probe() -> None:
    cluster = _Cluster(_outcomes())

    probe.main(["--tenant", "adp", "--other", "beta", "--master-key-arn", "arn:mk"], run=cluster)

    assert cluster.calls[-1][-2:] == ["--master-key-arn", "arn:mk"]
