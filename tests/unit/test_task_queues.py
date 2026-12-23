"""Each tenant's runs use their own task queue, which the workflow worker also polls."""

from __future__ import annotations

import pytest
from scripts.tenant_registry import Platform, RegistryError, TenantRecord, validate_record
from services.orchestration.task_queues import (
    TENANT_NAME,
    review_task_queue,
    run_review_task_queue,
    run_task_queue,
    tenant_schedule_id,
    workflow_namespaces,
)
from tests.support import hermetic_settings

PLATFORM = Platform(
    name_prefix="agentic-platform",
    cluster_name="agentic-platform-eks",
    mcp_gateway_domain="",
    secret_store_keys=frozenset(),
    github_oidc_provider_arn="",
)


def test_a_tenant_runs_on_its_own_queue() -> None:
    settings = hermetic_settings(temporal_task_queue="agent-platform", tenant="adp")

    assert run_task_queue(settings) == "agent-platform-adp"
    assert tenant_schedule_id("orphan-reaper", settings) == "orphan-reaper-adp"


def test_a_process_without_a_tenant_uses_the_base_queue() -> None:
    settings = hermetic_settings(temporal_task_queue="agent-platform", tenant="")

    assert run_task_queue(settings) == "agent-platform"
    assert tenant_schedule_id("orphan-reaper", settings) == "orphan-reaper"


def test_a_tenant_reviews_on_its_own_review_queue() -> None:
    settings = hermetic_settings(review_task_queue="agent-platform-review", tenant="beta")

    assert review_task_queue(settings, "adp") == "agent-platform-review-adp"
    assert run_review_task_queue(settings) == "agent-platform-review-beta"
    assert run_review_task_queue(settings.model_copy(update={"tenant": ""})) == (
        "agent-platform-review"
    )


def test_the_workflow_worker_polls_the_platform_namespace_and_every_tenant_namespace() -> None:
    settings = hermetic_settings(temporal_task_queue="agent-platform", tenants="adp, payments")

    assert workflow_namespaces(settings) == {
        "platform": "agent-platform",
        "tenant-adp": "agent-platform-adp",
        "tenant-payments": "agent-platform-payments",
    }


@pytest.mark.parametrize(
    "name",
    ["adp", "a1", "payments2026", "abcdefghijklmnop", "abcdefghijklmnopq", "1abc", "default"],
)
def test_the_tenant_name_pattern_accepts_what_the_tenant_registry_accepts(name: str) -> None:
    record = TenantRecord.from_dict({"name": name, "description": f"{name} tenant"})
    try:
        validate_record(record, PLATFORM)
        registry_accepts = True
    except RegistryError as refused:
        registry_accepts = "tenant name" not in str(refused)

    assert (TENANT_NAME.fullmatch(name) is not None) == registry_accepts


def test_the_workflow_worker_polls_the_namespace_of_each_tenant_it_is_given() -> None:
    settings = hermetic_settings(temporal_task_queue="agent-platform", tenants="adp")

    assert workflow_namespaces(settings, ["beta", "gamma"]) == {
        "platform": "agent-platform",
        "tenant-beta": "agent-platform-beta",
        "tenant-gamma": "agent-platform-gamma",
    }
