"""The limit-grant operator command's request checks, which run before any store is read."""

from __future__ import annotations

from types import SimpleNamespace

from scripts import limit_grant


async def test_a_run_limit_request_without_the_runs_usage_is_refused(capsys, monkeypatch):
    monkeypatch.setattr("services.orchestration.limit_grants.PostgresLimitGrants", lambda: object())

    code = await limit_grant._request(
        SimpleNamespace(tenant="acme"),
        limit_name="IMPLEMENTATION_MAX_COST_USD",
        amount=1.0,
        execution_id="intake-1",
        usage=None,
    )

    assert code == 1
    assert "pass the run's usage with --usage" in capsys.readouterr().out
