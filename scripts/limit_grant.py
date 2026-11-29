"""Request a limit increase, or approve or deny one, as the Slack limit buttons do.

Runs in the tenant's activity worker, or on the host with the tenant's settings file. A request
is checked against the same band as Request increase and reaches the administrators the same
way. Approve and deny take the request ID the administrators' alert names, edit that alert,
and resume the runs a grant releases. Each writes the audit event the buttons write, with the
operator as the actor.
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

OPERATOR_ACTOR_TYPE = "operator"


async def _request(
    settings: Any, *, limit_name: str, amount: float, execution_id: str, usage: float | None
) -> int:
    from services.orchestration.limit_grants import PERIOD_SCOPE, PostgresLimitGrants, limit_scope
    from services.orchestration.tenant_jobs import read_period_budget

    store = PostgresLimitGrants()
    period = None
    if limit_scope(limit_name) == PERIOD_SCOPE:
        budget = await read_period_budget(settings, grants=store)
        if budget is None or budget.period is None:
            print(f"[limit-grant] the tenant has no {limit_name} period to raise")
            return 1
        period = budget.period
        usage = budget.spend if usage is None else usage
    elif usage is None:
        print(f"[limit-grant] {limit_name} is a run limit, so pass the run's usage with --usage")
        return 1
    try:
        outcome = await _request_increase(
            settings, store, limit_name, amount, execution_id, usage, period
        )
    except ValueError as exc:
        print(f"[limit-grant] {exc}")
        return 1
    suffix = f" Request ID {outcome.request_id}." if outcome.request_id else ""
    print(f"[limit-grant] {outcome.reply or 'Requested.'}{suffix}")
    return 0 if outcome.accepted else 1


async def _request_increase(settings, store, limit_name, amount, execution_id, usage, period):
    from services.orchestration.limit_grants import LimitIncreaseRequest, request_limit_increase
    from services.orchestration.temporal_activities.persistence import record_audit_event

    from scripts.operator_identity import local_operator

    return await request_limit_increase(
        LimitIncreaseRequest(
            tenant=settings.tenant.strip(),
            limit_name=limit_name,
            amount=amount,
            requester=local_operator(),
            usage=usage,
            execution_id=execution_id,
            period=period,
            requester_type=OPERATOR_ACTOR_TYPE,
        ),
        settings=settings,
        store=store,
        audit=record_audit_event,
    )


async def _decide(settings: Any, *, request_id: str, approve: bool) -> int:
    from services import temporal_client
    from services.orchestration.alert_actions import build_limit_grant_decisions
    from services.orchestration.limit_grants import DENIED, GRANTED, GrantDecision

    from scripts.config import to_host_hostport
    from scripts.operator_identity import local_operator

    client = await temporal_client.connect(to_host_hostport(settings.temporal_host), settings)
    outcome = await build_limit_grant_decisions(settings, client).decide(
        GrantDecision(
            tenant=settings.tenant.strip(),
            request_id=request_id,
            state=GRANTED if approve else DENIED,
            actor=local_operator(),
            actor_type=OPERATOR_ACTOR_TYPE,
            basis="command",
        )
    )
    reply = outcome.reply or ("The request names no pending limit increase of this tenant.")
    print(f"[limit-grant] {reply}")
    return 0 if outcome.applied else 1


def main(argv: list[str] | None = None) -> int:
    from scripts.config import get_settings

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--request", action="store_true", help="Request a limit increase.")
    action.add_argument("--approve", action="store_true", help="Approve a pending request.")
    action.add_argument("--deny", action="store_true", help="Deny a pending request.")
    parser.add_argument("--limit", default="", help="The limit to raise, for --request.")
    parser.add_argument("--amount", type=float, default=0.0, help="How much more, for --request.")
    parser.add_argument("--execution-id", default="", help="The run a run limit raises.")
    parser.add_argument("--usage", type=float, default=None, help="The run's usage of the limit.")
    parser.add_argument("--request-id", default="", help="The request, for --approve or --deny.")
    args = parser.parse_args(argv)
    settings = get_settings()
    if args.request:
        if not args.limit:
            parser.error("--request needs --limit and --amount")
        return asyncio.run(
            _request(
                settings,
                limit_name=args.limit,
                amount=args.amount,
                execution_id=args.execution_id,
                usage=args.usage,
            )
        )
    if not args.request_id:
        parser.error("--approve and --deny need --request-id")
    return asyncio.run(_decide(settings, request_id=args.request_id, approve=args.approve))


if __name__ == "__main__":
    raise SystemExit(main())
