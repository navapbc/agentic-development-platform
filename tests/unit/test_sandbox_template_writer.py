"""The template writer names exactly the pods the workers claim, and collects only stale ones."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from openhands.runtime.conversation import FakeConversationDriver
from openhands.runtime.provisioner import FakeSandboxProvisioner, sandbox_template
from openhands.runtime.runtime import SandboxRuntime
from scripts.tenant_registry import State
from services.integration import image_resolution
from services.integration.image_resolution import bound_digests, recorded
from services.integration.tenant_config import pinned
from services.orchestration.gates import image_admission
from services.orchestration.gates.claim_ops import builder_pool
from services.orchestration.gates.pod_runner import CHECKS_POD_RESOURCES, build_pod_manifest
from services.orchestration.sandbox_claims import WARM_POOLS
from services.orchestration.sandbox_template_writer import (
    TemplateWriter,
    sandbox_image_references,
    tenant_templates,
)
from services.orchestration.sandbox_templates import MANAGED_SELECTOR, SandboxTemplates
from tests.registry_fakes import BUCKET, RegistryBucket, record, serve_registry
from tests.support import hermetic_settings, write_image_policy

NAMESPACE = "tenant-acme-sandbox"
CUSTOM_IMAGE = "registry.example/custom-agent:1"
REPOSITORIES = """config_version: 1
defaults:
  backend: local
repositories:
  svc:
    path: ../svc
    profile: python-fastapi
  portal:
    path: ../portal
    profile: portal-e2e
"""
PROFILES = f"""config_version: 1
profiles:
  portal-e2e:
    description: The portal with its own agent image.
    sandbox_image: {CUSTOM_IMAGE}
