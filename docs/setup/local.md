# Local setup

Stand the platform up on a workstation, from the host tools to a healthy stack.

## Prerequisites

Install these on the host before you start.

| Requirement | Why | Notes |
| --- | --- | --- |
| Docker Desktop with Compose v2 and Kubernetes enabled | Runs the Compose services and the cluster workloads | The `docker compose` command must work, and `kubectl` must reach the context in `K8S_CONTEXT`, `docker-desktop` by default. Another conformant cluster works with `K8S_CONTEXT`, `K8S_COMPOSE_ADDRESS`, and `K8S_IMAGE_LOAD` set for it |
| Python 3.14 | Task runner, migrations, local scripts | `.python-version` names it, and `uv sync` and CI read it. `inv` refuses an older interpreter. The platform images run 3.14 too |
| uv 0.13.3 or newer | Installs the locked Python dependencies | Install it from [docs.astral.sh/uv](https://docs.astral.sh/uv/). `pyproject.toml` refuses an older uv |
| git | Clone this repo and its siblings | |
| An AWS profile with Bedrock access | Inference | An IAM principal with `bedrock:InvokeModel`. Set the profile and region in `config/local/platform.env`. `inv aws-login` copies its credentials into the cluster. See [Credentials in the cluster](bedrock.md#credentials-in-the-cluster) |
| AWS CLI v2 | The jumphost tunnel, the jumphost image push, and the secret values | The default `jumphost` connectivity provider calls it |
| AWS Session Manager plugin | The jumphost tunnel | Install `session-manager-plugin` from the [AWS documentation](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) |
| jq | The jumphost tunnel | The connect script parses the ECS and SSM responses with it |

Deploying the infrastructure to AWS needs these as well. See [Deploying to AWS](aws.md#deploying-to-aws).

| Requirement | Why | Notes |
| --- | --- | --- |
| Terraform 1.11 or newer | Applies the infrastructure roots under `infra/terraform` | Every module requires it, because the secrets are written through write-only arguments from ephemeral resources. `.terraform-version` pins 1.11.4, which tfenv selects inside this repository whatever its global version is |
| An AWS profile for the target account | Creates the network, IAM roles, KMS keys, data tier, and secrets | The examples use the `agentic-platform` profile. Confirm it with `aws sts get-caller-identity --profile agentic-platform` |
| Docker Buildx | Builds the arm64 jumphost image | Docker Desktop includes it |

The review path installs `rebar` (distribution `nava-rebar`) from PyPI through the `review` extra, so no local checkout of the library is required.

Repository intelligence mounts each repository of a tenant's `repositories.yaml` that names a `path`, read-only. The tenant template `config/local/tenants/tenant.example/repositories.yaml` lists the test repositories below in the same parent directory. Check out the ones you plan to exercise, or remove the entries you do not need.

| Test repository | Used by |
| --- | --- |
| `agentic-demo-service` | Repository Intelligence and the demo tasks |
| `agentic-demo-greenfield`, `agentic-demo-ts`, `agentic-demo-tf`, `agentic-demo-java`, `agentic-demo-php`, `agentic-demo-ruby` | Repository Intelligence, mounted read-only |

One host tool is optional and only needed for a specific path.

| Optional tool | Needed for |
| --- | --- |

## First-time setup

Run these once from the repository root.

1. Copy the platform settings file with `cp config/local/platform.env.example config/local/platform.env`, then fill in the placeholders. It holds only platform settings, and it refuses `TENANT`, `TENANTS`, and every setting a tenant owns. See [Configuration](../config/configuration.md#configuration). Never commit `config/local/platform.env`.
2. Create the first tenant with `cp -R config/local/tenants/tenant.example config/local/tenants/<tenant>` and `cp config/local/tenants/tenant.example.env config/local/tenants/<tenant>.env`, where `<tenant>` is the tenant name, 2 to 16 lower-case letters and digits that starts with a letter, such as `adp`. Edit `repositories.yaml`, `github.yaml`, and `jira.yaml` in the tenant's folder. In `<tenant>.env`, set the tokens those files name and replace the `MCP_GATEWAY_TOKEN` placeholder with the output of `openssl rand -hex 32`. A template whose name ends in `.example` is optional, and the tenant uses it by removing the suffix, such as `tickets.yaml` when `TICKET_BACKEND=rebar`. See [Local tenants](../config/tenants.md#local-tenants), [Integration credentials](../config/configuration.md#integration-credentials), and [Ticket and source-control backends](../config/configuration.md#ticket-and-source-control-backends). Every file under `config/local/tenants/` other than the templates is git-ignored.
3. Copy the platform config with `cp config/local/integrations.yaml.example config/local/integrations.yaml`, `cp config/local/gates.yaml.example config/local/gates.yaml`, and `cp config/local/image_policy.yaml.example config/local/image_policy.yaml`. `gates.yaml` is required for any run that evaluates gates, and a tenant's own `gates.yaml` or `integrations.yaml` replaces the platform copy for that tenant. See [Configurable gates](../config/gates.md#configurable-gates). The cluster render refuses to run without the image policy, because it names the registries a tenant pod may pull from. See [image governance](../image-governance.md#the-image-policy). The template names the `platform-development` preset, and a workstation without access to the platform's ECR changes it to `client-development`. An `image_policy.yaml` copied before the presets existed names no preset, so add `preset: platform-development` to it. See [Image presets](../images/presets.md). With `TICKET_BACKEND=rebar`, also copy `config/local/tickets_isolation.yaml.example` to `config/local/tickets_isolation.yaml`. Never commit the `config/local/*.yaml` operator files. `inv config-check` reports the version of each platform file and of each tenant's files.
4. Provision review-verdict signing, which every review requires. Generate a key and trust root and set the signing variables by following the local setup in [docs/review-verdict-signing.md](../review-verdict-signing.md). Without this the review worker fails closed at startup.
5. Install the locked dependencies into `.venv` with `uv sync --locked --all-extras`, then activate it with `source .venv/bin/activate`. `uv.lock` pins every package with its hashes, and `--locked` refuses a lock that no longer matches `pyproject.toml`. See [CONTRIBUTING.md](../../CONTRIBUTING.md) for changing a dependency.
6. Confirm the toolchain with `REQUIRE_POSTGRES=0 REQUIRE_ZOEKT=0 inv ci`, which runs the lint, the format check, the type check, the tests, and the evaluation gate. It skips the row-level security, tenant database role, and tenant backfill tests, which need the stack that step 10 starts, and the Zoekt tests, which run in the repository intelligence image that step 10 builds.
7. Choose a Bedrock connectivity provider in `config/local/platform.env` and open the path with `inv tunnel-start`. See [Bedrock connectivity](bedrock.md#bedrock-connectivity).
8. Validate the Bedrock path and local reachability with `inv connectivity-check`.
9. Build the catalog sandbox images, the builder image, and the checks, semgrep, trivy, and osv-scanner images with `inv runtime-images`. It starts the local registry, pushes the images there or into the cluster's image store, and writes `RUNTIME_IMAGES`, `OPENHANDS_AGENT_SERVER_IMAGE`, `GATE_ENGINE_BUILDER_IMAGE`, `SEMGREP_IMAGE`, `TRIVY_IMAGE`, and `OSV_SCANNER_IMAGE` into `config/local/platform.env`, each pinned by digest. Then build the catalog gate engines with `inv gate-engine-images`, which writes `GATE_ENGINE_IMAGES`, because the shipped profiles enable the `security-policy` and `test-policy` gates. A tenant whose `repositories.yaml` or `checks.yaml` names a catalog image, or whose profile enables a catalog gate engine, is not deployed until these are written.
10. Build the images, apply database migrations, and start the stack with `inv local-up`. It first issues the certificate each Compose service serves TLS with and refuses to start while a certificate is missing or a setting selects a plain connection, as [Transport encryption](#transport-encryption) describes. It runs `inv repos-compose`, which writes the git-ignored `compose.repositories.yaml` that mounts each tenant's bundle directory and each tenant's repositories with a `path` read-only into repository intelligence, the repositories at `/tenants/<tenant>/repositories/<name>`, then starts Compose, then deploys the cluster workloads with `inv k8s-reload`, writes the AWS credentials with `inv aws-login`, and copies the local-backend repositories in with `inv repos-sync`. See [The cluster workloads](../operations/services.md#the-cluster-workloads). Under `platform-development`, the build pulls each low-churn image ECR already holds for the local sources and builds the rest, as [Image reuse and local publishing](../images/reuse-and-publishing.md) describes.
11. Each tenant's activity worker registers its Temporal reap and intake schedules, `orphan-reaper-<tenant>` and `<source>-intake-<tenant>`, on its task queue when it starts. `inv schedules-install` removes the untenanted schedules an earlier version registered.
12. Publish the prompt library to Langfuse with `inv prompts-seed`. Without it each stage falls back to the static text in `services/prompts/library.py` and logs a prompt fetch warning on every run.
13. Confirm everything is healthy with `inv smoke-test`. From here on, `inv ci` needs the stack running. It runs the row-level security, tenant database role, and tenant backfill tests against the local Postgres as the superuser that `ALEMBIC_DATABASE_URL` in `config/local/platform.env` names, and fails when the database is unreachable, its schema predates the row-level security migration, or the role cannot create roles. `REQUIRE_POSTGRES=0 inv ci` skips those tests instead, as the GitHub Actions `ci` job does. `inv ci` also runs the Zoekt tests in the `agentic-dev-platform-repo-intelligence` image, which carries the `zoekt` and `zoekt-index` builds the platform runs, against this checkout, and fails when the image is missing. `REQUIRE_ZOEKT=0` skips them, as the GitHub Actions `ci` job does.
14. Load allowlisted seed data with `inv seed` when you need demo fixtures.

## Vendored binaries

One binary lives under `vendor/bin` and is provisioned outside the Python install. The Jira Cloud ticket source calls the Jira REST API v3 directly with the site's account email and API token, so it needs no Atlassian CLI.

`codebase-memory-mcp` is an optional Repository Intelligence provider that supplies file-level reference and caller candidates. It has no release binary and is built from its upstream MIT-licensed source at `https://github.com/DeusData/codebase-memory-mcp`. Run `inv cbm-build`, which clones the upstream repository at the pinned tag and builds the binary into `vendor/bin/codebase-memory-mcp`. Pass `--source <path>` to build from an existing local checkout for a closed environment, or `--ref <tag>` to build a different upstream version. The Repository Intelligence services mount that path read-only and drive the binary as a per-call subprocess, so CBM engages automatically once the binary is present. When the binary is absent the provider is skipped and the stack runs on its other providers.

## Transport encryption

Every Compose service serves TLS on its client port and refuses a plain connection, with a server certificate of the local CA. `inv local-up` and `inv k8s-reload` write the CA and the certificates under `~/.local/state/agentic-dev-platform/local-tls`, or under `$XDG_STATE_HOME/agentic-dev-platform/local-tls` when it is set, before Compose starts. `uv run python -m scripts.local_tls issue` writes them as well. Each service has a directory there that holds the CA and its own certificates and keys alone, which Compose mounts read-only, and the `ca` directory holds the CA alone for the clients. The CA key stays in `slack-poster-tls`, the local CA that also issues the LiteLLM, coordination, tenant broker, and Slack posting service certificates of the local cluster. A certificate is issued again when it is within 30 days of its expiry or when `K8S_COMPOSE_ADDRESS` changes the names it must carry. A mount fails while its directory is missing, so `docker compose up` refuses to start a service without its certificate.

`inv local-up` and `inv k8s-reload` also refuse to start while `config/local/platform.env` or a tenant settings file selects a plain connection. `uv run python -m scripts.local_tls check` lists each certificate and setting in the way. A settings file copied from an earlier template needs `PGSSLMODE=verify-full`, `TEMPORAL_TLS_SERVER_NAME=temporal`, `https://` in `LANGFUSE_HOST`, `OTEL_EXPORTER_OTLP_ENDPOINT`, and `SANDBOX_TRANSFER_ENDPOINT_URL`, and `GATE_REGISTRY_TLS_VERIFY=true`. A `config/local/rebar-store-aws-config` copied from an earlier template needs `https://` in each `endpoint_url`.

| Service | Client port | Its clients and how they verify it |
| --- | --- | --- |
| `postgres` | 5432, published on `127.0.0.1` | `pg_hba.conf` refuses every TCP connection without TLS. The platform processes connect with `PGSSLMODE=verify-full` against the CA. Temporal, its admin tools, Langfuse, and the local cluster's LiteLLM verify the certificate and the host name against the CA |
| `temporal` | 7233, published on `127.0.0.1`, and the internal frontend on 7236 | The frontend serves the `temporal` certificate, which the clients verify with `TEMPORAL_TLS_SERVER_NAME=temporal` and `TEMPORAL_TLS_CA`. The internal frontend and the internode listeners require the internode client certificate, which only the Temporal UI and admin tools hold |
| `temporal-ui` | 8080, published as `https://localhost:3001` | A browser |
| `clickhouse` | 8443 over HTTPS and 9440 for the native protocol | Langfuse verifies the certificate against the CA. `clickhouse-migrate` applies the Langfuse ClickHouse migrations with verification before Langfuse starts, because the Langfuse web entrypoint migrates without it |
| `redis` | 6379 | Langfuse with `REDIS_TLS_ENABLED` and the CA |
| `minio` | 9000, published as `https://localhost:9090`, and the console as `https://localhost:9091` | Langfuse, Tempo, and the platform processes verify the certificate against the CA. A builder pod verifies the sandbox transfer URLs with the CA its `litellm-ca` ConfigMap holds |
| `langfuse-web` | 3000, published as `https://localhost:3000` | Next.js listens on the loopback of its network namespace, and `langfuse-web-tls`, a TLS proxy that shares it, serves the published port. The platform processes and the local cluster's LiteLLM verify it against the CA |
| `repo-intelligence` | 8120, published on `127.0.0.1` | The workflow worker and the cluster's workers verify it against the CA |
| `otel-collector` | 4317 and 4318 for OTLP and 8889 for metrics, published on `127.0.0.1` | The platform processes verify the OTLP endpoint against the CA, and Prometheus verifies the metrics endpoint |
| `tempo` | 3200 and its OTLP receiver on 4317 | The collector and Grafana verify it against the CA |
| `prometheus` | 9090, published as `https://localhost:9092` | Grafana verifies it against the CA |
| `grafana` | 3000, published as `https://localhost:3300` | A browser |
| `registry` | 5000, published as `localhost:5001` | The gate, checks, and scanner pods pull with `GATE_REGISTRY_TLS_VERIFY=true` and trust the CA of their `litellm-ca` ConfigMap beside the builder's system roots. Docker on the host pushes to `localhost:5001` |

Each published port binds `127.0.0.1` alone, so no other host on the network reaches it. Docker Desktop forwards `host.docker.internal` to the host's loopback, so the cluster's pods still reach the published ports. Mailpit, which the `verify` profile starts as a stand-in SMTP relay, serves plain SMTP and HTTP on loopback alone.

A command `inv` runs on the host verifies the local services against the CA, because `inv` sets `PGSSLMODE`, `PGSSLROOTCERT`, `TEMPORAL_TLS_CA`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, and `AWS_CA_BUNDLE` for it. The bundle those name holds the roots the shell trusted beside the CA. For a host command run outside `inv`, export the same variables with `eval "$(uv run python -m scripts.local_tls env)"`. A browser warns on the local UIs until the CA is trusted, which on macOS is `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ~/.local/state/agentic-dev-platform/local-tls/ca/ca.pem`.

The keys are readable by their owner alone. Docker Desktop presents a bind-mounted file as owned by the container user that reads it, so each service reads its key. Postgres copies its key to a file the `postgres` user owns before it starts.

## Verifying the stack

`inv smoke-test` checks the database and the `agent_platform` schema, that each published port binds the loopback address alone and completes a TLS handshake verified against the local CA, the LiteLLM and Langfuse health endpoints, that each cluster deployment is ready, OPA on the activity worker's loopback through `kubectl exec`, the expiry of the cluster's AWS credentials, whether the cluster enforces the network policies of each tenant's sandbox namespace, probed from a pod running the agent-server image, and a Bedrock inference round trip through LiteLLM. `inv durability-proof` shows a workflow surviving a worker restart. `inv workflow-status` lists recent Temporal executions.

### Validating the deployment

`inv deployment-validate` runs the deployment validation inside the cluster of the current kube context, locally or in EKS, prints its report, and exits 1 when a check fails. Name exactly one scope:

- `--platform` runs the platform checks.
- `--all-tenants` runs the platform checks and the validation of every tenant.
- `--tenant <tenant>` runs the platform checks and the validation of that tenant.

`--post` posts each validated tenant's report to its Slack channel, and that post is the tenant's Slack post check. Without it the validation posts no message. `--context` names a kubectl context other than the current one.

The task creates a Job from the template of the `deployment-validate` CronJob in the platform namespace and waits for it. The kubectl user needs `get` on `cronjobs`, `create`, `get`, and `delete` on `jobs`, and `get` on `pods` and `pods/log` in that namespace. The task deletes the Job once it has read the report, and a Job it cannot delete stays until its `ttlSecondsAfterFinished` of one day passes. The Job runs the platform image as the `deployment-validate` service account. It calls each model alias LiteLLM's `/v1/models` lists with a one-token completion and names a failing hop from LiteLLM's answer. It checks the AWS identity LiteLLM signs Bedrock calls with, the database schema against the migration head of the image, Temporal, and a workflow poller and an activity poller on each tenant's task queue. Locally the Job mounts the `aws-credentials` Secret, so it reports the expiry of the session `inv aws-login` stored and the identity STS names for it. In EKS it reports whether Bedrock accepts a call LiteLLM signs with its Pod Identity role.

For each tenant in scope, the Job starts `TenantValidationWorkflow` on the tenant's task queue, whose activity runs in the tenant's activity worker with the tenant's own settings and credentials. It checks the tenant's active config bundle and the latest published one, Slack `auth.test` for a tenant on its own app, a search of each Jira project or a read of the rebar store, each GitHub repository with its token and the token's expiry from the `github-authentication-token-expiration` header, and the checkout of each local repository. A GitHub token within 7 days of its expiry fails. The tenant's report shows the model path, Temporal, and the database schema as one pass or fail line each, with no platform detail and nothing of another tenant. Each failing check names its cause, the fix for the deployment posture, and how to confirm the fix.

The CronJob runs `--all-tenants --alert-failures` every day at 14:00 UTC. Each tenant whose validation fails sends one alert listing its failing checks to its own escalation channels, and a passing tenant sends none. A platform failure reaches each tenant as a failing dependency line. A tenant whose activity worker does not take the validation within a minute appears only in the Job's report, because only that worker holds the tenant's channels. Read the last scheduled report with `kubectl -n agentic-dev-platform logs job/<job>`, where `kubectl -n agentic-dev-platform get jobs` lists the Jobs.

Locally the Docker Desktop VM pauses while the Mac sleeps, and the Kubernetes controllers' timers stop with it. A scheduled run then starts late, or not at all once its `startingDeadlineSeconds` of one hour has passed, and a finished Job outlives its `ttlSecondsAfterFinished` by the time the Mac slept. `inv cronjob-catch-up` starts the latest scheduled run of each CronJob that missed it, as the CronJob controller would have started it, and `--dry-run` lists the overdue CronJobs without starting anything. The kubectl user needs `list` on `cronjobs`, `patch` on `cronjobs/status`, and `create` on `jobs`.

`inv k8s-reload` and `inv k8s-deploy` run the `--all-tenants` validation after the rollout and print its failures without failing the deploy. `inv eks-deploy` does the same in the eks-deployer task, whose log carries the failures. The EKS operator path is in the [AWS overlay](../../deploy/kubernetes/README.md#the-aws-overlay).
