"""Tenant records in the tenant config bucket, their leases, tombstones, and uniqueness markers."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from scripts.tenant_registry import (
    ClaimHeldError,
    ClaimKind,
    InvalidRecordError,
    LeaseHeldError,
    Platform,
    PurgeRefusedError,
    RecordExistsError,
    RegistryStore,
    StaleRecordError,
    State,
    TenantRecord,
    TombstoneError,
    require_removed,
    validate_record,
)

BUCKET = "agentic-tenant-config"
PLATFORM = Platform(
    name_prefix="agentic",
    cluster_name="agentic-eks",
    mcp_gateway_domain="mcp.example.internal",
    secret_store_keys=frozenset({"registry_token"}),
    github_oidc_provider_arn="arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com",
)


def _error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class FakeS3:
    """A versioned bucket that honors IfNoneMatch and IfMatch on PutObject."""

    def __init__(self) -> None:
        self.objects: dict[str, list[dict[str, Any]]] = {}
        self.writes: list[str] = []
        self.before_put: dict[str, Callable[[], object]] = {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, ContentType=None):
        if hook := self.before_put.pop(Key, None):
            hook()
        versions = self.objects.get(Key, [])
        if IfNoneMatch == "*" and versions:
            raise _error("PreconditionFailed", "PutObject")
        if IfMatch is not None and (not versions or versions[-1]["ETag"] != IfMatch):
            raise _error("PreconditionFailed", "PutObject")
        number = len(versions) + 1
        version = {"VersionId": f"v{number}", "ETag": f'"{Key}#{number}"', "Body": Body}
        self.objects.setdefault(Key, []).append(version)
        self.writes.append(Key)
        return {"VersionId": version["VersionId"], "ETag": version["ETag"]}

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise _error("NoSuchKey", "GetObject")
        version = self.objects[Key][-1]
        return {
            "Body": io.BytesIO(version["Body"]),
            "ETag": version["ETag"],
            "VersionId": version["VersionId"],
        }

    def get_paginator(self, operation: str):
        assert operation == "list_objects_v2"
        return SimpleNamespace(paginate=self._pages)

    def _pages(self, *, Bucket, Prefix):
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        return [{"Contents": [{"Key": key} for key in keys]}]

    def body(self, key: str) -> dict[str, Any]:
        return json.loads(self.objects[key][-1]["Body"])


def _record(name: str, **changes: Any) -> TenantRecord:
    fields: dict[str, Any] = {
        "name": name,
        "description": f"{name} tenant",
        "config_repository": {"github_repository": f"navapbc/{name}-config"},
        "ticket_store": {
            "bucket_name": f"agentic-{name}-tickets",
            "operators": ["arn:aws:iam::123456789012:user/platform-admin"],
        },
        "mcp_gateway_host": f"mcp-{name}.mcp.example.internal",
        "settings": {"TICKET_BACKEND": "rebar"},
        **changes,
    }
    return TenantRecord.from_dict(fields)


def _expire_lease(fake: FakeS3, tenant: str) -> None:
    key = f"platform/tenants/{tenant}.json"
    body = fake.body(key)
    body["lease"]["expires_at"] = "2020-01-01T00:00:00+00:00"
    fake.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body).encode())


@pytest.fixture
def fake() -> FakeS3:
    return FakeS3()


@pytest.fixture
def store(fake: FakeS3) -> RegistryStore:
    return RegistryStore(fake, BUCKET)


def test_a_concurrent_create_of_the_same_tenant_loses_the_precondition_and_names_the_holder(
    fake: FakeS3, store: RegistryStore
) -> None:
    fake.before_put["platform/tenants/delta.json"] = lambda: store.create(
        _record("delta"), PLATFORM, holder="alice"
    )

    with pytest.raises(RecordExistsError, match="alice"):
        store.create(_record("delta"), PLATFORM, holder="bob")

    stored = store.read("delta")
    assert stored is not None
    assert stored.record.lease is not None and stored.record.lease.holder == "alice"
    assert fake.writes.count("platform/tenants/delta.json") == 1


def test_an_update_with_a_stale_etag_fails_and_leaves_the_stored_record(
    store: RegistryStore,
) -> None:
    created = store.create(_record("delta"), PLATFORM, holder="alice")
    first = store.update(
        created, replace(created.record, description="first"), PLATFORM, holder="alice"
    )

    with pytest.raises(StaleRecordError):
        store.update(
            created, replace(created.record, description="second"), PLATFORM, holder="alice"
        )

    stored = store.read("delta")
    assert stored is not None
    assert stored.record.description == "first"
    assert stored.etag == first.etag
    assert stored.record.generation == 2


def test_a_lease_held_by_another_administrator_blocks_writes_until_it_expires(
    fake: FakeS3, store: RegistryStore
) -> None:
    created = store.create(_record("delta"), PLATFORM, holder="alice")

    with pytest.raises(LeaseHeldError, match="alice"):
        store.acquire_lease("delta", holder="bob")
    with pytest.raises(LeaseHeldError, match="alice"):
        store.update(created, replace(created.record, description="x"), PLATFORM, holder="bob")

    _expire_lease(fake, "delta")
    leased = store.acquire_lease("delta", holder="bob")
    assert leased.record.lease is not None and leased.record.lease.holder == "bob"
    updated = store.update(leased, replace(leased.record, description="x"), PLATFORM, holder="bob")
    assert updated.record.description == "x"

    released = store.release_lease(updated, holder="bob")
    assert released.record.lease is None


def test_break_lease_clears_the_lease_and_returns_the_prior_holder(store: RegistryStore) -> None:
    store.create(_record("delta"), PLATFORM, holder="alice")

    assert store.break_lease("delta") == "alice"

    leased = store.acquire_lease("delta", holder="bob")
    assert leased.record.lease is not None and leased.record.lease.holder == "bob"


@pytest.mark.parametrize("tombstone", [State.REMOVED, State.PURGED])
def test_a_removed_tenant_name_is_refused_before_any_write_and_names_the_tombstone_version(
    fake: FakeS3, store: RegistryStore, tombstone: State
) -> None:
    stored = store.create(_record("gamma"), PLATFORM, holder="alice")
    stored = store.update(
        stored,
        replace(stored.record, desired_state=State.REMOVED, observed_state=State.REMOVED),
        PLATFORM,
        holder="alice",
    )
    if tombstone is State.PURGED:
        stored = store.update(
            stored,
            replace(stored.record, desired_state=State.PURGED, observed_state=State.PURGED),
            PLATFORM,
            holder="alice",
        )
    store.release_lease(stored, holder="alice")
    version = fake.objects["platform/tenants/gamma.json"][-1]["VersionId"]
    writes = len(fake.writes)

    with pytest.raises(RecordExistsError, match=rf"{tombstone}.*{version}"):
        store.create(_record("gamma", config_repository=None), PLATFORM, holder="bob")
    assert len(fake.writes) == writes


def test_a_tombstone_never_returns_to_active(store: RegistryStore) -> None:
    stored = store.create(_record("gamma"), PLATFORM, holder="alice")
    stored = store.update(
        stored, replace(stored.record, desired_state=State.REMOVED), PLATFORM, holder="alice"
    )

    with pytest.raises(TombstoneError, match="gamma"):
        store.update(
            stored, replace(stored.record, desired_state=State.ACTIVE), PLATFORM, holder="alice"
        )


def test_a_unique_value_another_tenant_holds_is_refused_before_a_record_is_written(
    fake: FakeS3, store: RegistryStore
) -> None:
    store.create(
        _record("delta", config_repository={"github_repository": "navapbc/shared"}),
        PLATFORM,
        holder="alice",
    )

    with pytest.raises(ClaimHeldError, match="delta"):
        store.create(
            _record("omega", config_repository={"github_repository": "NavaPBC/Shared"}),
            PLATFORM,
            holder="bob",
        )
    assert "platform/tenants/omega.json" not in fake.objects

    store.claim("delta", ClaimKind.CONFIG_REPOSITORY, "navapbc/shared")


def test_a_value_a_tenant_once_held_stays_reserved_after_it_changes(store: RegistryStore) -> None:
    stored = store.create(_record("delta"), PLATFORM, holder="alice")
    store.update(
        stored,
        replace(stored.record, config_repository={"github_repository": "navapbc/delta-next"}),
        PLATFORM,
        holder="alice",
    )

    with pytest.raises(ClaimHeldError, match="delta"):
        store.create(
            _record("omega", config_repository={"github_repository": "navapbc/delta-config"}),
            PLATFORM,
            holder="bob",
        )


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"name": "default"}, "default"),
        ({"name": "A1"}, "A1"),
        ({"name": "a" * 17}, "a" * 17),
        ({"settings": {"JIRA_TOKEN": "x"}}, "JIRA_TOKEN"),
        ({"settings": {"MAX_CONCURRENT_RUNS": "9"}}, "MAX_CONCURRENT_RUNS"),
        ({"settings": {"TENANT_CONFIG_BUCKET": "b"}}, "TENANT_CONFIG_BUCKET"),
        (
            {
                "ticket_store": {
                    "operators": ["arn:aws:iam::123456789012:role/agentic-eks-tenant-beta"]
                }
            },
            "agentic-eks-tenant-beta",
        ),
        (
            {"mcp_gateway_token_readers": ["arn:aws:iam::123456789012:role/agentic-eks-webhook"]},
            "agentic-eks-webhook",
        ),
        ({"mcp_gateway_host": "mcp-delta.other.example"}, "mcp-delta.other.example"),
        ({"shared_secrets": ["litellm_master_key"]}, "litellm_master_key"),
        ({"secrets": ["mcp_gateway_token"]}, "mcp_gateway_token"),
        ({"config_repository": {"github_repository": "no-slash"}}, "no-slash"),
        (
            {"config_repository": {"github_repository": "o/r", "allowed_refs": ["main"]}},
            "allowed_refs",
        ),
        ({"ticket_store": {"bucket_name": "Upper_Case"}}, "Upper_Case"),
        ({"escalation_action_key_version": 0}, "escalation_action_key_version"),
    ],
)
def test_validation_refuses_the_entry_and_names_the_offending_value(
    changes: dict[str, Any], named: str
) -> None:
    with pytest.raises(InvalidRecordError, match=named):
        validate_record(_record(**({"name": "delta"} | changes)), PLATFORM)


def test_validation_accepts_the_tenant_own_roles_as_principals() -> None:
    own = "arn:aws:iam::123456789012:role/agentic-tenant-delta-upload"

    validate_record(_record("delta", mcp_gateway_token_readers=[own]), PLATFORM)


def test_a_config_repository_needs_a_github_oidc_provider() -> None:
    with pytest.raises(InvalidRecordError, match="oidc"):
        validate_record(_record("delta"), replace(PLATFORM, github_oidc_provider_arn=""))


@pytest.mark.parametrize("field", ["model_limits", "sandbox_quota", "colour"])
def test_a_record_with_a_platform_only_or_unknown_field_is_refused(field: str) -> None:
    fields = {"name": "delta", "description": "d", field: {"monthly_budget_usd": 900}}

    with pytest.raises(InvalidRecordError, match=field):
        TenantRecord.from_dict(fields)


def test_merged_tenants_lets_a_record_win_and_drops_tombstones(store: RegistryStore) -> None:
    stored = store.create(_record("adp"), PLATFORM, holder="alice")
    store.update(
        stored, replace(stored.record, observed_state=State.ACTIVE), PLATFORM, holder="alice"
    )
    gamma = store.create(_record("gamma"), PLATFORM, holder="alice")
    store.update(
        gamma, replace(gamma.record, desired_state=State.REMOVED), PLATFORM, holder="alice"
    )
    listed = [{"name": "adp", "settings": {}}, {"name": "beta"}, {"name": "gamma"}]

    merged = store.merged_tenants(listed)

    assert [tenant.name for tenant in merged] == ["adp", "beta"]
    adp, beta = merged
    assert adp.record is not None and adp.record.settings == {"TICKET_BACKEND": "rebar"}
    assert adp.listed is None
    assert beta.record is None and beta.listed == {"name": "beta"}
    assert beta.desired_state is State.ACTIVE
    assert [record.name for record in store.live_records()] == ["adp"]


def test_list_records_filters_by_desired_state(store: RegistryStore) -> None:
    store.create(_record("adp"), PLATFORM, holder="alice")
    beta = store.create(_record("beta"), PLATFORM, holder="alice")
    store.update(beta, replace(beta.record, desired_state=State.DISABLED), PLATFORM, holder="alice")

    assert [record.name for record in store.list_records()] == ["adp", "beta"]
    assert [record.name for record in store.list_records({State.DISABLED})] == ["beta"]


def test_recorded_resources_merge_under_the_holder_lease(store: RegistryStore) -> None:
    store.create(_record("gamma"), PLATFORM, holder="tenant-gamma-onboard")

    store.record_resources("gamma", {"kms_key": {"arn": "key/1"}}, holder="tenant-gamma-onboard")
    stored = store.record_resources(
        "gamma",
        {"database_role": {"role": "tenant_gamma"}, "kms_key": None},
        holder="tenant-gamma-onboard",
    )

    assert stored.record.resources == {"database_role": {"role": "tenant_gamma"}}
    gamma = store.read("gamma")
    assert gamma is not None
    assert gamma.record.resources == {"database_role": {"role": "tenant_gamma"}}


def test_a_resource_is_not_recorded_while_another_holder_leases_the_record(
    store: RegistryStore,
) -> None:
    store.create(_record("gamma"), PLATFORM, holder="alice")

    with pytest.raises(LeaseHeldError):
        store.record_resources(
            "gamma", {"kms_key": {"arn": "key/1"}}, holder="tenant-gamma-onboard"
        )

    gamma = store.read("gamma")
    assert gamma is not None
    assert gamma.record.resources == {}


def test_purge_is_refused_until_the_removal_completes(store: RegistryStore) -> None:
    store.create(_record("beta"), PLATFORM, holder="remove")
    store.set_state("beta", holder="remove", desired=State.REMOVED, observed=State.REMOVING)

    removing = store.read("beta")
    assert removing is not None
    with pytest.raises(PurgeRefusedError):
        require_removed(removing.record)

    store.set_state("beta", holder="remove", observed=State.REMOVED, release=True)
    removed = store.read("beta")
    assert removed is not None
    require_removed(removed.record)
    assert removed.record.lease is None
