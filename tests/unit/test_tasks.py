"""Unit test for the invoke task surface."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any, cast

import pytest
import tasks as tasks_module
import yaml
from invoke.collection import Collection
from invoke.context import Context
from invoke.exceptions import Exit
from invoke.runners import Result
from invoke.tasks import Task
from tests.support import hermetic_settings, local_tenants

EXPECTED_TASKS = {
    "tunnel-start",
    "tunnel-stop",
    "tunnel-status",
    "connectivity-check",
    "config-check",
    "repos-compose",
    "local-up",
    "temporal-upgrade",
    "local-down",
    "local-stop",
    "local-destroy",
    "logs",
    "platform-logs",
    "db-migrate",
    "schedules-install",
    "db-reset",
    "db-bootstrap-roles",
    "seed",
    "import-rebar-tickets",
    "rebar-changes",
    "rebar-store-remote",
    "rebar-review-plan",
    "rebar-review-code",
    "operator-done",
    "smoke-test",
    "prompts-seed",
    "evidence-bucket-bootstrap",
    "review-eval",
    "context-eval",
    "cost-rollup",
    "reconcile-usage",
    "test",
    "ci",
    "sast",
    "terraform-test",
    "workflow-status",
    "resume-parked",
    "tenant-jobs",
    "limit-grant",
    "tenant-onboard",
    "tenant-update",
    "tenant-disable",
    "tenant-enable",
    "tenant-remove",
    "tenant-purge",
    "tenant-approve",
    "tenant-break-lease",
    "ci-binding",
    "durability-proof",
    "prune-worker-versions",
    "cbm-build",
    "publish-jumphost-image",
    "publish-temporal-images",
    "publish-platform-images",
    "github-release-guards",
    "image-scan",
    "image-mode-findings",
    "aws-release",
    "aws-services-check",
    "aws-destroy",
    "go-test",
    "temporal-certs",
    "clickhouse-certs",
    "webhook-certs",
    "litellm-certs",
    "tenant-broker-certs",
    "coordination-certs",
    "slack-poster-certs",
    "mcp-gateway-certs",
    "eks-deploy",
    "deployment-validate",
    "cronjob-catch-up",
    "langfuse-ui",
    "eks-api",
    "temporal-deploy",
    "platform-deploy",
    "temporal-ui",
    "reap",
    "scrub-workspaces",
    "intake",
    "index-repo",
    "repair",
    "gate",
    "restart",
    "demo-durable-task",
    "demo-durable-counter",
    "demo-coordination",
    "demo-repo-intelligence",
    "demo-draft-pr",
    "approve-pr",
    "k8s-deploy",
    "k8s-delete",
    "k8s-reload",
    "aws-login",
    "local-renew",
    "local-renew-install",
    "local-renew-uninstall",
    "repos-sync",
    "fetch-results",
    "gate-engine-images",
    "runtime-images",
    "image-push",
    "local-publish",
    "local-publish-install",
    "local-publish-status",
    "local-publish-uninstall",
    "tenant-config-validate",
    "tenant-config-publish",
    "tenant-config-upload",
    "tenant-config-env",
    "tenant-config-claims",
    "tenant-verify-aws",
    "tenant-isolation-probe",
    "webhook-setup",
    "webhook-teardown",
    "image-exceptions-add",
    "image-exceptions-prune",
    "semgrep-rules-update",
    "worktree-new",
    "worktree-check",
}


def test_invoke_namespace_exposes_documented_tasks():
    ns = tasks_module.ns
    assert isinstance(ns, Collection)
    assert set(ns.task_names) == EXPECTED_TASKS


def test_every_defined_task_is_registered_in_the_namespace():
    registered = set(tasks_module.ns.tasks.values())
    defined = {
        value
        for name, value in vars(tasks_module).items()
        if isinstance(value, Task) and not name.startswith("_")
    }

    assert defined <= registered


class _RecordingContext(Context):
    def __init__(self) -> None:
        super().__init__()
        self.commands: list[str] = []

    def run(self, command: str, **_: object) -> None:
        self.commands.append(command)


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("TENANT", raising=False)
    local_tenants(monkeypatch, tmp_path, "adp")
    from scripts.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _in_activity_worker(command: str) -> str:
    from scripts.config import get_settings
    from scripts.k8s_cluster import exec_argv
    from scripts.operator_identity import local_operator

    argv = ["env", f"ADP_OPERATOR={local_operator()}", "platform-entrypoint", *shlex.split(command)]
    return shlex.join(exec_argv(get_settings(), argv, tty=False))


def test_repair_runs_in_the_activity_worker(project):
    container, host = _RecordingContext(), _RecordingContext()

    tasks_module.repair(container, "T-1", retry=True)
    tasks_module.repair(host, "T-1", abandon=True, local=True)

    assert container.commands == [_in_activity_worker("python -m scripts.repair T-1 --retry")]
    assert host.commands == [f"{tasks_module.HOST_PYTHON} -m scripts.repair T-1 --abandon"]


def test_a_host_task_without_a_tenant_acts_on_the_one_local_tenant(project):
    container, host = _EnvRecordingContext(), _EnvRecordingContext()

    tasks_module.repair(container, "T-1", retry=True)
    tasks_module.repair(host, "T-1", retry=True, local=True)

    argv = shlex.split(container.runs[0][0])
    assert argv[argv.index("--namespace") + 1] == "tenant-adp"
    assert host.runs[0][1] == {"TENANT": "adp"}


@pytest.mark.parametrize(
    "invoke",
    [
        lambda c: tasks_module.repair(c, "T-1", retry=True),
        lambda c: tasks_module.repair(c, "T-1", retry=True, local=True),
        lambda c: tasks_module.logs(c, "activity-worker"),
        lambda c: tasks_module.repos_sync(c),
        lambda c: tasks_module.tenant_config_validate(c),
    ],
)
def test_a_host_task_without_a_tenant_is_refused_with_two_tenants(project, monkeypatch, invoke):
    local_tenants(monkeypatch, project, "adp", "beta")
    context = _EnvRecordingContext()

    with pytest.raises(Exit, match="2 local tenants exist, adp, beta. Name the tenant"):
        invoke(context)

    assert context.runs == []


def test_gate_runs_in_the_activity_worker(project):
    container, host = _RecordingContext(), _RecordingContext()

    tasks_module.gate(container, "T-1", "plan", approve=True)
    tasks_module.gate(host, "T-1", "plan", reject=True, local=True)

    assert container.commands == [
        _in_activity_worker("python -m scripts.gate_decision T-1 --gate plan --approve")
    ]
    assert host.commands == [
        f"{tasks_module.HOST_PYTHON} -m scripts.gate_decision T-1 --gate plan --reject"
    ]


def test_restart_runs_in_the_activity_worker(project):
    container, host = _RecordingContext(), _RecordingContext()

    tasks_module.restart(container, "T-1", repo="demo")
    tasks_module.restart(host, "T-1", local=True)

    assert container.commands == [_in_activity_worker("python -m scripts.restart T-1 --repo demo")]
    assert host.commands == [f"{tasks_module.HOST_PYTHON} -m scripts.restart T-1"]


def test_a_scripted_task_reaches_the_cluster_its_context_names(project):
    container = _RecordingContext()

    tasks_module.restart(container, "T-1", context="agentic-platform-eks")

    [command] = container.commands
    assert command.startswith("kubectl --context agentic-platform-eks --namespace tenant-adp exec")
    assert command.endswith("platform-entrypoint python -m scripts.restart T-1")


def test_resume_parked_resumes_one_model_path_park_in_the_activity_worker(project):
    container, host, builds = _RecordingContext(), _RecordingContext(), _RecordingContext()

    tasks_module.resume_parked(container, issue="T-1")
    tasks_module.resume_parked(host, workflow_id="draft-pr-T-1-exec-1", local=True)
    tasks_module.resume_parked(builds)
    tasks_module.resume_parked(builds, tenant="adp")

    assert container.commands == [
        _in_activity_worker("python -m scripts.resume_parked --issue T-1")
    ]
    assert host.commands == [
        f"{tasks_module.HOST_PYTHON} -m scripts.resume_parked --workflow-id draft-pr-T-1-exec-1"
    ]
    assert builds.commands == [
        f"{tasks_module.HOST_PYTHON} -m scripts.resume_parked",
        f"{tasks_module.HOST_PYTHON} -m scripts.resume_parked --tenant adp",
    ]


class _EnvRecordingContext(Context):
    def __init__(self) -> None:
        super().__init__()
        self.runs: list[tuple[str, dict[str, str]]] = []

    def run(self, command: str, **kwargs: object) -> None:
        env = kwargs.get("env") or {}
        assert isinstance(env, dict)
        self.runs.append((command, env))


@pytest.mark.parametrize(
    ("invoke", "script"),
    [
        (lambda c, **kw: tasks_module.restart(c, "T-1", **kw), "scripts.restart"),
        (lambda c, **kw: tasks_module.repair(c, "T-1", retry=True, **kw), "scripts.repair"),
        (lambda c, **kw: tasks_module.gate(c, "T-1", "plan", approve=True, **kw), "scripts.gate"),
    ],
)
def test_a_run_decision_reaches_the_worker_of_the_tenant_it_names(
    project, monkeypatch, invoke, script
):
    local_tenants(monkeypatch, project, "adp", "acme")
    container, host = _EnvRecordingContext(), _EnvRecordingContext()

    invoke(container, tenant="acme")
    invoke(host, tenant="acme", local=True)

    argv = shlex.split(container.runs[0][0])
    assert argv[argv.index("--namespace") + 1] == "tenant-acme"
    assert script in host.runs[0][0]
    assert host.runs[0][1] == {"TENANT": "acme"}


@pytest.mark.parametrize("service", ["mcp-gateway", "activity-worker"])
def test_logs_follows_the_tenant_deployment_in_its_namespace(project, service):
    context = _RecordingContext()

    tasks_module.logs(context, service)

    argv = shlex.split(context.commands[0])
    assert argv[argv.index("--namespace") + 1] == "tenant-adp"
    assert f"deployment/{service}" in argv


def test_logs_follows_a_platform_deployment_in_the_platform_namespace(project):
    context = _RecordingContext()

    tasks_module.logs(context, "inbound-webhook")

    argv = shlex.split(context.commands[0])
    assert argv[argv.index("--namespace") + 1] == "agentic-dev-platform"


def test_host_tasks_run_the_interpreter_that_runs_invoke(project):
    """A bare `python` on the host has none of the project's dependencies, so it fails on import."""
    host = _RecordingContext()

    tasks_module.smoke_test(host)
    tasks_module.config_check(host)
    tasks_module.connectivity_check(host)

    assert host.commands == [
        f"{tasks_module.HOST_PYTHON} -m scripts.smoke_test",
        f"{tasks_module.HOST_PYTHON} -m scripts.config_check",
        f"{tasks_module.HOST_PYTHON} -m scripts.connectivity",
    ]
    assert tasks_module.HOST_PYTHON != "python"


