"""The services check names each ECS service that does not run what the last release deployed."""

from __future__ import annotations

from scripts import aws_services_check

CLUSTER = "arn:aws:ecs:us-east-1:123456789012:cluster/agentic-platform-ecs"


def _definition(family: str, revision: int) -> str:
    return f"arn:aws:ecs:us-east-1:123456789012:task-definition/{family}:{revision}"


def _service(name, *, revision=2, desired=1, running=1, rollout="COMPLETED", deployments=1):
    primary = {"status": "PRIMARY", "rolloutState": rollout, "rolloutStateReason": "tasks failed"}
    return {
        "serviceName": name,
        "taskDefinition": _definition(name, revision),
        "desiredCount": desired,
        "runningCount": running,
        "deployments": [primary] + [{"status": "ACTIVE"}] * (deployments - 1),
    }


class _Ecs:
    def __init__(self, services, newest=2) -> None:
        self.services = services
        self.newest = newest

    def get_paginator(self, operation):
        assert operation == "list_services"
        return self

    def paginate(self, cluster):
        assert cluster == CLUSTER
        return [{"serviceArns": [service["serviceName"] for service in self.services]}]

    def describe_services(self, cluster, services):
        assert len(services) <= aws_services_check.DESCRIBE_BATCH
        return {"services": [s for s in self.services if s["serviceName"] in services]}

    def describe_task_definition(self, taskDefinition):
        return {"taskDefinition": {"taskDefinitionArn": _definition(taskDefinition, self.newest)}}


def test_a_service_rolled_back_short_or_still_rolling_is_named():
    ecs = _Ecs(
        [
            _service("langfuse"),
            _service("collector", revision=1),
            _service("clickhouse", running=0),
            _service("repo-intelligence", rollout="IN_PROGRESS", deployments=2),
            _service("tls", rollout="FAILED"),
        ]
        + [_service(f"filler-{index}") for index in range(8)]
    )

    problems = aws_services_check.service_problems(ecs, CLUSTER)

    assert problems == [
        "collector: runs collector:1, not the newest revision collector:2, so its deployment "
        "was rolled back",
        "clickhouse: runs 0 of 1 tasks",
        "repo-intelligence: a deployment is still rolling out",
        "tls: the deployment failed (tasks failed)",
    ]


def test_a_draining_slot_may_run_an_older_revision():
    ecs = _Ecs([_service("worker-blue", revision=1), _service("worker-green", desired=0)])
    deploy = {"versioned_services": {"worker": {"slots": {"blue": "worker-blue"}}}}

    assert (
        aws_services_check.service_problems(ecs, CLUSTER, aws_services_check.slot_services(deploy))
        == []
    )


def test_main_exits_nonzero_and_prints_each_problem(capsys):
    ecs = _Ecs([_service("collector", revision=1)])

    assert aws_services_check.main([], ecs=ecs, deploy={"cluster": CLUSTER}) == 1
    assert "collector: runs collector:1" in capsys.readouterr().out
