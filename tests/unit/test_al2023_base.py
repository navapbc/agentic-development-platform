"""The hardened base, the build argument that starts images from it, and the CIS scan gate."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path

import pytest
from scripts import al2023_base, base_versions, publish_temporal_images
from scripts.publish_temporal_images import HARDENED_BASE_FILES, ImageSpec, content_hash
from tests.unit._docker_client_fake import FakeDocker

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("path", "problems"),
    [
        ("/usr/local/bin:/usr/bin:/bin", []),
        ("/usr/bin::/bin", ["PATH entry '' is empty"]),
        (".:/usr/bin", ["PATH entry '.' is relative"]),
        ("/usr/bin:bin", ["PATH entry 'bin' is relative"]),
    ],
)
def test_a_path_with_an_empty_or_relative_entry_is_a_problem(path, problems) -> None:
    assert al2023_base.path_problems(path) == problems


def test_the_accepted_rules_each_carry_a_reason() -> None:
    text = (REPO_ROOT / "docker/al2023/cis-accepted.txt").read_text(encoding="utf-8")

    entries = [line.split(maxsplit=1) for line in text.splitlines() if line and line[0] != "#"]
    assert all(len(entry) == 2 and entry[1].strip() for entry in entries)


def _project(tmp_path: Path, dockerfile: str) -> Path:
    for name in HARDENED_BASE_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("base\n", encoding="utf-8")
    (tmp_path / "engine").mkdir()
    (tmp_path / "engine/Dockerfile").write_text(dockerfile, encoding="utf-8")
    return tmp_path


def test_a_base_change_retags_an_image_that_starts_from_it(tmp_path) -> None:
    root = _project(tmp_path, "ARG AL2023_IMAGE=x\nFROM ${AL2023_IMAGE}\n")
    spec = ImageSpec("engine", "Dockerfile", ())
    before = content_hash(spec, root / "engine")

    (root / "docker/al2023/cis-accepted.txt").write_text("changed\n", encoding="utf-8")

    assert content_hash(spec, root / "engine") != before


def test_a_base_change_leaves_an_image_on_another_base_alone(tmp_path) -> None:
    root = _project(tmp_path, "FROM scratch\n")
    spec = ImageSpec("engine", "Dockerfile", ())
    before = content_hash(spec, root / "engine")

    (root / "docker/al2023/cis-accepted.txt").write_text("changed\n", encoding="utf-8")

    assert content_hash(spec, root / "engine") == before


@pytest.fixture
def recorder(monkeypatch):
    def recorder(present: bool = True, env: tuple[str, ...] = ("PATH=/usr/bin:/bin",)):
        commands: list[list[str]] = []
        run = _Runner(commands)
        run.docker = FakeDocker(
            commands, present=present, inspect=lambda image: {"Config": {"Env": list(env)}}
        ).install(monkeypatch, al2023_base)
        return commands, run

    return recorder


class _Runner:
    docker: FakeDocker

    def __init__(self, commands: list[list[str]]) -> None:
        self.commands = commands

    def __call__(self, command, **_):
        self.commands.append(list(command))
        if command[:3] == ["docker", "buildx", "build"] and "--output" in command:
            destination = Path(command[command.index("--output") + 1].split("dest=", 1)[1])
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "results.tsv").write_text("rule_a\tpass\n", encoding="utf-8")
            (destination / "blocking.tsv").write_text("rule_b\tfail\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")


def test_an_absent_base_is_scanned_before_it_is_built(tmp_path, recorder) -> None:
    commands, run = recorder(present=False)
    base = al2023_base.Base("arm64", run)

    reference = base.reference(REPO_ROOT)

    builds = [command for command in commands if command[:3] == ["docker", "buildx", "build"]]
    assert builds[0][builds[0].index("--target") + 1] == "evidence"
    assert builds[1][builds[1].index("--target") + 1] == "base"
    assert reference.startswith("agentic-dev-platform-al2023-base:")
    assert base.reference(REPO_ROOT) == reference
    assert len([c for c in commands if c[:3] == ["docker", "buildx", "build"]]) == 2


def test_a_present_base_is_reused_without_a_build(recorder) -> None:
    commands, run = recorder(present=True)

    al2023_base.Base("arm64", run).reference(REPO_ROOT)

    assert not any(command[:3] == ["docker", "buildx", "build"] for command in commands)


def test_only_a_dockerfile_that_starts_from_the_base_receives_it(recorder) -> None:
    _, run = recorder(present=True)
    base = al2023_base.Base("arm64", run)

    assert set(base.build_args(REPO_ROOT, "FROM ${AL2023_IMAGE} AS go\n")) == {"AL2023_IMAGE"}
    required = "FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS go\n"
    assert set(base.build_args(REPO_ROOT, required)) == {"AL2023_IMAGE"}
    assert base.build_args(REPO_ROOT, "FROM ${AL2023_IMAGE_MODE}\n") == {}
    assert base.build_args(REPO_ROOT, "FROM scratch\n") == {}


def test_a_scan_reports_the_blocking_rules_and_writes_the_evidence(tmp_path, recorder) -> None:
    _, run = recorder(present=True, env=("PATH=/usr/bin::/bin",))
    base = al2023_base.Base("arm64", run, evidence=tmp_path)

    problems = base.scan(REPO_ROOT, "registry/image:tag", "image")

    assert problems == [
        "registry/image:tag: CIS rule rule_b fail",
        "registry/image:tag: PATH entry '' is empty",
    ]
    assert (tmp_path / "image" / "results.tsv").is_file()


class _Ecr:
    class exceptions:
        class ImageNotFoundException(Exception):
            pass

    def __init__(self, pushed: set[str] | frozenset[str] = frozenset()) -> None:
        self.pushed = pushed

    def get_authorization_token(self):
        token = base64.b64encode(b"AWS:password").decode()
        return {"authorizationData": [{"authorizationToken": token}]}

    def describe_images(self, repositoryName: str, imageIds: list[dict[str, str]]):
        if repositoryName not in self.pushed:
            raise self.exceptions.ImageNotFoundException
        return {"imageDetails": [{"imageDigest": "sha256:" + "a" * 64}]}


def test_share_pushes_each_shared_image_a_repository_lacks(recorder) -> None:
    commands, run = recorder(present=True)
    registry = "111111111111.dkr.ecr.us-east-1.amazonaws.com"

    al2023_base.Base("arm64", run).share(
        REPO_ROOT, _Ecr({"agentic-platform/al2023-base"}), registry, "agentic-platform"
    )

    pushes = [command[2] for command in commands if command[:2] == ["docker", "push"]]
    assert [push.split(":")[0] for push in pushes] == [
        f"{registry}/agentic-platform/al2023-openscap",
        f"{registry}/agentic-platform/go-components",
    ]
    assert {(auth.username, auth.password, auth.server) for auth in run.docker.auths} == {
        ("AWS", "password", registry)
    }


def test_shared_references_name_only_the_shared_images_the_repository_holds() -> None:
    registry = "111111111111.dkr.ecr.us-east-1.amazonaws.com"

    references = al2023_base.Base("arm64").shared_references(
        REPO_ROOT, _Ecr({"agentic-platform/al2023-base"}), registry, "agentic-platform"
    )

    [reference] = references
    assert reference.startswith(f"{registry}/agentic-platform/al2023-base:")
    assert reference.endswith("@sha256:" + "a" * 64)


def test_seed_pulls_the_shared_images_under_their_local_names(recorder) -> None:
    commands, run = recorder(present=True)
    registry = "111111111111.dkr.ecr.us-east-1.amazonaws.com"

    al2023_base.Base("arm64", run).seed(REPO_ROOT, _Ecr(), registry, "agentic-platform")

    tags = [command[2:] for command in commands if command[:2] == ["docker", "tag"]]
    assert [local.split(":")[0] for _, local in tags] == [
        "agentic-dev-platform-al2023-base",
        "agentic-dev-platform-al2023-openscap",
        "agentic-dev-platform-go-components",
    ]
    assert all(shared.split(":")[1] == local.split(":")[1] for shared, local in tags)
    pulls = [command for command in commands if command[:2] == ["docker", "pull"]]
    assert [pull[-1] for pull in pulls] == [shared for shared, _ in tags]
    assert {pull[3] for pull in pulls} == {"linux/arm64"}
    assert {(auth.username, auth.server) for auth in run.docker.auths} == {("AWS", registry)}


def test_a_group_job_does_not_scan_a_seeded_base_again(tmp_path, recorder) -> None:
    commands, run = recorder(present=True)

    al2023_base.Base("arm64", run, evidence=tmp_path, record_base=False).reference(REPO_ROOT)

    assert not any(command[:3] == ["docker", "buildx", "build"] for command in commands)


def test_the_go_components_build_on_the_base_and_keep_their_tag_across_a_base_change(
    tmp_path, recorder
) -> None:
    import shutil

    commands, run = recorder(present=False)
    base = al2023_base.Base("arm64", run)

    arguments = base.build_args(REPO_ROOT, "ARG GO_COMPONENTS_IMAGE\nFROM ${GO_COMPONENTS_IMAGE}\n")

    [build] = [
        c
        for c in commands
        if c[:3] == ["docker", "buildx", "build"] and "go-components" in " ".join(c)
    ]
    assert f"GO_BUILDER_IMAGE={base.reference(REPO_ROOT)}" in build
    assert arguments == {"GO_COMPONENTS_IMAGE": base.go_components(REPO_ROOT)}

    for name in (
        *publish_temporal_images.HARDENED_BASE_FILES,
        *publish_temporal_images.GO_COMPONENTS_FILES,
    ):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / name, tmp_path / name)
    before = publish_temporal_images.content_hash(al2023_base.GO_COMPONENTS, tmp_path)
    (tmp_path / "docker/al2023/cis-harden.sh").write_text("changed\n", encoding="utf-8")
    assert publish_temporal_images.content_hash(al2023_base.GO_COMPONENTS, tmp_path) == before


def test_every_stage_that_starts_from_the_non_root_base_switches_to_root() -> None:
    base_args = {al2023_base.BASE_ARG, al2023_base.GO_BUILDER_ARG}
    base_dockerfile = REPO_ROOT / al2023_base.BASE_DOCKERFILE
    unswitched = []
    for path in base_versions.dockerfiles(REPO_ROOT):
        if path == base_dockerfile:
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            words = line.split()
            if words[:1] == ["FROM"] and words[1].strip("${}") in base_args:
                following = lines[index + 1].strip() if index + 1 < len(lines) else ""
                if following != "USER root":
                    unswitched.append(f"{path.relative_to(REPO_ROOT)}:{index + 1}")
    assert unswitched == []
