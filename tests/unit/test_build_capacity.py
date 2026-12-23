"""The capacity gate sizes parallel image builds to the Docker host's memory and disk."""

from __future__ import annotations

import json
import time

import pytest
from scripts import build_capacity
from scripts.build_capacity import Capacity, Gate
from scripts.docker_api import Completed, DockerError

MEMINFO = """MemTotal:       16097500 kB
MemFree:          500000 kB
MemAvailable:    8800804 kB
SwapTotal:       1048572 kB
SwapFree:              0 kB
some avg10=12.50 avg60=3.10 avg300=0.80 total=5376525327
full avg10=4.00 avg60=1.00 avg300=0.10 total=3425324562
Filesystem     1024-blocks      Used Available Capacity Mounted on
overlay          205313000 134375176  60435732      69% /
"""


def _capacity(available=8192, pressure=0.0, disk_free=60000, cpus=12) -> Capacity:
    return Capacity(16000, available, 200000, disk_free, cpus, pressure)


def test_the_probe_output_reads_as_mebibytes():
    assert build_capacity.parse(MEMINFO, cpus=12) == Capacity(
        memory_total=15720,
        memory_available=8594,
        disk_size=200500,
        disk_free=59019,
        cpus=12,
        memory_pressure=12.5,
    )


def test_a_host_without_pressure_figures_reads_as_unstalled():
    without = "\n".join(line for line in MEMINFO.splitlines() if " avg10=" not in line)

    assert build_capacity.parse(without).memory_pressure == 0.0


@pytest.mark.parametrize(("setting", "limit"), [("auto", 6), ("", 6), ("3", 3), ("0", 1)])
def test_the_job_limit_is_half_the_cpus_in_auto_or_the_number_set(setting, limit):
    assert build_capacity.job_limit(setting, _capacity()) == limit


def test_a_build_starts_beside_others_only_within_the_memory_disk_and_pressure_limits(tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"first": {"disk_mib": 0, "memory_mib": 0}}))
    gate = Gate(lambda: _capacity(), limit=3, profile=profile)
    gate.acquire("first")

    assert gate.admits("unmeasured", _capacity(available=8192))
    assert not gate.admits("unmeasured", _capacity(available=5000))
    assert not gate.admits("unmeasured", _capacity(pressure=10.0))
    assert not gate.admits("unmeasured", _capacity(disk_free=15000))
    gate.release("first")
    assert gate.admits("anything", _capacity(available=0, pressure=90.0))


def test_a_running_build_holds_the_part_of_its_reservation_it_has_not_consumed(tmp_path):
    readings = iter([_capacity(available=8000), _capacity(available=4000)])
    gate = Gate(lambda: next(readings), limit=3, profile=tmp_path / "profile.json")
    gate.acquire("platform")

    assert not gate.admits("unmeasured", _capacity(available=8000))
    gate.sample()
    assert gate.admits("unmeasured", _capacity(available=6000))


def test_a_build_is_charged_the_highest_peaks_it_has_reached(tmp_path):
    readings = iter([_capacity(available=8000, disk_free=60000), _capacity(2000, disk_free=55000)])
    profile = tmp_path / "profile.json"
    gate = Gate(lambda: next(readings), limit=2, profile=profile)

    gate.acquire("langfuse-web")
    gate.sample()
    gate.release("langfuse-web")

    assert json.loads(profile.read_text()) == {
        "langfuse-web": {"disk_mib": 5000, "memory_mib": 6000}
    }
    later = Gate(lambda: _capacity(), limit=2, profile=profile)
    assert later.expected("langfuse-web", _capacity()) == (6000, 5000)
    assert later.expected("never-built", _capacity()) == (4000, 0)


def test_a_full_gate_waits_until_a_running_build_finishes(tmp_path):
    gate = Gate(lambda: _capacity(), limit=1, profile=tmp_path / "profile.json")
    gate.acquire("first")
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        gate.release("first")

    gate.sleep = sleep
    gate.acquire("second")

    assert waits == [build_capacity.SAMPLE_SECONDS]
    assert list(gate._running) == ["second"]


