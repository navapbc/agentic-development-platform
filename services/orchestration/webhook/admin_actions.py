"""The platform administrators' actions in the administrator Slack channel, admitted by the webhook.

Only platform code decides an administrator action, and a tenant never receives one. Each action
passes the same checks before the webhook starts or signals a workflow of the tenant-admin
management plane in the platform namespace:

- It comes from the shared app's organization and the administrator channel of
  platform-escalation.yaml, and the allowlist there admits the user, its groups read under
  ADMIN_GROUP_SCOPE.
- A button verifies under SLACK_PLATFORM_ACTION_KEY, which only the webhook and the management
  plane hold, so a button a tenant minted under its own action key is refused.

An Approve or Deny on a limit increase alert is the decide update of the request's
LimitGrantDecisionWorkflow, and one on a CI repository binding alert is the decide update of the
binding's CiBindingDecisionWorkflow. The /adp-tenant command disables, enables, removes, or purges a
tenant, and a removal or purge counts the issuer as one approving administrator, so a second
administrator approves by issuing the same command. /adp-tenant update <tenant> NAME=VALUE ...
sets tenant settings, where an empty value unsets one, and is refused for any name outside the
tenant settings. /adp-tenant onboard opens the onboarding
form, which collects only the tenant name, the IAM principal ARNs its upload role trusts, one or
more, and the source identities that narrow them, which are optional here. The form signs who
opened it under the platform action key, and its submission is refused for any other field and
without a principal. Every value is an identifier, never a secret.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from scripts.tenant_registry import TENANT_NAME

from services.integration.slack.dispatcher import (
    SLACK_ADMIN_ACTOR_TYPE,
    DecisionRecords,
    Refusal,
    RefusalRecord,
    SlackClick,
    approval_basis,
    refusal_reply,
    slack_actor,
)
from services.integration.slack.tokens import (
    CI_BINDING_ALERT,
    DENY_LIMIT,
    GRANT_LIMIT,
    LIMIT_ALERT,
    TokenRefusal,
    TokenRefused,
    verify_action_token,
)
from services.orchestration.escalation import REPAIR_KIND
from services.orchestration.platform_escalation import ADMIN_GROUP_SCOPE, AdminDestination
from services.tenant_admin import model
from services.tenant_admin.administrators import slack_principal
from services.tenant_admin.ci_bindings import CiBindingDecision, CiBindingOutcome
from services.tenant_admin.limit_grants import LimitDecision, LimitDecisionOutcome

log = logging.getLogger(__name__)

ADMIN_COMMAND = "/adp-tenant"
ONBOARD_VIEW = "adp_tenant_onboard"
VIEW_SECONDS = 1800
DECISION_BOUND_SECONDS = 2.5
TENANT_BLOCK = "tenant"
PRINCIPALS_BLOCK = "principal_arns"
SOURCE_IDENTITIES_BLOCK = "source_identities"
FORM_BLOCKS = frozenset({TENANT_BLOCK, PRINCIPALS_BLOCK, SOURCE_IDENTITIES_BLOCK})
VALUE_ACTION = "value"
_LIFECYCLE = {
    "disable": model.DISABLE,
    "enable": model.ENABLE,
    "remove": model.REMOVE,
    "purge": model.PURGE,
}
_DESTRUCTIVE = frozenset({model.REMOVE, model.PURGE})
_GERUNDS = {
    model.UPDATE: "Updating",
    model.DISABLE: "Disabling",
    model.ENABLE: "Enabling",
    model.ONBOARD: "Onboarding",
}
USAGE = (
    f"Use `{ADMIN_COMMAND} onboard`, `{ADMIN_COMMAND} update <tenant> NAME=VALUE ...`, or "
    f"`{ADMIN_COMMAND} disable|enable|remove|purge <tenant>`. An empty VALUE unsets the setting. "
    "A removal or purge runs once enough administrators issue the same command."
)
PENDING_REPLY = (
    "The management plane is taking this decision. Its outcome appears on the alert post."
)
_ARN = re.compile(r"^arn:aws[a-z-]*:(iam|sts)::\d{12}:\S+$")


class PlatformOperations(Protocol):
    async def decide_limit_grant(self, decision: LimitDecision) -> LimitDecisionOutcome: ...

    async def decide_ci_binding(self, decision: CiBindingDecision) -> CiBindingOutcome: ...

    async def start(
        self,
        operation: str,
        request: model.TenantRequest | model.OnboardRequest | model.UpdateRequest,
        approval: model.Approval | None,
    ) -> None: ...

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> bool: ...


@dataclass(frozen=True)
class AdminOutcome:
    """The reply to an administrator, as ephemeral ``text``, or as the ``response`` a form
    submission answers with."""

    text: str = ""
    response: dict[str, Any] | None = None


def _form_errors(errors: Mapping[str, str]) -> AdminOutcome:
    return AdminOutcome(response={"response_action": "errors", "errors": dict(errors)})


def view_metadata(key: bytes, organization: str, user: str, expires: int) -> str:
    subject = f"{organization}/{user}/{expires}"
    signature = hmac.new(key, f"{ONBOARD_VIEW}:{subject}".encode(), hashlib.sha256).hexdigest()
    return f"{subject}.{signature}"


def _metadata_valid(key: bytes, metadata: str, organization: str, user: str, now: float) -> bool:
    subject, _, signature = metadata.rpartition(".")
    try:
        claimed_organization, claimed_user, expires = subject.split("/")
        expires_at = int(expires)
    except ValueError:
        return False
    expected = view_metadata(key, claimed_organization, claimed_user, expires_at)
    return (
        hmac.compare_digest(expected.encode(), f"{subject}.{signature}".encode())
        and (claimed_organization, claimed_user) == (organization, user)
        and now < expires_at
    )


def _input(block_id: str, label: str, *, multiline: bool = False, hint: str = "") -> dict:
    element: dict[str, Any] = {"type": "plain_text_input", "action_id": VALUE_ACTION}
    if multiline:
        element["multiline"] = True
    block: dict[str, Any] = {
        "type": "input",
        "block_id": block_id,
        "optional": block_id == SOURCE_IDENTITIES_BLOCK,
        "label": {"type": "plain_text", "text": label},
        "element": element,
    }
    if hint:
        block["hint"] = {"type": "plain_text", "text": hint}
    return block


def onboarding_view(metadata: str) -> dict[str, Any]:
    """The onboarding form, which asks only for the tenant name and who uploads for it."""
    return {
        "type": "modal",
        "callback_id": ONBOARD_VIEW,
        "private_metadata": metadata,
        "title": {"type": "plain_text", "text": "Onboard a tenant"},
        "submit": {"type": "plain_text", "text": "Onboard"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            _input(TENANT_BLOCK, "Tenant name", hint="Lowercase letters and digits, 2 to 16."),
            _input(
                PRINCIPALS_BLOCK,
                "IAM principal ARNs that upload, one per line",
                multiline=True,
                hint="Such as an AWSReservedSSO_ role or a role in the tenant's own account.",
            ),
            _input(
                SOURCE_IDENTITIES_BLOCK,
                "Allowed source identities, one per line",
                multiline=True,
                hint="Required for a principal in another AWS account.",
            ),
        ],
    }


def _submitted(values: Mapping[str, Any]) -> dict[str, str] | str:
    """Return each submitted block's value, or the ID of a block the form does not hold."""
    submitted: dict[str, str] = {}
    for block_id, actions in values.items():
        action = actions.get(VALUE_ACTION) if isinstance(actions, Mapping) else None
        if not isinstance(action, Mapping) or len(actions) != 1:
            return str(block_id)
        if action.get("type") == "static_select":
            selected = action.get("selected_option") or {}
            submitted[block_id] = str(selected.get("value") or "")
        else:
            submitted[block_id] = str(action.get("value") or "").strip()
    return submitted


