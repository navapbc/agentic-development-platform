"""Invariants that keep developer machines and operator configuration out of tracked files."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

DEVELOPER_MACHINE_PATH_MARKERS = ("/Users/", "Documents/Projects")

THIS_FILE = "tests/unit/test_repo_hygiene.py"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout


def _files_containing(markers: tuple[str, ...]) -> list[str]:
    hits = []
    for name in _git("ls-files").splitlines():
        path = REPO_ROOT / name
        if name == THIS_FILE or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError, OSError:
            continue
        if any(marker in text for marker in markers):
            hits.append(name)
    return sorted(hits)


def test_no_tracked_file_carries_a_developer_machine_path():
    assert _files_containing(DEVELOPER_MACHINE_PATH_MARKERS) == []


@pytest.mark.parametrize(
    "scorecard",
    sorted(
        p.name
        for p in (REPO_ROOT / "services/repository_intelligence/eval/scorecards").glob("*.json")
    ),
)
def test_scorecard_provenance_paths_are_repository_relative(scorecard):
    card = json.loads(
        (REPO_ROOT / "services/repository_intelligence/eval/scorecards" / scorecard).read_text(
            encoding="utf-8"
        )
    )
    recorded = [card.get("gold", {}).get("path"), card.get("toolchain", {}).get("cbm_binary")]

    assert [p for p in recorded if p and p.startswith("/")] == []


@pytest.mark.parametrize(
    "example", sorted(p.name for p in (REPO_ROOT / "config" / "local").glob("*.yaml.example"))
)
def test_every_operator_config_is_ignored_and_has_an_example(example):
    operator_file = f"config/local/{example.removesuffix('.example')}"

    assert _git("check-ignore", "-v", "--no-index", operator_file).strip(), (
        f"{operator_file} ships an example but has no ignore rule, so an operator's copy "
        "can be committed"
    )
    assert f"config/local/{example}" in set(_git("ls-files").splitlines()), (
        f"config/local/{example} is ignored or missing, so an operator has no template to copy"
    )


TENANTS_DIR = "config/local/tenants"
TENANT_TEMPLATES = sorted(
    [f"tenant.example/{p.name}" for p in (REPO_ROOT / TENANTS_DIR / "tenant.example").iterdir()]
    + ["tenant.example.env"]
)


@pytest.mark.parametrize("template", TENANT_TEMPLATES)
def test_every_tenant_template_is_tracked_and_a_tenant_copy_is_ignored(template):
    copy = template.replace("tenant.example", "adp", 1).removesuffix(".example")

    assert f"{TENANTS_DIR}/{template}" in set(_git("ls-files").splitlines()), (
        f"{TENANTS_DIR}/{template} is ignored or missing, so an operator has no template to copy"
    )
    assert _git("check-ignore", "-v", "--no-index", f"{TENANTS_DIR}/{copy}").strip(), (
        f"{TENANTS_DIR}/{copy} has no ignore rule, so a tenant's copy can be committed"
    )


# Records of past work, which name the config layout as it stood when they were written.
_CONFIG_LAYOUT_HISTORY = ("docs/plans/", "docs/solutions/", "CHANGELOG.md")


def test_no_file_names_a_config_environment_directory():
    import re

    listed = _git("ls-files") + _git("ls-files", "--others", "--exclude-standard")
    pattern = re.compile(r"config/<env(?:ironment)?>")
    stale = []
    for name in sorted(set(listed.splitlines())):
        path = REPO_ROOT / name
        if name == THIS_FILE or name.startswith(_CONFIG_LAYOUT_HISTORY) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError, OSError:
            continue
        stale.extend(
            f"{name}:{number}"
            for number, line in enumerate(text.splitlines(), start=1)
            if pattern.search(line)
        )
    assert stale == [], (
        "config/local/ holds the platform config and config/local/tenants/<tenant>/ a tenant's"
    )


def test_project_compose_overlays_are_ignored():
    assert _git("check-ignore", "-v", "--no-index", "compose.pilot.yaml").strip()


def test_the_platform_settings_file_is_ignored_and_its_example_is_tracked():
    tracked = set(_git("ls-files").splitlines())

    assert _git("check-ignore", "-v", "--no-index", "config/local/platform.env").strip()
    assert "config/local/platform.env.example" in tracked


def test_the_platform_compose_files_stay_tracked():
    tracked = set(_git("ls-files").splitlines())

    assert {"compose.yaml", "compose.override.yaml"} <= tracked


def _setup_python_steps() -> list[tuple[str, dict]]:
    import yaml

    steps = []
    for workflow in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        jobs = yaml.safe_load(workflow.read_text())["jobs"]
        for job in jobs.values():
            for step in job.get("steps", []):
                steps.append((workflow.name, step))
    return steps


def test_every_workflow_takes_python_from_the_python_version_file():
    setup = [
        (name, step.get("with", {}))
        for name, step in _setup_python_steps()
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    ]
    assert setup
    assert [(name, inputs) for name, inputs in setup if "python-version" in inputs] == []
    assert {inputs.get("python-version-file") for _, inputs in setup} == {".python-version"}


def test_no_workflow_overrides_the_python_version_of_uv():
    overrides = [
        (name, step["run"])
        for name, step in _setup_python_steps()
        if "uv " in str(step.get("run", "")) and "--python" in str(step.get("run", ""))
    ]
    assert overrides == []


# Each pattern captures the minor version of a Python 3 reference.
_PYTHON_VERSION_PATTERNS = (
    r"python3\.(\d+)",
    r"python:3\.(\d+)",
    r"pip3\.(\d+)",
    r"[Pp]ython 3\.(\d+)",
    r"\bpy3(\d\d)\b",
    r"--python-version 3\.(\d+)",
    r"requires-python = \">=3\.(\d+)\"",
    r"pythonVersion = \"3\.(\d+)\"",
)
# Records of past runs, and the lock file, whose wheel tags name every Python a package supports.
_PYTHON_VERSION_HISTORY = ("uv.lock", "docs/plans/", "services/repository_intelligence/eval/")


def test_every_python_reference_names_the_python_version_file():
    import re

    pinned = (REPO_ROOT / ".python-version").read_text().strip().split(".")[1]
    pattern = re.compile("|".join(_PYTHON_VERSION_PATTERNS))
    listed = subprocess.run(
        ["git", "grep", "-I", "-n", "-E", "python|pip3|py3[0-9]", "--", "."],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    stale = []
    for line in listed.splitlines():
        path, number, text = line.split(":", 2)
        if path.startswith(_PYTHON_VERSION_HISTORY):
            continue
        for match in pattern.finditer(text):
            minor = next(group for group in match.groups() if group is not None)
            if minor != pinned:
                stale.append(f"{path}:{number}: {match.group(0)}")
    assert stale == []


def test_every_from_of_an_argument_without_a_default_requires_the_argument():
    import re

    unguarded = []
    for name in _git("ls-files").splitlines():
        if not (Path(name).name == "Dockerfile" or name.endswith(".Dockerfile")):
            continue
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        without_default = set(re.findall(r"^ARG ([A-Z0-9_]+)\s*$", text, re.M))
        for number, line in enumerate(text.splitlines(), 1):
            match = re.match(r"FROM \$\{([A-Z0-9_]+)\}", line)
            if match and match.group(1) in without_default:
                unguarded.append(f"{name}:{number}: {line}")
    assert unguarded == []


def test_every_security_group_description_uses_only_the_characters_ec2_accepts():
    import re

    accepted = re.compile(r"[a-zA-Z0-9. _\-:/()#,@\[\]+=&;{}!$*]*")
    resource = re.compile(
        r'resource\s+"(aws_security_group|aws_vpc_security_group_(?:egress|ingress)_rule|'
        r'aws_security_group_rule)"\s+"(\w+)"'
    )
    description = re.compile(r'^\s*description\s*=\s*"((?:[^"\\]|\\.)*)"', re.M)
    rejected = []
    for name in _git("ls-files", "infra/terraform").splitlines():
        if not name.endswith(".tf"):
            continue
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        for match in resource.finditer(text):
            block = text[match.end() : text.find("\n}", match.end())]
            for text_value in description.findall(block):
                literal = re.sub(r"\$\{[^}]*\}", "x", text_value)
                if len(literal) >= 256 or not accepted.fullmatch(literal):
                    rejected.append(f"{name}: {match.group(2)}: {text_value}")
    assert rejected == []


def test_no_container_services_file_refers_to_the_repository_module():
    import re

    references = []
    for name in _git("ls-files", "infra/terraform/container-services").splitlines():
        if not name.endswith(".tf"):
            continue
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            if re.search(r"\bmodule\.repository\b", line) and not line.lstrip().startswith("#"):
                references.append(f"{name}:{number}: {line.strip()}")
    assert references == []


TYPE_SUPPRESSION_MARKERS = ("# type: ignore", "# pyright: ignore")


def test_no_python_file_suppresses_a_type_error():
    suppressed = [
        name for name in _files_containing(TYPE_SUPPRESSION_MARKERS) if name.endswith(".py")
    ]
    assert suppressed == []


def test_the_type_check_has_no_baseline():
    assert not (REPO_ROOT / ".basedpyright" / "baseline.json").exists()
