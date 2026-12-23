# Connectivity, sandbox, and integration confirmations

This document records which assumptions about the deployed credential method, the coding sandbox, and the integration formats were confirmed against a running deployment, with the evidence, and which remain open, with the reason and the follow-on work. The deployed confirmations ran in the sandbox account on 2026-12-21 against the `private-bedrock` composition root with the tenants `adp` and `beta`. [docs/local-to-aws-mapping.md](local-to-aws-mapping.md) maps each local component to its AWS counterpart.

## Deployed credential method

Every deployed workload signs its AWS calls with the credentials of its own role, never with a laptop profile, and the local profile path through `PLATFORM_AWS_PROFILE` and `AWS_PROFILE` is unchanged.

| Workload | Credential source | Evidence |
| --- | --- | --- |
| Tenant activity worker, review worker, and MCP gateway on EKS | EKS Pod Identity of the tenant's role | Each container holds `AWS_CONTAINER_CREDENTIALS_FULL_URI` and `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE`, and no `AWS_PROFILE` or `AWS_ACCESS_KEY_ID` |
| LiteLLM and the inbound webhook on EKS | EKS Pod Identity of the platform role | The same variables, and no profile or key |
| workflow-worker, tenant-admin, and repo-intelligence on ECS | The task role | Each task definition names its task role and sets no `AWS_*` credential variable |
| Rebar ticket store, git-remote-s3 | The `rebar-tickets-reader` and `rebar-tickets-writer` profiles of `AWS_CONFIG_FILE`, each assuming the tenant's ticket store role with `credential_source = EcsContainer` | beta's runs fetched and wrote its tickets under those profiles |
| Evidence object store | The worker's Pod Identity | Runs wrote `tenants/adp/audit/<event_id>` and `tenants/adp/evidence/<execution>/` objects under Object Lock |
| Bedrock model calls | LiteLLM's Pod Identity, through `bedrock-runtime-fips` | Every model call of the runs went through LiteLLM over TLS on 4443, including the review gates, whose stages name LiteLLM aliases such as `evaluation-model`, so no workload holds its own Bedrock client |

Every deployed workload sets `AWS_USE_FIPS_ENDPOINT=true`, so the SDK resolves the FIPS endpoint of each service.

## Coding sandbox

Each run claims an agent sandbox from its tenant's `SandboxTemplate`, and the observed pod matches the settings, so no setting default changed.

| Item | Setting | Observed |
| --- | --- | --- |
| Namespace | `OPENHANDS_SANDBOX_NAMESPACE`, rendered per tenant | `tenant-<tenant>-sandbox` |
| Node placement | `SANDBOX_NODE_POOL=sandbox` | The template selects `agentic-dev-platform/node-pool: sandbox`, and only node DaemonSets run there besides sandbox, gate, checks, and scanner pods |
| Runtime class | `OPENHANDS_RUNTIME_CLASS`, empty by default | No `runtimeClassName`, so the pod runs under the node's default runtime |
| Service account token | | `automountServiceAccountToken: false` |
| Resources | | Requests 500m CPU and 1 GiB, limits 2 CPU and 4 GiB |
| Security context | | Runs as user and group 10001, non-root, read-only root file system, no privilege escalation, every capability dropped |
| Tool calls and wall clock | `OPENHANDS_MAX_TOOL_CALLS` 60 and `OPENHANDS_MAX_WALL_CLOCK_SECONDS` 1800, the defaults, which the AWS overlay does not override | The worker environment sets neither, so the defaults apply. The local overlay raises the tool calls to 100 |
| Network scope | The sandbox NetworkPolicies of the tenant's sandbox namespace | Egress admits cluster DNS, LiteLLM on 4443, and the in-namespace mediator on 8080. From a running agent sandbox, LiteLLM connected, and the Kubernetes API, 1.1.1.1:443, the Aurora cluster, the tenant broker, and the instance metadata address all timed out |
| Worker connection | The TLS sidecar | The claim reports its `serviceFQDN`, and only the tenant's activity worker reaches the sidecar on 8443 |

## Integration formats

| Integration | Status | Evidence or reason |
| --- | --- | --- |
| Jira Cloud authentication and description format | Confirmed | `services/integration/jira/cloud_client.py` runs against the Jira Cloud REST API v3 with an account email and API token, and adp's runs read ADSER tickets and wrote status changes and comments |
| Rebar ticket store | Confirmed | beta's runs polled, claimed, and updated rebar tickets in the platform ticket bucket |
| semgrep and trivy SARIF | Confirmed | Local runs whose scanner gates reached `promote_pr` parsed both formats. The AWS runs of 2026-12-21 blocked at review, before the scanner stage |
| gitleaks | Confirmed | `scripts/sast_scan.py` parses it on every pull request |
| opengrep | Out of scope | The platform has no opengrep adapter |
| Jira Data Center authentication and description format | Open | No Data Center host is available. Follow-on work is a run against a Data Center instance with a personal access token, confirming the description format the adapter reads |
| GHES API and the per-invocation git credential helper | Open | No GHES host is available. Follow-on work is a run against a GHES instance, confirming the API base path and that the credential helper serves the token for one git invocation |