def _lines(text: str) -> tuple[str, ...]:
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def onboarding_request(values: Mapping[str, Any]) -> tuple[str, model.UploadIdentity] | dict:
    """Read the tenant name and upload identity from a submitted form, or answer the errors by
    the block they belong to."""
    submitted = _submitted(values)
    if isinstance(submitted, str) or not set(submitted) <= FORM_BLOCKS:
        extra = submitted if isinstance(submitted, str) else sorted(set(submitted) - FORM_BLOCKS)[0]
        return {TENANT_BLOCK: f"The form holds no field {extra}, so it was not accepted."}
    tenant = submitted.get(TENANT_BLOCK, "")
    principals = _lines(submitted.get(PRINCIPALS_BLOCK, ""))
    errors: dict[str, str] = {}
    if not TENANT_NAME.match(tenant):
        errors[TENANT_BLOCK] = "Name the tenant with 2 to 16 lowercase letters and digits."
    if not principals:
        errors[PRINCIPALS_BLOCK] = "Name at least one IAM principal ARN."
    elif not all(_ARN.match(arn) for arn in principals):
        errors[PRINCIPALS_BLOCK] = "Each line must be one IAM principal ARN."
    if errors:
        return errors
    return tenant, model.UploadIdentity(
        principal_arns=principals,
        source_identities=_lines(submitted.get(SOURCE_IDENTITIES_BLOCK, "")),
    )