def test_no_host_task_invokes_a_bare_python(project):
    package = Path(tasks_module.__file__).parent
    source = "".join(path.read_text(encoding="utf-8") for path in package.glob("*.py"))

    assert 'c.run("python ' not in source
    assert 'c.run(f"python ' not in source


def test_rebar_store_remote_runs_in_a_one_off_worker_pod(project):
    container, host = _RecordingContext(), _RecordingContext()

    tasks_module.rebar_store_remote(container)
    tasks_module.rebar_store_remote(host, local=True)

    assert container.commands == [
        f"{tasks_module.HOST_PYTHON} -m scripts.k8s_cluster one-off --compose-file compose.yaml "
        "-- python -m scripts.rebar_store_remote"
    ]
    assert host.commands == [f"{tasks_module.HOST_PYTHON} -m scripts.rebar_store_remote"]


def test_rebar_store_remote_sets_the_tenant_of_its_one_off_pod(project, monkeypatch):
    local_tenants(monkeypatch, project, "adp", "beta")
    context = _EnvRecordingContext()

    tasks_module.rebar_store_remote(context, tenant="beta")

    assert context.runs[0][1] == {"TENANT": "beta"}


def test_temporal_certs_passes_each_name_and_switch_to_the_script(project):
    context = _RecordingContext()

    tasks_module.temporal_certs(
        context,
        "generate",
        out="~/tls",
        frontend_name="a.internal, b.internal",
        internal_name="coordination.platform.internal",
        no_frontend=True,
        force=True,
    )

    assert context.commands == [
        f"{tasks_module.HOST_PYTHON} -m scripts.temporal_certs generate --out '~/tls' --days 397"
        " --frontend-name a.internal --frontend-name b.internal"
        " --internal-name coordination.platform.internal --no-frontend --force"
    ]