def test_output_without_memory_or_root_filesystem_figures_is_refused():
    with pytest.raises(ValueError, match="no memory or root filesystem figures"):
        build_capacity.parse("")


def test_a_build_the_cache_satisfies_keeps_the_peak_of_its_full_build(tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"langfuse-web": {"disk_mib": 5000, "memory_mib": 6000}}))
    gate = Gate(lambda: _capacity(), limit=2, profile=profile)

    gate.acquire("langfuse-web")
    gate.release("langfuse-web")

    assert gate.expected("langfuse-web", _capacity()) == (6000, 5000)


def test_a_peak_recorded_with_another_dockerfile_neither_refuses_nor_outlasts_the_build(tmp_path):
    profile = tmp_path / "profile.json"
    stale = {"disk_mib": 0, "memory_mib": 12400, "dockerfile": "before"}
    profile.write_text(json.dumps({"langfuse-worker": stale}))
    readings = iter([_capacity(available=5600), _capacity(available=2200)])
    gate = Gate(lambda: next(readings), limit=1, profile=profile)

    gate.acquire("langfuse-worker", "after")
    gate.sample()
    gate.release("langfuse-worker")

    assert json.loads(profile.read_text())["langfuse-worker"] == {
        "disk_mib": 0,
        "memory_mib": 3400,
        "dockerfile": "after",
    }


def test_a_recorded_peak_applies_only_to_the_dockerfile_it_was_measured_with(tmp_path):
    profile = tmp_path / "profile.json"
    measured = {"disk_mib": 0, "memory_mib": 12300, "dockerfile": "current"}
    profile.write_text(json.dumps({"langfuse-web": measured}))

    assert build_capacity.recorded_peak("langfuse-web", profile, "current") == 12300
    assert build_capacity.recorded_peak("langfuse-web", profile, "edited") is None


def test_the_profile_path_is_read_when_the_gate_is_made(tmp_path, monkeypatch):
    monkeypatch.setattr(build_capacity, "PROFILE", tmp_path / "profile.json")

    assert Gate(lambda: _capacity(), limit=1).profile == tmp_path / "profile.json"


def test_builds_start_in_the_order_they_ask(tmp_path):
    gate = Gate(lambda: _capacity(available=12000), limit=1, profile=tmp_path / "profile.json")
    gate.acquire("running")
    gate._queue.append("platform")

    assert gate._queue[0] == "platform"
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            gate.release("running")
        else:
            gate._queue.remove("platform")

    gate.sleep = sleep
    gate.acquire("late")

    assert waits == [build_capacity.SAMPLE_SECONDS] * 2
    assert list(gate._running) == ["late"]


def test_a_build_that_fails_while_waiting_leaves_the_queue(tmp_path):
    def unreadable():
        raise RuntimeError("probe container exited")

    gate = Gate(unreadable, limit=1, profile=tmp_path / "profile.json")

    with pytest.raises(RuntimeError):
        gate.acquire("platform")
    assert gate._queue == []


def test_a_build_alone_whose_peak_exceeds_the_free_memory_is_refused_not_started(tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"langfuse-web": {"disk_mib": 0, "memory_mib": 8000}}))
    gate = Gate(lambda: _capacity(available=7500), limit=2, profile=profile)

    with pytest.raises(build_capacity.CapacityError, match="Required:     8000 MiB"):
        gate.acquire("langfuse-web")
    assert gate._queue == [] and gate._running == {}

    roomy = Gate(lambda: _capacity(available=8000), limit=2, profile=profile)
    roomy.acquire("langfuse-web")
    assert list(roomy._running) == ["langfuse-web"]


def test_an_unmeasured_langfuse_build_runs_alone_until_it_is_measured(tmp_path):
    gate = Gate(lambda: _capacity(available=15000), limit=4, profile=tmp_path / "profile.json")
    gate.acquire("langfuse-web")

    assert gate.expected("langfuse-web", _capacity()) == (14400, 0)
    assert not gate.admits("langfuse-worker", _capacity(available=15000))
    gate.release("langfuse-web")
    assert gate.expected("langfuse-web", _capacity()) == (0, 0)