"""


def _pin(reference: str) -> str:
    return f"{reference}@sha256:{hashlib.sha256(reference.encode()).hexdigest()}"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    env = tmp_path / "env"
    bundle = env / "tenants" / "acme"
    bundle.mkdir(parents=True)
    write_image_policy(env)
    (bundle / "repositories.yaml").write_text(REPOSITORIES)
    (bundle / "profiles.yaml").write_text(PROFILES)
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(env))

    async def _resolve(references):
        return {ref: _pin(ref) for ref in dict.fromkeys(references) if "@" not in ref}

    monkeypatch.setattr(image_resolution, "resolve_digests", _resolve)
    return hermetic_settings(
        tenants="acme",
        openhands_agent_server_image="ghcr.io/openhands/agent-server:1",
        gate_engine_builder_image="registry.example/buildah:1",
        sandbox_node_pool="sandbox",
        openhands_runtime_class="gvisor",
    )


async def _desired(settings, tmp_path: Path) -> set[str]:
    desired = await tenant_templates(settings, "acme", tmp_path / "store")
    assert desired.namespace == NAMESPACE
    return {template.name for template in desired.templates}


async def test_the_writer_names_the_templates_the_workers_claim(settings, tmp_path):
    names = await _desired(settings, tmp_path)
    digests = {
        reference: _pin(reference)
        for reference in (
            settings.gate_engine_builder_image,
            settings.openhands_agent_server_image,
            CUSTOM_IMAGE,
        )
    }

    with bound_digests(digests), pinned(tmp_path / "env" / "tenants" / "acme"):
        builder = recorded(settings.gate_engine_builder_image)
        account = image_admission.pod_service_account()
        gate = build_pod_manifest("gate-1", NAMESPACE, builder, node_pool="sandbox")
        checks = build_pod_manifest(
            "checks-1", NAMESPACE, builder, CHECKS_POD_RESOURCES, "sandbox", account
        )
        verify = build_pod_manifest(
            "verify-1",
            NAMESPACE,
            builder,
            node_pool="sandbox",
            service_account=image_admission.VERIFIER_SERVICE_ACCOUNT,
        )
        provisioner = FakeSandboxProvisioner()
        runtime = SandboxRuntime.from_settings(provisioner, FakeConversationDriver(), settings)
        runtime.namespace = NAMESPACE
        await runtime.run_implementation(execution_id="exec-1", task="t")
        runtime.image = recorded(CUSTOM_IMAGE)
        await runtime.run_implementation(execution_id="exec-2", task="t")

    assert {builder_pool(gate), builder_pool(checks), builder_pool(verify)} <= names
    agents = {sandbox_template(spec).name for spec in provisioner.specs}
    assert len(agents) == 2
    assert agents <= names


def test_a_ci_only_repository_adds_no_sandbox_image(settings, tmp_path):
    (tmp_path / "env" / "tenants" / "acme" / "repositories.yaml").write_text(
        "config_version: 1\ndefaults:\n  backend: local\n  profile: portal-e2e\n"
        "repositories:\n  svc:\n    path: ../svc\n    profile: python-fastapi\n"
        "  platform:\n    ci_only: true\n    owner: navapbc\n"
    )

    with pinned(tmp_path / "env" / "tenants" / "acme"):
        images = sandbox_image_references(settings)

    assert images == [settings.openhands_agent_server_image]


async def test_an_image_the_tenant_policy_refuses_gets_no_template(settings, tmp_path):
    write_image_policy(tmp_path / "env", "config_version: 1\nregistries: [registry.example/]\n")

    names = await _desired(settings, tmp_path)

    assert len([name for name in names if name.startswith("agent-")]) == 1
    assert any(name.startswith("builder-") for name in names)


async def test_a_tenant_whose_policy_refuses_the_tls_sidecar_gets_no_agent_template(
    settings, tmp_path
):
    write_image_policy(tmp_path / "env", "config_version: 1\nregistries: [registry.example/]\n")
    refused = settings.model_copy(
        update={"sandbox_tls_sidecar_image": f"elsewhere.example/tls-sidecar@sha256:{'f' * 64}"}
    )

    names = await _desired(refused, tmp_path)

    assert not [name for name in names if name.startswith("agent-")]
    assert any(name.startswith("builder-") for name in names)


class _Templates:
    def __init__(self, existing: dict[str, set[str]]) -> None:
        self.existing = existing
        self.applied: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, str]] = []

    async def apply(self, namespace, template):
        self.applied.append((namespace, template.name))
        self.existing.setdefault(namespace, set()).add(template.name)

    async def names(self, namespace):
        return set(self.existing.get(namespace, set()))

    async def delete(self, namespace, name):
        self.deleted.append((namespace, name))
        self.existing[namespace].discard(name)


class _Claims:
    def __init__(self, pools: list[str]) -> None:
        self.pools = pools

    async def list(self, namespace):
        return [SimpleNamespace(warm_pool=pool) for pool in self.pools]


async def test_a_stale_template_is_deleted_only_after_the_retention_and_never_while_claimed(
    settings, tmp_path
):
    now = [0.0]
    templates = _Templates({NAMESPACE: {"agent-stale", "agent-claimed"}})
    writer = TemplateWriter(
        settings=settings,
        templates=templates,
        claims=_Claims(["agent-claimed"]),
        store_root=tmp_path / "store",
        retention_seconds=100.0,
        clock=lambda: now[0],
    )

    assert await writer.reconcile() == []
    now[0] = 99.0
    await writer.reconcile()
    assert templates.deleted == []

    now[0] = 100.0
    await writer.reconcile()

    assert templates.deleted == [(NAMESPACE, "agent-stale")]
    assert "agent-claimed" in templates.existing[NAMESPACE]


async def test_a_tenant_without_a_bundle_fails_alone_and_collects_nothing(settings, tmp_path):
    templates = _Templates({"tenant-ghost-sandbox": {"agent-old"}})
    writer = TemplateWriter(
        settings=settings.model_copy(update={"tenants": "ghost,acme"}),
        templates=templates,
        claims=_Claims([]),
        store_root=tmp_path / "store",
        retention_seconds=0.0,
    )

    failures = await writer.reconcile()

    assert [failure.split(":")[0] for failure in failures] == ["ghost"]
    assert {namespace for namespace, _ in templates.applied} == {NAMESPACE}
    assert templates.deleted == []


class _Pools(_Templates):
    def __init__(self, existing: dict[str, set[str]], replicas: dict[str, dict[str, int]]) -> None:
        super().__init__(existing)
        self.replicas = replicas

    async def scale_to_zero(self, namespace):
        pools = self.replicas.get(namespace, {})
        scaled = sorted(name for name, count in pools.items() if count)
        pools.update(dict.fromkeys(pools, 0))
        return scaled


async def test_a_disabled_tenant_has_its_warm_pools_at_zero_and_a_removed_one_loses_its_templates(
    settings, tmp_path, monkeypatch
):
    serve_registry(
        monkeypatch, RegistryBucket(record("acme", State.DISABLED), record("gone", State.REMOVED))
    )
    gone = "tenant-gone-sandbox"
    templates = _Pools(
        {NAMESPACE: {"agent-kept"}, gone: {"agent-old", "builder-old"}},
        {NAMESPACE: {"agent-kept": 2}},
    )
    writer = TemplateWriter(
        settings=settings.model_copy(update={"tenant_config_bucket": BUCKET}),
        templates=templates,
        claims=_Claims([]),
        store_root=tmp_path / "store",
        retention_seconds=0.0,
    )

    assert await writer.reconcile() == []

    assert templates.applied == []
    assert templates.replicas[NAMESPACE] == {"agent-kept": 0}
    assert templates.existing[NAMESPACE] == {"agent-kept"}
    assert sorted(templates.deleted) == [(gone, "agent-old"), (gone, "builder-old")]


class _CustomObjects:
    def __init__(self, pools: dict[str, int]) -> None:
        self.pools = pools
        self.calls: list[tuple[str, str]] = []

    def list_namespaced_custom_object(self, group, version, namespace, plural, label_selector=""):
        assert (plural, label_selector) == (WARM_POOLS, MANAGED_SELECTOR)
        return {
            "items": [
                {"metadata": {"name": name}, "spec": {"replicas": count}}
                for name, count in self.pools.items()
            ]
        }

    def delete_namespaced_custom_object(self, group, version, namespace, plural, name):
        self.calls.append(("delete", name))
        del self.pools[name]

    def create_namespaced_custom_object(self, group, version, namespace, plural, body):
        self.calls.append(("create", body["metadata"]["name"]))
        assert body["spec"]["sandboxTemplateRef"] == {"name": body["metadata"]["name"]}
        self.pools[body["metadata"]["name"]] = body["spec"]["replicas"]


async def test_a_warm_pool_with_replicas_is_replaced_by_one_at_zero(monkeypatch):
    custom = _CustomObjects({"agent-busy": 3, "agent-idle": 0})
    templates = SandboxTemplates(in_cluster=False)
    monkeypatch.setattr(templates, "_custom", lambda: custom)

    assert await templates.scale_to_zero(NAMESPACE) == ["agent-busy"]

    assert custom.pools == {"agent-busy": 0, "agent-idle": 0}
    assert custom.calls == [("delete", "agent-busy"), ("create", "agent-busy")]
