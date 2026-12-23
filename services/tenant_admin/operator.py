"""The operator fallback of the administrators' Slack actions.

Run as `python -m services.tenant_admin.operator`.

In AWS it runs as a one-shot ECS task of the tenant-admin-operator task definition, whose entry
point is this module, so a caller names only its arguments. The operator's workstation passes
OPERATOR_IDENTITY, a presigned sts:GetCallerIdentity request that also signs the x-adp-command
header, the digest of the command's arguments. The task sends that request to STS, which answers
the ARN of the principal that signed it only while the signature holds, so a request signed for
another command, or altered, is refused. The ARN must be one the administrator registry names.
Only then does the task start or signal the management plane's workflow in the platform
namespace, as that administrator, with the ARN recorded as the approving principal.

In the local stack, which has no AWS identity, --local-user starts the same workflows directly
against local Temporal as the principal local:<user>, which the registry maps like any other.
It is refused wherever TENANT_ADMIN_AWS is set.

Commands:

- onboard --tenant T --principal-arn ARN [--principal-arn ...] [--source-identity S ...]
- update --tenant T --setting NAME=VALUE [--setting ...], where an empty value unsets the setting
- disable|enable|remove|purge --tenant T
- limit-grant --tenant T --request-id R (--approve [--amount A] | --deny)
- ci-binding --tenant T --repository-id R (--approve | --deny)

A removal or purge counts the operator as one approving administrator, so issuing it again as
another administrator approves it.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import re
import sys
from collections.abc import Callable, Sequence
from typing import Any, NoReturn
from urllib.parse import urlsplit
from xml.parsers import expat

import httpx

from services.tenant_admin import model
from services.tenant_admin.administrators import AdministratorRegistry, local_principal
from services.tenant_admin.limit_grants import LimitDecision

IDENTITY_ENV = "OPERATOR_IDENTITY"
COMMAND_HEADER = "x-adp-command"
STS_BODY = "Action=GetCallerIdentity&Version=2011-06-15"
STS_NAMESPACE = "{https://sts.amazonaws.com/doc/2011-06-15/}"
STS_TIMEOUT_SECONDS = 10.0
LOG = "[tenant-admin]"
EXIT_REFUSED = 2
LIFECYCLE = (model.DISABLE, model.ENABLE, model.REMOVE, model.PURGE, model.BREAK_LEASE)
_DESTRUCTIVE = (model.REMOVE, model.PURGE)
CI_BINDING = "ci-binding"
_STS_HOST = re.compile(r"^sts(-fips)?\.(?P<region>[a-z0-9-]+)\.amazonaws\.com$")


class OperatorRefused(Exception):
    """The operator's identity did not verify, or names no administrator."""


def command_digest(argv: Sequence[str]) -> str:
    return hashlib.sha256("\0".join(argv).encode()).hexdigest()


def presign_identity(credentials: Any, region: str, argv: Sequence[str]) -> str:
    """Sign sts:GetCallerIdentity for ``argv`` with the operator's credentials, for
    OPERATOR_IDENTITY. The request carries no credential, and STS honours it for 15 minutes."""
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    request = AWSRequest(
        method="POST",
        url=f"https://sts.{region}.amazonaws.com/",
        data=STS_BODY,
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            COMMAND_HEADER: command_digest(argv),
        },
    )
    SigV4Auth(credentials, "sts", region).add_auth(request)
    signed = {"url": request.url, "headers": dict(request.headers.items()), "body": STS_BODY}
    return base64.b64encode(json.dumps(signed).encode()).decode()


def _refuse_declaration(*_: object) -> NoReturn:
    raise expat.ExpatError("the answer declares a document type or an entity")


def _sts_arn(document: str) -> str:
    """Return the text of the first Arn element in the STS namespace, or an empty string.

    The parser refuses a document type or entity declaration, so the answer cannot expand an
    entity or reach an external resource.
    """
    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartDoctypeDeclHandler = _refuse_declaration
    parser.EntityDeclHandler = _refuse_declaration
    parser.ExternalEntityRefHandler = _refuse_declaration
    arn_element = f"{STS_NAMESPACE[1:]}Arn"
    text: list[str] = []
    reading = found = False

    def start(name: str, _attributes: object) -> None:
        nonlocal reading, found
        reading = not found and name == arn_element
        found = found or reading

    def end(_name: str) -> None:
        nonlocal reading
        reading = False

    def characters(data: str) -> None:
        if reading:
            text.append(data)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    parser.Parse(document, True)
    return "".join(text)


