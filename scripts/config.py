from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse, urlunparse

from pydantic import ValidationInfo, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from scripts.build_id import recorded_build_id
from scripts.env_file import PLATFORM_ENV_FILE, platform_env_path, tenant_env_path
from scripts.tenant_settings import TENANT_OWNED_SETTINGS as TENANT_OWNED_SETTINGS
from scripts.tenant_settings import TENANT_SETTINGS as TENANT_SETTINGS
from scripts.tenant_settings import WEBHOOK_SIGNING_SETTINGS as WEBHOOK_SIGNING_SETTINGS
from scripts.tenant_settings import PlatformSettingError as PlatformSettingError
from scripts.tenant_settings import refuse_platform_settings as refuse_platform_settings
from scripts.tenant_settings import tenant_may_set as tenant_may_set


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    log_level: str = "INFO"

    database_url: str = (
        "postgresql+asyncpg://platform:change-me-locally@postgres:5432/agent_platform"
    )
    database_pool_size: int = 5
    database_pool_max_overflow: int = 10
    database_iam_auth: bool = False

    temporal_host: str = "localhost:7233"
    temporal_tls_ca: str = ""
    temporal_tls_server_name: str = ""
    temporal_task_queue: str = "agent-platform"
    review_task_queue: str = "agent-platform-review"
    agent_build_id: str = recorded_build_id()
    worker_deployment_name: str = "agent-platform"
    worker_versioning_enabled: bool = True
    workflow_execution_timeout_seconds: float = 3600.0
    draft_pr_execution_timeout_seconds: float = 86400.0
    bind_host: str = "127.0.0.1"
    server_tls: bool = False
    server_tls_dir: str = ""
    server_tls_certificate_file: str = ""
    server_tls_key_file: str = ""
    health_heartbeat_file: str = ""
    health_heartbeat_interval_seconds: float = 15.0

    litellm_base_url: str = "https://localhost:4443"
    litellm_master_key: str = "change-me-locally"
    run_model_budget_usd: float = 5.0
    run_model_access_ttl_seconds: int = 86400
    tenant_model_budget_usd: float = 500.0
    tenant_model_budget_duration: str = "30d"
    tenant_model_rpm_limit: int = 0
    tenant_model_tpm_limit: int = 200000
    limit_grant_step_percent: float = 25.0
    limit_grant_period_percent: float = 100.0

    rebar_llm_base_url: str = "https://localhost:4443"
    rebar_llm_api_key: str = "change-me-locally"
    rebar_llm_model_provider: str = "openai-chat"
    rebar_llm_max_tokens: int = 8192
    rebar_llm_temperature: float = 0.0
    rebar_review_native: bool = True
    review_signing_enabled: bool = True
    review_signing_key: str = ""
    review_signing_key_path: str = ""
    review_trust_root_path: str = ""
    authorship_signing_enabled: bool = True
    authorship_identity_id: str = ""
    authorship_signing_key: str = ""
    authorship_signing_key_path: str = ""
    repair_analysis_use_llm: bool = True

    evidence_object_store_enabled: bool = False
    evidence_object_store_endpoint_url: str = ""
    evidence_object_store_bucket: str = ""
    evidence_object_store_region: str = ""
    evidence_object_store_access_key: str = ""
    evidence_object_store_secret_key: str = ""
    sandbox_transfer_bucket: str = ""
    sandbox_transfer_endpoint_url: str = ""
    sandbox_transfer_region: str = ""
    sandbox_transfer_access_key: str = ""
    sandbox_transfer_secret_key: str = ""
    evidence_object_lock_mode: str = "COMPLIANCE"
    evidence_retention_days: int = 2555
    evidence_retention_classification_days: Annotated[dict[str, int], NoDecode] = {}

    slack_webhook_url: str = ""
    slack_bot_token: str = ""
    slack_app_token: str = ""
    slack_shared_bot_token: str = ""
    slack_posting_url: str = ""
    slack_posting_token_file: str = ""
    slack_posting_ca_file: str = ""
    escalation_action_key: str = ""
    alert_email_from: str = ""
    alert_email_to: str = ""
    alert_email_transport: Literal["smtp", "sns"] = "smtp"
    alert_email_topic_arn: str = ""
    admin_alert_topic_arn: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = False
    smtp_username: str = ""
    smtp_password: str = ""
    deployment_posture: Literal["host", "deployed"] = "host"

    aws_profile: str = "agentic-platform"
    aws_region: str = "us-east-1"
    aws_use_fips_endpoint: bool = False
    bedrock_runtime_endpoint: str = "com.amazonaws.us-east-1.bedrock-runtime"
    bedrock_runtime_host: str = "bedrock-runtime.us-east-1.amazonaws.com"
    bedrock_endpoint_url: str = ""
    bedrock_connectivity_provider: str = "jumphost"

    jumphost_name: str = ""
    jumphost_env: str = ""
    jumphost_connect_script: str = ""
    jumphost_session_duration_seconds: int = 0
    jumphost_keepalive_seconds: int = 0
    ssh_bastion_target: str = ""
    bedrock_tunnel_local_port: int = 8444

    aws_login_command: str = ""
    aws_login_session_seconds: int = 43200
    aws_login_static_passthrough: bool = False
    aws_credentials_warn_seconds: int = 900
    aws_credentials_file: str = ""
    local_publish_max_age_hours: int = 0
    publish_build_jobs: str = "auto"

    k8s_context: str = "docker-desktop"
    k8s_namespace: str = "agentic-dev-platform"
    k8s_compose_address: str = "host.docker.internal"
    k8s_image_load: str = "shared"
    k8s_image_load_target: str = ""

    @field_validator(
        "jumphost_session_duration_seconds",
        "jumphost_keepalive_seconds",
        "execution_orphan_grace_seconds",
        "aws_login_session_seconds",
        "aws_credentials_warn_seconds",
        "local_publish_max_age_hours",
        mode="before",
    )
    @classmethod
    def _blank_optional_int_to_default(cls, value: object, info: ValidationInfo) -> object:
        if info.field_name is not None and (value is None or value == ""):
            return cls.model_fields[info.field_name].default
        return value

    @field_validator("aws_login_session_seconds")
    @classmethod
    def _session_token_duration(cls, value: int) -> int:
        if not 900 <= value <= 129600:
            raise ValueError(
                "AWS_LOGIN_SESSION_SECONDS must be between 900 and 129600, the range "
                "sts:GetSessionToken accepts"
            )
        return value

    @field_validator("tenant_destruction_approvers")
    @classmethod
    def _at_least_one_approver(cls, value: int) -> int:
        if value < 1:
            raise ValueError("TENANT_DESTRUCTION_APPROVERS must be at least 1")
        return value

    @field_validator("k8s_image_load")
    @classmethod
    def _known_image_load(cls, value: str) -> str:
        method = value.strip().lower() or "shared"
        if method not in K8S_IMAGE_LOAD_METHODS:
            raise ValueError(
                f"K8S_IMAGE_LOAD must be one of {', '.join(K8S_IMAGE_LOAD_METHODS)}, got {value!r}"
            )
        return method

    @field_validator("log_level")
    @classmethod
    def _known_log_level(cls, value: str) -> str:
        name = value.strip().upper()
        if name not in logging.getLevelNamesMapping():
            raise ValueError(f"unknown LOG_LEVEL {value!r}")
        return name

    @field_validator("evidence_retention_classification_days", mode="before")
    @classmethod
    def _parse_classification_retention(cls, value: object) -> object:
        if isinstance(value, dict) or not value:
            return value or {}
        from services.review.classification import validate_classification

        parsed: dict[str, int] = {}
        for item in str(value).replace("\n", ",").split(","):
            entry = item.strip()
            if not entry:
                continue
            key, sep, days = entry.partition(":")
            key, days = key.strip(), days.strip()
            if not sep or not days.isdigit():
                raise ValueError(
                    f"invalid EVIDENCE_RETENTION_CLASSIFICATION_DAYS entry {entry!r}. "
                    "expected classification:days"
                )
            parsed[validate_classification(key)] = int(days)
        return parsed

    opa_url: str = "http://localhost:8181"
    langfuse_host: str = "http://localhost:3000"
    langfuse_project_id: str = "agentic-dev-platform"

    postgres_host_port: int = 5432
    temporal_host_port: int = 7233
    litellm_host_port: int = 4443
    langfuse_web_host_port: int = 3000
    otel_grpc_host_port: int = 4317
    otel_http_host_port: int = 4318
    otel_metrics_host_port: int = 8889

    repo_intelligence_url: str = "https://localhost:8120"
    repo_intelligence_cbm_binary: str = ""
    repo_intelligence_token: str = ""
    repo_intelligence_token_key: str = ""

    coordination_url: str = ""
    mcp_allowed_hosts: str = ""
    mcp_gateway_token: str = ""
    repo_index_poll_interval_seconds: float = 30.0
    repo_index_worker_concurrency: int = 2

    jira_parked_status: str = ""

    ticket_backend: str = "jira"
    repository_root: str = "/repos"
    source_control_local_artifacts_root: str = ""
    source_control_local_operators: str = ""

    github_webhook_secret: str = ""
    jira_webhook_secret: str = ""
    slack_signing_secret: str = ""
    slack_shared_signing_secret: str = ""
    slack_shared_app_token: str = ""

    semgrep_binary: str = "semgrep"
    semgrep_config: str = ""
    trivy_binary: str = "trivy"
    scanner_execution: str = "subprocess"
    scan_scope: str = "changed"
    semgrep_image: str = (
        "docker.io/semgrep/semgrep:1.177.0"
        "@sha256:acaac22ffc7b7cc5926de0751b223bce0b2491c33d18422fa72f632c78d81198"
    )
    trivy_image: str = (
        "docker.io/aquasec/trivy:0.74.0"
        "@sha256:62b1e65e8869bc4b4c6aa4fa2b21595256c7c2f6018a9d9ad61caf87187c1969"
    )
    osv_scanner_image: str = (
        "ghcr.io/google/osv-scanner:v2.7.1"
        "@sha256:a70ffffc2bfd33482953e5d6b64c6fcdb30239717a07b0f0d3ab2859ce3e4cde"
    )
    security_blocking_threshold: str = "high"

    openhands_agent_server_image: str = (
        "ghcr.io/openhands/agent-server:1.66.0-python"
        "@sha256:a68ad4aca451bbc2b8fd39ef5003b47957347475d0356d2db479750378ddad46"
    )
    openhands_runtime_class: str = ""
    sandbox_node_pool: str = ""
    sandbox_tls_sidecar_image: str = ""
    openhands_sandbox_namespace: str = "agent-sandbox"
    openhands_server_port: int = 8000
    openhands_max_tool_calls: int = 60
    openhands_max_wall_clock_seconds: float = 1800.0
    openhands_in_cluster: bool = False
    coding_model: str = "coding-model"

    execution_workspace_root: str = ".agent-workspaces"
    implementation_max_cost_usd: float = 5.0
    implementation_max_llm_calls: int = 200
    implementation_max_tokens: int = 2_000_000
    sandbox_workspace_mount_path: str = "/workspace"
    sandbox_litellm_base_url: str = "https://litellm.agentic-dev-platform.svc.cluster.local:4443"
    gate_engine_execution: str = "subprocess"
    gate_engine_namespace: str = "agent-sandbox"
    gate_engine_builder_image: str = (
        "quay.io/buildah/stable:v1.43.5"
        "@sha256:7c2b605262748ace2c5c57c5550942d0adad57aec82ede3070927722306c0ffb"
    )
    gate_engine_root: str = "/workspaces/engines"
    gate_engine_images: dict[str, str] = {}
    runtime_images: dict[str, str] = {}
    image_scan_wait_seconds: int = 600
    tenant: str = ""
    tenants: str = ""
    tenant_config_bucket: str = ""
    tenant_upload_queue_url: str = ""
    tenant_signing_profile: str = ""
    tenant_kms_key_arn: str = ""
    tenant_config_refresh_seconds: int = 60
    image_watch_seconds: int = 300
    tenant_config_store_root: str = ""
    index_checkout_sync_seconds: int = 300
    # The distinct administrators who approve a tenant removal or purge before it runs.
    tenant_destruction_approvers: int = 2
    tenant_broker_url: str = ""
    tenant_broker_ca_file: str = ""
    tenant_admin_aws: dict[str, object] = {}
    tenant_admin_registry_root: str = ""
    # Signs the buttons of administrator posts. Only the inbound webhook and the management plane
    # hold it, so a tenant cannot mint an administrator decision.
    slack_platform_action_key: str = ""
    gate_registry_tls_verify: bool = True

    reap_schedule_id: str = "orphan-reaper"
    reap_schedule_interval_minutes: int = 60
    reap_schedule_dry_run: bool = False

    intake_schedule_id: str = ""
    intake_schedule_interval_seconds: int = 60
    intake_run_reviews: bool = False
    intake_run_policy: bool = False
    intake_run_approval: bool = False
    model_path_probe: bool = True

    max_concurrent_runs: int = 4
    max_parked_runs: int = 8
    execution_orphan_grace_seconds: int = 120

    dependency_detection_enabled: bool = False
    dependency_replan_attempts: int = 3

    def mcp_allowed_host_values(self) -> tuple[str, ...]:
        """Parse the Host header values the MCP gateway accepts, empty when unconfigured."""
        raw = self.mcp_allowed_hosts.replace("\n", ",").replace(";", ",")
        return tuple(entry.strip() for entry in raw.split(",") if entry.strip())

    def local_artifacts_root(self) -> str:
        """Return where the local backend writes its artifacts and done ledger.

        The default sits under the execution workspace root, which the workers and the host
        share through a mount, so operator-done reads what a worker wrote.
        """
        configured = self.source_control_local_artifacts_root.strip()
        return configured or f"{self.execution_workspace_root.rstrip('/')}/.agent-publish"