class AdminActions:
    def __init__(
        self,
        *,
        action_key: bytes,
        records: DecisionRecords,
        platform: PlatformOperations,
        bound_seconds: float = DECISION_BOUND_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._key = action_key
        self._records = records
        self._platform = platform
        self._bound = bound_seconds
        self._clock = clock
        self._deciding: set[asyncio.Task[Any]] = set()

    async def _refuse(
        self, reason: Refusal, organization: str, user: str, tenant: str = "", channel: str = ""
    ) -> str:
        await self._records.record_refusal(
            RefusalRecord(
                tenant=tenant,
                reason=reason,
                organization=organization,
                user=user,
                channel=channel,
                admin=True,
            )
        )
        return refusal_reply(reason)

    async def _admitted(
        self, destination: AdminDestination, organization: str, user: str, channel: str | None
    ) -> str | Refusal:
        if organization != destination.organization_id or (
            channel is not None and channel != destination.slack_channel
        ):
            return Refusal.WORKSPACE
        return await approval_basis(
            destination.approvers(REPAIR_KIND), organization, user, self._records, ADMIN_GROUP_SCOPE
        )

    async def click(self, click: SlackClick, destination: AdminDestination) -> str:
        """Decide a button click on an administrator post."""
        organization, user = click.organization, click.user
        try:
            token = verify_action_token(click.value, self._key)
        except TokenRefused as refused:
            expired = refused.reason == TokenRefusal.EXPIRED
            reason = Refusal.EXPIRED if expired else Refusal.UNVERIFIED
            return await self._refuse(reason, organization, user, channel=click.channel)
        basis = await self._admitted(destination, organization, user, click.channel)
        if isinstance(basis, Refusal):
            return await self._refuse(basis, organization, user, token.tenant, click.channel)
        if (
            token.alert_subject not in (LIMIT_ALERT, CI_BINDING_ALERT)
            or click.action not in token.actions
            or click.action not in (GRANT_LIMIT, DENY_LIMIT)
        ):
            return await self._refuse(
                Refusal.NOT_PERMITTED, organization, user, token.tenant, click.channel
            )
        decided: Awaitable[LimitDecisionOutcome | CiBindingOutcome]
        if token.alert_subject == CI_BINDING_ALERT:
            decided = self._platform.decide_ci_binding(
                CiBindingDecision(
                    tenant=token.tenant,
                    repository_id=token.alert_id,
                    approve=click.action == GRANT_LIMIT,
                    actor=click.actor,
                    actor_type=SLACK_ADMIN_ACTOR_TYPE,
                    principal=slack_principal(organization, user),
                    channel=click.channel,
                    message_ts=click.message_ts,
                    message_blocks=list(click.message_blocks),
                )
            )
        else:
            decided = self._platform.decide_limit_grant(
                LimitDecision(
                    tenant=token.tenant,
                    request_id=token.alert_id,
                    approve=click.action == GRANT_LIMIT,
                    actor=click.actor,
                    actor_type=SLACK_ADMIN_ACTOR_TYPE,
                    principal=slack_principal(organization, user),
                    basis=basis,
                    channel=click.channel,
                    message_ts=click.message_ts,
                    message_blocks=list(click.message_blocks),
                )
            )
        deciding = asyncio.ensure_future(decided)
        self._deciding.add(deciding)
        deciding.add_done_callback(self._deciding.discard)
        try:
            outcome = await asyncio.wait_for(asyncio.shield(deciding), timeout=self._bound)
        except TimeoutError:
            return PENDING_REPLY
        return outcome.reply

    async def command(self, form: Mapping[str, str], destination: AdminDestination) -> str:
        """Run an /adp-tenant command issued in the administrator channel."""
        organization = form.get("enterprise_id") or form.get("team_id") or ""
        user = form.get("user_id", "")
        channel = form.get("channel_id", "")
        basis = await self._admitted(destination, organization, user, channel)
        if isinstance(basis, Refusal):
            return await self._refuse(basis, organization, user, channel=channel)
        words = form.get("text", "").split()
        if words == ["onboard"]:
            expires = int(self._clock()) + VIEW_SECONDS
            view = onboarding_view(view_metadata(self._key, organization, user, expires))
            if await self._platform.open_view(form.get("trigger_id", ""), view):
                return ""
            return "The onboarding form could not be opened. Run the command again."
        request: model.TenantRequest | model.UpdateRequest
        if words[:1] == ["update"] and len(words) > 2 and TENANT_NAME.match(words[1]):
            from services.tenant_admin.requests import settings_update

            operation, tenant = model.UPDATE, words[1]
            try:
                settings = settings_update(words[2:])
            except ValueError as exc:
                return f"The update of tenant {tenant} was refused. {exc}"
            request = model.UpdateRequest(
                tenant, slack_actor(organization, user), model.SLACK, settings=settings
            )
        elif len(words) == 2 and words[0] in _LIFECYCLE and TENANT_NAME.match(words[1]):
            operation, tenant = _LIFECYCLE[words[0]], words[1]
            request = model.TenantRequest(tenant, slack_actor(organization, user), model.SLACK)
        else:
            return USAGE
        approval = (
            model.Approval("", slack_principal(organization, user), model.SLACK)
            if operation in _DESTRUCTIVE
            else None
        )
        try:
            await self._platform.start(operation, request, approval)
        except Exception as exc:  # noqa: BLE001
            log.error("the %s of tenant %s did not start: %s", operation, tenant, exc)
            return f"The {operation} of tenant {tenant} did not start ({type(exc).__name__})."
        if approval is not None:
            return (
                f"Your approval of the {operation} of tenant {tenant} is recorded. It runs once "
                f"enough distinct administrators approve, each with `{ADMIN_COMMAND} "
                f"{words[0]} {tenant}`. The result is posted in this channel."
            )
        return f"{_GERUNDS[operation]} tenant {tenant}. The result is posted in this channel."

    async def submission(
        self, payload: Mapping[str, Any], destination: AdminDestination
    ) -> AdminOutcome:
        """Start the onboarding a submitted form asks for, or answer its errors."""
        view = payload.get("view") or {}
        if view.get("callback_id") != ONBOARD_VIEW:
            return AdminOutcome()
        user_entry = payload.get("user") or {}
        organization = str(
            (payload.get("enterprise") or {}).get("id") or user_entry.get("team_id") or ""
        )
        user = str(user_entry.get("id") or "")
        metadata = str(view.get("private_metadata") or "")
        if not _metadata_valid(self._key, metadata, organization, user, self._clock()):
            await self._refuse(Refusal.UNVERIFIED, organization, user)
            return _form_errors({TENANT_BLOCK: "This form could not be verified. Open it again."})
        basis = await self._admitted(destination, organization, user, None)
        if isinstance(basis, Refusal):
            return _form_errors({TENANT_BLOCK: await self._refuse(basis, organization, user)})
        values = (view.get("state") or {}).get("values") or {}
        read = onboarding_request(values)
        if isinstance(read, dict):
            return _form_errors(read)
        tenant, identity = read
        request = model.OnboardRequest(
            tenant=tenant,
            actor=slack_actor(organization, user),
            channel=model.SLACK,
            upload_identity=identity,
        )
        try:
            await self._platform.start(model.ONBOARD, request, None)
        except Exception as exc:  # noqa: BLE001
            log.error("the onboarding of tenant %s did not start: %s", tenant, exc)
            return _form_errors({TENANT_BLOCK: "The onboarding did not start. Submit again."})
        return AdminOutcome(response={"response_action": "clear"})


class TemporalPlatformOperations:
    """Start and signal the management plane's workflows over a platform namespace client, and
    open a form through the Slack posting service."""

    def __init__(self, client: Any, open_view: Callable[[str, dict[str, Any]], bool]) -> None:
        self._client = client
        self._open_view = open_view

    async def decide_limit_grant(self, decision: LimitDecision) -> LimitDecisionOutcome:
        from services.tenant_admin.requests import decide_limit_grant

        return await decide_limit_grant(self._client, decision)

    async def decide_ci_binding(self, decision: CiBindingDecision) -> CiBindingOutcome:
        from services.tenant_admin.ci_bindings import decide_ci_binding

        return await decide_ci_binding(self._client, decision)

    async def start(
        self,
        operation: str,
        request: model.TenantRequest | model.OnboardRequest | model.UpdateRequest,
        approval: model.Approval | None,
    ) -> None:
        from services.tenant_admin.requests import request_operation
        from services.tenant_admin.workflows import OPERATION_WORKFLOWS

        await request_operation(
            self._client, OPERATION_WORKFLOWS[operation], request, approval=approval
        )

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> bool:
        return await asyncio.to_thread(self._open_view, trigger_id, view)
