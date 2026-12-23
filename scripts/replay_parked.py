"""Replay every parked run on an older build with this image's workflows, moving none of them.

Exits 0 when each one replays and UNREPLAYABLE_EXIT_CODE when some do not, printing one line per
run as `<workflow id> <pinned build> <first line of the replay error>`. A deploy runs this as a
one-shot task on the new image before it replaces any worker, so it exits UNREACHABLE_EXIT_CODE
rather than passing when it cannot reach Temporal or does not know its own build.
"""

from __future__ import annotations

import argparse
import asyncio

from services import temporal_client
from services.orchestration.worker_versioning import ReplayFailure, unreplayable_parked_runs

from scripts.config import get_settings, to_host_hostport

UNREPLAYABLE_EXIT_CODE = 3
UNREACHABLE_EXIT_CODE = 4
_PREFIX = "[replay-parked]"


async def _failures(settings, build: str) -> list[ReplayFailure]:
    client = await temporal_client.connect(to_host_hostport(settings.temporal_host), settings)
    return await unreplayable_parked_runs(client, settings, build)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--build-id", default="", help="This image's build, when its settings name another."
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    if not settings.worker_versioning_enabled:
        print(f"{_PREFIX} worker versioning is off, so no run is pinned to a build")
        return 0
    build = args.build_id or settings.agent_build_id
    if not build:
        print(f"{_PREFIX} this process has no build ID, so it cannot check a release")
        return UNREACHABLE_EXIT_CODE
    try:
        failures = asyncio.run(_failures(settings, build))
    except Exception as exc:  # noqa: BLE001  any failure to check refuses the release
        print(f"{_PREFIX} could not replay the parked runs: {exc}")
        return UNREACHABLE_EXIT_CODE
    if not failures:
        print(f"{_PREFIX} every parked run replays on build {build}")
        return 0
    print(f"{_PREFIX} {len(failures)} parked run(s) do not replay on build {build}:")
    for failure in failures:
        error = failure.error.strip().splitlines()[0] if failure.error.strip() else ""
        print(f"  {failure.workflow_id} {failure.pinned_build} {error}")
    return UNREPLAYABLE_EXIT_CODE


if __name__ == "__main__":
    temporal_client.exit_without_finalization(main())
