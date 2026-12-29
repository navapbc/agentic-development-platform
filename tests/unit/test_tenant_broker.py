"""The tenant broker answers a tenant workload only for its own team, runs, and images."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any

import httpx
import pytest
from services.identity.local_issuer import LocalIssuer, LocalIssuerVerifier
from services.integration.image_policy import FindingException, ImagePolicy
from services.integration.litellm_admin import (
    LiteLLMAdminClient,
    TeamLimits,
    derive_run_model_key,
    derive_tenant_service_key,
    run_key_alias,
)
from services.tenant_admin.broker import ManagementBroker
from services.tenant_broker import (
    MANAGEMENT_WORKLOAD,
    SERVICE_ACCOUNT_AUDIENCE,
    WORKFLOW_WORKLOAD,
)
from services.tenant_broker.auth import CallerIdentity
from services.tenant_broker.client import BrokerRefused, TenantBrokerClient
from services.tenant_broker.images import TenantImages
from services.tenant_broker.server import BrokerService
from tests.support import hermetic_settings

DERIVATION = "derivation-secret-of-this-install"
ISSUER_KEY = "local-issuer-key-of-this-install"
MASTERS = ("sk-master-before", "sk-master-after")
REGISTRY = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
TENANT_PREFIX = f"{REGISTRY}/agentic/tenants/{{tenant}}/"
CACHE_PREFIX = f"{REGISTRY}/agentic/cache/docker-hub/"
DIGEST = "sha256:" + "a" * 64


class _FakeLiteLLM:
    """An in-memory LiteLLM admin API that enforces unique key aliases like the v1.109 proxy."""

    def __init__(self) -> None:
        self.keys: dict[str, dict] = {}
        self.teams: dict[str, dict] = {}
        self.spend_logs: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, str, dict]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] in {f"Bearer {master}" for master in MASTERS}
        body = json.loads(request.content) if request.content else {}
        params = dict(request.url.params)
        self.calls.append((request.method, request.url.path, body or params))
        route = (request.method, request.url.path)
        if route == ("POST", "/v2/key/info"):
            found = [self.keys[key] for key in body["keys"] if key in self.keys]
            return httpx.Response(200, json={"key": body["keys"], "info": found})
        if route == ("POST", "/key/generate"):
            taken = any(key["key_alias"] == body["key_alias"] for key in self.keys.values())
            if body["key"] in self.keys or taken:
                return httpx.Response(400, json={"error": "Key with alias already exists."})
            self.keys[body["key"]] = {"spend": 0.0, **body}
            return httpx.Response(200, json={"key": body["key"]})
        if route == ("POST", "/key/update"):
            self.keys[body["key"]].update(body)
            return httpx.Response(200, json=body)
        if route == ("GET", "/key/list"):
            held = [
                {k: v for k, v in key.items() if k != "key"}
                for key in self.keys.values()
                if key["key_alias"] == params["key_alias"]
            ]
            return httpx.Response(200, json={"keys": held})
        if route == ("POST", "/key/delete"):
            doomed = [
                value
                for value, key in self.keys.items()
                if value in body.get("keys", []) or key["key_alias"] in body.get("key_aliases", [])
            ]
            if not doomed:
                return httpx.Response(404, json={"detail": "no key"})
            for value in doomed:
                del self.keys[value]
            return httpx.Response(200, json={"deleted_keys": doomed})
        if route == ("GET", "/team/info"):
            team = self.teams.get(params["team_id"])
            if team is None:
                return httpx.Response(404, json={"detail": "team not found"})
            return httpx.Response(200, json={"team_id": params["team_id"], "team_info": team})
        if route == ("POST", "/team/new"):
            self.teams[body["team_id"]] = {**body, "spend": 0.0}
            return httpx.Response(200, json=body)
        if route == ("POST", "/team/update"):
            self.teams[body["team_id"]].update(body)
            return httpx.Response(200, json=body)
        if route == ("GET", "/spend/logs"):
            return httpx.Response(200, json=self.spend_logs.get(params["api_key"], []))
        return httpx.Response(404, json={"detail": "no route"})

    def generated(self) -> list[dict]:
        return [body for method, path, body in self.calls if path == "/key/generate"]

    def team_reads(self) -> list[str]:
        return [body["team_id"] for method, path, body in self.calls if path == "/team/info"]


class _Executions:
    def __init__(self, tenants: dict[str, str]) -> None:
        self._tenants = tenants

    async def tenant_of(self, execution_id: str) -> str | None:
        return self._tenants.get(execution_id)


def _review(token: str) -> dict[str, Any]:
    namespace, account = token.removeprefix("sa:").split(":")
    return {
        "authenticated": True,
        "audiences": [SERVICE_ACCOUNT_AUDIENCE],
        "user": {
            "username": f"system:serviceaccount:{namespace}:{account}",
            "extra": {"authentication.kubernetes.io/pod-uid": ["pod-uid"]},
        },
    }


class _Ecr:
    def __init__(self) -> None:
        self.requests: list[dict] = []

    def batch_get_image(self, **request: Any) -> dict:
        self.requests.append(request)
        return {
            "images": [{"imageManifestMediaType": "application/vnd.oci.image.manifest.v1+json"}]
        }


class _Inspector:
    def list_coverage(self, **request: Any) -> dict:
        return {
            "coveredResources": [{"scanStatus": {"statusCode": "ACTIVE", "reason": "SUCCESSFUL"}}]
        }

    def list_findings(self, **request: Any) -> dict:
        return {
            "findings": [
                {
                    "severity": "HIGH",
                    "packageVulnerabilityDetails": {"vulnerabilityId": "CVE-2026-0001"},
                }
            ]
        }


class _Aws:
    def __init__(self) -> None:
        self.ecr = _Ecr()
        self.inspector = _Inspector()

    def __call__(self, region: str) -> dict[str, Any]:
        return {"ecr": self.ecr, "inspector2": self.inspector}


def _images(
    aws: _Aws,
    registry: httpx.MockTransport | None = None,
    platform_exceptions: tuple[FindingException, ...] = (),
) -> TenantImages:
    policy = ImagePolicy(
        tenant_prefix=TENANT_PREFIX,
        caches=(CACHE_PREFIX,),
        platform_registries=(REGISTRY,),
    )
    return TenantImages(
        policy=lambda: policy,
        platform_exceptions=lambda: platform_exceptions,
        clients=aws,
        registry_token=lambda account, region: "QVdTOnRva2Vu",
        registry=httpx.Client(
            transport=registry or httpx.MockTransport(lambda r: httpx.Response(500))
        ),
    )


def _service(
    litellm: _FakeLiteLLM,
    *,
    master: str = MASTERS[0],
    aws: _Aws | None = None,
    registry=None,
    platform_exceptions: tuple[FindingException, ...] = (),
    grants: Any = None,
    implementation_max_cost_usd: float = 5.0,
    registry_tokens: Any = None,
):
    admin = LiteLLMAdminClient(
        "https://litellm:4443",
        master,
        transport=httpx.MockTransport(litellm.handle),
    )
    identity = CallerIdentity(
        review=_review,
        tenants=lambda: ("adp", "beta"),
        platform={
            "agentic-dev-platform-local": LocalIssuerVerifier(
                ISSUER_KEY, SERVICE_ACCOUNT_AUDIENCE, {MANAGEMENT_WORKLOAD, WORKFLOW_WORKLOAD}
            )
        },
    )
    return BrokerService(
        identity=identity,
        admin=admin,
        derivation_secret=DERIVATION,
        executions=_Executions({"exec-adp": "adp", "exec-beta": "beta"}),
        settings=hermetic_settings(
            run_model_budget_usd=4.5,
            run_model_access_ttl_seconds=3600,
            implementation_max_cost_usd=implementation_max_cost_usd,
            implementation_max_llm_calls=200,
            implementation_max_tokens=2_000_000,
        ),
        images=_images(aws or _Aws(), registry, platform_exceptions),
        grants=grants,
        registry_tokens=registry_tokens,
    )


def _client[Client: TenantBrokerClient](
    service: BrokerService, token: str, kind: type[Client] = TenantBrokerClient
) -> Client:
    async def route(request: httpx.Request) -> httpx.Response:
        reply = await service.handle(
            request.url.path, request.headers.get("Authorization"), request.content
        )
        return httpx.Response(reply.status, json=dict(reply.body))

    return kind(
        "https://tenant-broker:8170",
        lambda: token,
        transport=httpx.MockTransport(route),
    )


ADP_WORKER = "sa:tenant-adp:activity-worker"


def _admin_token() -> str:
    return LocalIssuer(ISSUER_KEY).token(MANAGEMENT_WORKLOAD, SERVICE_ACCOUNT_AUDIENCE)


def _workflow_token() -> str:
    return LocalIssuer(ISSUER_KEY).token(WORKFLOW_WORKLOAD, SERVICE_ACCOUNT_AUDIENCE)


@pytest.fixture
def litellm() -> _FakeLiteLLM:
    return _FakeLiteLLM()


async def test_a_tenant_worker_receives_a_run_key_of_its_team_for_model_routes_only(litellm):
    key = await _client(_service(litellm), ADP_WORKER).run_key("exec-adp")

    [generated] = litellm.generated()
    assert generated["key"] == key
    assert generated["team_id"] == "adp"
    assert generated["allowed_routes"] == ["llm_api_routes"]
    assert generated["max_budget"] == 4.5
    assert generated["duration"] == "3600s"
    assert "adp" in litellm.teams


async def test_a_run_key_for_another_tenants_execution_is_refused(litellm):
    with pytest.raises(BrokerRefused) as refused:
        await _client(_service(litellm), ADP_WORKER).run_key("exec-beta")

    assert refused.value.status == 403
    assert refused.value.error == "execution_not_owned"
    assert litellm.generated() == []


async def test_only_the_management_plane_applies_team_limits(litellm):
    limits = TeamLimits(max_budget=250.0, budget_duration="30d", tpm_limit=200000)

    with pytest.raises(BrokerRefused) as refused:
        await _client(_service(litellm), ADP_WORKER).apply_team_limits("adp", limits)
    assert refused.value.status == 403
    assert refused.value.error == "management_only"
    assert "adp" not in litellm.teams

    await _client(_service(litellm), _admin_token()).apply_team_limits("adp", limits)
    assert litellm.teams["adp"]["max_budget"] == 250.0
    assert litellm.teams["adp"]["tpm_limit"] == 200000


async def test_only_the_management_plane_blocks_and_unblocks_a_team(litellm):
    litellm.teams["beta"] = {"team_id": "beta", "spend": 0.0}

    def management(token: str) -> ManagementBroker:
        return _client(_service(litellm), token, ManagementBroker)

    with pytest.raises(BrokerRefused) as refused:
        await management(ADP_WORKER).block_team("beta")
    assert refused.value.status == 403
    assert refused.value.error == "management_only"
    assert "blocked" not in litellm.teams["beta"]

    await management(_admin_token()).block_team("beta")
    assert litellm.teams["beta"]["blocked"] is True
    await management(_admin_token()).unblock_team("beta")
    assert litellm.teams["beta"]["blocked"] is False


async def test_a_tenant_worker_naming_another_tenant_receives_its_own_service_key(litellm):
    key = await _client(_service(litellm), ADP_WORKER).service_key("beta")

    assert key == derive_tenant_service_key(DERIVATION, "adp")
    assert [generated["team_id"] for generated in litellm.generated()] == ["adp"]
    assert "beta" not in litellm.teams


async def test_the_management_plane_receives_the_service_key_of_the_tenant_it_names(litellm):
    key = await _client(_service(litellm), _admin_token()).service_key("beta")

    assert key == derive_tenant_service_key(DERIVATION, "beta")
    assert [generated["team_id"] for generated in litellm.generated()] == ["beta"]


async def test_a_workflow_token_receives_no_service_key(litellm):
    with pytest.raises(BrokerRefused) as refused:
        await _client(_service(litellm), _workflow_token()).service_key("beta")

    assert refused.value.status == 403
    assert refused.value.error == "management_only"
    assert litellm.generated() == []


async def test_a_tenant_worker_cannot_delete_keys(litellm):
    service_key = derive_tenant_service_key(DERIVATION, "adp")
    litellm.keys[service_key] = {"key": service_key, "key_alias": "tenant-adp", "spend": 0.0}

    with pytest.raises(BrokerRefused) as refused:
        await _client(_service(litellm), ADP_WORKER).delete_keys(
            "adp", ["exec-adp"], service_key=True
        )

    assert refused.value.status == 403
    assert refused.value.error == "management_only"
    assert service_key in litellm.keys


async def test_a_tenant_worker_cannot_delete_a_team(litellm):
    litellm.teams["adp"] = {"team_id": "adp", "spend": 0.0}

    with pytest.raises(BrokerRefused) as refused:
        await _client(_service(litellm), ADP_WORKER).delete_team("adp")

    assert refused.value.status == 403
    assert refused.value.error == "management_only"
    assert "adp" in litellm.teams


async def test_a_master_key_change_keeps_the_run_key(litellm):
    before = await _client(_service(litellm, master=MASTERS[0]), ADP_WORKER).run_key("exec-adp")
    after = await _client(_service(litellm, master=MASTERS[1]), ADP_WORKER).run_key("exec-adp")

    assert after == before == derive_run_model_key(DERIVATION, "exec-adp")
    assert before not in {derive_run_model_key(master, "exec-adp") for master in MASTERS}


async def test_an_alias_held_by_another_key_moves_its_spend_to_the_new_key(litellm):
    earlier = derive_run_model_key(MASTERS[0], "exec-adp")
    litellm.keys[earlier] = {"key": earlier, "key_alias": run_key_alias("exec-adp"), "spend": 1.75}

    key = await _client(_service(litellm), ADP_WORKER).run_key("exec-adp")

    assert earlier not in litellm.keys
    assert litellm.keys[key]["spend"] == 1.75
    assert litellm.keys[key]["key_alias"] == run_key_alias("exec-adp")


async def test_a_budget_read_returns_the_callers_team_only(litellm):
    litellm.teams["adp"] = {"team_id": "adp", "spend": 3.0, "max_budget": 500.0}
    litellm.teams["beta"] = {"team_id": "beta", "spend": 7.0, "max_budget": 500.0}
    service = _service(litellm)

    named_beta = await service.handle(
        "/v1/budget", f"Bearer {ADP_WORKER}", json.dumps({"tenant": "beta"}).encode()
    )
    budget = await _client(service, ADP_WORKER).budget()

    assert named_beta.status == 200
    assert named_beta.body["team"]["spend"] == 3.0
    assert budget.team_spend == 3.0
    assert litellm.team_reads() == ["adp", "adp"]


async def test_an_image_scan_answers_for_the_callers_images_only(litellm):
    aws = _Aws()
    client = _client(_service(litellm, aws=aws), ADP_WORKER)

    scan = await client.image_scan(f"{REGISTRY}/agentic/tenants/adp/app@{DIGEST}", "amd64")

    assert scan.state == "scanned"
    assert [(finding.id, finding.severity) for finding in scan.findings] == [
        ("CVE-2026-0001", "HIGH")
    ]
    with pytest.raises(BrokerRefused) as refused:
        await client.image_scan(f"{REGISTRY}/agentic/tenants/beta/app@{DIGEST}", "amd64")
    assert refused.value.status == 403
    assert refused.value.error == "image_not_admitted"
    assert [request["repositoryName"] for request in aws.ecr.requests] == [
        "agentic/tenants/adp/app"
    ]


def _accepting(image: str, finding: str = "CVE-2026-0001") -> FindingException:
    return FindingException(image, (finding,), "accepted", date(2999, 1, 1))


async def test_an_image_scan_leaves_out_the_findings_the_platform_exceptions_accept(litellm):
    image = f"{REGISTRY}/agentic/tenants/adp/app@{DIGEST}"
    accepted = _client(_service(litellm, platform_exceptions=(_accepting(image),)), ADP_WORKER)
    other = _client(
        _service(litellm, platform_exceptions=(_accepting(image, "CVE-2026-0002"),)), ADP_WORKER
    )

    assert (await accepted.image_scan(image, "amd64")).findings == ()
    assert [finding.id for finding in (await other.image_scan(image, "amd64")).findings] == [
        "CVE-2026-0001"
    ]


async def test_a_platform_exception_of_the_requested_name_applies_only_to_its_own_digest(
    litellm,
):
    requested = f"docker.io/library/python@{DIGEST}"
    cached = f"{CACHE_PREFIX}library/python@{DIGEST}"
    client = _client(_service(litellm, platform_exceptions=(_accepting(requested),)), ADP_WORKER)

    same = await client.image_scan(cached, "amd64", requested=requested)
    moved = await client.image_scan(
        cached, "amd64", requested=f"docker.io/library/python@sha256:{'b' * 64}"
    )

    assert same.findings == ()
    assert [finding.id for finding in moved.findings] == ["CVE-2026-0001"]


async def test_a_cache_fill_pulls_the_manifest_through_the_cache_with_the_brokers_token(litellm):
    pulled: list[httpx.Request] = []

    def registry(request: httpx.Request) -> httpx.Response:
        pulled.append(request)
        return httpx.Response(200)

    client = _client(_service(litellm, registry=httpx.MockTransport(registry)), ADP_WORKER)

    await client.fill_cache(f"{CACHE_PREFIX}library/python@{DIGEST}")
    with pytest.raises(BrokerRefused) as refused:
        await client.fill_cache(f"{REGISTRY}/agentic/tenants/adp/app@{DIGEST}")

    assert [request.url.path for request in pulled] == [
        f"/v2/agentic/cache/docker-hub/library/python/manifests/{DIGEST}"
    ]
    assert pulled[0].headers["Authorization"] == "Basic QVdTOnRva2Vu"
    assert refused.value.error == "not_a_cache_image"


ARTIFACTORY = "artifactory.example.gov"
BOT_TOKEN = "bot-token-of-the-registry"
MINTED = "minted-registry-token"


class _Artifactory:
    def __init__(self, answer: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.answer = answer or httpx.Response(
            200, json={"access_token": MINTED, "expires_in": 600, "token_type": "Bearer"}
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer


def _registry_tokens(monkeypatch, tmp_path, artifactory: _Artifactory, mode: str = "external"):
    from services.tenant_broker.registry_tokens import load_registry_tokens

    (tmp_path / "registries.yaml").write_text(
        f"config_version: 1\nmode: {mode}\n"
        + ("credential:\n  username: platform-puller\n" if mode == "external" else "")
        + f"mirrors:\n  docker.io: {ARTIFACTORY}/docker-remote\n"
    )
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(tmp_path))
    environ = {"REGISTRY_BOT_TOKEN": BOT_TOKEN, "REGISTRY_ACCESS_TTL_SECONDS": "600"}
    client = httpx.Client(transport=httpx.MockTransport(artifactory.handle))
    return lambda: load_registry_tokens(client, environ)


async def test_a_registry_token_is_minted_for_the_callers_execution_with_its_lifetime(
    litellm, monkeypatch, tmp_path
):
    from urllib.parse import parse_qs

    artifactory = _Artifactory()
    service = _service(
        litellm, registry_tokens=_registry_tokens(monkeypatch, tmp_path, artifactory)
    )

    issued = await _client(service, ADP_WORKER).registry_token("exec-adp")

    assert (issued.token, issued.expires_in_seconds) == (MINTED, 600)
    [request] = artifactory.requests
    assert str(request.url) == f"https://{ARTIFACTORY}/access/api/v1/tokens"
    assert request.headers["Authorization"] == f"Bearer {BOT_TOKEN}"
    assert parse_qs(request.content.decode()) == {
        "scope": ["applied-permissions/user"],
        "expires_in": ["600"],
        "description": ["agentic-dev-platform tenant adp execution exec-adp"],
    }
    assert MINTED not in repr(issued)


async def test_a_registry_token_for_another_tenants_execution_is_refused(
    litellm, monkeypatch, tmp_path
):
    artifactory = _Artifactory()
    service = _service(
        litellm, registry_tokens=_registry_tokens(monkeypatch, tmp_path, artifactory)
    )

    with pytest.raises(BrokerRefused) as refused:
        await _client(service, ADP_WORKER).registry_token("exec-beta")

    assert (refused.value.status, refused.value.error) == (403, "execution_not_owned")
    assert artifactory.requests == []


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(403, json={"errors": [{"message": "denied"}]}), httpx.Response(200, json={})],
)
async def test_an_artifactory_failure_answers_registry_unavailable_and_logs_no_token(
    litellm, monkeypatch, tmp_path, answer
):
    from structlog.testing import capture_logs

    artifactory = _Artifactory(answer)
    service = _service(
        litellm, registry_tokens=_registry_tokens(monkeypatch, tmp_path, artifactory)
    )

    with capture_logs() as logs, pytest.raises(BrokerRefused) as refused:
        await _client(service, ADP_WORKER).registry_token("exec-adp")

    assert (refused.value.status, refused.value.error) == (502, "registry_unavailable")
    assert [entry["event"] for entry in logs] == ["tenant_broker_registry_failed"]
    assert BOT_TOKEN not in repr(logs) and BOT_TOKEN not in str(refused.value)


async def test_an_issued_registry_token_is_logged_without_the_token(litellm, monkeypatch, tmp_path):
    from structlog.testing import capture_logs

    artifactory = _Artifactory()
    service = _service(
        litellm, registry_tokens=_registry_tokens(monkeypatch, tmp_path, artifactory)
    )

    with capture_logs() as logs:
        await _client(service, ADP_WORKER).registry_token("exec-adp")

    assert [entry["event"] for entry in logs] == ["tenant_broker_registry_token_issued"]
    assert logs[0]["tenant"] == "adp" and logs[0]["execution_id"] == "exec-adp"
    assert MINTED not in repr(logs) and BOT_TOKEN not in repr(logs)


async def test_a_registry_token_outside_external_mode_is_not_configured(
    litellm, monkeypatch, tmp_path
):
    artifactory = _Artifactory()
    tokens = _registry_tokens(monkeypatch, tmp_path, artifactory, mode="aws")

    with pytest.raises(BrokerRefused) as refused:
        await _client(_service(litellm, registry_tokens=tokens), ADP_WORKER).registry_token(
            "exec-adp"
        )

    assert (refused.value.status, refused.value.error) == (503, "not_configured")
    assert artifactory.requests == []


async def test_a_tenant_worker_revokes_only_the_run_keys_of_its_own_executions(litellm):
    adp = _client(_service(litellm), ADP_WORKER)
    key = await adp.run_key("exec-adp")
    beta_key = await _client(_service(litellm), "sa:tenant-beta:activity-worker").run_key(
        "exec-beta"
    )

    with pytest.raises(BrokerRefused) as refused:
        await adp.revoke_run_key("exec-beta")
    assert (refused.value.status, refused.value.error) == (403, "execution_not_owned")
    assert beta_key in litellm.keys

    assert await adp.revoke_run_key("exec-adp") is True
    assert key not in litellm.keys
    assert await adp.revoke_run_key("exec-adp") is False


async def test_the_workflow_worker_reads_a_runs_limits_and_the_usage_litellm_logged(litellm):
    key = derive_run_model_key(DERIVATION, "exec-adp")
    litellm.keys[key] = {"key": key, "key_alias": "run-exec-adp", "spend": 0.4}
    litellm.spend_logs[hashlib.sha256(key.encode()).hexdigest()] = [
        {"spend": 0.2, "total_tokens": 1200, "status": "success", "metadata": {}} for _ in range(3)
    ]

    budget = await _client(_service(litellm), _workflow_token()).run_budget("adp", "exec-adp")

    assert (budget.max_cost_usd, budget.max_llm_calls, budget.max_tokens) == (5.0, 200, 2_000_000)
    assert (budget.llm_calls, budget.tokens) == (3, 3600)
    assert budget.cost_usd == pytest.approx(0.6)


class _Grants:
    def __init__(self, *grants: Any) -> None:
        self._grants = list(grants)

    async def for_limit(self, tenant: str, limit_name: str) -> list[Any]:
        return [g for g in self._grants if (g.tenant, g.limit_name) == (tenant, limit_name)]


def _cost_grant(amount: float) -> Any:
    from services.orchestration.limit_grants import GRANTED, RUN_SCOPE, LimitGrant

    return LimitGrant(
        request_id="req-1",
        tenant="adp",
        limit_name="IMPLEMENTATION_MAX_COST_USD",
        scope=RUN_SCOPE,
        amount=amount,
        state=GRANTED,
        requester="slack:T1/UADMIN",
        execution_id="exec-adp",
    )


async def test_the_grants_apply_to_the_limits_a_run_pinned_and_not_the_current_settings(litellm):
    service = _service(litellm, grants=_Grants(_cost_grant(0.04)), implementation_max_cost_usd=5.0)
    pinned = {"max_cost_usd": 0.16, "max_llm_calls": 200, "max_tokens": 2_000_000}

    budget = await _client(service, _workflow_token()).run_budget(
        "adp", "exec-adp", configured=pinned
    )
    unpinned = await _client(service, _workflow_token()).run_budget("adp", "exec-adp")

    assert budget.configured == pinned
    assert budget.max_cost_usd == pytest.approx(0.20)
    assert unpinned.configured == {**pinned, "max_cost_usd": 5.0}
    assert unpinned.max_cost_usd == pytest.approx(5.04)


async def test_a_pinned_limit_that_is_not_a_number_is_refused(litellm):
    pinned = {"max_cost_usd": "lots", "max_llm_calls": 200, "max_tokens": 2_000_000}
    service = _service(litellm)

    reply = await service.handle(
        "/v1/run-budget",
        f"Bearer {_workflow_token()}",
        json.dumps({"tenant": "adp", "execution_id": "exec-adp", "configured": pinned}).encode(),
    )

    assert (reply.status, reply.body["error"]) == (400, "invalid_body")


@pytest.mark.parametrize(
    ("token", "tenant", "error"),
    [
        (ADP_WORKER, "adp", "workflow_only"),
        ("management", "adp", "workflow_only"),
        ("workflow", "beta", "execution_not_owned"),
    ],
)
async def test_a_run_budget_is_read_only_by_the_workflow_worker_for_the_runs_tenant(
    litellm, token: str, tenant, error
):
    caller = {"management": _admin_token(), "workflow": _workflow_token()}.get(token, token)

    with pytest.raises(BrokerRefused) as refused:
        await _client(_service(litellm), caller).run_budget(tenant, "exec-adp")

    assert (refused.value.status, refused.value.error) == (403, error)


@pytest.mark.parametrize("local", [False, True])
def test_the_workflow_client_presents_its_identity_and_verifies_the_configured_ca(
    monkeypatch, local
):
    import scripts.config
    from services import temporal_client
    from services.tenant_broker import client as broker_client

    class WebIdentity:
        def __init__(self, audience: str) -> None:
            self.audience = audience

        def token(self) -> str:
            return f"web-identity:{self.audience}"

    made: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        temporal_client,
        "process_values",
        lambda: {"LOCAL_IDENTITY_ISSUER_KEY": ISSUER_KEY} if local else {},
    )
    monkeypatch.setattr(temporal_client, "WebIdentityToken", WebIdentity)
    monkeypatch.setattr(
        scripts.config,
        "get_settings",
        lambda: hermetic_settings(tenant_broker_ca_file="/etc/agentic-local-ca/ca.pem"),
    )
    monkeypatch.setenv("TENANT_BROKER_URL", "https://broker.test:8170")
    monkeypatch.setattr(
        broker_client,
        "TenantBrokerClient",
        lambda url, token, **options: made.append((url, token(), options)),
    )

    broker_client.workflow_client()

    [(url, token, options)] = made
    assert url == "https://broker.test:8170"
    assert options == {"verify": "/etc/agentic-local-ca/ca.pem"}
    if local:
        verifier = LocalIssuerVerifier(ISSUER_KEY, SERVICE_ACCOUNT_AUDIENCE, {WORKFLOW_WORKLOAD})
        assert verifier.principal(token).workload == WORKFLOW_WORKLOAD
    else:
        assert token == f"web-identity:{SERVICE_ACCOUNT_AUDIENCE}"
