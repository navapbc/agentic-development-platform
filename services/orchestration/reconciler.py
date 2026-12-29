"""Reconciler that finds parked workflows and resumes the ones a newer build can retry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from services.orchestration.suspension import ResumeOn, is_newer_build
from services.orchestration.suspension_store import SuspensionRecord, SuspensionStore


@dataclass(frozen=True)
class ResumePlan:
    workflow_id: str
    trigger: ResumeOn
    tenant: str = ""


def plan_build_resumes(
    records: list[SuspensionRecord], *, current_build_id: str
) -> list[ResumePlan]:
    plans: list[ResumePlan] = []
    for record in records:
        if record.resume_on != ResumeOn.NEWER_BUILD.value:
            continue
        if is_newer_build(current_build_id, record.parked_build_id):
            plans.append(
                ResumePlan(
                    workflow_id=record.workflow_id,
                    trigger=ResumeOn.NEWER_BUILD,
                    tenant=record.tenant,
                )
            )
    return plans


async def reconcile(
    store: SuspensionStore,
    send_resume: Callable[[ResumePlan], Awaitable[None]],
    *,
    current_build_id: str,
    tenant: str = "",
) -> list[ResumePlan]:
    """Resume each parked run a newer build can retry, only the runs of ``tenant`` when given."""
    records = await store.list_open()
    if tenant:
        records = [record for record in records if record.tenant == tenant]
    plans = plan_build_resumes(records, current_build_id=current_build_id)
    for plan in plans:
        await send_resume(plan)
    return plans
