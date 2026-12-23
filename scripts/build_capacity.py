"""Decide how many image builds may run at once from the memory and disk of the Docker host.

The Docker host is the Docker Desktop VM on a workstation and the runner on CI. `Probe` reads its
`/proc/meminfo`, its memory pressure stall figures, and the free space of its image store through
one long-running container, so each reading costs a `docker exec`. The container lives only while
the process that opened it touches its heartbeat file, so a publish that is killed leaves no
container behind for longer than `PROBE_IDLE_SECONDS`. `Gate` starts a build only when
the host keeps a margin of memory and disk after the build's expected use, and never while tasks
stall on memory unless no other build runs. Free swap is no measure of pressure, because the Docker
Desktop VM keeps its swap nearly full of idle pages while memory is free. A build's expected use is
the peak it reached on an earlier run with the same Dockerfile, which `~/.adp/build-profile.json`
records with the Dockerfile's digest, or a quarter of the host's memory for a build never measured
with that Dockerfile. `PUBLISH_BUILD_JOBS` caps the builds at once, `auto` by default, which is half
the host's CPUs.

The builds `EXCLUSIVE` names take most of the memory an 8 GiB Docker host leaves a build. One never
measured with its Dockerfile runs alone. `BUILD_MODE_MEMORY_MIB` declares the memory an image
component needs in build mode, which no 8 GiB Docker host has. A build needs the larger of that
requirement, when the component's `<NAME>_IMAGE_MODE` pin is `build`, and its recorded peak, and a
build that needs more than the host's free memory is refused, never started. The refusal is a
framed block that names the requirement and its source, the host's memory, and the options, and
for a component in build mode it lists the findings of the pinned release that the build would fix,
as `scripts.build_mode_findings` compares them.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from services import process

from scripts.docker_api import Completed, Docker, DockerError

AUTO = "auto"
PROFILE = Path.home() / ".adp" / "build-profile.json"
UNMEASURED_SHARE = 0.25
MEMORY_MARGIN_SHARE = 0.10
DISK_MARGIN_SHARE = 0.10
PRESSURE_LIMIT_PERCENT = 10.0
SAMPLE_SECONDS = 5.0
BUILD_CACHE_LIMIT = "20GB"
PROBE_IDLE_SECONDS = 120
HEARTBEAT_SECONDS = 30.0
_HEARTBEAT_DIR = "/run/capacity-probe"
_HEARTBEAT = f"{_HEARTBEAT_DIR}/alive"
_HEARTBEAT_MOUNT = {_HEARTBEAT_DIR: "mode=0700,uid=65534,gid=65534,size=64k"}
_KEEPALIVE = (
    f"touch {_HEARTBEAT}; "
    f"while [ $(( $(date +%s) - $(stat -c %Y {_HEARTBEAT}) )) -lt {PROBE_IDLE_SECONDS} ]; "
    "do sleep 5; done"
)
_READ = "cat /proc/meminfo; cat /proc/pressure/memory 2>/dev/null; df -Pk /"
# The Langfuse web build reaches about 12 GiB, from Turbopack's native memory and the TypeScript 7
# type check, which no build environment setting of Next.js 16.4 bounds. The worker build peaks at
# about 4.7 GiB.
EXCLUSIVE = frozenset({"langfuse-web", "langfuse-worker"})
BUILD_MODE = "build"
# Capped builds on 2026-12-17 failed at 7,680 MiB and passed at 13,312 MiB, peaking at 11,929 MiB.
BUILD_MODE_MEMORY_MIB = {"langfuse-web": 13312}
DECLARED = "declared"
RECORDED = "recorded"
_SOURCES = {
    DECLARED: "the declared measurement of its build mode",
    RECORDED: "the peak recorded with this Dockerfile in ~/.adp/build-profile.json",
}
_RULE = "=" * 78
VERSIONS = "docker/al2023/versions.env"


@dataclass(frozen=True)
class Capacity:
    """The Docker host's memory and image store, in MiB.

    `memory_pressure` is the percentage of the last ten seconds in which a task stalled on memory.
    """

    memory_total: int
    memory_available: int
    disk_size: int
    disk_free: int
    cpus: int = 1
    memory_pressure: float = 0.0

    @property
    def under_pressure(self) -> bool:
        return self.memory_pressure >= PRESSURE_LIMIT_PERCENT


def parse(text: str, cpus: int = 1) -> Capacity:
    """Return the capacity `/proc/meminfo`, `/proc/pressure/memory`, and `df -Pk /` describe."""
    memory = {}
    pressure = 0.0
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if value.strip().endswith("kB"):
            memory[key] = int(value.split()[0]) // 1024
        elif line.startswith("some avg10="):
            pressure = float(line.split()[1].removeprefix("avg10="))
    disk = next((line.split() for line in text.splitlines() if line.rstrip().endswith(" /")), None)
    if "MemTotal" not in memory or disk is None:
        raise ValueError(f"no memory or root filesystem figures in {text!r}")
    return Capacity(
        memory_total=memory["MemTotal"],
        memory_available=memory["MemAvailable"],
        disk_size=int(disk[1]) // 1024,
        disk_free=int(disk[3]) // 1024,
        cpus=cpus,
        memory_pressure=pressure,
    )


def _cpus(docker: Docker) -> int:
    return int(docker.info().get("NCPU") or 1)


def _output(completed: Completed, action: str) -> str:
    if completed.exit_code != 0:
        raise DockerError(
            f"{action} exited {completed.exit_code}: {completed.stderr.strip()[-400:]}"
        )
    return completed.stdout


def current(image: str) -> Capacity:
    """Return the Docker host's capacity now, from a throwaway container of `image`."""
    with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
        output = _output(
            docker.run(image, ["-c", _READ], entrypoint=["sh"]), "the capacity container"
        )
        return parse(output, _cpus(docker))


