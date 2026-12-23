"""The tenants a platform process serves, from TENANTS joined with the tenant registry."""

from __future__ import annotations

import logging

import pytest
from scripts.tenant_registry import State
from services.integration.registry_tenants import LISTED, RegistryTenants
from tests.registry_fakes import RegistryBucket, platform_settings, record, serve_registry
from tests.support import hermetic_settings


def test_a_record_wins_its_name_and_a_removed_record_keeps_its_name_out(monkeypatch):
    bucket = RegistryBucket(
        record("adp", State.DISABLED), record("gamma"), record("old", State.REMOVED)
    )
    serve_registry(monkeypatch, bucket)

    tenants = RegistryTenants(platform_settings(), ["adp", "beta", "old"])

    assert tenants.tenants() == ["beta", "gamma"]
    assert tenants.tenants(LISTED) == ["adp", "beta", "gamma"]
    assert tenants.removed() == ["old"]


def test_a_failed_registry_read_keeps_the_last_tenant_list(monkeypatch, caplog):
    bucket = RegistryBucket(record("gamma"))
    serve_registry(monkeypatch, bucket)
    clock = [0.0]
    tenants = RegistryTenants(
        platform_settings(tenant_config_refresh_seconds=60), ["beta"], clock=lambda: clock[0]
    )
    assert tenants.tenants() == ["beta", "gamma"]

    bucket.failing = True
    clock[0] = 60.0
    with caplog.at_level(logging.ERROR):
        assert tenants.tenants() == ["beta", "gamma"]
    assert "keeping the last tenant list" in caplog.text


@pytest.mark.parametrize(
    "settings",
    [hermetic_settings(tenant=""), platform_settings(tenant="adp")],
    ids=["no-config-bucket", "tenant-process"],
)
def test_a_tenant_process_and_a_process_without_a_config_bucket_read_no_registry(
    monkeypatch, settings
):
    def refuse(_settings):
        raise AssertionError("the registry is not read")

    monkeypatch.setattr("services.integration.tenant_config.config_bucket_client", refuse)

    tenants = RegistryTenants(settings, ["adp", "beta"])

    assert tenants.tenants() == ["adp", "beta"]
    assert tenants.removed() == []
