"""Pause or resume a tenant's jobs, as Park all jobs and Resume jobs do on the tenant's alert.

Runs in the tenant's activity worker, or on the host with the tenant's settings file. A pause
makes intake defer every ticket while running runs finish, and a resume clears it and starts
the tenant's intake schedule. Each writes the audit event the Slack buttons write, with the
operator as the actor.
"""

from __future__ import annotations

import argparse
import asyncio

from services.operator_remedy import OPERATOR_ACTOR_TYPE


async def _run(*, pause: bool, actor: str) -> int:
    from services import temporal_client
    from services.orchestration.alert_actions import build_tenant_jobs
    from services.orchestration.tenant_jobs import JobsOperator

    from scripts.config import get_settings, to_host_hostport
    from scripts.tenant_bundle import activate_tenant_bundle

    settings = get_settings()
    activate_tenant_bundle(settings)
    client = await temporal_client.connect(to_host_hostport(settings.temporal_host), settings)
    jobs = build_tenant_jobs(settings, client)
    operator = JobsOperator(actor, OPERATOR_ACTOR_TYPE, "command")
    outcome = await (jobs.pause_jobs(operator) if pause else jobs.resume_jobs(operator))
    print(f"[tenant-jobs] {outcome.reply}")
    return 0 if outcome.applied else 1


def main(argv: list[str] | None = None) -> int:
    from scripts.operator_identity import local_operator

    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--pause", action="store_true", help="Park all of the tenant's jobs.")
    action.add_argument("--resume", action="store_true", help="Resume the tenant's jobs.")
    args = parser.parse_args(argv)
    return asyncio.run(_run(pause=args.pause, actor=local_operator()))


if __name__ == "__main__":
    raise SystemExit(main())