def test_an_unmeasured_build_alone_is_never_refused(tmp_path):
    gate = Gate(lambda: _capacity(available=500), limit=1, profile=tmp_path / "profile.json")

    gate.acquire("langfuse-web")

    assert list(gate._running) == ["langfuse-web"]


class FakeDocker:
    """The Docker client, holding no images and answering every capacity read with MEMINFO."""

    def __init__(self, timeout: float, exit_code: int = 0) -> None:
        self.calls: list[tuple] = []
        self.exit_code = exit_code

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def info(self) -> dict:
        return {"NCPU": 12}

    def image(self, image):
        return None

    def pull(self, image):
        self.calls.append(("pull", image))

    def create(self, image, command, *, entrypoint, auto_remove, user="", tmpfs=None):
        self.calls.append(("create", image, list(command), list(entrypoint), auto_remove))
        return "probe-1"

    def start(self, container):
        self.calls.append(("start", container))

    def exec(self, container, command):
        self.calls.append(("exec", container, command[0]))
        return Completed(self.exit_code, MEMINFO, "no /proc")

    def remove_container(self, container):
        self.calls.append(("remove", container))


def test_the_probe_reads_through_one_container_and_removes_it(monkeypatch):
    docker = FakeDocker(timeout=0)
    monkeypatch.setattr(build_capacity, "Docker", lambda timeout: docker)

    with pytest.raises(KeyboardInterrupt), build_capacity.probe("al2023") as read:
        assert read().cpus == 12
        raise KeyboardInterrupt

    assert docker.calls == [
        ("pull", "al2023"),
        ("create", "al2023", ["-c", build_capacity._KEEPALIVE], ["sh"], True),
        ("start", "probe-1"),
        ("exec", "probe-1", "sh"),
        ("remove", "probe-1"),
    ]


def test_the_probe_container_exits_once_its_heartbeat_stops(monkeypatch):
    docker = FakeDocker(timeout=0)
    monkeypatch.setattr(build_capacity, "Docker", lambda timeout: docker)
    monkeypatch.setattr(build_capacity, "HEARTBEAT_SECONDS", 0.01)

    with build_capacity.probe("al2023"):
        deadline = time.monotonic() + 5
        while ("exec", "probe-1", "touch") not in docker.calls and time.monotonic() < deadline:
            time.sleep(0.01)

    assert ("exec", "probe-1", "touch") in docker.calls
    assert docker.calls[-1] == ("remove", "probe-1")


def test_a_failed_capacity_reading_raises_a_docker_error(monkeypatch):
    monkeypatch.setattr(build_capacity, "Docker", lambda timeout: FakeDocker(timeout, 1))

    with build_capacity.probe("al2023") as read, pytest.raises(DockerError, match="no /proc"):
        read()


@pytest.fixture
def findings(monkeypatch) -> list[tuple[str, str]]:
    """Answer the comparison of release and build findings without Docker or AWS."""
    from scripts import build_mode_findings

    compared: list[tuple[str, str]] = []

    def section(name, arch):
        compared.append((name, arch))
        return ["Release findings the build fixes (stub):", "  CVE-2026-1 (high)"]

    monkeypatch.setattr(build_mode_findings, "section", section)
    return compared


def _small_host(image: str = "") -> Capacity:
    return Capacity(7841, 6000, 200000, 60000, 12)


@pytest.mark.parametrize(
    ("mode", "peak", "expected"),
    [
        ("build", None, (13312, build_capacity.DECLARED)),
        ("build", 14000, (14000, build_capacity.RECORDED)),
        ("release", None, None),
        ("release", 9000, (9000, build_capacity.RECORDED)),
    ],
)
def test_a_build_needs_the_larger_of_its_build_mode_declaration_and_its_recorded_peak(
    mode, peak, expected
):
    required = build_capacity.requirement("langfuse-web", mode, peak)

    assert (required and (required.memory_mib, required.source)) == expected