# shared: the cluster reads the Docker image store, as Docker Desktop does. kind: kind load
# docker-image into the cluster named by K8S_IMAGE_LOAD_TARGET. registry: push to the registry
# named by K8S_IMAGE_LOAD_TARGET, which the cluster pulls from.
K8S_IMAGE_LOAD_METHODS = ("shared", "kind", "registry")


# Each setting names the repositories.yaml field that replaced it.
REMOVED_SETTINGS = {
    "SOURCE_CONTROL_BACKEND": "each repository's backend",
    "SOURCE_CONTROL_LOCAL_REPOS": "the repositories with backend local",
    "SOURCE_CONTROL_LOCAL_ROOT": "REPOSITORY_ROOT and each local repository's path",
    "REPO_INTELLIGENCE_REPOS": "each repository's index flag",
    "REPO_INTELLIGENCE_REPO_ROOT": "each repository's index flag",
    "REPO_INTELLIGENCE_COMMIT": "each repository's index_ref",
    "GITHUB_DEFAULT_BASE_BRANCH": "defaults.default_branch and each repository's default_branch",
}


RETIRED_REGISTRY_CREDENTIAL_SETTING = "REGISTRY_TOKEN"
RETIRED_SETTINGS = {
    "ENVIRONMENT": (
        "A checkout reads config/local, and a deployed task reads PLATFORM_ENV_CONFIG_DIR."
    ),
    RETIRED_REGISTRY_CREDENTIAL_SETTING: (
        "The tenant broker issues each run's external registry token from REGISTRY_BOT_TOKEN, "
        "which only the broker holds."
    ),
}