def test_temporal_certs_put_signs_with_the_configured_profile(project, monkeypatch):
    recorded: list[tuple[str, dict]] = []

    class _EnvContext(Context):
        def run(self, command: str, **kwargs: object) -> None:
            recorded.append((command, cast(dict, kwargs["env"])))

    monkeypatch.setenv("AWS_PROFILE", "sandbox")
    from scripts.config import get_settings

    get_settings.cache_clear()
    tasks_module.temporal_certs(_EnvContext(), "put", dir="~/tls", import_to_acm=True)
    get_settings.cache_clear()

    [(command, env)] = recorded
    assert command.endswith("-m scripts.temporal_certs put --dir '~/tls' --import-to-acm")
    assert env["AWS_PROFILE"] == "sandbox"


@pytest.mark.parametrize(
    ("action", "options", "message"),
    [
        ("generate", {}, "provide --out"),
        ("put", {}, "provide --dir"),
        ("rotate", {}, "generate, issue-ui, or put"),
    ],
)
def test_temporal_certs_refuses_an_incomplete_request(project, action, options, message):
    with pytest.raises(Exit, match=message):
        tasks_module.temporal_certs(_RecordingContext(), action, **options)


def test_mcp_gateway_certs_passes_the_domain_and_the_profile_to_the_script(project, monkeypatch):
    recorded: list[tuple[str, dict]] = []

    class _EnvContext(Context):
        def run(self, command: str, **kwargs: object) -> None:
            recorded.append((command, cast(dict, kwargs["env"])))

    monkeypatch.setenv("AWS_PROFILE", "sandbox")
    from scripts.config import get_settings

    get_settings.cache_clear()
    tasks_module.mcp_gateway_certs(
        _EnvContext(), "issue", dir="~/tls", domain="mcp.sandbox.internal", force=True
    )
    tasks_module.mcp_gateway_certs(_EnvContext(), "import", dir="~/tls", domain="ignored")
    get_settings.cache_clear()

    [(issue, issue_env), (imported, import_env)] = recorded
    assert issue.endswith(
        "-m scripts.mcp_gateway_certs issue --dir '~/tls' --days 397"
        " --domain mcp.sandbox.internal --force"
    )
    assert imported.endswith("-m scripts.mcp_gateway_certs import --dir '~/tls'")
    assert issue_env["AWS_PROFILE"] == import_env["AWS_PROFILE"] == "sandbox"
    with pytest.raises(Exit, match="issue or import"):
        tasks_module.mcp_gateway_certs(_RecordingContext(), "put", dir="~/tls")


