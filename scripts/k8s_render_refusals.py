"""The render's refusals of a local tenant set that would let one tenant act as another."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

PLATFORM_REVIEW_SIGNING_KEY_FILE = "review-signing-key"
REVIEW_SIGNING_KEY_ENV = "REVIEW_SIGNING_KEY"
REPO_INTELLIGENCE_CALLER_ENV = "REPO_INTELLIGENCE_TOKEN"
SHARED_SLACK_SECRETS = frozenset(
    {"SLACK_SHARED_BOT_TOKEN", "SLACK_SHARED_SIGNING_SECRET", "SLACK_SHARED_APP_TOKEN"}
)
UNSHARED_SLACK_SETTINGS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ESCALATION_ACTION_KEY")


def _refuse_platform_review_signing_key(directory: Path) -> None:
    if (directory / PLATFORM_REVIEW_SIGNING_KEY_FILE).exists():
        raise ValueError(
            f"config/local/{PLATFORM_REVIEW_SIGNING_KEY_FILE} holds a platform review signing "
            "key, and each tenant's review worker signs with a key of its own. Set "
            "REVIEW_SIGNING_KEY in each tenant's settings file, "
            f"config/local/tenants/<tenant>.env, and remove "
            f"config/local/{PLATFORM_REVIEW_SIGNING_KEY_FILE}"
        )


@dataclass(frozen=True)
class TicketStore:
    repo_root: str
    bucket: str
    prefix: str


def ticket_store(bundle: Mapping[str, str]) -> TicketStore:
    """Return the rebar store that the tenant's tickets.yaml names."""
    raw = yaml.safe_load(bundle.get("tickets.yaml") or "") or {}
    backend, store = raw.get("backend") or {}, raw.get("store") or {}
    return TicketStore(
        repo_root=str(backend.get("repo_root") or "").strip().rstrip("/"),
        bucket=str(store.get("bucket") or "").strip(),
        prefix=str(store.get("prefix") or "").strip().strip("/"),
    )


def refuse_shared_stores(stores: Mapping[str, TicketStore]) -> None:
    """Refuse a rebar ticket store outside its tenant's workspace or outside its tenant's folder
    tenants/<tenant>/ of the bucket, so no two tenants' stores overlap."""
    from scripts.tenant_render import tenant_root

    for tenant, store in stores.items():
        root = tenant_root(tenant)
        if not store.repo_root.startswith(f"{root}/"):
            raise ValueError(
                f"tenant {tenant} keeps its rebar ticket store at {store.repo_root or 'no path'}, "
                f"outside its workspace {root}. Set backend.repo_root under {root} in its "
                "tickets.yaml"
            )
        folder = f"tenants/{tenant}"
        if store.bucket and not store.prefix.startswith(f"{folder}/"):
            raise ValueError(
                f"tenant {tenant} syncs its rebar ticket store to prefix "
                f"{store.prefix or '(root)'} of bucket {store.bucket}, outside its folder "
                f"{folder}/. Set store.prefix to {folder}/tickets in its tickets.yaml"
            )


def _refuse_shared_schedules(pod_env: Mapping[str, Mapping[str, str]]) -> None:
    seen: dict[str, str] = {}
    for tenant, values in pod_env.items():
        schedule = values.get("INTAKE_SCHEDULE_ID", "")
        if not schedule:
            continue
        if schedule in seen:
            raise ValueError(
                f"tenants {seen[schedule]} and {tenant} share INTAKE_SCHEDULE_ID {schedule}, so "
                "each worker would replace the other's intake schedule"
            )
        seen[schedule] = tenant


def _repo_intelligence_credential(name: str) -> bool:
    """Return whether the setting is a repository intelligence token or the token key."""
    from services.repository_intelligence.tenant_tokens import ENV_PREFIX

    return name == REPO_INTELLIGENCE_CALLER_ENV or name.startswith(ENV_PREFIX)


def _refuse_shared_slack_credentials(
    pod_env: Mapping[str, Mapping[str, str]],
) -> None:
    """Refuse two tenants holding one Slack credential, as either could act as the other."""
    for setting in UNSHARED_SLACK_SETTINGS:
        holders: dict[str, list[str]] = {}
        for name, values in pod_env.items():
            value = (values.get(setting) or "").strip()
            if value:
                holders.setdefault(value, []).append(name)
        shared = [sorted(names) for names in holders.values() if len(names) > 1]
        if shared:
            raise ValueError(
                f"tenants {', '.join(shared[0])} share one {setting}. Give each tenant its own "
                "in config/local/tenants/<tenant>.env"
            )


