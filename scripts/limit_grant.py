"""Request a limit increase, as the Slack Request increase select does.

Runs in the tenant's activity worker, or on the host with the tenant's settings file. A request
is checked against the same band as Request increase and recorded for the administrators the same
way, with the operator as the requester. Approving or denying a request is a platform decision,
which inv limit-grant --approve and --deny start in the management plane.
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

from services.operator_remedy import OPERATOR_ACTOR_TYPE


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
    from services.orchestration.limit_grants import LimitIncreaseRequest, request_limit_increase
    from services.orchestration.temporal_activities.persistence import record_audit_event

    from scripts.operator_identity import local_operator

    try:
        outcome = await request_limit_increase(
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
    except ValueError as exc:
        print(f"[limit-grant] {exc}")
        return 1
    suffix = f" Request ID {outcome.request_id}." if outcome.request_id else ""
    print(f"[limit-grant] {outcome.reply or 'Requested.'}{suffix}")
    return 0 if outcome.accepted else 1


def main(argv: list[str] | None = None) -> int:
    from scripts.config import get_settings
    from scripts.tenant_bundle import activate_tenant_bundle

    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--request", action="store_true", required=True, help="Request more.")
    parser.add_argument("--limit", required=True, help="The limit to raise.")
    parser.add_argument("--amount", type=float, default=0.0, help="How much more of the limit.")
    parser.add_argument("--execution-id", default="", help="The run a run limit raises.")
    parser.add_argument("--usage", type=float, default=None, help="The run's usage of the limit.")
    args = parser.parse_args(argv)
    settings = get_settings()
    activate_tenant_bundle(settings)
    return asyncio.run(
        _request(
            settings,
            limit_name=args.limit,
            amount=args.amount,
            execution_id=args.execution_id,
            usage=args.usage,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
