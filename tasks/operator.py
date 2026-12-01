"""Operator commands that take the Slack tenant job and limit actions from the shell."""

from __future__ import annotations

import shlex

from invoke import Exit, task

from tasks._host import _CONTEXT_HELP, _TENANT_HELP, _run_scripted


@task(
    help={
        "pause": "Park all of the tenant's jobs, so intake defers every ticket.",
        "resume": "Resume the tenant's jobs and start intake again.",
        "local": "Run on the host instead of the activity worker pod.",
        "tenant": _TENANT_HELP,
        "context": _CONTEXT_HELP,
    }
)
def tenant_jobs(c, pause=False, resume=False, local=False, tenant="", context=""):
    """Pause or resume a tenant's jobs, as Park all jobs and Resume jobs do in Slack."""
    if pause == resume:
        raise Exit("pass exactly one of --pause or --resume")
    flag = "--pause" if pause else "--resume"
    _run_scripted(
        c, f"python -m scripts.tenant_jobs {flag}", local=local, tenant=tenant, context=context
    )


@task(
    help={
        "request": "Request a limit increase.",
        "approve": "Approve the pending request --request-id names.",
        "deny": "Deny the pending request --request-id names.",
        "limit": "The limit to raise with --request, for example IMPLEMENTATION_MAX_COST_USD.",
        "amount": "How much more of the limit to request.",
        "execution_id": "The run a run limit raises.",
        "usage": "The run's usage of a run limit, shown to the administrators.",
        "request_id": "The request ID the administrators' alert names.",
        "local": "Run on the host instead of the activity worker pod.",
        "tenant": _TENANT_HELP,
        "context": _CONTEXT_HELP,
    }
)
def limit_grant(
    c,
    request=False,
    approve=False,
    deny=False,
    limit="",
    amount=0.0,
    execution_id="",
    usage="",
    request_id="",
    local=False,
    tenant="",
    context="",
):
    """Request a limit increase, or approve or deny one, as the Slack limit buttons do."""
    if [request, approve, deny].count(True) != 1:
        raise Exit("pass exactly one of --request, --approve, or --deny")
    if request:
        flags = f"--request --limit {shlex.quote(limit)} --amount {float(amount)}"
        flags += f" --execution-id {shlex.quote(execution_id)}" if execution_id else ""
        flags += f" --usage {float(usage)}" if usage != "" else ""
    else:
        flags = f"{'--approve' if approve else '--deny'} --request-id {shlex.quote(request_id)}"
    _run_scripted(
        c, f"python -m scripts.limit_grant {flags}", local=local, tenant=tenant, context=context
    )
