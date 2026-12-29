"""The smoke test names each Compose service of a published image that is not running healthy."""

from __future__ import annotations

from typing import cast

import pytest
from scripts.docker_api import Docker
from scripts.smoke_test import compose_services_healthy


class _Docker:
    """A Docker client listing one Compose container per line of service, state, and status."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    def containers(self, *, all: bool, filters: dict) -> list[dict]:
        assert all and filters == {"label": ["com.docker.compose.project=agentic-dev-platform"]}
        listed = []
        for line in self.lines:
            service, state, status = line.split("\t")
            labels = {"com.docker.compose.service": service}
            listed.append({"Labels": labels, "State": state, "Status": status})
        return listed


def test_running_services_pass_with_or_without_a_healthcheck():
    docker = cast(
        Docker,
        _Docker(
            ["clickhouse\trunning\tUp 2 hours (healthy)", "otel-collector\trunning\tUp 2 hours"]
        ),
    )

    assert (
        compose_services_healthy(["clickhouse", "otel-collector"], docker) == "2 services healthy"
    )


def test_each_unhealthy_starting_stopped_or_missing_service_is_named():
    docker = cast(
        Docker,
        _Docker(
            [
                "clickhouse\trunning\tUp 2 minutes (unhealthy)",
                "langfuse-web\trunning\tUp 5 seconds (health: starting)",
                "langfuse-worker\texited\tExited (1) 3 minutes ago",
            ]
        ),
    )

    with pytest.raises(RuntimeError) as raised:
        compose_services_healthy(
            ["clickhouse", "langfuse-web", "langfuse-worker", "repo-intelligence"], docker
        )

    assert str(raised.value) == (
        "clickhouse is unhealthy, langfuse-web is health: starting, langfuse-worker is exited, "
        "repo-intelligence has no container"
    )