class _TerraformContext(Context):
    def __init__(self, version: str, *, exited: int = 0, stderr: str = "") -> None:
        super().__init__()
        self.version = version
        self.exited = exited
        self.stderr = stderr
        self.commands: list[str] = []
        self.envs: list[object] = []

    def run(self, command: str, **kwargs: object) -> Result:
        self.commands.append(command)
        self.envs.append(kwargs.get("env"))
        return Result(
            stdout=json.dumps({"terraform_version": self.version}),
            stderr=self.stderr,
            exited=self.exited,
        )


def _pinned_terraform_version() -> str:
    path = Path(tasks_module.__file__).parent.parent / ".terraform-version"
    return path.read_text(encoding="utf-8").strip()


def test_terraform_modules_finds_a_composition_root_below_the_top_level(tmp_path):
    (tmp_path / "ecs-cluster" / "tests").mkdir(parents=True)
    (tmp_path / "examples" / "private-bedrock" / "tests").mkdir(parents=True)
    (tmp_path / "ecs-cluster" / ".terraform" / "modules" / "vendored" / "tests").mkdir(parents=True)

    assert tasks_module._terraform_modules(str(tmp_path)) == [
        str(tmp_path / "ecs-cluster"),
        str(tmp_path / "examples" / "private-bedrock"),
    ]


