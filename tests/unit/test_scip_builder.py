"""Unit tests for the language-keyed SCIP indexer selection and invocation shape."""

from __future__ import annotations

import os
from pathlib import Path

from services.repository_intelligence.indexing.scip_builder import (
    SCIP_JAVA_INDEXER,
    SCIP_PYTHON_INDEXER,
    SCIP_RUBY_INDEXER,
    SCIP_TYPESCRIPT_INDEXER,
    scip_indexer_for,
)
from services.repository_intelligence.languages import Language


def test_scip_indexer_for_maps_supported_languages():
    assert scip_indexer_for(Language.PYTHON) is SCIP_PYTHON_INDEXER
    assert scip_indexer_for(Language.TYPESCRIPT) is SCIP_TYPESCRIPT_INDEXER
    assert scip_indexer_for(Language.JAVASCRIPT) is SCIP_TYPESCRIPT_INDEXER
    assert scip_indexer_for(Language.JAVA) is SCIP_JAVA_INDEXER
    assert scip_indexer_for(Language.RUBY) is SCIP_RUBY_INDEXER


def test_scip_indexer_for_returns_none_without_an_indexer():
    assert scip_indexer_for(Language.TERRAFORM) is None
    assert scip_indexer_for(Language.UNKNOWN) is None


def test_python_indexer_argv_uses_project_flags_and_quiet():
    argv = SCIP_PYTHON_INDEXER.index_argv("proj", "abc1234", Path("/out/index.scip"))

    assert "index" in argv
    assert argv[argv.index("--project-name") + 1] == "proj"
    assert argv[argv.index("--project-version") + 1] == "abc1234"
    assert argv[argv.index("--output") + 1] == "/out/index.scip"
    assert "--quiet" in argv


def test_typescript_indexer_argv_omits_project_flags():
    argv = SCIP_TYPESCRIPT_INDEXER.index_argv("proj", "abc1234", Path("/out/index.scip"))

    assert "--project-name" not in argv
    assert "--quiet" not in argv
    assert argv[-2:] == ["--output", "/out/index.scip"]
    assert argv[:2] == ["scip-typescript", "index"]


def test_each_scip_indexer_version_matches_the_repo_intelligence_image():
    dockerfile = (
        Path(__file__).resolve().parents[2] / "docker" / "repo-intelligence.Dockerfile"
    ).read_text(encoding="utf-8")
    pins = {
        "SCIP_PYTHON_VERSION": SCIP_PYTHON_INDEXER,
        "SCIP_TYPESCRIPT_VERSION": SCIP_TYPESCRIPT_INDEXER,
    }
    for arg, indexer in pins.items():
        assert f"ARG {arg}={indexer.version}\n" in dockerfile, arg


def test_typescript_indexer_infers_tsconfig_when_missing(tmp_path):
    argv = SCIP_TYPESCRIPT_INDEXER.index_argv("proj", "abc1234", Path("/out/index.scip"), tmp_path)

    assert "--infer-tsconfig" in argv


def test_typescript_indexer_keeps_existing_tsconfig(tmp_path):
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")

    argv = SCIP_TYPESCRIPT_INDEXER.index_argv("proj", "abc1234", Path("/out/index.scip"), tmp_path)

    assert "--infer-tsconfig" not in argv


def test_java_indexer_argv_omits_project_flags_and_venv(tmp_path):
    argv = SCIP_JAVA_INDEXER.index_argv("proj", "abc1234", Path("/out/index.scip"))

    assert argv[:2] == ["scip-java", "index"]
    assert "--project-name" not in argv
    assert "--infer-tsconfig" not in argv
    assert argv[-2:] == ["--output", "/out/index.scip"]
    assert SCIP_JAVA_INDEXER.source_suffixes == (".java",)
    assert SCIP_JAVA_INDEXER.index_env(tmp_path).get("VIRTUAL_ENV") is None


def test_ruby_indexer_argv_uses_sorbet_index_file_and_gem_metadata(tmp_path):
    argv = SCIP_RUBY_INDEXER.index_argv("proj", "abc1234", Path("/out/index.scip"))

    assert argv[0] == "scip-ruby"
    assert "index" not in argv
    assert "--output" not in argv
    assert argv[argv.index("--index-file") + 1] == "/out/index.scip"
    assert argv[argv.index("--gem-metadata") + 1] == "proj@abc1234"
    assert argv[-1] == "."
    assert SCIP_RUBY_INDEXER.source_suffixes == (".rb",)
    assert SCIP_RUBY_INDEXER.version == "0.4.7"
    assert SCIP_RUBY_INDEXER.index_env(tmp_path).get("VIRTUAL_ENV") is None


def test_python_indexer_env_injects_venv_when_present(tmp_path):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)

    env = SCIP_PYTHON_INDEXER.index_env(tmp_path)

    assert env["VIRTUAL_ENV"] == str(tmp_path / ".venv")
    assert env["PATH"].split(os.pathsep)[0] == str(tmp_path / ".venv" / "bin")


def test_typescript_indexer_env_leaves_path_untouched(tmp_path):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)

    env = SCIP_TYPESCRIPT_INDEXER.index_env(tmp_path)

    assert "VIRTUAL_ENV" not in env or env.get("VIRTUAL_ENV") == os.environ.get("VIRTUAL_ENV")
    assert env["PATH"] == os.environ.get("PATH", "")


def test_the_java_indexer_builds_in_a_copy_and_leaves_the_checkout_untouched(tmp_path, monkeypatch):
    from services.repository_intelligence.indexing import scip_builder

    repo = tmp_path / "agentic-demo-java"
    (repo / "src").mkdir(parents=True)
    (repo / "pom.xml").write_text("<project/>")
    (repo / "target").mkdir()
    seen: dict[str, object] = {}

    def run(argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        seen["cwd"] = cwd
        seen["files"] = sorted(path.name for path in cwd.iterdir())
        (cwd / "target" / "classes").mkdir(parents=True)
        return None

    monkeypatch.setattr(scip_builder.process, "run", run)

    scip_builder._generate_scip(
        repo, "agentic-demo-java", "0b1f3b2", scip_builder.SCIP_JAVA_INDEXER, tmp_path / "out.scip"
    )

    assert seen["cwd"] != repo
    assert seen["files"] == ["pom.xml", "src"]
    assert sorted(path.name for path in repo.iterdir()) == ["pom.xml", "src", "target"]
    assert not (repo / "target" / "classes").exists()