def _refuse_claim_clashes(platform_dir: Path, backends: Mapping[str, str]) -> None:
    """Refuse two tenants naming one value only one tenant may hold, such as a Slack channel."""
    from services.integration.tenant_claims import bundle_claims, find_clashes

    from scripts.tenant_config import tenant_files

    claims = {
        name: bundle_claims(tenant_files(platform_dir / "tenants" / name), backend)
        for name, backend in backends.items()
    }
    clashes = find_clashes(claims)
    if clashes:
        raise ValueError(
            f"{clashes[0]}. Give each tenant a value of its own in config/local/tenants/<tenant>/"
        )


def _refuse_invalid_registries(
    platform_dir: Path,
    tenant: str,
    bundle: Mapping[str, str],
    platform_env: Mapping[str, str | None],
) -> None:
    """Refuse a tenant registries.yaml the platform file does not admit, and an external registry
    whose bot token the tenant broker does not hold."""
    from services.integration.credentials import ConfigError
    from services.orchestration.gates.registry_mirrors import (
        EXTERNAL,
        RegistryConfigError,
        parse_texts,
    )
    from services.tenant_broker.registry_tokens import BOT_CREDENTIAL_SETTING

    platform = platform_dir / "registries.yaml"
    if not platform.is_file():
        return
    try:
        config = parse_texts(platform.read_text(encoding="utf-8"), bundle.get("registries.yaml"))
    except (ConfigError, RegistryConfigError) as exc:
        raise ValueError(f"tenant {tenant}: {exc}") from exc
    if config.mode == EXTERNAL and not (platform_env.get(BOT_CREDENTIAL_SETTING) or "").strip():
        raise ValueError(
            f"the platform registries.yaml is in external mode and config/local/platform.env "
            f"sets no {BOT_CREDENTIAL_SETTING}, the token of the registry's bot user that the "
            "tenant broker issues each run's registry token from"
        )


def _refuse_gateway_tokens(pod_env: Mapping[str, Mapping[str, str]]) -> None:
    """Refuse a tenant without its own MCP gateway token, or two tenants sharing one.

    Each tenant's gateway accepts only its tenant's token, so a shared token would open every
    sharing tenant's gateway to the holder.
    """
    holders: dict[str, list[str]] = {}
    for name, values in pod_env.items():
        token = (values.get("MCP_GATEWAY_TOKEN") or "").strip()
        if not token:
            raise ValueError(
                f"tenant {name} has no MCP_GATEWAY_TOKEN. Set a token of its own in "
                f"config/local/tenants/{name}.env, for example the output of "
                "`openssl rand -hex 32`"
            )
        holders.setdefault(token, []).append(name)
    shared = [sorted(names) for names in holders.values() if len(names) > 1]
    if shared:
        raise ValueError(
            f"tenants {', '.join(shared[0])} share one MCP_GATEWAY_TOKEN. Give each tenant a "
            "token of its own in config/local/tenants/<tenant>.env"
        )


def _refuse_review_signing_keys(keys: Mapping[str, str], signing: Mapping[str, bool]) -> None:
    """Refuse a signing tenant without a review signing key, or two tenants sharing one."""
    for name, key in keys.items():
        if signing[name] and not key:
            raise ValueError(
                f"tenant {name} has no {REVIEW_SIGNING_KEY_ENV}, the private key its review "
                f"worker signs verdicts with. Set it in config/local/tenants/{name}.env to a key "
                f"that review-trust-root.yaml lists as an active key of tenant {name}, or set "
                "REVIEW_SIGNING_ENABLED=false"
            )
    holders: dict[str, list[str]] = {}
    for name, key in keys.items():
        if key:
            holders.setdefault(key, []).append(name)
    shared = [sorted(names) for names in holders.values() if len(names) > 1]
    if shared:
        raise ValueError(
            f"tenants {', '.join(shared[0])} share one {REVIEW_SIGNING_KEY_ENV}. Give each tenant "
            "a review signing key of its own in config/local/tenants/<tenant>.env"
        )