def test_terraform_test_refuses_a_version_other_than_the_pin(monkeypatch):
    monkeypatch.delenv("TFENV_TERRAFORM_VERSION", raising=False)
    context = _TerraformContext("0.0.0")

    with pytest.raises(Exit, match=_pinned_terraform_version()):
        tasks_module.terraform_test(context)

    assert context.commands == ["terraform version -json"]


def test_terraform_test_reports_a_terraform_it_could_not_run():
    context = _TerraformContext("", exited=127, stderr="bash: terraform: command not found")

    with pytest.raises(Exit, match="command not found"):
        tasks_module.terraform_test(context)

    assert context.commands == ["terraform version -json"]


def test_terraform_test_names_the_tfenv_override_that_selects_the_wrong_version(monkeypatch):
    monkeypatch.setenv("TFENV_TERRAFORM_VERSION", "1.14.3")

    with pytest.raises(Exit, match="Unset TFENV_TERRAFORM_VERSION, which selects 1.14.3"):
        tasks_module.terraform_test(_TerraformContext("1.14.3"))


def test_terraform_test_points_past_a_shadowing_binary_when_no_override_is_set(monkeypatch):
    monkeypatch.delenv("TFENV_TERRAFORM_VERSION", raising=False)

    with pytest.raises(Exit, match="ahead of any other terraform on PATH"):
        tasks_module.terraform_test(_TerraformContext("0.0.0"))


def test_ci_installs_the_pinned_terraform_version():
    workflow = Path(tasks_module.__file__).parent.parent / ".github" / "workflows" / "ci.yml"

    assert f'terraform_version: "{_pinned_terraform_version()}"' in workflow.read_text(
        encoding="utf-8"
    )


def test_terraform_test_runs_every_module_on_the_pinned_version(monkeypatch, tmp_path):
    cache = tmp_path / "plugin-cache"
    monkeypatch.setenv("TF_PLUGIN_CACHE_DIR", str(cache))
    context = _TerraformContext(_pinned_terraform_version())

    tasks_module.terraform_test(context)

    modules = tasks_module._terraform_modules(
        str(Path(tasks_module.__file__).parent.parent / "infra" / "terraform")
    )
    assert context.commands[0] == "terraform version -json"
    assert context.commands[1:] == [
        *(
            command
            for module in modules
            for command in (
                f"terraform -chdir={module} init -backend=false -input=false",
                f"terraform -chdir={module} test",
            )
        ),
        f"{tasks_module.HOST_PYTHON} -m scripts.tenant_isolation_check",
    ]
    init_envs = [
        env
        for command, env in zip(context.commands, context.envs, strict=True)
        if command.endswith(" init -backend=false -input=false")
    ]
    assert len(init_envs) == len(modules)
    cache_env = {
        "TF_PLUGIN_CACHE_DIR": str(cache),
        "TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE": "true",
    }
    assert init_envs == [cache_env] * len(modules)
    assert cache.is_dir()


_CI_PYTEST = (
    f"{tasks_module.HOST_PYTHON} -m pytest -q tests/unit tests/end_to_end tests/integration"
)


def test_ci_requires_postgres_at_the_platform_migration_url(project, monkeypatch):
    monkeypatch.delenv("REQUIRE_POSTGRES", raising=False)
    monkeypatch.setenv("REQUIRE_ZOEKT", "0")
    monkeypatch.delenv("POSTGRES_HOST_PORT", raising=False)
    (project / "config" / "local" / "platform.env").write_text(
        "ALEMBIC_DATABASE_URL=postgresql+psycopg://platform:pw@postgres:5432/agent_platform\n"
        "POSTGRES_HOST_PORT=15432\n",
        encoding="utf-8",
    )
    context = _EnvRecordingContext()

    tasks_module.ci(context)

    assert dict(context.runs)[_CI_PYTEST] == {
        "REQUIRE_POSTGRES": "1",
        "ALEMBIC_DATABASE_URL": "postgresql+psycopg://platform:pw@localhost:15432/agent_platform",
    }


