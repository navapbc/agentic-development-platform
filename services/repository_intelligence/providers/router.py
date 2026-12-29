"""Hybrid router implementing the repository-intelligence provider interface.

Delegates each tool to the authoritative backend per the R2 routing table and
merges multi-source results with provenance and confidence. Optional backends
(Zoekt, CBM) degrade gracefully: the router falls back to SCIP when they are
unavailable. Gate-scored tools (symbol definition, references, callers, related
tests) keep their authoritative source's precision; CBM file-level candidates
are used only as a fallback when the authoritative source yields nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol, TypeVar

from services.repository_intelligence.indexing.scip_builder import scip_indexer_for
from services.repository_intelligence.languages import Language, primary_language
from services.repository_intelligence.normalization.models import (
    CallEdge,
    ChangeImpact,
    ContextPackage,
    DependencyEdge,
    IndexStatus,
    Provenance,
    Reference,
    RelatedTest,
    RepoRef,
    SearchHit,
    Source,
    Symbol,
)
from services.repository_intelligence.providers.ast_grep.ast_grep_provider import AstGrepProvider
from services.repository_intelligence.providers.build_metadata.build_metadata_provider import (
    BuildMetadataProvider,
)
from services.repository_intelligence.providers.cbm.cbm_provider import CBMProvider
from services.repository_intelligence.providers.coverage.coverage_provider import CoverageProvider
from services.repository_intelligence.providers.custom.python_provider import CustomPythonProvider
from services.repository_intelligence.providers.lsp.lsp_client import server_spec_for
from services.repository_intelligence.providers.lsp.lsp_provider import LspProvider
from services.repository_intelligence.providers.scip.scip_provider import ScipProvider
from services.repository_intelligence.providers.zoekt.zoekt_provider import ZoektProvider

_T = TypeVar("_T")


class _Attributed(Protocol):
    @property
    def provenance(self) -> Provenance: ...


def _authoritative[T: _Attributed](items: list[T]) -> list[T]:
    return [item for item in items if item.provenance.authoritative]


def _sorted_references(refs: list[Reference]) -> list[Reference]:
    return sorted(
        refs,
        key=lambda ref: (ref.location.path, ref.location.start_line, 0 if ref.is_definition else 1),
    )


def _sorted_callers(edges: list[CallEdge]) -> list[CallEdge]:
    return sorted(
        edges, key=lambda edge: (edge.caller.location.path, edge.caller.location.start_line)
    )


class RouterProvider:
    """Routes each repository-intelligence tool to its authoritative backend."""

    def __init__(
        self,
        *,
        scip: ScipProvider | None = None,
        zoekt: ZoektProvider | None = None,
        coverage: CoverageProvider | None = None,
        build_metadata: BuildMetadataProvider | None = None,
        custom: CustomPythonProvider | None = None,
        cbm: CBMProvider | None = None,
        ast_grep: AstGrepProvider | None = None,
        lsp: LspProvider | None = None,
    ) -> None:
        self._scip = scip
        self._zoekt = zoekt
        self._coverage = coverage
        self._build_metadata = build_metadata
        self._custom = custom
        self._cbm = cbm
        self._ast_grep = ast_grep
        self._lsp = lsp
        self._cbm_available: bool | None = None

    @classmethod
    def from_repo(
        cls,
        repo_root: str | Path,
        *,
        commit: str | None = None,
        index_root: Path | None = None,
        venv_python: str | Path | None = None,
        cbm_binary: str | Path | None = None,
        cbm_allowed_root: str | Path | None = None,
        cbm_cache_dir: str | Path | None = None,
    ) -> RouterProvider:
        root = Path(repo_root)
        language = primary_language(root)
        python = language is Language.PYTHON
        indexer = scip_indexer_for(language)
        lsp_spec = server_spec_for(language)
        cbm = (
            CBMProvider(
                root,
                cbm_binary,
                allowed_root=cbm_allowed_root or root,
                cache_dir=cbm_cache_dir,
            )
            if cbm_binary is not None
            else None
        )
        return cls(
            scip=ScipProvider(root, commit=commit, index_root=index_root, indexer=indexer)
            if indexer is not None
            else None,
            zoekt=ZoektProvider(root, commit=commit, index_root=index_root),
            coverage=CoverageProvider(root, venv_python=venv_python) if python else None,
            build_metadata=BuildMetadataProvider(root),
            custom=CustomPythonProvider(root) if python else None,
            ast_grep=AstGrepProvider(root),
            cbm=cbm,
            lsp=LspProvider(root, lsp_spec, commit=commit) if lsp_spec is not None else None,
        )

    @staticmethod
    def _safe(fn: Callable[[], _T], default: _T) -> _T:
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return default

    def _scip_call(self, fn: Callable[[ScipProvider], _T], default: _T) -> _T:
        scip = self._scip
        if scip is None:
            return default
        return self._safe(lambda: fn(scip), default)

    def _lsp_call(self, fn: Callable[[LspProvider], _T], default: _T) -> _T:
        lsp = self._lsp
        if lsp is None:
            return default
        return self._safe(lambda: fn(lsp), default)

    def _cbm_call(self, fn: Callable[[CBMProvider], _T], default: _T) -> _T:
        """Call the codebase-memory provider, or return ``default`` when it is absent or down."""
        cbm = self._cbm
        if cbm is None:
            return default
        if self._cbm_available is None:
            self._cbm_available = self._safe(cbm.is_available, False)
        if not self._cbm_available:
            return default
        return self._safe(lambda: fn(cbm), default)

    def repo_search_code(self, repo: RepoRef, query: str, *, limit: int = 50) -> list[SearchHit]:
        zoekt = self._zoekt
        if zoekt is not None:
            hits = self._safe(lambda: zoekt.repo_search_code(repo, query, limit=limit), None)
            if hits is not None:
                return hits
        return self._scip_call(lambda scip: scip.repo_search_code(repo, query, limit=limit), [])

    def repo_find_symbol(self, repo: RepoRef, name: str, *, limit: int = 50) -> list[Symbol]:
        primary = _authoritative(
            self._scip_call(lambda scip: scip.repo_find_symbol(repo, name, limit=limit), [])
        )
        if primary:
            return primary
        return _authoritative(
            self._lsp_call(lambda lsp: lsp.repo_find_symbol(repo, name, limit=limit), [])
        )

    def repo_find_references(
        self, repo: RepoRef, symbol: str, *, include_definition: bool = True
    ) -> list[Reference]:
        primary = _authoritative(
            self._scip_call(
                lambda scip: scip.repo_find_references(
                    repo, symbol, include_definition=include_definition
                ),
                [],
            )
        )
        if primary:
            return _sorted_references(primary)
        lsp = _authoritative(
            self._lsp_call(
                lambda lsp: lsp.repo_find_references(
                    repo, symbol, include_definition=include_definition
                ),
                [],
            )
        )
        if lsp:
            return _sorted_references(lsp)
        return _sorted_references(
            _authoritative(self._cbm_call(lambda cbm: cbm.candidate_references(repo, symbol), []))
        )

    def repo_find_implementations(self, repo: RepoRef, symbol: str) -> list[Symbol]:
        return _authoritative(
            self._scip_call(lambda scip: scip.repo_find_implementations(repo, symbol), [])
        )

    def repo_get_callers(self, repo: RepoRef, symbol: str) -> list[CallEdge]:
        primary = _authoritative(
            self._scip_call(lambda scip: scip.repo_get_callers(repo, symbol), [])
        )
        if primary:
            return _sorted_callers(primary)
        return _sorted_callers(
            _authoritative(self._cbm_call(lambda cbm: cbm.candidate_callers(repo, symbol), []))
        )

    def repo_get_callees(self, repo: RepoRef, symbol: str) -> list[CallEdge]:
        return _authoritative(self._scip_call(lambda scip: scip.repo_get_callees(repo, symbol), []))

    def repo_get_related_tests(self, repo: RepoRef, target: str) -> list[RelatedTest]:
        coverage = self._coverage
        if coverage is not None:
            return _authoritative(
                self._safe(lambda: coverage.repo_get_related_tests(repo, target), [])
            )
        return _authoritative(
            self._cbm_call(lambda cbm: cbm.repo_get_related_tests(repo, target), [])
        )

    def repo_get_module_dependencies(self, repo: RepoRef, module: str) -> list[DependencyEdge]:
        edges: list[DependencyEdge] = []
        custom = self._custom
        if custom is not None:
            edges += self._safe(lambda: custom.repo_get_module_dependencies(repo, module), [])
        build_metadata = self._build_metadata
        if build_metadata is not None:
            edges += self._safe(lambda: build_metadata.repo_get_module_dependencies(repo, ""), [])
        unique: dict[tuple[str, str, str], DependencyEdge] = {}
        for edge in _authoritative(edges):
            unique.setdefault((edge.from_module, edge.to_module, edge.kind), edge)
        return sorted(
            unique.values(), key=lambda edge: (edge.to_module, edge.kind, edge.from_module)
        )

    def repo_get_change_impact(self, repo: RepoRef, changed: list[str]) -> ChangeImpact:
        base = self._scip_call(lambda scip: scip.repo_get_change_impact(repo, changed), None)
        if base is None:
            base = ChangeImpact(
                changed=tuple(changed),
                impacted_symbols=(),
                impacted_files=(),
                impacted_tests=(),
                provenance=Provenance(source=Source.SCIP, confidence=0.0),
            )
        tests = list(base.impacted_tests)
        seen = {(test.test_id, test.location.path) for test in tests}
        for target in changed:
            for test in self.repo_get_related_tests(repo, target):
                key = (test.test_id, test.location.path)
                if key not in seen:
                    seen.add(key)
                    tests.append(test)
        return ChangeImpact(
            changed=base.changed,
            impacted_symbols=base.impacted_symbols,
            impacted_files=base.impacted_files,
            impacted_tests=tuple(tests),
            provenance=base.provenance,
        )

    def repo_get_context_package(self, repo: RepoRef, focus: str) -> ContextPackage:
        return ContextPackage(
            focus=focus,
            symbols=tuple(self.repo_find_symbol(repo, focus)),
            references=tuple(self.repo_find_references(repo, focus)),
            related_tests=tuple(self.repo_get_related_tests(repo, focus)),
            dependencies=tuple(self.repo_get_module_dependencies(repo, focus)),
        )

    def repo_get_index_status(self, repo: RepoRef) -> IndexStatus:
        status = self._cbm_call(lambda cbm: cbm.repo_get_index_status(repo), None)
        if status is not None and status.indexed_commit is not None:
            return status
        status = self._scip_call(lambda scip: scip.repo_get_index_status(repo), None)
        if status is not None:
            return status
        status = self._lsp_call(lambda lsp: lsp.repo_get_index_status(repo), None)
        if status is not None:
            return status
        zoekt = self._zoekt
        if zoekt is not None:
            status = self._safe(lambda: zoekt.repo_get_index_status(repo), None)
            if status is not None:
                return status
        return IndexStatus(repo=repo, indexed_commit=None, is_fresh=False, languages=("python",))
