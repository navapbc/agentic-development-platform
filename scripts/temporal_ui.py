"""Start the Temporal UI on demand and forward a local port to it through the jump-host.

The UI service runs no task until an operator opens it. This scales the service to one task,
waits for the task to run, and forwards the local port to the task's private address on the UI
port through a jump-host task with the connect script the Bedrock tunnel uses. The UI task
security group admits the jump-host task group. When the forward ends, or the command is
interrupted, the service scales back to zero.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import time
from collections.abc import Callable
from typing import Any

from services import process

from scripts.connectivity_providers import JumphostConfigError, jumphost_command
from scripts.temporal_certs import terraform_output

DEFAULT_LOCAL_PORT = 8443
START_TIMEOUT_SECONDS = 300.0
POLL_SECONDS = 5.0
FORWARD_EXIT_SECONDS = 30.0
LOG = "[temporal-ui]"


class UiUnavailableError(Exception):
    """The control plane has no UI, or its task did not start."""


class Terminated(KeyboardInterrupt):
    """SIGTERM reached this process and not the forward it runs."""


def require_ui(ui: dict[str, Any] | None) -> dict[str, Any]:
    if not ui:
        raise UiUnavailableError(
            "The control plane has no UI. Set temporal_ui_image and apply private-bedrock."
        )
    return ui


def scale(ecs: Any, ui: dict[str, Any], count: int) -> None:
    ecs.update_service(cluster=ui["cluster"], service=ui["service"], desiredCount=count)


def _private_ip(task: dict[str, Any]) -> str:
    for attachment in task.get("attachments", []):
        if attachment.get("type") != "ElasticNetworkInterface":
            continue
        for detail in attachment.get("details", []):
            if detail.get("name") == "privateIPv4Address" and detail.get("value"):
                return detail["value"]
    return ""


def running_task_ip(ecs: Any, ui: dict[str, Any]) -> str:
    """Return the private address of a running task of the UI service, or empty."""
    arns = ecs.list_tasks(cluster=ui["cluster"], serviceName=ui["service"], desiredStatus="RUNNING")
    if not arns["taskArns"]:
        return ""
    tasks = ecs.describe_tasks(cluster=ui["cluster"], tasks=arns["taskArns"])["tasks"]
    for task in tasks:
        if task.get("lastStatus") == "RUNNING" and (address := _private_ip(task)):
            return address
    return ""


def wait_for_task_ip(
    ecs: Any,
    ui: dict[str, Any],
    *,
    timeout: float = START_TIMEOUT_SECONDS,
    poll: float = POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    deadline = clock() + timeout
    while not (address := running_task_ip(ecs, ui)):
        if clock() >= deadline:
            raise UiUnavailableError(
                f"No task of {ui['service']} ran within {int(timeout)} seconds. Its stopped "
                "reason is in the ECS console, and its output in the UI log group."
            )
        sleep(poll)
    return address


def open_ui(
    ecs: Any,
    ui: dict[str, Any],
    forward: Callable[[str], int],
    *,
    wait: Callable[[Any, dict[str, Any]], str] = wait_for_task_ip,
) -> int:
    """Run one UI task while `forward` holds the forward to its address open."""
    scale(ecs, ui, 1)
    print(f"{LOG} started {ui['service']}, waiting for its task to run")
    try:
        return forward(wait(ecs, ui))
    finally:
        scale(ecs, ui, 0)
        print(f"{LOG} scaled {ui['service']} back to zero")


def run_forward(
    command: list[str], env: dict[str, str], *, popen: Callable[..., Any] = process.popen
) -> int:
    """Run the forward until it exits, leaving it time to stop its jump-host task on interrupt.

    The terminal delivers Ctrl-C to the forward as well, and SIGTERM reaches this process only.
    """
    forward = popen(command, env=env)
    try:
        return forward.wait()
    except KeyboardInterrupt as interrupt:
        if isinstance(interrupt, Terminated):
            forward.terminate()
        try:
            forward.wait(timeout=FORWARD_EXIT_SECONDS)
        except process.TimeoutExpired:
            forward.kill()
        raise


def _terminate_on_sigterm() -> None:
    def terminate(signum: int, frame: object) -> None:
        raise Terminated

    signal.signal(signal.SIGTERM, terminate)


def _terraform_ui(env: dict[str, str]) -> dict[str, Any] | None:
    return json.loads(terraform_output("temporal_ui", env, UiUnavailableError))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DEFAULT_LOCAL_PORT)
    args = parser.parse_args(argv)

    from scripts.aws_clients import configure_aws_fips
    from scripts.config import get_settings

    settings = get_settings()
    configure_aws_fips(settings)
    env = {**os.environ, "AWS_PROFILE": settings.aws_profile, "AWS_REGION": settings.aws_region}
    try:
        ui = require_ui(_terraform_ui(env))
        # Refuses an unset jump-host before a UI task starts.
        jumphost_command(settings, f"{args.port}:127.0.0.1:{ui['port']}")
    except (UiUnavailableError, JumphostConfigError) as exc:
        print(f"{LOG} {exc}")
        return 1
    import boto3

    session = boto3.Session(
        profile_name=settings.aws_profile or None, region_name=settings.aws_region
    )

    def forward(address: str) -> int:
        print(
            f"{LOG} forwarding localhost:{args.port} to {address}:{ui['port']}. Open "
            f"https://{ui['server_name']}:{args.port} with {ui['server_name']} mapped to "
            "127.0.0.1 and the Temporal CA trusted. Interrupt to stop the UI."
        )
        return run_forward(jumphost_command(settings, f"{args.port}:{address}:{ui['port']}"), env)

    _terminate_on_sigterm()
    try:
        return open_ui(session.client("ecs"), ui, forward)
    except UiUnavailableError as exc:
        print(f"{LOG} {exc}")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