def test_ci_without_postgres_reads_no_settings_file(project, monkeypatch):
    monkeypatch.setenv("REQUIRE_POSTGRES", "0")
    monkeypatch.setenv("REQUIRE_ZOEKT", "0")
    context = _EnvRecordingContext()

    tasks_module.ci(context)

    assert not (project / "config" / "local" / "platform.env").exists()
    assert dict(context.runs)[_CI_PYTEST] == {"REQUIRE_POSTGRES": "0"}


def test_the_ci_workflow_runs_inv_ci_without_postgres():
    workflow = Path(tasks_module.__file__).parent.parent / ".github" / "workflows" / "ci.yml"

    job = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["ci"]

    assert job["env"]["REQUIRE_POSTGRES"] == "0"
    assert job["env"]["REQUIRE_ZOEKT"] == "0"


class _ImageContext(Context):
    def __init__(self, *, image: bool) -> None:
        super().__init__()
        self.image = image
        self.commands: list[str] = []

    def run(self, command: str, **kwargs: Any) -> Result:
        self.commands.append(command)
        exited = 0 if self.image or not command.startswith("docker image inspect") else 1
        return Result(command=command, exited=exited)


def test_ci_runs_the_zoekt_tests_in_the_repository_intelligence_image(monkeypatch):
    monkeypatch.delenv("REQUIRE_ZOEKT", raising=False)
    context = _ImageContext(image=True)

    tasks_module._zoekt_tests(context)

    run = context.commands[-1]
    assert run.startswith("docker run --rm --network none -e REQUIRE_ZOEKT=1")
    assert f" {tasks_module.ZOEKT_TEST_IMAGE} -m pytest " in run
    assert run.endswith(f"--noconftest {tasks_module.ZOEKT_TESTS}")


def test_ci_without_the_repository_intelligence_image_names_how_to_build_it(monkeypatch):
    monkeypatch.delenv("REQUIRE_ZOEKT", raising=False)

    with pytest.raises(Exit, match="inv local-up"):
        tasks_module._zoekt_tests(_ImageContext(image=False))


def test_ci_with_require_zoekt_off_runs_no_zoekt_tests(monkeypatch):
    monkeypatch.setenv("REQUIRE_ZOEKT", "0")
    context = _ImageContext(image=True)

    tasks_module._zoekt_tests(context)

    assert context.commands == []


def test_go_modules_finds_each_module_and_skips_vendored_copies(tmp_path):
    for module in ("healthprobe", "tls-sidecar", "tls-sidecar/vendor/example.com/lib"):
        (tmp_path / module).mkdir(parents=True)
        (tmp_path / module / "go.mod").write_text("module example\n", encoding="utf-8")

    assert tasks_module._go_modules(str(tmp_path)) == [
        str(tmp_path / "healthprobe"),
        str(tmp_path / "tls-sidecar"),
    ]


def test_ci_tests_go_with_the_version_the_images_build_with():
    root = Path(tasks_module.__file__).parent.parent
    workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    versions = (root / "docker" / "al2023" / "versions.env").read_text(encoding="utf-8")
    tested_match = re.search(r'go-version: "(\d+\.\d+\.\d+)"', workflow)
    pinned_match = re.search(r"^GO_VERSION=(\S+)$", versions, re.MULTILINE)
    assert tested_match is not None and pinned_match is not None
    tested = tested_match.group(1)
    pinned = pinned_match.group(1)
    builders = {
        match.group(1)
        for dockerfile in (root / "docker").glob("*Dockerfile")
        for match in re.finditer(r"/golang:(\d+\.\d+)-", dockerfile.read_text(encoding="utf-8"))
    }

    assert tested == pinned
    assert builders <= {tested.rsplit(".", 1)[0]}


class _GoContext(Context):
    def __init__(self, *, unformatted: str = "") -> None:
        super().__init__()
        self.unformatted = unformatted
        self.commands: list[str] = []

    def run(self, command: str, **_: object) -> Result:
        self.commands.append(command)
        return Result(stdout=self.unformatted if command.startswith("gofmt") else "go version")


