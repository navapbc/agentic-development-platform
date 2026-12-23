"""What a sandbox image must provide to run as the agent server in a sandbox pod.

The sandbox pod runs the image's own entrypoint, the agent server, with the arguments server_args
returns, so it binds loopback and serves only the pod's TLS sidecar. It runs as user ID
SANDBOX_UID with a read-only root filesystem, from SANDBOX_WORKSPACE as its working directory.
Only HOME, SANDBOX_TMP, and SANDBOX_WORKSPACE are writable, and TEMP_ENV points the temporary
files of the shell, tmux, and the JVM at SANDBOX_TMP. The platform runs the tools in
REQUIRED_TOOLS inside the pod to copy the checkout in and to extract the agent's patch, and probes
HEALTH_PATH with curl for readiness. Tools a project build needs, such as a JDK or Maven, must be
installed when the image is built, since nothing can be installed into a read-only root later.
"""

from __future__ import annotations

SANDBOX_UID = 10001
SANDBOX_HOME = "/home/sandbox"
SANDBOX_TMP = f"{SANDBOX_HOME}/.tmp"
SANDBOX_WORKSPACE = "/workspace"
WRITABLE_PATHS = (SANDBOX_HOME, SANDBOX_TMP, SANDBOX_WORKSPACE)
TEMP_ENV = {
    "TMPDIR": SANDBOX_TMP,
    "TMUX_TMPDIR": SANDBOX_TMP,
    "JAVA_TOOL_OPTIONS": f"-Djava.io.tmpdir={SANDBOX_TMP}",
}
REQUIRED_TOOLS = ("sh", "tar", "git", "curl", "mktemp")
SERVER_PORT = 8000
HEALTH_PATH = "/health"


def server_args(port: int = SERVER_PORT) -> list[str]:
    return ["--host", "127.0.0.1", "--port", str(port)]
