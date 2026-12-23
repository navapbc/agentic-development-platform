"""The eks-deployer image holds every module its scripts import, and its hash covers each one."""

from __future__ import annotations

import ast
import re
import sys
from importlib.metadata import packages_distributions
from pathlib import Path

from scripts.publish_platform_images import EKS_DEPLOYER

REPOSITORY = Path(__file__).resolve().parents[2]
DOCKERFILE = REPOSITORY / "docker" / "eks-deployer.Dockerfile"
REQUIREMENTS = REPOSITORY / "docker" / "eks-deployer" / "requirements.txt"
PACKAGES = ("scripts", "services")


def _copied_modules() -> set[str]:
    modules: set[str] = set()
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"COPY (?!--from)(.+) /opt/eks-deployer/(scripts|services)/$", line)
        if match:
            modules.update(
                source.removesuffix(".py").replace("/", ".")
                for source in match.group(1).split()
                if source.endswith(".py")
            )
    return modules


def _runtime_imports(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and getattr(node.test, "id", "") == "TYPE_CHECKING":
            node.body = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.append(node.module)
    return names


def test_every_import_of_the_copied_scripts_is_copied_or_in_the_standard_library() -> None:
    copied = _copied_modules()
    assert "scripts.eks_deploy_task" in copied

    locked = {
        line.split("==")[0].lower()
        for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
        if "==" in line and not line.startswith(" ")
    }
    distributions = packages_distributions()

    def available(name: str) -> bool:
        top = name.split(".")[0]
        if top in PACKAGES:
            return name in copied or name == top
        installed = {dist.lower() for dist in distributions.get(top, [])}
        return top in sys.stdlib_module_names or bool(installed & locked)

    missing = sorted(
        f"{module} imports {name}"
        for module in copied
        for name in _runtime_imports(
            ast.parse((REPOSITORY / f"{module.replace('.', '/')}.py").read_text(encoding="utf-8"))
        )
        if not available(name)
    )

    assert missing == []


def test_the_image_content_hash_covers_every_file_the_dockerfile_copies() -> None:
    sources = set()
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"COPY (?!--from)(.+) \S+$", line)
        if match:
            sources.update(match.group(1).split())
    inputs = set(EKS_DEPLOYER.inputs)
    covered = {
        source
        for source in sources
        if source in inputs or any(source.startswith(f"{root}/") for root in inputs)
    }

    assert sources - covered == set()
