"""Temporal schema setup and the minor-release upgrade path in the invoke task runner."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
import tasks as tasks_module
import yaml
from invoke import Exit
from invoke.context import Context
from invoke.runners import Result
from tests.support import local_tenants

COMPOSE = f"{tasks_module.COMPOSE} -f compose.yaml"
BUILD_ID = "0.3.0.20261028093000"


class _DatabaseContext(Context):
    """Answers the schema_version and pg_database queries and records every other command."""

    def __init__(self, versions: dict[str, str | None], databases: set[str] | None = None) -> None:
        super().__init__()
        self.versions = versions
        self.databases = {"litellm"} if databases is None else databases
        self.created: list[str] = []
        self.commands: list[tuple[str, dict[str, str]]] = []

    def run(self, command: str, **kwargs: object) -> Result:  # pyright: ignore[reportIncompatibleMethodOverride]
        if "psql" in command and "-d postgres" in command:
            if "create database litellm" in command:
                self.created.append("litellm")
                return Result()
            return Result(stdout="1" if "litellm" in self.databases else "")
        if "psql" in command:
            database = next(name for name in ("temporal_visibility", "temporal") if name in command)
            version = self.versions.get(database)
            if "to_regclass" in command:
                return Result(stdout="schema_version" if version else "")
            return Result(stdout=version or "")
        env = kwargs.get("env") or {}
        assert isinstance(env, dict)
        self.commands.append((command, env))
        return Result()


@pytest.fixture(autouse=True)
def fixed_build_id(monkeypatch):
    """Hold the build identifier still so `local_up` neither digests the sources nor reaches
    Temporal. A matching recorded identifier means this build replaces no worker, which is the
    case these tests exercise."""
    monkeypatch.setattr(tasks_module, "resolve_build_id", lambda: BUILD_ID)
    monkeypatch.setattr(tasks_module, "recorded_build_id", lambda: BUILD_ID)
    monkeypatch.setattr(tasks_module, "_use_hardened_base", lambda: None)
    monkeypatch.setattr(tasks_module, "_report_exceptions_setup", lambda: None)
    monkeypatch.setattr(tasks_module, "_require_local_tls", lambda: None)


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    return tmp_path


def _versions(steps: list[tasks_module.TemporalRelease]) -> list[str]:
    return [release.version for release in steps]


@pytest.mark.parametrize(
    ("schema", "visibility", "expected"),
    [
        ((1, 18), (1, 9), ["1.30.8", "1.31.4", "1.32.3", "1.33.0"]),
        ((1, 18), (1, 13), ["1.31.4", "1.32.3", "1.33.0"]),
        ((1, 19), (1, 14), ["1.32.3", "1.33.0"]),
        ((1, 19), (1, 15), ["1.33.0"]),
    ],
)
def test_upgrade_runs_each_minor_release_after_the_current_one(schema, visibility, expected):
    assert _versions(tasks_module._temporal_upgrade_steps(schema, visibility)) == expected


@pytest.mark.parametrize(
    ("schema", "visibility"), [((1, 17), (1, 8)), ((1, 18), (1, 12)), ((1, 20), (1, 15))]
)
def test_upgrade_refuses_a_schema_off_the_path(schema, visibility):
    with pytest.raises(Exit, match="No upgrade path"):
        tasks_module._temporal_upgrade_steps(schema, visibility)


def test_only_the_intermediate_releases_override_the_compose_builds():
    *intermediate, target = tasks_module._temporal_upgrade_steps((1, 18), (1, 9))
    compose = Path(tasks_module.__file__).parent.parent / "compose.yaml"
    environment = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["temporal"][
        "environment"
    ]
    platform_settings = {
        name
        for name in environment
        if name == "TEMPORAL_SERVER_CONFIG_FILE_PATH" or name.startswith("TEMPORAL_TLS_")
    }

    assert target.compose_override() == ""
    for release in intermediate:
        override = yaml.safe_load(release.compose_override().replace("!reset null", "null"))
        services = override["services"]
        pin = f":{release.version}@sha256:"
        assert services["temporal"]["image"].startswith(f"docker.io/temporalio/server{pin}")
        assert services["temporal-admin-tools"]["image"].startswith(
            f"docker.io/temporalio/admin-tools{pin}"
        )
        assert "build: !reset null" in release.compose_override()
        assert services["temporal"]["healthcheck"]["test"][:2] == ["CMD", "wget"]
        shell, flag, script = services["temporal"]["entrypoint"]
        assert (shell, flag) == ("sh", "-c")
        assert script.endswith("&& exec /etc/temporal/entrypoint.sh")
        unset = script.removeprefix("unset ").split(" && ")[0].split()
        assert set(unset) == platform_settings
        assert not any(name.startswith("SQL_") for name in unset)


def test_the_target_matches_the_release_the_dockerfiles_build():
    from scripts.publish_temporal_images import source_version

    root = Path(tasks_module.__file__).parent.parent
    for name in ("temporal.Dockerfile", "temporal-admin-tools.Dockerfile"):
        dockerfile = (root / "docker" / name).read_text(encoding="utf-8")
        assert source_version(dockerfile) == tasks_module.TEMPORAL_TARGET.version


def test_local_up_starts_compose_then_the_cluster_with_credentials_and_repositories(
    project, monkeypatch
):
    local_tenants(monkeypatch, project, "adp", "beta")
    context = _DatabaseContext({"temporal": None, "temporal_visibility": None})

    tasks_module.local_up(context)

    assert [command for command, _ in context.commands] == [
        f"{tasks_module.HOST_PYTHON} -m scripts.repositories_compose",
        f"{tasks_module.HOST_PYTHON} -m scripts.image_reuse --compose '{COMPOSE}' "
        f"--build-id {BUILD_ID}",
        f"{COMPOSE} run --rm --build db-migrate",
        f"{COMPOSE} run --rm --build temporal-admin-tools schema",
        f"{tasks_module.HOST_PYTHON} -m scripts.temporal_kubeconfig",
        f"{COMPOSE} up -d --wait --wait-timeout 600 temporal",
        f"{COMPOSE} run --rm -e TENANTS=adp,beta temporal-admin-tools namespace",
        f"{COMPOSE} up -d --wait --wait-timeout 600 --remove-orphans",
        f"{COMPOSE} --profile registry up -d --wait registry",
        f"{tasks_module.HOST_PYTHON} -m scripts.k8s_cluster reload --build-id {BUILD_ID} "
        f"--compose-file compose.yaml --keep-build {BUILD_ID}",
        f"{tasks_module.HOST_PYTHON} -m scripts.aws_login",
        f"{tasks_module.HOST_PYTHON} -m scripts.repos_sync",
        f"{tasks_module.HOST_PYTHON} -m scripts.repos_sync",
    ]
    assert [env for _, env in context.commands[-2:]] == [{"TENANT": "adp"}, {"TENANT": "beta"}]


@pytest.mark.parametrize(("databases", "created"), [(set(), ["litellm"]), ({"litellm"}, [])])
def test_local_up_creates_the_litellm_database_only_when_absent(project, databases, created):
    context = _DatabaseContext({"temporal": None, "temporal_visibility": None}, databases)

    tasks_module.local_up(context)

    assert context.created == created


def test_local_up_accepts_a_database_at_the_target_schema(project):
    context = _DatabaseContext({"temporal": "1.19", "temporal_visibility": "1.15"})

    tasks_module.local_up(context)

    stack = [command for command, _ in context.commands if command.startswith(COMPOSE)]
    assert stack[-2:] == [
        f"{COMPOSE} up -d --wait --wait-timeout 600 --remove-orphans",
        f"{COMPOSE} --profile registry up -d --wait registry",
    ]


def test_local_up_refuses_to_skip_minor_releases(project):
    context = _DatabaseContext({"temporal": "1.18", "temporal_visibility": "1.9"})

    with pytest.raises(Exit, match="Run inv temporal-upgrade"):
        tasks_module.local_up(context)

    assert not any("temporal-admin-tools" in command for command, _ in context.commands)


def test_local_up_refuses_a_schema_newer_than_the_target(project):
    context = _DatabaseContext({"temporal": "1.20", "temporal_visibility": "1.14"})

    with pytest.raises(Exit, match="newer than server"):
        tasks_module.local_up(context)


def test_temporal_upgrade_walks_each_release_with_its_images(project, monkeypatch):
    context = _DatabaseContext({"temporal": "1.18", "temporal_visibility": "1.9"})
    overrides: list[str] = []
    real_run = context.run

    def run(command, **kwargs):
        compose_file = (kwargs.get("env") or {}).get("COMPOSE_FILE", "")
        if compose_file:
            override = compose_file.split(os.pathsep)[-1]
            overrides.append(Path(override).read_text(encoding="utf-8"))
        return real_run(command, **kwargs)

    monkeypatch.setattr(context, "run", run)

    tasks_module.temporal_upgrade(context, skip_backup=True)

    bare = tasks_module.COMPOSE
    server_up = "up -d --build --no-deps --wait --wait-timeout 600 temporal"
    assert [command for command, _ in context.commands] == [
        f"{COMPOSE} up -d --wait postgres",
        *[f"{bare} run --rm temporal-admin-tools schema", f"{bare} {server_up}"] * 3,
        f"{COMPOSE} run --rm --build temporal-admin-tools schema",
        f"{COMPOSE} {server_up}",
        f"{COMPOSE} run --rm temporal-admin-tools namespace",
    ]
    files = [env.get("COMPOSE_FILE", "") for _, env in context.commands]
    assert [entry.split(os.pathsep)[0] for entry in files if entry] == ["compose.yaml"] * 6
    images = [
        line.split()[-1] for text in overrides for line in text.splitlines() if "image:" in line
    ]
    assert [image.partition("@")[0] for image in images[::2]] == [
        "docker.io/temporalio/server:1.30.8",
        "docker.io/temporalio/server:1.30.8",
        "docker.io/temporalio/server:1.31.4",
        "docker.io/temporalio/server:1.31.4",
        "docker.io/temporalio/server:1.32.3",
        "docker.io/temporalio/server:1.32.3",
    ]
    assert not list(Path(tempfile.gettempdir()).glob("temporal-1.3*-*.yaml"))


def test_temporal_upgrade_backs_up_both_databases_before_any_schema_change(project, tmp_path):
    context = _DatabaseContext({"temporal": "1.19", "temporal_visibility": "1.14"})
    backups = tmp_path / "backup"

    tasks_module.temporal_upgrade(context, backup_dir=str(backups))

    commands = [command for command, _ in context.commands]
    dumps = [command for command in commands if "pg_dump" in command]
    assert [dump.rsplit("> ", 1)[1] for dump in dumps] == [
        str(backups / "temporal.dump"),
        str(backups / "temporal_visibility.dump"),
    ]
    schemas = [command for command in commands if "temporal-admin-tools schema" in command]
    assert commands.index(dumps[-1]) < commands.index(schemas[0])
    assert backups.is_dir()


def test_temporal_upgrade_refuses_an_empty_database(project):
    context = _DatabaseContext({"temporal": None, "temporal_visibility": None})

    with pytest.raises(Exit, match="inv local-up"):
        tasks_module.temporal_upgrade(context, skip_backup=True)


def test_after_the_rollout_a_stranded_pass_ends_and_a_stranded_ticket_run_is_named(
    project, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    from services import temporal_client
    from services.orchestration import worker_versioning
    from services.orchestration.worker_versioning import RepinOutcome, RepinStatus

    local_tenants(monkeypatch, project, "adp")
    types = {"intake-run": "IntakeWorkflow", "draft-pr-ADSER-9": "DraftPullRequestWorkflow"}
    pinned = {
        "platform": {"intake-run": RepinStatus.BUSY},
        "tenant-adp": {
            "moved-run": RepinStatus.MOVED,
            "draft-pr-ADSER-9": RepinStatus.CANNOT_REPLAY,
        },
    }
    terminated: list[tuple[str, str]] = []

    class _Handle:
        def __init__(self, namespace: str, workflow_id: str) -> None:
            self.namespace = namespace
            self.workflow_id = workflow_id

        async def describe(self):
            return SimpleNamespace(workflow_type=types[self.workflow_id])

        async def terminate(self, reason: str) -> None:
            terminated.append((self.namespace, self.workflow_id))

    class _Client:
        def __init__(self, namespace: str) -> None:
            self.namespace = namespace

        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            return _Handle(self.namespace, workflow_id)

    async def connect(host, settings, *, namespace):
        return _Client(namespace)

    async def move(client, settings, build):
        assert settings.agent_build_id == "new-build"
        return {
            workflow_id: RepinOutcome(status, build)
            for workflow_id, status in pinned[client.namespace].items()
        }

    monkeypatch.setattr(temporal_client, "connect", connect)
    monkeypatch.setattr(worker_versioning, "move_pinned_runs", move)

    unmoved = "tenant-adp draft-pr-ADSER-9 does not replay on build new-build"
    with pytest.raises(Exit, match=unmoved):
        tasks_module._move_stranded("old-build", "new-build")

    assert terminated == [("platform", "intake-run")]
    assert "moved moved-run from build old-build to build new-build" in capsys.readouterr().out


def test_the_strand_check_lists_the_pinned_runs_of_every_local_namespace(
    project, monkeypatch
) -> None:
    from services import temporal_client
    from services.orchestration import worker_versioning

    local_tenants(monkeypatch, project, "adp", "beta")
    stranded = {"tenant-beta": ["draft-pr-BETA-2 has a step in flight"]}
    connected: list[str] = []

    async def connect(host, settings, *, namespace):
        connected.append(namespace)
        return namespace

    async def stranded_executions(client, settings, outgoing, build_id):
        return stranded.get(client, [])

    monkeypatch.setattr(temporal_client, "connect", connect)
    monkeypatch.setattr(worker_versioning, "stranded_executions", stranded_executions)

    with pytest.raises(Exit, match="tenant-beta draft-pr-BETA-2 has a step in flight"):
        tasks_module._refuse_to_strand("old-build", "new-build")

    assert connected == ["platform", "tenant-adp", "tenant-beta"]