def test_go_test_vets_and_tests_every_module():
    context = _GoContext()

    tasks_module.go_test(context)

    modules = tasks_module._go_modules(str(Path(tasks_module.__file__).parent.parent / "docker"))
    assert modules and context.commands[0] == "go version"
    assert [command for command in context.commands if "go test" in command] == [
        f"cd {module} && go vet ./... && go test ./..." for module in modules
    ]


def test_go_test_refuses_unformatted_code():
    with pytest.raises(Exit, match="gofmt would rewrite"):
        tasks_module.go_test(_GoContext(unformatted="docker/tls-sidecar/main.go"))


def test_operator_done_reads_the_workspace_artifacts_at_their_host_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "scripts.config.get_settings",
        lambda: hermetic_settings(source_control_local_artifacts_root="/workspaces/.agent-publish"),
    )

    assert tasks_module._host_source_control_env() == {
        "SOURCE_CONTROL_LOCAL_ARTIFACTS_ROOT": str(
            tmp_path / ".agent-workspaces" / ".agent-publish"
        )
    }


def test_the_jumphost_image_publishes_through_the_governed_publish_path() -> None:
    calls: list[str] = []

    class _Context(Context):
        def run(self, command, **kwargs):
            calls.append(command)

    tasks_module.publish_jumphost_image(_Context(), "v2")

    assert calls == [
        f"{tasks_module.HOST_PYTHON} -m scripts.publish_jumphost_image --tag v2 --arch arm64"
    ]


def test_inv_refuses_an_interpreter_older_than_the_python_version_file(tmp_path):
    pinned = tmp_path / ".python-version"
    pinned.write_text("3.14\n")

    with pytest.raises(SystemExit, match="requires 3.14"):
        tasks_module.require_pinned_python(str(pinned), running=(3, 12))
    tasks_module.require_pinned_python(str(pinned), running=(3, 14))


def test_k8s_reload_regenerates_the_compose_override_before_compose_starts(project, monkeypatch):
    context = _RecordingContext()
    monkeypatch.setattr(tasks_module, "recorded_build_id", lambda: "b1")
    monkeypatch.setattr(tasks_module, "resolve_build_id", lambda: "b1")
    monkeypatch.setattr(tasks_module, "_compose_build", lambda c, files, build_id: None)
    monkeypatch.setattr(tasks_module, "_ensure_litellm_database", lambda c: None)
    monkeypatch.setattr(tasks_module, "_k8s", lambda c, action, build_id, extra="": None)
    monkeypatch.setattr(tasks_module, "_require_local_tls", lambda: None)

    tasks_module.k8s_reload(context)

    override = f"{tasks_module.HOST_PYTHON} -m scripts.repositories_compose"
    assert context.commands.index(override) < next(
        index for index, command in enumerate(context.commands) if " up -d " in command
    )


@pytest.mark.parametrize(
    ("options", "flags"),
    [
        ({"platform": True}, "--platform"),
        ({"all_tenants": True, "context": "eks"}, "--all-tenants --context eks"),
        ({"tenant": "adp", "post": True}, "--tenant adp --post"),
    ],
)
def test_deployment_validate_runs_the_job_for_one_scope(options, flags):
    context = _RecordingContext()

    tasks_module.deployment_validate(context, **options)

    assert context.commands == [f"{tasks_module.HOST_PYTHON} -m scripts.validation_job {flags}"]


def test_tenant_isolation_probe_runs_the_probe_for_the_named_tenant(project):
    context = _RecordingContext()

    tasks_module.tenant_isolation_probe(context, "adp", other="beta", context="eks")

    assert context.commands == [
        f"{tasks_module.HOST_PYTHON} -m scripts.tenant_isolation_probe --tenant adp "
        "--other beta --context eks"
    ]


@pytest.mark.parametrize("options", [{}, {"platform": True, "tenant": "adp"}])
def test_deployment_validate_refuses_no_scope_or_two(options):
    context = _RecordingContext()

    with pytest.raises(Exit, match="exactly one of --platform, --all-tenants, or --tenant"):
        tasks_module.deployment_validate(context, **options)

    assert context.commands == []