def margin(capacity: Capacity) -> int:
    """Return the memory, in MiB, the host keeps free of every build."""
    return int(capacity.memory_total * MEMORY_MARGIN_SHARE)


def dockerfile_digest(dockerfile: str) -> str:
    """Return the digest that ties a recorded peak to the Dockerfile text it was measured with."""
    return hashlib.sha256(dockerfile.encode("utf-8")).hexdigest()[:12]


def _measured(entry: dict | None, dockerfile: str) -> dict:
    """Return the recorded peaks of a profile entry when they were measured with `dockerfile`."""
    entry = entry or {}
    return entry if entry.get("dockerfile", "") == dockerfile else {}


def recorded_peak(name: str, profile: Path | None = None, dockerfile: str = "") -> int | None:
    """Return the highest memory, in MiB, the build of `name` has reached with `dockerfile`."""
    try:
        peaks = json.loads((profile or PROFILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    memory = _measured(peaks.get(name), dockerfile).get("memory_mib")
    return None if memory is None else int(memory)


class CapacityError(RuntimeError):
    """A build needs more memory than the host can give it."""


@dataclass(frozen=True)
class Requirement:
    """The memory, in MiB, the build of `name` in image `mode` needs, and its source."""

    name: str
    memory_mib: int
    source: str
    mode: str = ""

    @property
    def compares_modes(self) -> bool:
        """Return whether a refusal lists the release findings that the build would fix."""
        return self.mode == BUILD_MODE and self.name in BUILD_MODE_MEMORY_MIB


def requirement(name: str, mode: str = "", peak: int | None = None) -> Requirement | None:
    """Return the larger of the declared build-mode requirement of `name` and its recorded peak."""
    declared = BUILD_MODE_MEMORY_MIB.get(name) if mode == BUILD_MODE else None
    if declared is not None and (peak is None or declared >= peak):
        return Requirement(name, declared, DECLARED, mode)
    if peak is not None:
        return Requirement(name, peak, RECORDED, mode)
    return None


def _gib(mib: int) -> str:
    return f"{mib} MiB ({mib / 1024:.1f} GiB)"


def _mode_findings(name: str, arch: str) -> list[str]:
    from scripts import build_mode_findings

    return build_mode_findings.section(name, arch)


def refusal(required: Requirement, capacity: Capacity, arch: str = "") -> str:
    """Return the framed block that refuses the build `required` describes on this host."""
    from scripts.publish_platform_images import mode_pin

    name = required.name
    pin = mode_pin(name)
    never = required.memory_mib > capacity.memory_total
    lines = [
        _RULE,
        "BUILD REFUSED",
        _RULE,
        f"Component:    {name}",
        *([f"Image mode:   {required.mode}, from {pin} in {VERSIONS}"] if required.mode else []),
        f"Required:     {_gib(required.memory_mib)}, {_SOURCES[required.source]}",
        f"Docker host:  {capacity.memory_total} MiB total, {capacity.memory_available} MiB free",
        "",
    ]
    if never:
        lines.append(
            f"The Docker host has {capacity.memory_total} MiB of memory in total, so it can never "
            f"provide {required.memory_mib} MiB. Stopping the local stack does not help."
        )
    else:
        lines.append(
            f"Only the free memory is short. The Docker host has {capacity.memory_total} MiB in "
            "total, and stopping the local stack with inv local-down frees memory."
        )
    options = [] if never else ["Stop the local stack with inv local-down, then build again."]
    if required.compares_modes:
        options.append(
            f"Set {pin}=release in {VERSIONS} and run "
            "uv run python -m scripts.base_versions --update."
        )
    options.append(
        f"Build on a host with at least {_gib(required.memory_mib)} of Docker memory and publish "
        "the image with inv publish-platform-images, so this host pulls it."
    )
    lines += ["", "Options:", *(f"  {n}. {option}" for n, option in enumerate(options, 1))]
    if required.compares_modes:
        lines += ["", *_mode_findings(name, arch)]
    return "\n".join([*lines, _RULE])


def refuse_unfit(required: Requirement, capacity: Capacity, arch: str = "") -> None:
    """Refuse the build `required` describes when it needs more than the host's free memory.

    The publish, the local builds, and the gate all refuse through here. A refusal of a component
    in build mode runs the comparison of its release and build findings for `arch`, which takes
    minutes.
    """
    if required.memory_mib > capacity.memory_available:
        raise CapacityError(refusal(required, capacity, arch))


def refuse_unless_fits(
    name: str, image: Callable[[], str], dockerfile: str = "", mode: str = "", arch: str = ""
) -> None:
    """Refuse a build of `name` that needs more memory than the host has free.

    The build needs the declared requirement of a component whose `mode` is `build`, or the peak
    recorded for an exclusive build with the Dockerfile of the `dockerfile` digest, whichever is
    larger. `image` returns the image a throwaway container reads the host's memory from, and is
    called only for a build that has a requirement.
    """
    peak = recorded_peak(name, dockerfile=dockerfile) if name in EXCLUSIVE else None
    required = requirement(name, mode, peak)
    if required is not None:
        refuse_unfit(required, current(image()), arch)


@contextmanager
def probe(image: str) -> Iterator[Callable[[], Capacity]]:
    """Yield a reader of the Docker host's capacity, through a container of `image`."""
    with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
        cpus = _cpus(docker)
        if docker.image(image) is None:
            docker.pull(image)
        container = docker.create(
            image,
            ["-c", _KEEPALIVE],
            entrypoint=["sh"],
            user="65534:65534",
            tmpfs=_HEARTBEAT_MOUNT,
            auto_remove=True,
        )
        stop = threading.Event()

        def heartbeat() -> None:
            while not stop.wait(HEARTBEAT_SECONDS):
                with suppress(DockerError):
                    docker.exec(container, ["touch", _HEARTBEAT])

        def read() -> Capacity:
            return parse(
                _output(docker.exec(container, ["sh", "-c", _READ]), "the capacity reading"),
                cpus,
            )

        beating = threading.Thread(target=heartbeat, daemon=True)
        try:
            docker.start(container)
            beating.start()
            yield read
        finally:
            stop.set()
            if beating.is_alive():
                beating.join()
            with suppress(DockerError):
                docker.remove_container(container)


def bound_build_cache(log: str) -> None:
    """Prune the build cache, least recently used first, down to BUILD_CACHE_LIMIT."""
    with Docker(timeout=process.LONG_COMMAND_TIMEOUT_SECONDS) as docker:
        reclaimed = int(
            docker.prune_build_cache(max_used_space=BUILD_CACHE_LIMIT).get("SpaceReclaimed") or 0
        )
    print(
        f"{log} pruned the build cache to {BUILD_CACHE_LIMIT}, reclaiming {reclaimed // 2**20} MiB"
    )


def job_limit(setting: str, capacity: Capacity) -> int:
    """Return the most builds at once that PUBLISH_BUILD_JOBS allows on this host."""
    if setting.strip().lower() in ("", AUTO):
        return max(1, capacity.cpus // 2)
    return max(1, int(setting))


class Gate:
    """Admit each build when the host keeps its memory and disk margins, and record its peaks.

    Builds start in the order they ask. A running build holds a reservation of the memory and
    disk it is expected to use, and only the part it has not yet consumed counts against a new
    build.
    """

    def __init__(
        self,
        read: Callable[[], Capacity],
        limit: int,
        profile: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        arch: str = "",
    ) -> None:
        self.read = read
        self.arch = arch
        self.limit = limit
        self.profile = profile or PROFILE
        self.sleep = sleep
        self._lock = threading.Lock()
        self._running: dict[str, tuple[int, int]] = {}
        self._lowest: dict[str, tuple[int, int]] = {}
        self._reserved: dict[str, tuple[int, int]] = {}
        self._dockerfiles: dict[str, str] = {}
        self._queue: list[str] = []
        self._peaks: dict[str, dict[str, int | str]] = self._load()

    def _load(self) -> dict[str, dict[str, int | str]]:
        try:
            return json.loads(self.profile.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return {}

    def _recorded(self, name: str) -> dict:
        return _measured(self._peaks.get(name), self._dockerfiles.get(name, ""))

    def expected(self, name: str, capacity: Capacity) -> tuple[int, int]:
        """Return the memory and disk, in MiB, the build of `name` is expected to use.

        An unmeasured exclusive build is expected to use the whole host above the margin, so it
        runs alone until its first build records a peak.
        """
        recorded = self._recorded(name)
        unmeasured = int(capacity.memory_total * UNMEASURED_SHARE)
        if name in EXCLUSIVE:
            unmeasured = capacity.memory_total - margin(capacity)
        return int(recorded.get("memory_mib", unmeasured)), int(recorded.get("disk_mib", 0))

    def _outstanding(self, capacity: Capacity, excluding: str = "") -> tuple[int, int]:
        """Return the memory and disk the running builds have reserved and not yet consumed."""
        memory = disk = 0
        for name, (start_memory, start_disk) in self._running.items():
            if name == excluding:
                continue
            low_memory, low_disk = self._lowest[name]
            reserved_memory, reserved_disk = self._reserved[name]
            consumed_memory = start_memory - min(low_memory, capacity.memory_available)
            consumed_disk = start_disk - min(low_disk, capacity.disk_free)
            memory += max(0, reserved_memory - consumed_memory)
            disk += max(0, reserved_disk - consumed_disk)
        return memory, disk

    def admits(self, name: str, capacity: Capacity) -> bool:
        """Return whether the build of `name` may start beside the running builds."""
        if not self._running:
            return True
        if len(self._running) >= self.limit or capacity.under_pressure:
            return False
        memory, disk = self.expected(name, capacity)
        held_memory, held_disk = self._outstanding(capacity)
        memory_left = capacity.memory_available - held_memory - memory
        disk_left = capacity.disk_free - held_disk - disk
        return (
            memory_left >= capacity.memory_total * MEMORY_MARGIN_SHARE
            and disk_left >= capacity.disk_size * DISK_MARGIN_SHARE
        )

    def acquire(self, name: str, dockerfile: str = "", mode: str = "") -> None:
        """Wait until the build of `name` is the oldest waiting and may start, then run it.

        `dockerfile` is the digest of the Dockerfile the build runs, which selects the recorded
        peaks that apply to it, and `mode` the image mode of a third-party component. A build
        whose requirement exceeds the host's total memory is refused at once, and one whose
        requirement exceeds the free memory when it would run alone is refused then.
        """
        with self._lock:
            self._queue.append(name)
            self._dockerfiles[name] = dockerfile
        try:
            while True:
                capacity = self.read()
                with self._lock:
                    unfit = self._unfit(name, mode, capacity)
                    if unfit is None and self._queue[0] == name and self.admits(name, capacity):
                        self._queue.pop(0)
                        start = (capacity.memory_available, capacity.disk_free)
                        self._running[name] = start
                        self._lowest[name] = start
                        self._reserved[name] = self.expected(name, capacity)
                        return
                if unfit is not None:
                    refuse_unfit(unfit, capacity, self.arch)
                self.sleep(SAMPLE_SECONDS)
        except BaseException:
            with self._lock:
                if name in self._queue:
                    self._queue.remove(name)
                    self._dockerfiles.pop(name, None)
            raise

    def _unfit(self, name: str, mode: str, capacity: Capacity) -> Requirement | None:
        """Return the requirement of `name` when the host cannot meet it, or None."""
        peak = self._recorded(name).get("memory_mib")
        required = requirement(name, mode, None if peak is None else int(peak))
        if required is None or required.memory_mib <= capacity.memory_available:
            return None
        alone = self._queue[0] == name and not self._running
        return required if alone or required.memory_mib > capacity.memory_total else None

    @contextmanager
    def building(self, name: str, dockerfile: str = "", mode: str = "") -> Iterator[None]:
        """Run the block as the build of `name` with the Dockerfile of that digest once admitted."""
        self.acquire(name, dockerfile, mode)
        try:
            yield
        finally:
            self.release(name)

    def sample(self) -> None:
        """Lower the recorded minimum memory and disk of every running build."""
        capacity = self.read()
        with self._lock:
            for name, (memory, disk) in self._lowest.items():
                self._lowest[name] = (
                    min(memory, capacity.memory_available),
                    min(disk, capacity.disk_free),
                )

    def release(self, name: str) -> None:
        """Count the build of `name` as finished and keep the larger of its recorded and new peaks.

        A build the cache or an existing tag satisfies reaches almost no peak, so a new peak never
        lowers one recorded with the same Dockerfile. A peak recorded with another Dockerfile is
        replaced.
        """
        with self._lock:
            start_memory, start_disk = self._running.pop(name)
            low_memory, low_disk = self._lowest.pop(name)
            self._reserved.pop(name)
            recorded = self._recorded(name)
            dockerfile = self._dockerfiles.pop(name, "")
            peaks: dict[str, int | str] = {
                "memory_mib": max(start_memory - low_memory, int(recorded.get("memory_mib", 0))),
                "disk_mib": max(start_disk - low_disk, int(recorded.get("disk_mib", 0))),
            }
            if dockerfile:
                peaks["dockerfile"] = dockerfile
            self._peaks[name] = peaks
            self.profile.parent.mkdir(parents=True, exist_ok=True)
            self.profile.write_text(json.dumps(self._peaks, indent=2, sort_keys=True) + "\n")

    @contextmanager
    def sampling(self) -> Iterator[None]:
        """Sample the host every SAMPLE_SECONDS while the block runs."""
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(SAMPLE_SECONDS):
                try:
                    self.sample()
                except DockerError:
                    continue

        worker = threading.Thread(target=loop, daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()
