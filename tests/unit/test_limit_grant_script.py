"""The limit-grant operator command."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from scripts import limit_grant
from services.integration.slack.dispatcher import AlertOutcome
from services.orchestration.limit_grants import DENIED, GRANTED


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


def _operator_command(monkeypatch, outcome: AlertOutcome) -> tuple[list, list]:
    settings = SimpleNamespace(tenant="acme", temporal_host="temporal:7233")
    activated: list = []
    decisions: list = []

    class _Decisions:
        async def decide(self, decision):
            decisions.append(decision)
            return outcome

    async def connect(host, settings):
        return "client"

    monkeypatch.setattr("scripts.config.get_settings", lambda: settings)
    monkeypatch.setattr("scripts.config.to_host_hostport", lambda host: host)
    monkeypatch.setattr("scripts.tenant_bundle.activate_tenant_bundle", activated.append)
    monkeypatch.setattr("scripts.operator_identity.local_operator", lambda: "jdoe")
    monkeypatch.setattr("services.temporal_client.connect", connect)
    monkeypatch.setattr(
        "services.orchestration.alert_actions.build_limit_grant_decisions",
        lambda settings, client: _Decisions(),
    )
    return activated, decisions


@pytest.mark.parametrize(("flag", "state"), [("--approve", GRANTED), ("--deny", DENIED)])
def test_a_decision_runs_as_the_operator_under_the_tenant_bundle(monkeypatch, capsys, flag, state):
    outcome = AlertOutcome(reply="Decided.", applied=True)
    activated, decisions = _operator_command(monkeypatch, outcome)

    assert limit_grant.main([flag, "--request-id", "req-1"]) == 0

    [decision] = decisions
    assert (decision.tenant, decision.request_id, decision.state) == ("acme", "req-1", state)
    assert (decision.actor, decision.actor_type, decision.basis) == ("jdoe", "operator", "command")
    assert len(activated) == 1
    assert capsys.readouterr().out == "[limit-grant] Decided.\n"


def test_a_decision_on_no_pending_request_exits_nonzero(monkeypatch, capsys):
    _operator_command(monkeypatch, AlertOutcome())

    assert limit_grant.main(["--deny", "--request-id", "missing"]) == 1
    assert "names no pending limit increase" in capsys.readouterr().out
