"""Hold intake while a tenant's parked runs reach MAX_PARKED_RUNS, alerting once per episode.

A run parked for a person holds no run slot, so without this cap a tenant could accumulate open
workflows without bound. An episode opens when the parked runs reach the cap and closes when they
drop below it. The side-effect ledger keys the alert on the episode, so each episode alerts the
tenant's channel once across every worker and intake pass.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import structlog

from services.coordination.idempotency import SideEffectLedger, SideEffectRef

AWAITING_HUMAN = "AWAITING_HUMAN"
PARKED_RUN_CAP = "parked_run_cap"
PARKED_CAP_ALERT_TITLE = "Parked runs reached MAX_PARKED_RUNS"
PARKED_CAP_NEXT_STEP = (
    "Decide the parked runs in their threads, or abandon the ones nobody will decide with "
    "inv restart, and intake admits new tickets once fewer runs are parked than the cap."
)

log = structlog.get_logger("parked_cap")


@dataclass(frozen=True)
class ParkedRun:
    execution_id: str
    task_id: str
    workflow_id: str
    since: datetime | None = None


class ParkedRuns(Protocol):
    async def list_parked_runs(self) -> list[ParkedRun]: ...


class CapEpisodes(Protocol):
    async def open(self, tenant: str) -> str: ...

    async def close(self, tenant: str) -> None: ...


def parked_cap_reason(count: int, cap: int) -> str:
    return f"{PARKED_RUN_CAP}: {count} parked runs reach MAX_PARKED_RUNS {cap}"


def parked_cap_alert_ref(tenant: str, episode: str) -> SideEffectRef:
    return SideEffectRef(
        task_id=f"parked-cap@{tenant}",
        execution_id="",
        operation="parked_cap_alert",
        target=episode,
    )


class ParkedRunCap:
    """Decide whether the tenant's parked runs hold intake, opening and closing its episode."""

    def __init__(
        self,
        *,
        tenant: str,
        cap: int,
        runs: ParkedRuns,
        episodes: CapEpisodes,
        ledger: SideEffectLedger,
        alert: Callable[[Sequence[ParkedRun], int], Awaitable[dict[str, Any]]],
    ) -> None:
        self._tenant = tenant
        self._cap = cap
        self._runs = runs
        self._episodes = episodes
        self._ledger = ledger
        self._alert = alert
        self._reason: str | None = None

    async def admit(self) -> str:
        """Return why intake defers every ticket this pass, or an empty string to admit them."""
        if self._reason is None:
            self._reason = await self._check()
        return self._reason

    async def _check(self) -> str:
        parked = await self._runs.list_parked_runs()
        if len(parked) < self._cap:
            await self._episodes.close(self._tenant)
            return ""
        episode = await self._episodes.open(self._tenant)
        try:
            await self._ledger.run_once(
                parked_cap_alert_ref(self._tenant, episode),
                lambda: self._alert(parked, self._cap),
            )
        except Exception:  # noqa: BLE001
            log.warning("parked_cap_alert_failed", tenant=self._tenant, exc_info=True)
        return parked_cap_reason(len(parked), self._cap)


class PostgresCapEpisodes:
    """One row per tenant whose parked runs reach the cap, naming the open episode."""

    def __init__(self) -> None:
        self._engine: Any = None

    def _get_engine(self) -> Any:
        if self._engine is None:
            from database.engine import shared_platform_engine

            self._engine = shared_platform_engine()
        return self._engine

    async def open(self, tenant: str) -> str:
        from database.models.schema import parked_run_caps as table
        from sqlalchemy.dialects.postgresql import insert

        stmt = (
            insert(table)
            .values(tenant=tenant, episode=uuid.uuid4().hex)
            .on_conflict_do_update(index_elements=[table.c.tenant], set_={"tenant": tenant})
            .returning(table.c.episode)
        )
        async with self._get_engine().begin() as conn:
            return str((await conn.execute(stmt)).scalar_one())

    async def close(self, tenant: str) -> None:
        from database.models.schema import parked_run_caps as table
        from sqlalchemy import delete

        async with self._get_engine().begin() as conn:
            await conn.execute(delete(table).where(table.c.tenant == tenant))


def park_link(post: Any, host: str) -> str:
    """Return the Slack link of a park post, the archive URL of its channel and timestamp."""
    if post is None or not post.channel or not post.ts:
        return ""
    return f"https://{host}/archives/{post.channel}/p{post.ts.replace('.', '')}"


def parked_cap_message(
    tenant: str, parked: Sequence[ParkedRun], cap: int, links: dict[str, str]
) -> Any:
    from services.integration.slack.messages import labeled_blocks
    from services.orchestration.notifications import AlertMessage

    runs = "\n".join(
        " ".join(
            part
            for part in (
                run.task_id,
                f"parked since {run.since:%Y-%m-%d %H:%M} UTC" if run.since else "",
                links.get(run.execution_id, ""),
            )
            if part
        )
        for run in parked
    )
    lines = [
        ("Tenant", tenant),
        ("Parked runs", f"{len(parked)} of MAX_PARKED_RUNS {cap}"),
        ("Effect", "Intake defers every ticket while this many runs wait for a person."),
        ("Parked", runs),
        ("Next step", PARKED_CAP_NEXT_STEP),
    ]
    body = "\n".join(f"{label}: {value}" for label, value in lines if value)
    return AlertMessage(
        subject=f"[ADP] {PARKED_CAP_ALERT_TITLE} for {tenant}",
        body=body,
        issue_key="",
        slack_text=f"{PARKED_CAP_ALERT_TITLE} for {tenant}",
        slack_blocks=labeled_blocks(PARKED_CAP_ALERT_TITLE, lines, []),
    )


async def send_parked_cap_alert(
    settings: Any, parked: Sequence[ParkedRun], cap: int, *, posts: Any
) -> dict[str, Any]:
    """Deliver the cap's alert, linking each parked run to its park post when one was recorded."""
    from services.orchestration.notifications import deliver_alert, tenant_slack

    slack = tenant_slack(settings)
    host = slack.api_host if slack is not None else ""
    links = {}
    if host:
        for run in parked:
            link = park_link(await posts.park_post(run.execution_id), host)
            if link:
                links[run.execution_id] = link
    message = parked_cap_message(settings.tenant.strip(), parked, cap, links)
    channels = await asyncio.to_thread(deliver_alert, message, settings)
    return {"channels": list(channels), "parked": [run.execution_id for run in parked]}


def build_parked_cap(settings: Any, ledger: SideEffectLedger) -> ParkedRunCap | None:
    """Return the parked run cap of the worker's tenant, or None without a tenant or a cap."""
    tenant = settings.tenant.strip()
    if not tenant or settings.max_parked_runs <= 0:
        return None
    from services.orchestration.intake_runtime import PostgresExecutionSeeder
    from services.orchestration.release_sweep import PostgresSweepStore

    posts = PostgresSweepStore(tenant)

    async def _alert(parked: Sequence[ParkedRun], cap: int) -> dict[str, Any]:
        return await send_parked_cap_alert(settings, parked, cap, posts=posts)

    return ParkedRunCap(
        tenant=tenant,
        cap=settings.max_parked_runs,
        runs=PostgresExecutionSeeder(),
        episodes=PostgresCapEpisodes(),
        ledger=ledger,
        alert=_alert,
    )