def test_a_build_mode_component_without_a_recorded_peak_is_refused_with_its_release_findings(
    tmp_path, monkeypatch, findings
):
    monkeypatch.setattr(build_capacity, "PROFILE", tmp_path / "profile.json")
    monkeypatch.setattr(build_capacity, "current", _small_host)

    with pytest.raises(build_capacity.CapacityError) as refused:
        build_capacity.refuse_unless_fits("langfuse-web", lambda: "al2023", "d1", "build", "arm64")

    block = str(refused.value)
    assert block.splitlines()[1] == "BUILD REFUSED"
    assert (
        "Image mode:   build, from LANGFUSE_WEB_IMAGE_MODE in docker/al2023/versions.env" in block
    )
    assert "Required:     13312 MiB (13.0 GiB), the declared measurement" in block
    assert "Docker host:  7841 MiB total, 6000 MiB free" in block
    assert "so it can never provide 13312 MiB. Stopping the local stack does not help." in block
    assert "inv local-down" not in block
    assert (
        "  1. Set LANGFUSE_WEB_IMAGE_MODE=release in docker/al2023/versions.env and run "
        "uv run python -m scripts.base_versions --update."
    ) in block
    assert "  2. Build on a host with at least 13312 MiB (13.0 GiB) of Docker memory" in block
    assert "  CVE-2026-1 (high)" in block
    assert findings == [("langfuse-web", "arm64")]


def test_a_component_in_release_mode_is_never_refused_or_measured(tmp_path, monkeypatch, findings):
    monkeypatch.setattr(build_capacity, "PROFILE", tmp_path / "profile.json")
    monkeypatch.setattr(build_capacity, "current", lambda image: pytest.fail("read the host"))

    build_capacity.refuse_unless_fits("langfuse-web", lambda: "al2023", "d1", "release", "arm64")

    assert findings == []


def test_a_host_short_only_of_free_memory_is_told_to_stop_the_local_stack(findings):
    required = build_capacity.Requirement("langfuse-web", 13312, build_capacity.DECLARED, "build")

    with pytest.raises(build_capacity.CapacityError) as refused:
        build_capacity.refuse_unfit(required, _capacity(available=9000), "arm64")

    block = str(refused.value)
    assert "Only the free memory is short." in block
    assert "stopping the local stack with inv local-down frees memory" in block
    assert "  1. Stop the local stack with inv local-down, then build again." in block
    assert "can never provide" not in block


def test_a_recorded_peak_refusal_of_another_image_carries_no_release_findings(tmp_path, findings):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"platform": {"disk_mib": 0, "memory_mib": 9000}}))
    gate = Gate(lambda: _capacity(available=8000), limit=1, profile=profile)

    with pytest.raises(build_capacity.CapacityError) as refused:
        gate.acquire("platform")

    assert "Release findings" not in str(refused.value)
    assert "IMAGE_MODE" not in str(refused.value)
    assert findings == []


def test_a_gated_build_mode_build_the_host_can_never_hold_is_refused_without_waiting(
    tmp_path, findings
):
    gate = Gate(
        lambda: Capacity(7841, 6000, 200000, 60000, 12),
        limit=2,
        profile=tmp_path / "profile.json",
        sleep=lambda seconds: pytest.fail("waited for the running build"),
        arch="arm64",
    )
    gate.acquire("platform")

    with pytest.raises(build_capacity.CapacityError, match="can never provide 13312 MiB"):
        gate.acquire("langfuse-web", "d1", "build")

    assert list(gate._running) == ["platform"] and gate._queue == []
    assert findings == [("langfuse-web", "arm64")]


def test_the_build_cache_is_pruned_to_the_shared_limit(monkeypatch, capsys):
    pruned: list[str] = []

    class _Docker(FakeDocker):
        def prune_build_cache(self, *, max_used_space=""):
            pruned.append(max_used_space)
            return {"SpaceReclaimed": 3 * 2**20}

    monkeypatch.setattr(build_capacity, "Docker", lambda timeout: _Docker(timeout))

    build_capacity.bound_build_cache("[publish]")

    assert pruned == [build_capacity.BUILD_CACHE_LIMIT]
    assert "reclaiming 3 MiB" in capsys.readouterr().out
