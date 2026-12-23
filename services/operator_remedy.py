"""Operator remedies as structured actions, rendered for the audience that reads the alert.

A remedy is authored once, as prose interleaved with actions such as restarting a run or deciding
a gate. The delivery layer renders it for the deployment posture of the operator who reads the
alert. A host operator works in a platform checkout and runs ``inv`` tasks. A deployed operator
works against the deployment with ``kubectl`` and ``aws`` and has no checkout, so each action
renders as the command that reaches the tenant's activity worker directly.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import assert_never

NEXT_STEP_PREFIX = "Next step:"
OPERATOR_ACTOR_TYPE = "operator"

WORKER_DEPLOYMENT = "activity-worker"
# A kubectl exec process starts without the variables the entrypoint exports for the worker,
# among them TEMPORAL_TLS_CA, so an operator module runs through the entrypoint. The operator
# variable names the account in the command's audit events in place of the image user.
WORKER_EXEC_PREFIX = 'env ADP_OPERATOR="$USER" platform-entrypoint'
LITELLM_NAMESPACE = "agentic-dev-platform"
LITELLM_DEPLOYMENT = "litellm"
DEPLOYED_OPERATOR_TOOLS = frozenset({"aws", "kubectl"})


class DeploymentPosture(StrEnum):
    HOST = "host"
    DEPLOYED = "deployed"


class StepKind(StrEnum):
    TEXT = "text"
    RESTART_RUN = "restart_run"
    RETRY_REPAIR = "retry_repair"
    ABANDON_REPAIR = "abandon_repair"
    APPROVE_GATE = "approve_gate"
    REJECT_GATE = "reject_gate"
    REDO_GATE = "redo_gate"
    ROLL_UP_COST = "roll_up_cost"
    CONFIG_KEY = "config_key"
    WORKER_SETTING = "worker_setting"
    RESTORE_MODEL_PATH = "restore_model_path"
    RESUME_PARKED = "resume_parked"


COMMAND_KINDS = frozenset(
    {
        StepKind.RESTART_RUN,
        StepKind.RETRY_REPAIR,
        StepKind.ABANDON_REPAIR,
        StepKind.APPROVE_GATE,
        StepKind.REJECT_GATE,
        StepKind.REDO_GATE,
        StepKind.ROLL_UP_COST,
        StepKind.RESTORE_MODEL_PATH,
        StepKind.RESUME_PARKED,
    }
)

# Keyed by the model path hop tokens of services.orchestration.model_path.
_MODEL_PATH_HOST_COMMANDS = {
    "credentials": "inv aws-login",
    "bedrock_path": "inv tunnel-start --detach",
    "litellm": "inv k8s-reload",
}


@dataclass(frozen=True)
class RemedyStep:
    """One piece of a remedy, either prose or an action with the arguments it needs.

    ``kind`` crosses the Temporal payload boundary as a plain ``str``, because an enum-typed field
    raises in the data converter when a worker receives a member it does not know. The renderer
    narrows it, and an unknown kind renders as its ``text``.
    """

    kind: str
    text: str = ""
    issue_key: str = ""
    tenant: str = ""
    gate: str = ""
    execution_id: str = ""
    config: str = ""
    key: str = ""


@dataclass(frozen=True)
class Remedy:
    steps: tuple[RemedyStep, ...] = ()

    def for_tenant(self, tenant: str) -> Remedy:
        """Bind every action that names no tenant to ``tenant``, the tenant whose run alerted."""
        return Remedy(
            tuple(step if step.tenant else replace(step, tenant=tenant) for step in self.steps)
        )

    @property
    def actions(self) -> tuple[RemedyStep, ...]:
        """The steps an operator runs, which a chat renderer can present as buttons."""
        return tuple(step for step in self.steps if step.kind in COMMAND_KINDS)


def remedy(*parts: str | RemedyStep) -> Remedy:
    return Remedy(
        tuple(
            RemedyStep(StepKind.TEXT, text=part) if isinstance(part, str) else part
            for part in parts
        )
    )


def restart_run(issue_key: str) -> RemedyStep:
    return RemedyStep(StepKind.RESTART_RUN, issue_key=issue_key)


def retry_repair(issue_key: str) -> RemedyStep:
    return RemedyStep(StepKind.RETRY_REPAIR, issue_key=issue_key)


def abandon_repair(issue_key: str) -> RemedyStep:
    return RemedyStep(StepKind.ABANDON_REPAIR, issue_key=issue_key)


def approve_gate(issue_key: str, gate: str) -> RemedyStep:
    return RemedyStep(StepKind.APPROVE_GATE, issue_key=issue_key, gate=gate)


def reject_gate(issue_key: str, gate: str) -> RemedyStep:
    return RemedyStep(StepKind.REJECT_GATE, issue_key=issue_key, gate=gate)


def redo_gate(issue_key: str, gate: str) -> RemedyStep:
    return RemedyStep(StepKind.REDO_GATE, issue_key=issue_key, gate=gate)


_GATE_DECISION_FLAGS = {
    StepKind.APPROVE_GATE: "--approve",
    StepKind.REJECT_GATE: "--reject",
    StepKind.REDO_GATE: "--redo",
}


def roll_up_cost(execution_id: str) -> RemedyStep:
    return RemedyStep(StepKind.ROLL_UP_COST, execution_id=execution_id)


def config_key(config: str, key: str) -> RemedyStep:
    """Name a key of a platform or tenant config file, located for the operator's posture.

    Both halves are checked against the committed template by the operator remedy contract tests,
    so a key renamed in the template fails the suite rather than sending an operator to a key that
    is not there.
    """
    return RemedyStep(StepKind.CONFIG_KEY, config=config, key=key)


def worker_setting(name: str) -> RemedyStep:
    return RemedyStep(StepKind.WORKER_SETTING, key=name)


def restore_model_path(hop: str) -> RemedyStep:
    return RemedyStep(StepKind.RESTORE_MODEL_PATH, key=hop)


def resume_parked_run(issue_key: str) -> RemedyStep:
    return RemedyStep(StepKind.RESUME_PARKED, issue_key=issue_key)


def _value(value: str, placeholder: str) -> str:
    return shlex.quote(value) if value else placeholder


def _host_command(kind: StepKind, step: RemedyStep) -> str:
    issue = _value(step.issue_key, "<issue_key>")
    tenant = f" --tenant {shlex.quote(step.tenant)}" if step.tenant else ""
    match kind:
        case StepKind.RESTART_RUN:
            return f"inv restart --issue {issue}{tenant}"
        case StepKind.RETRY_REPAIR:
            return f"inv repair --issue {issue} --retry{tenant}"
        case StepKind.ABANDON_REPAIR:
            return f"inv repair --issue {issue} --abandon{tenant}"
        case StepKind.APPROVE_GATE | StepKind.REJECT_GATE | StepKind.REDO_GATE:
            decision = _GATE_DECISION_FLAGS[kind]
            gate = _value(step.gate, "<gate>")
            return f"inv gate --issue {issue} --gate {gate} {decision}{tenant}"
        case StepKind.ROLL_UP_COST:
            return f"inv cost-rollup --execution-id {_value(step.execution_id, '<execution_id>')}"
        case StepKind.RESTORE_MODEL_PATH:
            return _MODEL_PATH_HOST_COMMANDS.get(step.key, "inv connectivity-check")
        case StepKind.RESUME_PARKED:
            return f"inv resume-parked --issue {issue}{tenant}"
        case StepKind.TEXT | StepKind.CONFIG_KEY | StepKind.WORKER_SETTING:
            return ""
        case _:
            assert_never(kind)


def _worker_module(kind: StepKind, step: RemedyStep) -> str:
    issue = _value(step.issue_key, "<issue_key>")
    match kind:
        case StepKind.RESTART_RUN:
            return f"scripts.restart {issue}"
        case StepKind.RETRY_REPAIR:
            return f"scripts.repair {issue} --retry"
        case StepKind.ABANDON_REPAIR:
            return f"scripts.repair {issue} --abandon"
        case StepKind.APPROVE_GATE | StepKind.REJECT_GATE | StepKind.REDO_GATE:
            decision = _GATE_DECISION_FLAGS[kind]
            return f"scripts.gate_decision {issue} --gate {_value(step.gate, '<gate>')} {decision}"
        case StepKind.ROLL_UP_COST:
            execution = _value(step.execution_id, "<execution_id>")
            return f"scripts.cost_rollup --execution-id {execution}"
        case StepKind.RESUME_PARKED:
            return f"scripts.resume_parked --issue {issue}"
        case (
            StepKind.TEXT
            | StepKind.CONFIG_KEY
            | StepKind.WORKER_SETTING
            | StepKind.RESTORE_MODEL_PATH
        ):
            return ""
        case _:
            assert_never(kind)


def _deployed_command(kind: StepKind, step: RemedyStep) -> str:
    if kind is StepKind.RESTORE_MODEL_PATH:
        return f"kubectl -n {LITELLM_NAMESPACE} rollout restart deploy/{LITELLM_DEPLOYMENT}"
    module = _worker_module(kind, step)
    if not module:
        return ""
    namespace = f"tenant-{_value(step.tenant, '<tenant>')}"
    return (
        f"kubectl -n {namespace} exec -i deploy/{WORKER_DEPLOYMENT} -c {WORKER_DEPLOYMENT} -- "
        f"{WORKER_EXEC_PREFIX} python -m {module}"
    )


def _kind(step: RemedyStep) -> StepKind | None:
    try:
        return StepKind(step.kind)
    except ValueError:
        return None


def command(step: RemedyStep, posture: DeploymentPosture) -> str:
    """Return the shell command an action runs for ``posture``, or ``""`` for a prose step."""
    kind = _kind(step)
    if kind is None:
        return ""
    match posture:
        case DeploymentPosture.HOST:
            return _host_command(kind, step)
        case DeploymentPosture.DEPLOYED:
            return _deployed_command(kind, step)
        case _:
            assert_never(posture)


def _is_tenant_file(config: str) -> bool:
    from services.integration.tenant_config import TENANT_FILES

    return config in TENANT_FILES


def _config_location(step: RemedyStep, posture: DeploymentPosture) -> str:
    from services.integration.tenant_config import TENANT_ONLY_FILES

    file = f"{step.config}.yaml"
    tenant = step.tenant or "<tenant>"
    tenant_only = step.config in TENANT_ONLY_FILES
    match posture:
        case DeploymentPosture.HOST:
            shared = f"config/local/{file}"
            own = f"config/local/tenants/{tenant}/{file}"
            if tenant_only:
                return f"`{step.key}` in `{own}`"
            if not _is_tenant_file(step.config):
                return f"`{step.key}` in `{shared}`"
            return (
                f"`{step.key}` in `{own}`, or in `{shared}` when the tenant's folder does not "
                f"hold `{file}`"
            )
        case DeploymentPosture.DEPLOYED:
            platform = (
                f"`{file}` of the platform config the platform reads from `PLATFORM_ENV_CONFIG_DIR`"
            )
            if not _is_tenant_file(step.config):
                return f"`{step.key}` in {platform}"
            bundle = (
                f"`{step.key}` in `{file}` of the tenant config bundle under `tenants/{tenant}/` "
                "of the bucket `TENANT_CONFIG_BUCKET` names, published from the tenant's config "
                "repository"
            )
            return (
                bundle
                if tenant_only
                else f"{bundle}, or in {platform} when the bundle does not hold it"
            )
        case _:
            assert_never(posture)


def _setting_location(step: RemedyStep, posture: DeploymentPosture) -> str:
    match posture:
        case DeploymentPosture.HOST:
            from scripts.config import is_tenant_setting

            tenant = step.tenant or "<tenant>"
            location = f"`config/local/tenants/{tenant}.env`"
            if not is_tenant_setting(step.key):
                location += " for one tenant, or in `config/local/platform.env` for every tenant"
            return f"`{step.key}` in {location}, applied to the workers with `inv k8s-reload`"
        case DeploymentPosture.DEPLOYED:
            tenant = step.tenant or "<tenant>"
            return (
                f"`{step.key}` in the settings of tenant `{tenant}` in the deployment's `tenants` "
                "variable, applied by redeploying the tenant's activity worker"
            )
        case _:
            assert_never(posture)


def render_step(step: RemedyStep, posture: DeploymentPosture) -> str:
    kind = _kind(step)
    if kind is None:
        return step.text
    match kind:
        case StepKind.TEXT:
            return step.text
        case StepKind.CONFIG_KEY:
            return _config_location(step, posture)
        case StepKind.WORKER_SETTING:
            return _setting_location(step, posture)
        case (
            StepKind.RESTART_RUN
            | StepKind.RETRY_REPAIR
            | StepKind.ABANDON_REPAIR
            | StepKind.APPROVE_GATE
            | StepKind.REJECT_GATE
            | StepKind.REDO_GATE
            | StepKind.ROLL_UP_COST
            | StepKind.RESTORE_MODEL_PATH
            | StepKind.RESUME_PARKED
        ):
            return f"`{command(step, posture)}`"
        case _:
            assert_never(kind)


def render(remedy: Remedy, posture: DeploymentPosture) -> str:
    return "".join(render_step(step, posture) for step in remedy.steps)


BUTTON_LABELS = {
    StepKind.RESTART_RUN: "Restart run",
    StepKind.RETRY_REPAIR: "Retry repair",
    StepKind.ABANDON_REPAIR: "Abandon",
    StepKind.APPROVE_GATE: "Approve",
    StepKind.REJECT_GATE: "Reject",
    StepKind.REDO_GATE: "Redo on the current version",
}
"""The label of the Slack button each tenant action becomes."""

ACKNOWLEDGE_LABEL = "Acknowledge"
VALIDATE_LABEL = "Run validation"
FIX_DONE_LABEL = "Fix done"
ADMINISTRATORS = "the platform administrators"
_RUN_VERB = re.compile(r"(?i)\b(run|running)\s+$")
_TENANT_VERBS = {
    (True, "run"): "press",
    (True, "running"): "pressing",
    (False, "run"): "ask for",
    (False, "running"): "asking for",
}


def _administrator_action(kind: StepKind, step: RemedyStep) -> str:
    match kind:
        case StepKind.ROLL_UP_COST:
            execution = f"`{step.execution_id}`" if step.execution_id else "of this run"
            return f"the cost rollup of execution {execution}"
        case StepKind.RESTORE_MODEL_PATH:
            return "the restore of the model path"
        case StepKind.RESUME_PARKED:
            return "the resume of the parked run"
        case _:
            return ""


def _tenant_config_location(step: RemedyStep) -> str:
    file = f"{step.config}.yaml"
    if _is_tenant_file(step.config):
        tenant = f" of tenant `{step.tenant}`" if step.tenant else ""
        return f"`{step.key}` in `{file}` of the tenant config repository{tenant}"
    return f"`{step.key}` in the platform's `{file}`, which {ADMINISTRATORS} change"


def render_tenant_step(step: RemedyStep) -> str:
    """Render one step for a tenant who acts through Slack buttons and holds no platform access.

    The rendering names no shell command, path, or platform location in any posture.
    """
    kind = _kind(step)
    if kind is None or kind is StepKind.TEXT:
        return step.text
    label = BUTTON_LABELS.get(kind)
    if label:
        return f"the {label} button"
    if kind is StepKind.CONFIG_KEY:
        return _tenant_config_location(step)
    if kind is StepKind.WORKER_SETTING:
        return f"the `{step.key}` setting, which {ADMINISTRATORS} set"
    return f"{_administrator_action(kind, step)} from {ADMINISTRATORS}"


def render_for_tenant(remedy: Remedy) -> str:
    """Render a remedy whose actions are buttons on the tenant's Slack alert.

    Remedy prose is written for a command, as in ``then run`` before an action, so the verb that
    precedes a button becomes ``press`` and the verb that precedes an administrator action becomes
    ``ask for``.
    """
    parts: list[str] = []
    for step in remedy.steps:
        kind = _kind(step)
        if kind in COMMAND_KINDS and parts:
            button = kind in BUTTON_LABELS

            def _verb(match: re.Match[str], button: bool = button) -> str:
                word = match.group(1)
                verb = _TENANT_VERBS[(button, word.lower())]
                return (verb[:1].upper() + verb[1:] if word[0].isupper() else verb) + " "

            parts[-1] = _RUN_VERB.sub(_verb, parts[-1])
        parts.append(render_tenant_step(step))
    return "".join(parts)


def button_actions(remedy: Remedy) -> tuple[RemedyStep, ...]:
    """The remedy's actions that a tenant takes with a button, in the order the prose names them."""
    return tuple(step for step in remedy.actions if _kind(step) in BUTTON_LABELS)


def with_remedy(body: str, remedy_text: str) -> str:
    """Append the remedy to ``body`` as a ``Next step:`` line, or return ``body`` unchanged."""
    if not remedy_text:
        return body
    return f"{body}\n{NEXT_STEP_PREFIX} {remedy_text}"