def test_tenant_jobs_pauses_or_resumes_in_the_activity_worker(project):
    pause, resume = _RecordingContext(), _RecordingContext()

    tasks_module.tenant_jobs(pause, pause=True)
    tasks_module.tenant_jobs(resume, resume=True, local=True)

    assert pause.commands == [_in_activity_worker("python -m scripts.tenant_jobs --pause")]
    assert resume.commands == [f"{tasks_module.HOST_PYTHON} -m scripts.tenant_jobs --resume"]
    with pytest.raises(Exit):
        tasks_module.tenant_jobs(_RecordingContext())


def test_limit_grant_passes_a_request_to_the_activity_worker(project):
    request = _RecordingContext()

    tasks_module.limit_grant(
        request,
        request=True,
        limit="IMPLEMENTATION_MAX_COST_USD",
        amount=1.0,
        execution_id="intake-1",
        usage="3.9",
    )

    assert request.commands == [
        _in_activity_worker(
            "python -m scripts.limit_grant --request --limit IMPLEMENTATION_MAX_COST_USD "
            "--amount 1.0 --execution-id intake-1 --usage 3.9"
        )
    ]
    with pytest.raises(Exit):
        tasks_module.limit_grant(_RecordingContext(), approve=True, deny=True)


def test_the_python_guard_reads_the_version_file_of_the_repository_root():
    with pytest.raises(SystemExit, match=r"\.python-version requires"):
        tasks_module.require_pinned_python(running=(3, 0))


class _PushContext(Context):
    def __init__(self, preflight_exit: int) -> None:
        super().__init__()
        self.preflight_exit = preflight_exit
        self.commands: list[str] = []

    def run(self, command: str, **_: object) -> Result:
        self.commands.append(command)
        exited = self.preflight_exit if "scripts.image_preflight" in command else 0
        return Result(command=command, exited=exited)


def test_image_push_pushes_an_image_that_passes_the_preflight(capsys):
    context = _PushContext(preflight_exit=0)

    tasks_module.image_push(context, "java-sandbox:1", "tenants/adp/java:1")

    assert context.commands[0].endswith("-m scripts.image_preflight java-sandbox:1")
    assert "docker tag java-sandbox:1 localhost:5001/tenants/adp/java:1" in context.commands
    assert "docker push localhost:5001/tenants/adp/java:1" in context.commands
    assert "host.docker.internal:5001/tenants/adp/java:1" in capsys.readouterr().out


def test_image_push_pushes_nothing_when_the_preflight_refuses_the_image():
    context = _PushContext(preflight_exit=1)

    with pytest.raises(Exit, match="was not pushed"):
        tasks_module.image_push(context, "java-sandbox:1", "tenants/adp/java:1")

    assert not [command for command in context.commands if command.startswith("docker")]


def test_tenant_config_publish_passes_the_tenant_key_that_encrypts_the_bundle(project):
    context = _RecordingContext()

    tasks_module.tenant_config_publish(
        context,
        tenant="adp",
        bucket="config-bucket",
        kms_key_arn="arn:aws:kms:us-east-1:111111111111:key/adp",
    )

    [command] = context.commands
    assert "scripts.tenant_config publish" in command
    assert "--kms-key-arn arn:aws:kms:us-east-1:111111111111:key/adp" in command


def test_local_up_refuses_to_start_the_stack_without_its_certificates(project, monkeypatch):
    context = _RecordingContext()
    monkeypatch.setattr(tasks_module, "recorded_build_id", lambda: "b1")
    monkeypatch.setattr(tasks_module, "resolve_build_id", lambda: "b1")
    monkeypatch.setattr("scripts.local_tls.issue", lambda address: None)

    with pytest.raises(Exit) as refused:
        tasks_module.local_up(context)

    from scripts.slack_poster_tls import CA_CERTIFICATE, state_dir

    message = str(refused.value)
    assert str(state_dir() / CA_CERTIFICATE) in message
    assert "needs PGSSLMODE=verify-full" in message
    assert context.commands == []
