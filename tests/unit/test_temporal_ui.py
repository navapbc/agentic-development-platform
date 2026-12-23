"""The Temporal UI runs one task while the jump-host forward to it stays open."""

from __future__ import annotations

import subprocess

import pytest
from scripts import temporal_ui
from scripts.connectivity_providers import JumphostConfigError, jumphost_command
from tests.support import hermetic_settings

UI = {
    "cluster": "arn:aws:ecs:us-east-1:111111111111:cluster/platform",
    "service": "platform-temporal-ui",
    "port": 8080,
    "server_name": "temporal-ui.temporal.internal",
}
TASK = "arn:aws:ecs:us-east-1:111111111111:task/platform/ui"


def _task(status: str, address: str = "10.0.31.17") -> dict:
    return {
        "taskArn": TASK,
        "lastStatus": status,
        "attachments": [
            {
                "type": "ElasticNetworkInterface",
                "details": [
                    {"name": "subnetId", "value": "subnet-mgmt-a"},
                    {"name": "privateIPv4Address", "value": address},
                ],
            }
        ],
    }


class _Ecs:
    def __init__(self, *statuses: str) -> None:
        self.statuses = list(statuses)
        self.counts: list[int] = []

    def update_service(self, cluster: str, service: str, desiredCount: int) -> None:
        assert (cluster, service) == (UI["cluster"], UI["service"])
        self.counts.append(desiredCount)

    def list_tasks(self, cluster: str, serviceName: str, desiredStatus: str) -> dict:
        assert desiredStatus == "RUNNING"
        return {"taskArns": [TASK] if self.statuses else []}

    def describe_tasks(self, cluster: str, tasks: list[str]) -> dict:
        return {"tasks": [_task(self.statuses.pop(0))]}


def _wait_without_sleeping(ecs, ui) -> str:
    return temporal_ui.wait_for_task_ip(ecs, ui, sleep=lambda seconds: None)


def test_the_ui_scales_up_forwards_to_the_running_task_and_scales_back_to_zero() -> None:
    ecs = _Ecs("PROVISIONING", "PENDING", "RUNNING")
    forwarded: list[str] = []

    def forward(address: str) -> int:
        forwarded.append(address)
        assert ecs.counts == [1]
        return 0

    assert temporal_ui.open_ui(ecs, UI, forward, wait=_wait_without_sleeping) == 0

    assert forwarded == ["10.0.31.17"]
    assert ecs.counts == [1, 0]


def test_the_forward_targets_the_task_address_on_the_ui_port(tmp_path) -> None:
    script = tmp_path / "connect.sh"
    script.write_text("#!/bin/sh\n")
    settings = hermetic_settings(
        jumphost_name="bedrock-jumphost",
        jumphost_env="sandbox",
        jumphost_connect_script=str(script),
    )

    address = _wait_without_sleeping(_Ecs("RUNNING"), UI)

    assert jumphost_command(settings, f"8443:{address}:{UI['port']}")[-2:] == [
        "-p",
        "8443:10.0.31.17:8080",
    ]


@pytest.mark.parametrize("failure", [RuntimeError("the session ended"), KeyboardInterrupt()])
def test_the_ui_scales_back_to_zero_when_the_forward_fails(failure) -> None:
    ecs = _Ecs("RUNNING")

    def forward(address: str) -> int:
        raise failure

    with pytest.raises(type(failure)):
        temporal_ui.open_ui(ecs, UI, forward, wait=_wait_without_sleeping)

    assert ecs.counts == [1, 0]


def test_a_task_that_never_runs_is_reported_and_the_ui_scales_back_to_zero() -> None:
    ecs = _Ecs()
    ticks = iter([0.0, 100.0, 400.0])

    def wait(ecs, ui) -> str:
        return temporal_ui.wait_for_task_ip(
            ecs, ui, timeout=300, clock=lambda: next(ticks), sleep=lambda seconds: None
        )

    with pytest.raises(temporal_ui.UiUnavailableError, match="within 300 seconds"):
        temporal_ui.open_ui(ecs, UI, lambda address: 0, wait=wait)

    assert ecs.counts == [1, 0]


@pytest.mark.parametrize("ui", [None, {}])
def test_a_root_without_the_ui_is_refused(ui) -> None:
    with pytest.raises(temporal_ui.UiUnavailableError, match="temporal_ui_image"):
        temporal_ui.require_ui(ui)


def test_an_unnamed_jumphost_is_refused() -> None:
    with pytest.raises(JumphostConfigError, match="JUMPHOST_NAME"):
        jumphost_command(hermetic_settings(jumphost_name=""), "8443:10.0.31.17:8080")


class _Forward:
    def __init__(self, interrupt: KeyboardInterrupt, exits: bool = True) -> None:
        self.interrupt, self.exits = interrupt, exits
        self.signals: list[str] = []

    def wait(self, timeout: float | None = None) -> int:
        if timeout is None:
            raise self.interrupt
        if not self.exits:
            raise subprocess.TimeoutExpired("connect.sh", timeout)
        return 130

    def terminate(self) -> None:
        self.signals.append("terminate")

    def kill(self) -> None:
        self.signals.append("kill")


@pytest.mark.parametrize(
    ("interrupt", "exits", "signals"),
    [
        (KeyboardInterrupt(), True, []),
        (temporal_ui.Terminated(), True, ["terminate"]),
        (KeyboardInterrupt(), False, ["kill"]),
    ],
)
def test_an_interrupted_forward_stops_its_jumphost_session(interrupt, exits, signals) -> None:
    forward = _Forward(interrupt, exits)

    with pytest.raises(KeyboardInterrupt):
        temporal_ui.run_forward(["connect.sh"], {}, popen=lambda command, env: forward)

    assert forward.signals == signals