def verify_identity(
    encoded: str,
    argv: Sequence[str],
    *,
    region: str,
    post: Callable[..., Any] | None = None,
) -> str:
    """Return the ARN of the principal that signed the request for ``argv``, or refuse."""
    try:
        signed = json.loads(base64.b64decode(encoded, validate=True))
        url, headers, body = signed["url"], signed["headers"], signed["body"]
    except (ValueError, TypeError, KeyError) as exc:
        raise OperatorRefused("OPERATOR_IDENTITY is not a presigned identity request") from exc
    if not isinstance(headers, dict) or body != STS_BODY:
        raise OperatorRefused("the identity request is not sts:GetCallerIdentity")
    parts = urlsplit(str(url))
    host = _STS_HOST.match(parts.hostname or "")
    if parts.scheme != "https" or host is None or host["region"] != region or parts.path != "/":
        raise OperatorRefused(f"the identity request is not addressed to STS in {region}")
    lowered = {str(name).lower(): str(value) for name, value in headers.items()}
    signed_headers = lowered.get("authorization", "").partition("SignedHeaders=")[2]
    if COMMAND_HEADER not in signed_headers.split(",")[0].split(";"):
        raise OperatorRefused("the identity request does not sign the command")
    if lowered.get(COMMAND_HEADER) != command_digest(argv):
        raise OperatorRefused("the identity request was signed for another command")
    try:
        send = post or httpx.post
        response = send(str(url), content=body, headers=headers, timeout=STS_TIMEOUT_SECONDS)
    except httpx.HTTPError as exc:
        raise OperatorRefused(f"STS did not answer ({type(exc).__name__})") from exc
    if response.status_code != 200:
        raise OperatorRefused(f"STS refused the identity request with HTTP {response.status_code}")
    try:
        arn = _sts_arn(response.text)
    except expat.ExpatError as exc:
        raise OperatorRefused("STS answered without an identity") from exc
    if not arn:
        raise OperatorRefused("STS answered without an identity")
    return arn


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="services.tenant_admin.operator")
    parser.add_argument("--local-user", default="", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    onboard = commands.add_parser(model.ONBOARD)
    onboard.add_argument("--tenant", required=True)
    onboard.add_argument("--principal-arn", action="append", required=True, dest="principals")
    onboard.add_argument("--source-identity", action="append", default=[], dest="sources")
    onboard.add_argument("--setting", action="append", default=[], dest="settings")
    update = commands.add_parser(model.UPDATE)
    update.add_argument("--tenant", required=True)
    update.add_argument("--setting", action="append", required=True, dest="settings")
    for name in LIFECYCLE:
        commands.add_parser(name).add_argument("--tenant", required=True)
    grant = commands.add_parser("limit-grant")
    grant.add_argument("--tenant", required=True)
    grant.add_argument("--request-id", required=True)
    decision = grant.add_mutually_exclusive_group(required=True)
    decision.add_argument("--approve", action="store_true")
    decision.add_argument("--deny", action="store_true")
    grant.add_argument("--amount", type=float, default=0.0)
    binding = commands.add_parser(CI_BINDING)
    binding.add_argument("--tenant", required=True)
    binding.add_argument("--repository-id", required=True)
    binding_decision = binding.add_mutually_exclusive_group(required=True)
    binding_decision.add_argument("--approve", action="store_true")
    binding_decision.add_argument("--deny", action="store_true")
    return parser


async def run(
    args: argparse.Namespace, principal: str, *, registry: AdministratorRegistry, client: Any
) -> int:
    """Act as the administrator ``principal`` names, or refuse a principal no administrator
    holds."""
    from services.tenant_admin.requests import (
        decide_limit_grant,
        request_operation,
        settings_update,
    )
    from services.tenant_admin.workflows import OPERATION_WORKFLOWS

    administrator = await asyncio.to_thread(registry.by_principal, principal)
    if administrator is None:
        raise OperatorRefused(f"{principal} is no administrator the administrator registry names")
    actor = administrator.id
    if args.command == "limit-grant":
        outcome = await decide_limit_grant(
            client,
            LimitDecision(
                tenant=args.tenant,
                request_id=args.request_id,
                approve=args.approve,
                actor=actor,
                actor_type=model.OPERATOR,
                principal=principal,
                basis="command",
                amount=args.amount,
            ),
        )
        print(f"{LOG} {outcome.reply}")
        return 0 if outcome.applied else 1
    if args.command == CI_BINDING:
        from services.tenant_admin import ci_bindings

        binding = await ci_bindings.decide_ci_binding(
            client,
            ci_bindings.CiBindingDecision(
                tenant=args.tenant,
                repository_id=args.repository_id,
                approve=args.approve,
                actor=actor,
                actor_type=model.OPERATOR,
                principal=principal,
            ),
        )
        print(f"{LOG} {binding.reply}")
        return 0 if binding.applied else 1
    request: model.TenantRequest | model.OnboardRequest | model.UpdateRequest
    if args.command == model.UPDATE:
        try:
            settings = settings_update(args.settings)
        except ValueError as exc:
            raise OperatorRefused(str(exc)) from exc
        request = model.UpdateRequest(args.tenant, actor, model.OPERATOR, settings=settings)
    elif args.command == model.ONBOARD:
        try:
            settings = settings_update(args.settings) if args.settings else {}
        except ValueError as exc:
            raise OperatorRefused(str(exc)) from exc
        if unset := sorted(name for name, value in settings.items() if not value):
            raise OperatorRefused(f"onboarding sets no empty setting: {', '.join(unset)}")
        request = model.OnboardRequest(
            tenant=args.tenant,
            actor=actor,
            channel=model.OPERATOR,
            upload_identity=model.UploadIdentity(
                principal_arns=tuple(args.principals), source_identities=tuple(args.sources)
            ),
            settings=settings,
        )
    else:
        request = model.TenantRequest(args.tenant, actor, model.OPERATOR)
    approval = (
        model.Approval("", principal, model.OPERATOR) if args.command in _DESTRUCTIVE else None
    )
    handle = await request_operation(
        client, OPERATION_WORKFLOWS[args.command], request, approval=approval
    )
    print(f"{LOG} the {args.command} of tenant {args.tenant} runs as workflow {handle.id}")
    return 0


async def _main(argv: Sequence[str]) -> int:
    from scripts.config import get_settings, to_host_hostport
    from scripts.tenant_registry import RegistryStore

    from services import temporal_client
    from services.orchestration.task_queues import PLATFORM_NAMESPACE

    args = parser().parse_args(argv)
    settings = get_settings()
    if args.local_user:
        if settings.tenant_admin_aws:
            raise OperatorRefused("--local-user serves only the local stack")
        from pathlib import Path

        from services.tenant_admin.local import DirectoryObjects
        from services.tenant_admin.worker import LOCAL_REGISTRY_BUCKET

        objects: Any = DirectoryObjects(Path(settings.tenant_admin_registry_root))
        registry = AdministratorRegistry(objects, LOCAL_REGISTRY_BUCKET)
        principal = local_principal(args.local_user)
        host = to_host_hostport(settings.temporal_host)
    else:
        import os

        principal = verify_identity(
            os.environ.get(IDENTITY_ENV, ""), list(argv), region=settings.aws_region
        )
        store = RegistryStore.from_settings(settings)
        registry = AdministratorRegistry(store.client, store.bucket)
        host = settings.temporal_host
    client = await temporal_client.connect(host, settings, namespace=PLATFORM_NAMESPACE)
    return await run(args, principal, registry=registry, client=client)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return asyncio.run(_main(list(sys.argv[1:] if argv is None else argv)))
    except OperatorRefused as exc:
        print(f"{LOG} refused: {exc}")
        return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
