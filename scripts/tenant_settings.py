"""The settings a tenant's own settings may hold, with the standard library only.

The eks-deployer image installs no pydantic, so the deployer and the tenant registry read the
allowlist from here, and `scripts.config` exports the same names.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

# The secrets each tenant holds on its own in AWS, plus the identity it signs its own ticket
# store with, which exists only in that store.
TENANT_OWNED_SETTINGS = frozenset(
    {
        "GITHUB_TOKEN",
        "JIRA_API_TOKEN",
        "JIRA_PAT",
        "SLACK_WEBHOOK_URL",
        "SLACK_BOT_TOKEN",
        "SLACK_APP_TOKEN",
        "ESCALATION_ACTION_KEY",
        "AUTHORSHIP_SIGNING_KEY",
        "AUTHORSHIP_SIGNING_KEY_PATH",
        "AUTHORSHIP_IDENTITY_ID",
        "MCP_GATEWAY_TOKEN",
    }
)
WEBHOOK_SIGNING_SETTINGS = frozenset(
    {
        "GITHUB_WEBHOOK_SECRET",
        "JIRA_WEBHOOK_SECRET",
        "SLACK_SIGNING_SECRET",
        "ESCALATION_ACTION_KEY",
    }
)
# The role and key `inv tenant-config-upload` uploads the tenant's configuration with.
TENANT_UPLOAD_SETTINGS = frozenset({"TENANT_UPLOAD_ROLE_ARN", "TENANT_UPLOAD_KMS_KEY_ARN"})
# The tenant's choices, which carry no credential, so the platform settings may set their default.
TENANT_CHOICE_SETTINGS = frozenset({"TICKET_BACKEND", "REBAR_PROJECT", "ALERT_EMAIL_TO"})
# The platform settings a tenant pod may receive, which carry no credential, the tenant choices
# among them. A render passes a tenant pod no other platform setting, and the tenant isolation check
# reports any other setting a tenant pod receives that is not the tenant's own.
NON_CREDENTIAL_SETTINGS = TENANT_CHOICE_SETTINGS | frozenset(
    {
        "AGENT_BUILD_ID",
        "ADMIN_ALERT_TOPIC_ARN",
        "ALERT_EMAIL_FROM",
        "ALERT_EMAIL_TOPIC_ARN",
        "ALERT_EMAIL_TRANSPORT",
        "AUTHORSHIP_SIGNING_ENABLED",
        "AWS_CONFIG_FILE",
        "AWS_CREDENTIALS_FILE",
        "AWS_CREDENTIALS_WARN_SECONDS",
        "AWS_LOGIN_COMMAND",
        "AWS_LOGIN_SESSION_SECONDS",
        "AWS_LOGIN_STATIC_PASSTHROUGH",
        "AWS_REGION",
        "AWS_USE_FIPS_ENDPOINT",
        "BEDROCK_CONNECTIVITY_PROVIDER",
        "BEDROCK_ENDPOINT_URL",
        "BEDROCK_RUNTIME_ENDPOINT",
        "BEDROCK_RUNTIME_HOST",
        "BEDROCK_TUNNEL_LOCAL_PORT",
        "BIND_HOST",
        "CODING_MODEL",
        "COORDINATION_TOKEN_FILE",
        "COORDINATION_URL",
        "DATABASE_IAM_AUTH",
        "DATABASE_POOL_MAX_OVERFLOW",
        "DATABASE_POOL_SIZE",
        "DATABASE_URL",
        "DEPENDENCY_DETECTION_ENABLED",
        "DEPENDENCY_REPLAN_ATTEMPTS",
        "DEPLOYMENT_POSTURE",
        "DRAFT_PR_EXECUTION_TIMEOUT_SECONDS",
        "EVIDENCE_OBJECT_LOCK_MODE",
        "EVIDENCE_OBJECT_STORE_BUCKET",
        "EVIDENCE_OBJECT_STORE_ENABLED",
        "EVIDENCE_OBJECT_STORE_ENDPOINT_URL",
        "EVIDENCE_OBJECT_STORE_REGION",
        "EVIDENCE_RETENTION_CLASSIFICATION_DAYS",
        "EVIDENCE_RETENTION_DAYS",
        "EXECUTION_ORPHAN_GRACE_SECONDS",
        "EXECUTION_WORKSPACE_ROOT",
        "GATE_ENGINE_BUILDER_IMAGE",
        "GATE_ENGINE_EXECUTION",
        "GATE_ENGINE_IMAGES",
        "GATE_ENGINE_NAMESPACE",
        "GATE_ENGINE_ROOT",
        "GATE_REGISTRY_TLS_VERIFY",
        "HEALTH_HEARTBEAT_FILE",
        "HEALTH_HEARTBEAT_INTERVAL_SECONDS",
        "IMAGE_SCAN_WAIT_SECONDS",
        "IMAGE_WATCH_SECONDS",
        "IMPLEMENTATION_MAX_COST_USD",
        "IMPLEMENTATION_MAX_LLM_CALLS",
        "IMPLEMENTATION_MAX_TOKENS",
        "INDEX_CHECKOUT_SYNC_SECONDS",
        "INTAKE_RUN_APPROVAL",
        "INTAKE_RUN_POLICY",
        "INTAKE_RUN_REVIEWS",
        "INTAKE_SCHEDULE_ID",
        "INTAKE_SCHEDULE_INTERVAL_SECONDS",
        "JIRA_PARKED_STATUS",
        "JUMPHOST_CONNECT_SCRIPT",
        "JUMPHOST_ENV",
        "JUMPHOST_KEEPALIVE_SECONDS",
        "JUMPHOST_NAME",
        "JUMPHOST_SESSION_DURATION_SECONDS",
        "K8S_COMPOSE_ADDRESS",
        "K8S_CONTEXT",
        "K8S_IMAGE_LOAD",
        "K8S_IMAGE_LOAD_TARGET",
        "K8S_NAMESPACE",
        "LANGFUSE_HOST",
        "LANGFUSE_PROJECT_ID",
        "LANGFUSE_WEB_HOST_PORT",
        "LIMIT_GRANT_PERIOD_PERCENT",
        "LIMIT_GRANT_STEP_PERCENT",
        "LITELLM_BASE_URL",
        "LITELLM_DATABASE_HOST",
        "LITELLM_DATABASE_PORT",
        "LITELLM_HOST_PORT",
        "LOCAL_PUBLISH_MAX_AGE_HOURS",
        "LOG_LEVEL",
        "MAX_CONCURRENT_RUNS",
        "MAX_PARKED_RUNS",
        "MCP_ALLOWED_HOSTS",
        "MODEL_PATH_PROBE",
        "OPA_URL",
        "OPENHANDS_AGENT_SERVER_IMAGE",
        "OPENHANDS_IN_CLUSTER",
        "OPENHANDS_MAX_TOOL_CALLS",
        "OPENHANDS_MAX_WALL_CLOCK_SECONDS",
        "OPENHANDS_RUNTIME_CLASS",
        "OPENHANDS_SANDBOX_NAMESPACE",
        "OPENHANDS_SERVER_PORT",
        "OSV_SCANNER_IMAGE",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_GRPC_HOST_PORT",
        "OTEL_HTTP_HOST_PORT",
        "OTEL_LOGS_EXPORTER",
        "OTEL_METRICS_EXPORTER",
        "OTEL_METRICS_HOST_PORT",
        "OTEL_TRACES_EXPORTER",
        "PGSSLMODE",
        "PGUSER",
        "PLATFORM_CA_PEM",
        "PLATFORM_ENV_CONFIG",
        "PLATFORM_ENV_CONFIG_DIR",
        "PLATFORM_SECRETS_DIR",
        "POSTGRES_DB",
        "POSTGRES_HOST_PORT",
        "PUBLISH_BUILD_JOBS",
        "REAP_SCHEDULE_DRY_RUN",
        "REAP_SCHEDULE_ID",
        "REAP_SCHEDULE_INTERVAL_MINUTES",
        "REBAR_LLM_BASE_URL",
        "REBAR_LLM_CONFIG_FILE",
        "REBAR_LLM_MAX_TOKENS",
        "REBAR_LLM_MODEL_PROVIDER",
        "REBAR_LLM_TEMPERATURE",
        "REBAR_REVIEW_NATIVE",
        "REBAR_STORE_AWS_CONFIG",
        "REPAIR_ANALYSIS_USE_LLM",
        "REPOSITORY_ROOT",
        "REPO_INDEX_POLL_INTERVAL_SECONDS",
        "REPO_INDEX_WORKER_CONCURRENCY",
        "REPO_INTELLIGENCE_CBM_BINARY",
        "REPO_INTELLIGENCE_URL",
        "REVIEW_SIGNING_ENABLED",
        "REVIEW_TASK_QUEUE",
        "REVIEW_TRUST_ROOT_PATH",
        "RUNTIME_IMAGES",
        "RUN_MODEL_ACCESS_TTL_SECONDS",
        "RUN_MODEL_BUDGET_USD",
        "SANDBOX_LITELLM_BASE_URL",
        "SANDBOX_NODE_POOL",
        "SANDBOX_TLS_SIDECAR_IMAGE",
        "SANDBOX_TRANSFER_BUCKET",
        "SANDBOX_TRANSFER_ENDPOINT_URL",
        "SANDBOX_TRANSFER_REGION",
        "SANDBOX_WORKSPACE_MOUNT_PATH",
        "SCANNER_EXECUTION",
        "SCAN_SCOPE",
        "SECURITY_BLOCKING_THRESHOLD",
        "SEMGREP_BINARY",
        "SEMGREP_CONFIG",
        "SEMGREP_IMAGE",
        "SERVER_TLS",
        "SERVER_TLS_CERTIFICATE_FILE",
        "SERVER_TLS_DIR",
        "SERVER_TLS_KEY_FILE",
        "SLACK_POSTING_CA_FILE",
        "SLACK_POSTING_TOKEN_FILE",
        "SLACK_POSTING_URL",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_STARTTLS",
        "SOURCE_CONTROL_LOCAL_ARTIFACTS_ROOT",
        "SOURCE_CONTROL_LOCAL_OPERATORS",
        "SSH_BASTION_TARGET",
        "TELEMETRY_TOKEN_FILE",
        "TEMPORAL_HOST",
        "TEMPORAL_HOST_PORT",
        "TEMPORAL_TASK_QUEUE",
        "TEMPORAL_TLS_CA",
        "TEMPORAL_TLS_SERVER_NAME",
        "TEMPORAL_TOKEN_FILE",
        "TENANT",
        "TENANTS",
        "TENANT_BROKER_CA_FILE",
        "TENANT_BROKER_URL",
        "TENANT_CONFIG_BUCKET",
        "TENANT_CONFIG_REFRESH_SECONDS",
        "TENANT_CONFIG_STORE_ROOT",
        "TENANT_DESTRUCTION_APPROVERS",
        "TENANT_MODEL_BUDGET_DURATION",
        "TENANT_MODEL_BUDGET_USD",
        "TENANT_MODEL_RPM_LIMIT",
        "TENANT_MODEL_TPM_LIMIT",
        "TENANT_KMS_KEY_ARN",
        "TENANT_SIGNING_PROFILE",
        "TRIVY_BINARY",
        "TRIVY_IMAGE",
        "WORKER_DEPLOYMENT_NAME",
        "WORKER_ROLE",
        "WORKER_VERSIONING_ENABLED",
        "WORKFLOW_EXECUTION_TIMEOUT_SECONDS",
    }
)
# The tenant's own login of the local object store, whose policy admits only the tenant's prefix of
# the evidence and sandbox transfer buckets.
TENANT_OBJECT_STORE_SETTINGS = frozenset(
    {
        "EVIDENCE_OBJECT_STORE_ACCESS_KEY",
        "EVIDENCE_OBJECT_STORE_SECRET_KEY",
        "SANDBOX_TRANSFER_ACCESS_KEY",
        "SANDBOX_TRANSFER_SECRET_KEY",
    }
)
# The only settings a tenant's own settings may hold. Every other setting, the model budgets, run
# limits, grant bands, and capacity among them, is a platform setting that applies to every tenant,
# so a tenant raises a limit only through a grant a platform administrator approves. PGPASSWORD is
# the password of the tenant's own database login role in the local stack.
TENANT_SETTINGS = (
    TENANT_OWNED_SETTINGS
    | WEBHOOK_SIGNING_SETTINGS
    | TENANT_UPLOAD_SETTINGS
    | TENANT_CHOICE_SETTINGS
    | TENANT_OBJECT_STORE_SETTINGS
    | frozenset({"REVIEW_SIGNING_KEY", "PGPASSWORD"})
)


def tenant_may_set(name: str) -> bool:
    """Return whether a tenant's own settings may hold the name, a suffixed secret included."""
    upper = name.upper()
    return upper in TENANT_SETTINGS or any(
        upper.startswith(f"{setting}_") for setting in WEBHOOK_SIGNING_SETTINGS
    )


class PlatformSettingError(ValueError):
    """Raised when a tenant's settings set a setting that only the platform settings hold."""


def refuse_platform_settings(names: Iterable[str], source: str | Path) -> None:
    """Refuse a tenant's settings that name a setting only the platform settings hold."""
    found = sorted({name.upper() for name in names if not tenant_may_set(name)})
    if not found:
        return
    one = len(found) == 1
    raise PlatformSettingError(
        f"{source} sets {', '.join(found)}, which only the platform settings hold, so every "
        f"tenant runs under the same value. Remove {'it' if one else 'them'} from the tenant's "
        "settings. A tenant that needs a higher limit requests an increase, which a platform "
        "administrator approves."
    )
