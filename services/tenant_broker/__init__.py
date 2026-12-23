"""The tenant broker, a platform service that holds the LiteLLM master key, the model key
derivation secret, and the external registry's bot token, and answers each tenant workload only
for its own team, runs, and images."""

PORT = 8170
SERVICE_ACCOUNT_AUDIENCE = "tenant-broker"
MANAGEMENT_WORKLOAD = "tenant-admin"
WORKFLOW_WORKLOAD = "workflow-worker"

RUN_KEYS_PATH = "/v1/run-keys"
SERVICE_KEY_PATH = "/v1/service-key"
BUDGET_PATH = "/v1/budget"
IMAGE_SCANS_PATH = "/v1/image-scans"
CACHE_FILLS_PATH = "/v1/cache-fills"
TEAM_LIMITS_PATH = "/v1/team-limits"
KEY_DELETIONS_PATH = "/v1/key-deletions"
TEAM_DELETIONS_PATH = "/v1/team-deletions"
RUN_KEY_REVOCATIONS_PATH = "/v1/run-key-revocations"
RUN_BUDGET_PATH = "/v1/run-budget"
REGISTRY_TOKENS_PATH = "/v1/registry-tokens"
