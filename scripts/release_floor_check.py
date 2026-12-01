"""Print this image's release floor, and refuse a build below it or a floor above another.

Prints `[release-floor] floor <minimum build>`, or `floor none` when the file declares none. With
--build, exits BELOW_OWN_FLOOR_EXIT when that build is below this image's floor, so a deploy
refuses a build that carries the floor it is below. With --not-above, exits LOWER_FLOOR_EXIT when
this image's floor is higher than the given floor, so a deploy can refuse a release whose floor
is lower than the build it replaces. An image older than this check exits 1 with no such module,
which a deploy reads as an image with no floor.
"""

from __future__ import annotations

import argparse

from services.orchestration.release_floor import load_release_floor
from services.orchestration.suspension import is_newer_build

BELOW_OWN_FLOOR_EXIT = 3
LOWER_FLOOR_EXIT = 4
NO_FLOOR = "none"
_PREFIX = "[release-floor]"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", default="", help="Refuse this build when it is below the floor.")
    parser.add_argument(
        "--not-above", default="", help=f"Refuse when this floor is higher, or {NO_FLOOR}."
    )
    args = parser.parse_args(argv)
    floor = load_release_floor()
    print(f"{_PREFIX} floor {floor.minimum_build or NO_FLOOR}")
    if args.build and floor.below(args.build):
        entry = floor.entry_below(args.build)
        print(
            f"{_PREFIX} build {args.build} is below its own floor: {entry.reason if entry else ''}"
        )
        return BELOW_OWN_FLOOR_EXIT
    other = "" if args.not_above in ("", NO_FLOOR) else args.not_above
    if (
        args.not_above
        and floor.minimum_build
        and (not other or is_newer_build(floor.minimum_build, other))
    ):
        print(f"{_PREFIX} floor {floor.minimum_build} is higher than {args.not_above}")
        return LOWER_FLOOR_EXIT
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
