"""The audit event ID migration's downgrade, run against SQLite through a stand-in for op."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa

_MIGRATION = (
    Path(__file__).parents[2] / "database/migrations/versions/0017_audit_event_id_length.py"
)


class _Op:
    def __init__(self, connection: sa.Connection) -> None:
        self._connection = connection
        self.altered: list[dict] = []

    def get_bind(self) -> sa.Connection:
        return self._connection

    def alter_column(self, table: str, column: str, **kwargs) -> None:
        self.altered.append({"table": table, "column": column, **kwargs})


@pytest.fixture
def connection() -> Iterator[sa.Connection]:
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        connection.exec_driver_sql("ATTACH DATABASE ':memory:' AS agent_platform")
        connection.exec_driver_sql("CREATE TABLE agent_platform.audit_events (event_id TEXT)")
        yield connection
    engine.dispose()


def _migration(op: _Op, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("audit_event_id_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "op", op)
    return module


def test_the_downgrade_refuses_an_event_id_longer_than_64_characters(connection, monkeypatch):
    connection.exec_driver_sql("INSERT INTO agent_platform.audit_events VALUES (?)", (("a" * 65),))
    op = _Op(connection)

    with pytest.raises(RuntimeError, match="65 characters"):
        _migration(op, monkeypatch).downgrade()
    assert op.altered == []


@pytest.mark.parametrize("event_ids", [[], ["a" * 64]])
def test_the_downgrade_narrows_the_column_when_every_event_id_fits(
    connection, monkeypatch, event_ids
):
    for event_id in event_ids:
        connection.exec_driver_sql(
            "INSERT INTO agent_platform.audit_events VALUES (?)", (event_id,)
        )
    op = _Op(connection)

    _migration(op, monkeypatch).downgrade()

    assert [change["column"] for change in op.altered] == ["event_id"]