PLATFORM_ENV_REFUSED_SETTINGS = (
    frozenset({"TENANT", "TENANTS", "REVIEW_SIGNING_KEY"})
    | TENANT_OWNED_SETTINGS
    | WEBHOOK_SIGNING_SETTINGS
)


def is_tenant_setting(name: str) -> bool:
    """Return whether only a tenant's settings may set the name, a suffixed secret included."""
    upper = name.upper()
    return upper in PLATFORM_ENV_REFUSED_SETTINGS or any(
        upper.startswith(f"{setting}_") for setting in WEBHOOK_SIGNING_SETTINGS
    )


class RemovedSettingError(RuntimeError):
    """Raised when the environment still sets a setting that repositories.yaml replaced."""


class TenantSettingError(RuntimeError):
    """Raised when the platform settings file sets a setting that belongs to one tenant."""


def settings_files(environ: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """Return config/local/platform.env and, when TENANT names a tenant, its settings file.

    A host command for one tenant reads the tenant's file after the platform file, so a tenant
    value replaces the platform value of the same name. The process environment replaces both.
    Only the files that exist are returned.
    """
    values = os.environ if environ is None else environ
    files = [platform_env_path()]
    tenant = values.get("TENANT", "").strip()
    if tenant:
        files.append(tenant_env_path(tenant))
    return tuple(path for path in files if path.is_file())


def _setting_names(env_files: Iterable[Path]) -> dict[str, str]:
    from dotenv import dotenv_values

    return {key.upper(): key for path in env_files for key in dotenv_values(path)}


def refuse_removed_settings(*env_files: str | Path) -> None:
    """Fail when the process environment or a settings file still sets a removed setting.

    Without env_files, the settings files this process reads are checked.
    """
    files = [Path(path) for path in env_files] or list(settings_files())
    present = _setting_names(path for path in files if path.exists())
    present.update({key.upper(): key for key in os.environ})
    retired = sorted(name for name in RETIRED_SETTINGS if name in present)
    if retired:
        reasons = " ".join(RETIRED_SETTINGS[name] for name in retired)
        raise RemovedSettingError(
            f"{', '.join(retired)} {'is' if len(retired) == 1 else 'are'} no longer read. "
            f"{reasons} Remove {'it' if len(retired) == 1 else 'them'} from the process "
            "environment and the settings files."
        )
    found = sorted(name for name in REMOVED_SETTINGS if name in present)
    if found:
        replacements = "; ".join(f"{name} by {REMOVED_SETTINGS[name]}" for name in found)
        raise RemovedSettingError(
            f"{', '.join(found)} {'is' if len(found) == 1 else 'are'} no longer read. "
            f"config/local/tenants/<tenant>/repositories.yaml replaces {replacements}. Remove "
            "them from the environment and the settings files, and configure the repositories "
            "from config/local/tenants/tenant.example/repositories.yaml."
        )


def refuse_tenant_settings(names: Iterable[str], source: str | Path = PLATFORM_ENV_FILE) -> None:
    """Refuse platform settings that name a setting only a tenant's settings file holds."""
    found = sorted({name.upper() for name in names if is_tenant_setting(name)})
    if not found:
        return
    one = len(found) == 1
    raise TenantSettingError(
        f"{source} sets {', '.join(found)}, which only a tenant's settings hold. Move "
        f"{'it' if one else 'each'} to config/local/tenants/<tenant>.env. The local tenants are "
        "the folders of config/local/tenants/ with their settings files, and the render gives "
        "each pod its TENANT and TENANTS."
    )


EXAMPLE_CREDENTIAL_VALUE = "change-me-locally"
PER_INSTALL_SECRETS = (
    "POSTGRES_PASSWORD",
    "LITELLM_MASTER_KEY",
    "MODEL_KEY_DERIVATION_SECRET",
    "LOCAL_IDENTITY_ISSUER_KEY",
    "SLACK_PLATFORM_ACTION_KEY",
)
DATABASE_URL_SETTINGS = ("DATABASE_URL", "ALEMBIC_DATABASE_URL")


class ExampleSecretError(RuntimeError):
    """Raised when a platform process starts with a per-install secret at its example value."""


def refuse_example_secrets(env_files: Iterable[Path]) -> None:
    """Refuse a platform process whose settings keep a per-install secret at its example value.

    Local pods reach the Compose services by address, so a value every checkout shares would admit
    them. A platform process runs in the platform image without a TENANT. A tenant process and a
    host tool are not checked.
    """
    if os.environ.get("TENANT", "").strip() or not _in_platform_image():
        return
    from dotenv import dotenv_values

    values = {
        key.upper(): value or "" for path in env_files for key, value in dotenv_values(path).items()
    }
    values.update({key.upper(): value for key, value in os.environ.items()})
    found = [name for name in PER_INSTALL_SECRETS if values.get(name) == EXAMPLE_CREDENTIAL_VALUE]
    found += [
        name
        for name in DATABASE_URL_SETTINGS
        if urlparse(values.get(name, "")).password == EXAMPLE_CREDENTIAL_VALUE
    ]
    if found:
        raise ExampleSecretError(
            f"{', '.join(found)} {'holds' if len(found) == 1 else 'hold'} the example value "
            f"{EXAMPLE_CREDENTIAL_VALUE}, which every checkout shares. Run `uv run python -m "
            "scripts.local_secrets` to generate this install's values, then restart the local "
            "stack."
        )


@lru_cache
def get_settings() -> Settings:
    files = settings_files()
    refuse_removed_settings(*files)
    platform = platform_env_path()
    for path in files:
        if path == platform:
            refuse_tenant_settings(_setting_names([path]))
        else:
            refuse_platform_settings(_setting_names([path]), path)
    refuse_example_secrets(files)
    return settings_from(files)


def settings_from(env_files: Iterable[Path] | None, **values: object) -> Settings:
    """Build Settings from ``env_files`` and ``values`` only, reading no settings file for None.

    pydantic-settings accepts ``_env_file`` at construction, but the constructor its model
    metaclass presents to type checkers lists only the fields.
    """
    files = tuple(env_files) if env_files is not None else None
    return _construct(Settings, _env_file=files, **values)


def _construct(factory: Callable[..., Settings], **arguments: object) -> Settings:
    return factory(**arguments)


def configured_log_level() -> str:
    """Return LOG_LEVEL without populating the settings cache, for module-import logging setup."""
    return settings_from(settings_files()).log_level


_COMPOSE_PUBLISHED_PORTS: dict[str, dict[int, str]] = {
    "litellm": {4443: "litellm_host_port"},
    "langfuse-web": {3000: "langfuse_web_host_port"},
    "postgres": {5432: "postgres_host_port"},
    "temporal": {7233: "temporal_host_port"},
    "otel-collector": {
        4317: "otel_grpc_host_port",
        4318: "otel_http_host_port",
        8889: "otel_metrics_host_port",
    },
}

_COMPOSE_SERVICE_HOSTS = frozenset(_COMPOSE_PUBLISHED_PORTS)

_SYNC_DRIVERS = {"postgresql+asyncpg": "postgresql+psycopg", "postgresql": "postgresql+psycopg"}


def in_platform_image() -> bool:
    """Report whether this process runs inside the platform image rather than on the host."""
    return _in_platform_image()


def litellm_verify() -> str | bool:
    """Return what a client verifies the LiteLLM gateway's certificate with.

    The platform image's entrypoint adds PLATFORM_CA_PEM to the roots SSL_CERT_FILE names, so a
    client there keeps the default. A host tool trusts the local CA that issues the local cluster's
    LiteLLM certificate, when the local render has written it.
    """
    if _in_platform_image():
        return True
    from scripts.slack_poster_tls import CA_CERTIFICATE, state_dir

    ca = state_dir() / CA_CERTIFICATE
    return str(ca) if ca.is_file() else True


def _in_platform_image() -> bool:
    """Report whether this process runs inside the platform image.

    docker/Dockerfile sets PLATFORM_IN_CONTAINER, so the marker is present for every
    container built from it and absent on the host.
    """
    return os.environ.get("PLATFORM_IN_CONTAINER") == "1"


def _published_port(service: str, port: int | None, settings: Settings | None) -> int | None:
    """Map a service's in-network port to the host port Compose publishes it on.

    compose.yaml publishes each port through the same ``*_HOST_PORT`` variable that backs
    the matching setting, so an operator who remaps a port in config/local/platform.env moves
    both sides at once.
    """
    if port is None:
        return None
    field = _COMPOSE_PUBLISHED_PORTS.get(service, {}).get(port)
    if field is None:
        return port
    return int(getattr(settings or get_settings(), field))


def to_host_url(url: str, settings: Settings | None = None) -> str:
    """Rewrite a Compose-internal service URL to its host-published localhost equivalent.

    Host-run tooling shares config/local/platform.env with in-network services, which address
    each other by Compose service name. Those names do not resolve on the host, where the same
    ports are published on localhost. Inside the platform image the service names do resolve
    and localhost is the container itself, so the rewrite is inert there.
    """
    if _in_platform_image():
        return url
    parsed = urlparse(url)
    if parsed.hostname in _COMPOSE_SERVICE_HOSTS:
        userinfo = ""
        if parsed.username:
            userinfo = parsed.username
            if parsed.password:
                userinfo += f":{parsed.password}"
            userinfo += "@"
        published = _published_port(parsed.hostname, parsed.port, settings)
        port = f":{published}" if published else ""
        return urlunparse(parsed._replace(netloc=f"{userinfo}localhost{port}"))
    return url


def _sync_driver(url: str) -> str:
    """Swap the async driver for the sync one Alembic needs, leaving the rest intact."""
    scheme, separator, remainder = url.partition("://")
    if not separator:
        return url
    return f"{_SYNC_DRIVERS.get(scheme, scheme)}://{remainder}"


def alembic_database_url() -> str:
    """Resolve the synchronous migration URL, rewritten for the host when run there.

    The fallback derives from the configured DATABASE_URL rather than a literal, so an
    operator who sets a password keeps one source of truth. Both forms name the Compose
    service rather than localhost, so a remapped published port is picked up by the same
    rewrite that every other host-run tool uses.
    """
    configured = os.environ.get("ALEMBIC_DATABASE_URL")
    return to_host_url(configured or _sync_driver(get_settings().database_url))


def to_host_hostport(value: str, settings: Settings | None = None) -> str:
    """Rewrite a Compose-internal ``host:port`` (e.g. Temporal) to its localhost form."""
    if _in_platform_image():
        return value
    host, sep, port = value.partition(":")
    if host in _COMPOSE_SERVICE_HOSTS:
        if not sep:
            return "localhost"
        published = _published_port(host, int(port) if port.isdigit() else None, settings)
        return f"localhost:{published if published else port}"
    return value
