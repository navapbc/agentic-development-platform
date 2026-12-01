# agentic-dev-platform

A Docker-based agentic software delivery platform. Given a ticket it plans, writes code, runs tests, scans for security issues, and delivers a change against an allowlisted repository, with human approvals, a full audit trail, and observability. Parallel multi-agent execution is a design goal.

The ticket source and the source-control target are pluggable and selected independently. The platform reads work from a Jira project or a git-backed rebar ticket store, and it delivers to GitHub as a draft pull request or to a local git folder as a promoted branch with a summary and patch. See [Ticket and source-control backends](#ticket-and-source-control-backends).

The end goal is a hosted deployment on AWS. The Docker Compose stack in this repository is the development environment that stands the platform up on a workstation. Components are built to move to AWS without changing platform code. Inference targets Amazon Bedrock through a swappable connectivity provider, so the same code path runs in development and in the hosted environment.

This README gets a new developer from a fresh clone to a running stack. Contribution rules are in [CONTRIBUTING.md](CONTRIBUTING.md).

## What you will be running

The stack runs under Docker Compose and the local Kubernetes cluster, and talks to Amazon Bedrock over a connectivity provider you choose. The activity worker, the review worker, LiteLLM, and OPA run in the cluster, and everything else runs in Compose. The pieces are described in [System components](#system-components) below, and [docs/architecture.md](docs/architecture.md) diagrams the local and AWS deployments with the connections between components. Inference always passes through the LiteLLM container, which is the single path to Bedrock.

## Prerequisites

Install these on the host before you start.

| Requirement | Why | Notes |
| --- | --- | --- |
| Docker Desktop with Compose v2 and Kubernetes enabled | Runs the Compose services and the cluster workloads | The `docker compose` command must work, and `kubectl` must reach the context in `K8S_CONTEXT`, `docker-desktop` by default. Another conformant cluster works with `K8S_CONTEXT`, `K8S_COMPOSE_ADDRESS`, and `K8S_IMAGE_LOAD` set for it |
| Python 3.14 | Task runner, migrations, local scripts | `.python-version` names it, and `uv sync` and CI read it. `inv` refuses an older interpreter. The platform images run 3.14 too |
| uv 0.13.3 or newer | Installs the locked Python dependencies | Install it from [docs.astral.sh/uv](https://docs.astral.sh/uv/). `pyproject.toml` refuses an older uv |
| git | Clone this repo and its siblings | |
| An AWS profile with Bedrock access | Inference | An IAM principal with `bedrock:InvokeModel`. Set the profile and region in `config/local/platform.env`. `inv aws-login` copies its credentials into the cluster. See [Credentials in the cluster](#credentials-in-the-cluster) |
| AWS CLI v2 | The jumphost tunnel, the jumphost image push, and the secret values | The default `jumphost` connectivity provider calls it |
| AWS Session Manager plugin | The jumphost tunnel | Install `session-manager-plugin` from the [AWS documentation](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) |
| jq | The jumphost tunnel | The connect script parses the ECS and SSM responses with it |

Deploying the infrastructure to AWS needs these as well. See [Deploying to AWS](#deploying-to-aws).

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

1. Copy the platform settings file with `cp config/local/platform.env.example config/local/platform.env`, then fill in the placeholders. It holds only platform settings, and it refuses `TENANT`, `TENANTS`, and every setting a tenant owns. See [Configuration](#configuration). Never commit `config/local/platform.env`.
2. Create the first tenant with `cp -R config/local/tenants/tenant.example config/local/tenants/<tenant>` and `cp config/local/tenants/tenant.example.env config/local/tenants/<tenant>.env`, where `<tenant>` is the tenant name, 2 to 16 lower-case letters and digits that starts with a letter, such as `adp`. Edit `repositories.yaml`, `github.yaml`, and `jira.yaml` in the tenant's folder. In `<tenant>.env`, set the tokens those files name and replace the `MCP_GATEWAY_TOKEN` placeholder with the output of `openssl rand -hex 32`. A template whose name ends in `.example` is optional, and the tenant uses it by removing the suffix, such as `tickets.yaml` when `TICKET_BACKEND=rebar`. See [Local tenants](#local-tenants), [Integration credentials](#integration-credentials), and [Ticket and source-control backends](#ticket-and-source-control-backends). Every file under `config/local/tenants/` other than the templates is git-ignored.
3. Copy the platform config with `cp config/local/integrations.yaml.example config/local/integrations.yaml`, `cp config/local/gates.yaml.example config/local/gates.yaml`, and `cp config/local/image_policy.yaml.example config/local/image_policy.yaml`. `gates.yaml` is required for any run that evaluates gates, and a tenant's own `gates.yaml` or `integrations.yaml` replaces the platform copy for that tenant. See [Configurable gates](#configurable-gates). The cluster render refuses to run without the image policy, because it names the registries a tenant pod may pull from. See [image governance](docs/image-governance.md#the-image-policy). With `TICKET_BACKEND=rebar`, also copy `config/local/tickets_isolation.yaml.example` to `config/local/tickets_isolation.yaml`. Never commit the `config/local/*.yaml` operator files. `inv config-check` reports the version of each platform file and of each tenant's files.
4. Provision review-verdict signing, which is on by default. Generate a key and trust root and set the signing variables by following the local setup in [docs/review-verdict-signing.md](docs/review-verdict-signing.md). Without this the review worker fails closed at startup. To skip signing, set `REVIEW_SIGNING_ENABLED=false`.
5. Install the locked dependencies into `.venv` with `uv sync --locked --all-extras`, then activate it with `source .venv/bin/activate`. `uv.lock` pins every package with its hashes, and `--locked` refuses a lock that no longer matches `pyproject.toml`. See [CONTRIBUTING.md](CONTRIBUTING.md) for changing a dependency.
6. Confirm the toolchain with `inv ci`, which runs the lint, the format check, the hermetic tests, and the evaluation gate.
7. Choose a Bedrock connectivity provider in `config/local/platform.env` and open the path with `inv tunnel-start`. See [Bedrock connectivity](#bedrock-connectivity).
8. Validate the Bedrock path and local reachability with `inv connectivity-check`.
9. Build the images, apply database migrations, and start the stack with `inv local-up`. It runs `inv repos-compose`, which writes the git-ignored `compose.repositories.yaml` that mounts each tenant's bundle directory and each tenant's repositories with a `path` read-only into repository intelligence, the repositories at `/tenants/<tenant>/repositories/<name>`, then starts Compose, then deploys the cluster workloads with `inv k8s-reload`, writes the AWS credentials with `inv aws-login`, and copies the local-backend repositories in with `inv repos-sync`. See [The cluster workloads](#the-cluster-workloads).
10. Each tenant's activity worker registers its Temporal reap and intake schedules, `orphan-reaper-<tenant>` and `<source>-intake-<tenant>`, on its task queue when it starts. `inv schedules-install` removes the untenanted schedules an earlier version registered.
11. Publish the prompt library to Langfuse with `inv prompts-seed`. Without it each stage falls back to the static text in `services/prompts/library.py` and logs a prompt fetch warning on every run.
12. Confirm everything is healthy with `inv smoke-test`.
13. Load allowlisted seed data with `inv seed` when you need demo fixtures.

## Deploying to AWS

These steps stand up the AWS infrastructure for one account from a workstation: the tiered network, the private Bedrock path, the Fargate jumphost, the data tier, the secret store, the platform ECS cluster, the Temporal control plane, and the platform services. Run them from the repository root unless a step changes directory, and pass the `agentic-platform` profile, or your own, to every AWS command. The [AWS diagrams](docs/architecture.md#aws-environment) show what this composition provisions and how the pieces connect.

1. Create the state bucket and the access-log bucket once per account. Run `cd infra/terraform/bootstrap`, copy `terraform.tfvars.example` to `terraform.tfvars` only to override a default, then run `terraform init` and `AWS_PROFILE=agentic-platform terraform apply`. This root keeps its own state locally. See the [bootstrap README](infra/terraform/bootstrap/README.md).
2. Write the backend settings for the composition root with `terraform output -raw backend_hcl > ../examples/private-bedrock/backend.hcl`, and record the access-log bucket name from `terraform output -raw access_log_bucket`. The file belongs in `infra/terraform/examples/private-bedrock`, next to the committed `backend.hcl.example` that shows its shape, so you can also copy the example and fill in the bucket by hand. Never commit `backend.hcl`.
3. Choose the network shape. Run `cd ../examples/private-bedrock`, then copy `greenfield.tfvars.example` to `greenfield.tfvars` to create the VPC, or `existing-network.tfvars.example` to `existing-network.tfvars` to reuse one. Set `access_log_bucket`, `region`, and `name_prefix`. Never commit the tfvars files.
4. Choose the services in the same tfvars file by setting each toggle to `true`. `create_aurora`, `create_cache`, `create_clickhouse_storage`, and `create_langfuse_bucket` add the data tier, and `create_secret_store` adds the secret store with the per-service database credentials and their rotation. With `create_eks`, list the tenants in `tenants`, which gives each tenant its own worker identity, secrets, image prefix, config bundle prefix, and rebar ticket store, as [onboarding a tenant](infra/terraform/examples/private-bedrock/README.md#onboarding-a-tenant) describes. Each tenant's `ticket_store.admins` names the operators that seed and empty its store. `create_ecs_cluster` adds the platform ECS cluster, `create_temporal_control_plane` adds the Temporal control plane, which needs that cluster, and `create_container_services` adds the image repositories for the platform containers. The data tier and the secret store together cost a few dollars a day while they run. See the [composition root README](infra/terraform/examples/private-bedrock/README.md) for every toggle.
5. Initialize the remote state with `terraform init -backend-config=backend.hcl`. A working directory that already holds a local `terraform.tfstate` from an earlier apply moves it into the bucket once with `terraform init -migrate-state -backend-config=backend.hcl`. Confirm with a plan that no changes are pending, then delete the local `terraform.tfstate` and `terraform.tfstate.backup`.
6. Review the change set with `AWS_PROFILE=agentic-platform terraform plan -var-file=greenfield.tfvars`, then apply it with `AWS_PROFILE=agentic-platform terraform apply -var-file=greenfield.tfvars`. Use `existing-network.tfvars` in both commands for an existing network. With every service enabled the apply creates about 220 resources and takes 15 to 20 minutes, most of it Aurora and ElastiCache. A second plan reports no changes.
7. Return to the repository root and push the jumphost image to the repository in the `jumphost_ecr_repository_url` output with `inv publish-jumphost-image --tag v1`. The tag must match `jumphost_image_tag`, and the repository must not hold it yet unless an earlier run of the task signed it. The task scans the image like the platform images and signs it with the platform signing profile inside the buildah image that `inv publish-platform-images` pushes, so run it after that task, or pass `--unsigned` when `create_container_services` is off and the root creates no signing profile. See the [bedrock-jumphost-fargate README](infra/terraform/bedrock-jumphost-fargate/README.md#image-delivery). With `create_container_services` enabled, push the platform container images to the repositories in the `container_repository_urls` output with `inv publish-platform-images`, which builds the platform, repository-intelligence, collector, TLS sidecar, OPA, buildah, OpenHands agent-server, Langfuse, ClickHouse, LiteLLM, semgrep, and trivy images on Amazon Linux 2023 from the versions `docker/al2023/versions.env` pins. It scans each image with Amazon Inspector before the push and pushes none while any carries a HIGH or CRITICAL finding that `--exceptions` does not accept, as [image governance](docs/image-governance.md) describes. It writes each reference with its digest to the git-ignored `images.auto.tfvars.json` in the composition root, which every later plan reads with no flag. Do not also set the image variables in the tfvars file, because a `-var-file` value overrides the file. In a government account the images come from CI instead. See [Publishing the images from CI](#publishing-the-images-from-ci). To add the internal load balancer, issue its certificate as the [container-services README](infra/terraform/container-services/README.md) describes, import it into ACM, set `container_internal_acm_certificate_arn` to its ARN, and apply again.
8. Record the `bedrock_invoke_policy_arn` output. It grants `bedrock:InvokeModel`, and the composition attaches it to the task role of the review worker, the platform service that calls Bedrock. A workstation keeps signing with the profile from the prerequisites, which already needs `bedrock:InvokeModel`, so nothing is attached at this step for local use.
9. With the secret store and Aurora enabled, and with `.venv` active, create the per-service database roles and databases before anything connects to the cluster with `inv db-bootstrap-roles --function-name "$(AWS_PROFILE=agentic-platform terraform -chdir=infra/terraform/examples/private-bedrock output -raw role_bootstrap_function_name)"`. The task signs with `AWS_PROFILE` from `config/local/platform.env`. The first scheduled rotation fails until the roles exist. Run it again whenever the Aurora cluster is created anew, as after a destroy and apply, because the new cluster has none of the roles. A service that connects before then fails with `password authentication failed`. After the first install, `inv aws-release` runs the bootstrap after each apply.
10. With `create_temporal_control_plane` enabled, deploy the Temporal control plane. It needs `create_ecs_cluster`, `create_aurora`, `create_secret_store`, and the `temporal` database role from step 9, and the UI needs two `management_subnet_cidrs` in different Availability Zones. The [temporal-control-plane README](infra/terraform/temporal-control-plane/README.md) describes each setting.
    1. Push the server, admin-tools, and UI images to the repositories in the `temporal_server_repository_url`, `temporal_admin_tools_repository_url`, and `temporal_ui_repository_url` outputs with `inv publish-temporal-images`, which prints each image reference with its digest.
    2. Choose the source of the frontend and internode certificates and set its variables in the tfvars file. Keep every certificate directory outside the repository.
        - Generated. Run `inv temporal-certs generate --out ~/.agentic-platform/temporal-tls`. It names the certificates `frontend.temporal.internal` and `internode.temporal.internal`, which are the defaults of `temporal_frontend_server_name` and `temporal_internode_server_name`. To issue other names, pass `--frontend-name` and `--internode-name` and set the two variables to match.
        - Your PKI. Place `ca.pem`, `internode.pem`, `internode-key.pem`, `frontend.pem`, and `frontend-key.pem` in one directory. `ca.pem` holds the chain to the root, and the internode certificate carries both the server and client authentication usages. Set `temporal_frontend_server_name` and `temporal_internode_server_name` to the names on the certificates.
        - ACM for the frontend. Request or import the frontend certificate in ACM, set `temporal_frontend_acm_certificate_arn` to its ARN and `temporal_frontend_server_name` to its name, and set `temporal_frontend_certificate_publicly_trusted = true` when it chains to a public root. The internode pair and `ca.pem` still come from one of the sources above, and the directory holds no frontend files.
    3. Issue the UI certificate for the name operators open the UI under, either by adding `--ui-name NAME` to `generate` or from your PKI. Import it with `aws acm import-certificate --profile agentic-platform --certificate fileb://ui.pem --private-key fileb://ui-key.pem --certificate-chain fileb://ca.pem`, and set `temporal_ui_acm_certificate_arn` to the ARN it returns.
    4. Set `temporal_server_image`, `temporal_admin_tools_image`, and `temporal_ui_image` to the references from the first step, and set `temporal_fips_140_mode = true` in a FedRAMP environment, which restricts the Temporal processes to FIPS-approved algorithms. Then plan and apply as in step 6. The server service starts at a count of zero.
    5. Write the certificates with `inv temporal-certs put --dir DIR`. It refuses a certificate that does not verify against `ca.pem`, that has expired, or that does not carry the configured server name. To track the expiry of the internode certificate in ACM, add `--import-to-acm`, set `temporal_internode_acm_certificate_arn` to the ARN it prints, apply, and subscribe the operators to `certificate_expiry_topic_arn` in the `temporal_tls` output.
    6. Run `inv temporal-deploy`. It applies the schema, starts the server, registers the namespace, and restarts the UI. Run it again after every apply that changes an image and after every `put`.
    7. Open the UI with `inv temporal-ui`, which forwards `localhost:8443` to the UI load balancer through the jumphost named by `JUMPHOST_NAME` in `config/local/platform.env`, as step 15 sets it. Map the UI certificate name to `127.0.0.1` in `/etc/hosts`, trust the CA that issued it, and browse to `https://NAME:8443`.
11. With the secret store enabled, set each external secret, for example `aws secretsmanager put-secret-value --profile agentic-platform --secret-id agentic-platform/external/github-token --secret-string file://github-token.txt`. The [secret-store README](infra/terraform/secret-store/README.md) lists every secret, which ones Terraform generates, and how each one rotates.
12. With `create_container_services`, the internal load balancer from step 7, and the Temporal control plane from step 10, run the platform services. They need the `review-signing-key` external secret from step 11.
    1. Set `container_platform_ca_file` to the `ca.pem` that issued the internal load balancer certificate. The platform and repository-intelligence images come from `images.auto.tfvars.json`.
    2. Place the platform config files, such as `integrations.yaml`, `gates.yaml`, `review-trust-root.yaml`, and, for a tenant on the rebar backend, `tickets_isolation.yaml`, in a directory outside the repository and set `container_config_dir` to it. The tasks receive them through the task definitions, so a file holds settings and never a credential. The plan refuses a tenant-only file in that directory, such as `repositories.yaml`, `github.yaml`, `jira.yaml`, or `tickets.yaml`, which each tenant publishes in its own bundle with `inv tenant-config-publish`. See [docs/tenant-config.md](docs/tenant-config.md).
    3. Adjust `container_service_counts`. The services find each repository in `repositories.yaml` at `/repositories/<name>` on the checkouts file system. With tenants, repository intelligence reads each tenant's repositories at `/tenants/<tenant>/repositories/<name>` instead, and indexes each repository with `index: true`. The tenant's activity worker keeps the checkout of each such GitHub repository there, at its `index_ref` or the tip of its default branch. The collector runs with the collector and TLS sidecar images from `images.auto.tfvars.json`, and exports traces to X-Ray and metrics to a Prometheus workspace unless `container_collector_exports_enabled = false`, and `container_xray_encryption_enabled = true` sets the region's X-Ray encryption to a customer managed key.
    4. To run Langfuse and ClickHouse, which need `create_cache`, `create_clickhouse_storage`, and `create_langfuse_bucket`, set `container_langfuse_admin_email` to the administrator's email. The Langfuse, ClickHouse, and TLS sidecar images come from `images.auto.tfvars.json`. List the operator role or user that signs in first under `langfuse_admin_password` in `secret_readers`, so it can read the generated password. Issue the ClickHouse certificate from the internal load balancer CA with `inv clickhouse-certs issue --dir DIR`.
    5. Apply as in step 6. With Langfuse, write the ClickHouse certificate to its secret with `inv clickhouse-certs put --dir DIR` after the apply.
    6. Run `inv platform-deploy`. It migrates the database as `platform_migrator`, starts ClickHouse and migrates its Langfuse schema, moves every service to its current task definition, starts a new build of each Temporal worker in its idle slot, registers the reap and intake schedules, and prunes the drained Worker Deployment versions. It leaves an older worker slot running while executions are pinned to its build, and the next deploy scales that slot to zero once they finish. Run it after every apply that changes an image or the configuration. The [container-services README](infra/terraform/container-services/README.md) describes the services and the slots.
    7. With Langfuse, open it with `inv langfuse-ui`, which forwards `localhost:8444` to Langfuse through the jumphost. Map `langfuse.<container_internal_domain>` to `127.0.0.1` in `/etc/hosts`, trust the internal load balancer CA, browse to `https://langfuse.<container_internal_domain>:8444`, and sign in as the administrator with the password from `aws secretsmanager get-secret-value --secret-id agentic-platform/generated/langfuse-admin-password`.
    8. With `create_eks`, run the EKS workloads. In an environment without a public domain, issue the inbound webhook certificate with `inv webhook-certs issue --dir DIR` and import it with `inv webhook-certs import --dir DIR`. Set `eks_webhook_certificate_arn` to the ARN it prints. Issue the MCP gateway certificate for `*.<eks_mcp_gateway_domain>` from the platform CA with `inv mcp-gateway-certs issue --dir DIR --domain DOMAIN`, where DIR holds the `ca.pem` of `inv temporal-certs generate --internal-name`, and import it with `inv mcp-gateway-certs import --dir DIR`. Set `eks_mcp_gateway_domain` to DOMAIN, `eks_mcp_gateway_certificate_arn` to the ARN it prints, which may not be the webhook certificate, and `eks_mcp_gateway_client_cidrs` to the gateways' client subnets, then apply as in step 6. Each tenant's MCP gateway receives its own internal load balancer with that certificate and those subnets. The apply creates each tenant's `<name_prefix>/tenants/<tenant>/github-webhook-secret` and `<name_prefix>/tenants/<tenant>/jira-webhook-secret` without a value, whatever the tenant count. Store each with `aws secretsmanager put-secret-value` before the deploy, because the webhook refuses a tenant's deliveries until its secrets hold a value. See [Inbound webhooks and CI](#inbound-webhooks-and-ci). Run `inv eks-deploy`. It starts the eks-deployer task in the management tier, which installs the AWS Load Balancer Controller, applies the [AWS overlay](deploy/kubernetes/README.md#the-aws-overlay), and waits for each deployment, so the workstation needs no kubectl, helm, or route to the private API. It leaves out any mounted secret without a value and prints the task's log. Run it after every apply that changes an image or the configuration, as `inv aws-release` does. Once it reports that every pod is selected by a NetworkPolicy, set `eks_network_policy_enforcing_mode = "strict"` and apply, which denies any pod no policy selects.
    9. With `tenants`, check the tenant boundary with `inv tenant-verify-aws --context <eks-context>`, as [Verifying the tenant boundary in AWS](#verifying-the-tenant-boundary-in-aws) describes.
13. To scale the platform and Temporal services to zero overnight, set `off_hours_enabled = true` and apply. The default schedule sleeps at 20:00 every day and wakes at 07:00 Monday through Friday, America/New_York, which keeps the services at zero across the quarterly Sunday credential rotation, and the Aurora cluster pauses after an hour without a connection. Set `off_hours_timezone`, `off_hours_sleep_schedule`, and `off_hours_wake_schedule` to change it, set `off_hours_sleep_enabled` or `off_hours_wake_enabled` to `false` to keep that schedule disabled across applies, and invoke the `off_hours` output's function with `aws lambda invoke --invocation-type Event --payload '{"Run":"wake"}'` to wake the services early. The sleep also scales the EKS deployments that connect to Aurora to zero, and checks before and after it stops the Temporal server that no service, pod, or database connection remains, and a failed check keeps the cluster awake and publishes to the `off_hours` output's alert topic. On a cluster bootstrapped before the secret store created the `database_monitor` secret, run the step 9 bootstrap again, so the `monitor` role the check reads as exists. The [off-hours README](infra/terraform/off-hours/README.md) describes the order, the checks, and the counts it restores.
14. For a tenant on the rebar backend, set `store.bucket`, `roles.read_only`, and `roles.write` in the tenant's `tickets.yaml` from the `bucket`, `reader_role_arn`, and `writer_role_arn` of `tenants.<tenant>.ticket_store` in `terraform output -json tenants`. Add the `rebar-tickets-reader` and `rebar-tickets-writer` profiles to `~/.aws/config` with those role ARNs, as the [rebar-ticket-store README](infra/terraform/rebar-ticket-store/README.md) shows. Point the store at the bucket with `inv rebar-store-remote`, adding `--local` when the store lives on this host, then seed it once with `git -C <store> push origin tickets`. Set `AWS_USE_FIPS_ENDPOINT=true` for that push when FIPS endpoints are required.
15. Point the local stack at the deployed jumphost. Set `BEDROCK_CONNECTIVITY_PROVIDER=jumphost`, `JUMPHOST_NAME` to the `jumphost_name` variable, which defaults to `bedrock-jumphost`, and `AWS_PROFILE` and `AWS_REGION` to the target account in `config/local/platform.env`.
16. Open the tunnel with `inv tunnel-start --detach` and confirm the private Bedrock path with `inv connectivity-check`.

For a later change, run the plan and apply from step 6 again. Read the breaking changes in [CHANGELOG.md](CHANGELOG.md) before applying a new release, because some releases need a `terraform init -upgrade` or a one-time state step.

### Verifying the tenant boundary in AWS

`inv tenant-verify-aws` checks the tenant boundary of a deployment with read-only calls. It reads `terraform output -json` of the composition root, or the file `--outputs FILE` names, prints PASS, FAIL, or SKIP for each check, and exits 1 on any FAIL and 2 on a setup error. `--context` names the kubectl context of the EKS cluster, `--region` the region, `--admin-role-arn` a role that must read no tenant secret, `--repo TENANT=REPOSITORY`, which repeats, the repository to probe for a tenant, and `--only` a comma-separated subset of the six groups below.

- `iam` runs `simulate-principal-policy` with each secret's resource policy for every tenant secret, including each secret tagged `tenant=<tenant>`. It expects each named reader to be allowed and every role of the other tenants and the admin role to be denied, and checks the tenant KMS key, the config bucket, and the bucket key the same way, with each tenant's activity worker and review worker as the readers of its own key and bundle.
- `env` reads the variable names in `/proc/1/environ` and the file names under `/mnt/secrets` of every container in each tenant's worker and review namespaces and of every `*-<tenant>` Deployment in the platform namespace, and never a value. It fails on a name of another tenant, on `REPO_INTELLIGENCE_TOKEN_KEY`, and on a SecretProviderClass that names a secret of another tenant.
- `ri` calls repository intelligence from each tenant's activity worker and expects 401 without a token, 403 for a repository of another tenant, and 200 for the tenant's own repository.
- `mounts` expects the activity worker and the review worker each to hold `/tenants/<tenant>` and the `.git` of the probed checkout, no root of another tenant, and only its own bundle. Through ECS Exec it expects the checkouts and the `scip` and `zoekt` indexes of repo-index-worker under `<tenant>/`.
- `review` expects a ready `review-worker` replica in each `tenant-<tenant>-review` namespace, running with its own `TENANT`, whose review signing key is an active key of the tenant in the trust root it loads. The probe runs inside the review worker pod and reports the key's SHA-256 fingerprint and its trust root key ID, never the key. A key of another tenant, a key the trust root does not hold, and an unset key fail.
- `claims` simulates the claim protocol against the bucket policy. Each tenant's publisher may delete its own claim marker and no other tenant's, and with `tenant_config_enforce_claims_protocol` on may upload a bundle file only with the `claims-protocol=1` tag, which also needs `s3:PutObjectTagging`. Each claims probe role trusts web identity and lists one claim digest but not `claims/`. The publishers, the probes, the inbound webhook, and `slack-poster` may read `platform/claims-protocol.json`, which must exist.
- `slack` runs with the shared Slack app deployed. It expects a ready `slack-poster` replica, and from each tenant's activity worker a 200 from `/ready` over TLS that trusts only `SLACK_POSTING_CA_FILE`, with at least 30 days left on the certificate, and the fingerprint of the worker's action key matches the one `slack-poster` holds for the tenant.

The ECS checks need `container_enable_execute_command = true` and the session-manager-plugin, and report SKIP without them. The kubectl checks need a route to the private EKS API.

To verify a sandbox account end to end, run these steps from the repository root.

1. In `infra/terraform/examples/private-bedrock/tenants.auto.tfvars`, define two tenants as `tenants.tfvars.example` shows, and set `tenant_config_admin_principals` and `container_enable_execute_command = true`.
2. Publish the images with `inv publish-platform-images`, then apply with `inv aws-release --var-file greenfield.tfvars`.
3. Write the deployment's settings into a copy of the platform config directory with `inv tenant-config-env --platform-dir <dir>`, then publish each tenant's bundle with `inv tenant-config-publish --tenant <tenant> --bundle-dir <bundle> --platform-dir <dir>`.
4. Deploy with `inv platform-deploy` and `inv eks-deploy`.
5. Keep `inv eks-api` running, run `inv tenant-verify-aws`, and expect 0 failed checks.
6. Run one ticket per tenant to a promoted pull request. Merge a pull request of the second tenant on GitHub and confirm that the inbound webhook delivers it.
7. Rotate a tenant's repository intelligence token with `aws secretsmanager rotate-secret --secret-id <arn>`, where the ARN is `repo_intelligence_token_arn` of the tenant in `terraform output -json tenants`. Then run `inv tenant-verify-aws --only ri`, and confirm that the repository intelligence log group shows no 401 response after the rotation other than those of the probe without a token.

### Publishing the images from CI

The `publish-images` workflow in `.github/workflows` builds and pushes every platform image on each `v*` tag and on manual dispatch, for `arm64` by default. It runs `inv publish-platform-images` and holds no build logic of its own, so a workflow run and a local run of the same clean commit produce the same references. The workflow runs it in stages to build in parallel. The `base` job builds and CIS-scans the hardened base and the OpenSCAP scanner and pushes both to the `al2023-base` and `al2023-openscap` repositories. One `images` job per group in `PUBLISH_GROUPS` of `scripts/publish_platform_images.py` pulls them and builds, scans, and pushes its images with `--stage group`. The `publish` job merges the groups with `--stage finalize`, which fails when a group refused an image or did not report, then signs the catalog images and writes the references. A local run without `--stage` does all of this in one process. Whichever runs first pushes, and the other finds the images already in ECR and reuses them. The workflow uploads `images.auto.tfvars.json` and a manifest as the `images-<arch>` artifact, and attaches a build provenance attestation to each image it pushed, stored in ECR beside the image. Verify one with `gh attestation verify oci://<reference> --repo navapbc/agentic-development-platform`.

The workflow signs in to AWS through the account's GitHub OIDC provider, so GitHub holds no AWS key.

1. Set `create_github_image_publisher = true` in the tfvars file, and `github_oidc_provider_arn` to the account's provider for `token.actions.githubusercontent.com` when one already exists, then apply. The `github_image_publisher_role_arn` output is the role. It trusts only this repository's workflows on `main` and on `v*` tags, through `github_repository` and `github_publish_refs`, and can push only to the platform repositories. This repository's tokens carry GitHub's immutable subject, so also set `github_repository_ids = { owner_id = 11320847, repository_id = 1339837798 }`.
2. Set the repository variables with `gh variable set AWS_PUBLISH_ROLE_ARN --body <role arn>`, `gh variable set AWS_PUBLISH_REGION --body <region>`, and `gh variable set AWS_IMAGE_SIGNING_PROFILE_ARN --body "$(terraform -chdir=infra/terraform/examples/private-bedrock output -raw image_signing_profile_arn)"`. For finding exceptions, also run `gh variable set AWS_CONFIG_BUCKET --body "$(terraform -chdir=infra/terraform/examples/private-bedrock output -raw config_bucket)"` and `gh variable set AWS_IMAGE_EXCEPTION_ROLE_ARN --body "$(terraform -chdir=infra/terraform/examples/private-bedrock output -raw github_image_exception_role_arn)"`. Then create a GitHub environment named `image-exception` under Settings, Environments, add the required reviewers who approve platform finding exceptions, and enable Prevent self-review. Under Deployment branches and tags, limit the environment to `main`. The `image-exception` workflow runs only after a reviewer approves it, and its AWS role trusts no job outside that environment or off `main`.
3. Push a `v*` tag, or run `gh workflow run publish-images.yml` once the workflow is on `main`.
4. Download the artifact into the composition root with `gh run download <run id> --name images-arm64 --dir infra/terraform/examples/private-bedrock`, then run `inv aws-release`, which plans the root, applies after confirmation, and runs `inv platform-deploy`.

### Tearing down the AWS infrastructure

The composition root protects its data by default, so a destroy needs a preparation apply first. The bootstrap root stays, because it holds the state of every other root.

1. Set `aurora_deletion_protection = false` in the tfvars file. In a disposable environment also set `aurora_skip_final_snapshot = true` to delete the cluster without a final snapshot, and `secret_recovery_window_days = 0`. Apply the change with `AWS_PROFILE=agentic-platform terraform apply -var-file=greenfield.tfvars`. Terraform reads these settings from state when it destroys, so this apply must come first.
2. Stop the tunnel with `inv tunnel-stop`.
3. Run `inv aws-destroy`, or `inv aws-destroy --plan-only` to see what it removes and keeps. It plans a destroy of every resource the composition root manages except the ECR repositories, their keys, and their images, and each tenant's rebar ticket store with its bucket, key, and roles, because the store is the system of record for the tenant's tickets. It applies the destroy only after you type the account ID. It refuses to run when a kept module depends on a resource the destroy removes, which an apply of the current configuration resolves. Before the destroy it removes what Terraform does not own but would trip over, which is the load balancers, target groups, and security groups the AWS Load Balancer Controller created for Ingress resources and any ECS task started outside a service, such as a jumphost session. It also empties every bucket it destroys that Terraform would refuse to delete, such as the tenant config bucket, so run it as a principal in `tenant_config_admin_principals`. After the destroy it deletes the secrets left pending deletion, so a rebuild can reuse their names, and lists every tagged resource that still carries the name prefix. That list includes the kept repositories, the kept ticket stores, the bootstrap buckets, and, for some hours, deleted resources the tagging API still reports, such as inactive ECS clusters and task definitions. Add `--delete-images` to delete the repositories and their images too. Add `--delete-stores` to delete the ticket stores and the tickets they hold. Each store bucket carries `prevent_destroy`, so the run leaves it out of the planned destroy and applies the destroy, which removes the store's bucket policy, key, and roles. It then empties each bucket, every version and delete marker included, immediately before it deletes the bucket with `aws s3api delete-bucket`, because a writer can add versions while the destroy runs, and removes the bucket from state with `terraform state rm`. The bucket policy is gone by then, so IAM alone governs that step, and the principal that runs it needs `s3:ListBucketVersions`, `s3:DeleteObjectVersion`, and `s3:DeleteBucket` on the store buckets. A bucket the run cannot delete stays in state. The run still purges the pending secrets, then exits non-zero and prints the rerun command, such as `inv aws-destroy --var-file greenfield.tfvars --delete-stores`. A rerun with only released buckets left skips the plan and treats a bucket that no longer exists as deleted.

The destroy removes the external secret values, so a rebuild sets them again as in step 11. The KMS keys wait 30 days before deletion and can be restored with `aws kms cancel-key-deletion` during that time. A final snapshot, when one is taken, and the ClickHouse file system backups in the `aws/efs/automatic-backup-vault` vault remain after the destroy and are deleted separately.

Rebuild with the steps above from step 6. The kept repositories still hold the images, and `images.auto.tfvars.json` still names them, so the rebuild needs no publish unless the sources changed. The kept ticket stores keep their bucket names and roles, and their roles trust each recreated worker role by its ARN, so each tenant's worker finds its tickets after the rebuild.

## Vendored binaries

One binary lives under `vendor/bin` and is provisioned outside the Python install. The Jira Cloud ticket source calls the Jira REST API v3 directly with the site's account email and API token, so it needs no Atlassian CLI.

`codebase-memory-mcp` is an optional Repository Intelligence provider that supplies file-level reference and caller candidates. It has no release binary and is built from its upstream MIT-licensed source at `https://github.com/DeusData/codebase-memory-mcp`. Run `inv cbm-build`, which clones the upstream repository at the pinned tag and builds the binary into `vendor/bin/codebase-memory-mcp`. Pass `--source <path>` to build from an existing local checkout for a closed environment, or `--ref <tag>` to build a different upstream version. The Repository Intelligence services mount that path read-only and drive the binary as a per-call subprocess, so CBM engages automatically once the binary is present. When the binary is absent the provider is skipped and the stack runs on its other providers.

## Configuration

`config/local/platform.env` holds the platform settings, grouped by concern. The defaults in `config/local/platform.env.example` work for a local run except where a value is specific to your account or deployment. Each tenant's settings and credentials live in `config/local/tenants/<tenant>.env`, copied from `config/local/tenants/tenant.example.env`, and a value there replaces the platform value of the same name for that tenant's pods. The platform settings file refuses `TENANT`, `TENANTS`, and every setting the table below places in the tenant's settings file. See [Local tenants](#local-tenants).

| Group | Keys | What to set |
| --- | --- | --- |
| Postgres | `POSTGRES_*`, `DATABASE_URL`, `ALEMBIC_DATABASE_URL` | Defaults work locally. Both URLs target the `postgres` service, and a host-run task rewrites the address to the published port |
| Temporal | `TEMPORAL_HOST`, `TEMPORAL_NAMESPACE`, `TEMPORAL_TASK_QUEUE`, `TEMPORAL_TLS_CA`, `TEMPORAL_TLS_SERVER_NAME` | Defaults work locally, without TLS. A deployed client sets `TEMPORAL_TLS_CA` to the CA bundle, inline or as a file path, and `TEMPORAL_TLS_SERVER_NAME` to the name on the frontend certificate. A server name alone verifies against the system trust store, as for a public ACM certificate |
| Bedrock | `AWS_PROFILE`, `PLATFORM_AWS_PROFILE`, `AWS_REGION`, `BEDROCK_CONNECTIVITY_PROVIDER`, `BEDROCK_ENDPOINT_URL`, provider keys | Set your profile and provider. See [Bedrock connectivity](#bedrock-connectivity) |
| Cluster credentials | `AWS_LOGIN_COMMAND`, `AWS_LOGIN_SESSION_SECONDS`, `AWS_LOGIN_STATIC_PASSTHROUGH`, `AWS_CREDENTIALS_WARN_SECONDS` | How `inv aws-login` obtains the credentials it copies into the cluster. See [Credentials in the cluster](#credentials-in-the-cluster) |
| Cluster | `K8S_CONTEXT`, `K8S_NAMESPACE`, `K8S_COMPOSE_ADDRESS`, `K8S_IMAGE_LOAD`, `K8S_IMAGE_LOAD_TARGET` | The cluster, the namespace, the address pods reach Compose on, and how images reach the cluster. Defaults suit Docker Desktop. See [The cluster workloads](#the-cluster-workloads) |
| LiteLLM | `LITELLM_BASE_URL`, `LITELLM_MASTER_KEY`, `RUN_MODEL_BUDGET_USD`, `RUN_MODEL_ACCESS_TTL_SECONDS`, `TENANT_MODEL_BUDGET_USD`, `TENANT_MODEL_BUDGET_DURATION`, `TENANT_MODEL_RPM_LIMIT`, `TENANT_MODEL_TPM_LIMIT` | Set a local master key. The model limits apply to the per-run keys pods receive. See [The cluster workloads](#the-cluster-workloads) |
| Review (rebar) | `REBAR_LLM_*`, `REVIEW_ATTESTATION_SECRET` | Point at LiteLLM, set an attestation secret for the HMAC fallback |
| Review signing | `REVIEW_SIGNING_ENABLED`, `REVIEW_SIGNING_KEY`, `REVIEW_TRUST_ROOT_PATH` | On by default. Each tenant sets its own `REVIEW_SIGNING_KEY` in its settings file, a key the trust root lists as an active key of the tenant. Provision the keys and the trust root, or set enabled to false. See [docs/review-verdict-signing.md](docs/review-verdict-signing.md) |
| Authorship signing | `AUTHORSHIP_SIGNING_ENABLED`, `AUTHORSHIP_IDENTITY_ID`, `AUTHORSHIP_SIGNING_KEY_PATH` or `AUTHORSHIP_SIGNING_KEY` | On by default, active only on the rebar backend with an identity set. Jira does not participate. The identity and the key belong in the tenant's settings file. See [docs/authored-identity-signing.md](docs/authored-identity-signing.md) |
| Backends | `TICKET_BACKEND`, `REPOSITORY_ROOT`, `SOURCE_CONTROL_LOCAL_*` | Select the ticket backend, where repository checkouts appear in a container, and the local backend's artifacts and operators. Each repository's source-control backend is set in `repositories.yaml`. See [Ticket and source-control backends](#ticket-and-source-control-backends) |
| Admission | `MAX_CONCURRENT_RUNS`, `EXECUTION_ORPHAN_GRACE_SECONDS`, `MODEL_PATH_PROBE` | Cap on the tenant's runs in flight, the grace window before a dead run's slot is reclaimed, and the model path probe that defers intake while the model path is down. Defaults work locally. See [Limits](#limits) |
| Dependency discovery | `DEPENDENCY_DETECTION_ENABLED`, `DEPENDENCY_REPLAN_ATTEMPTS` | Enable cross-ticket dependency discovery and set the re-plan attempt cap. Defaults to off. See [Cross-ticket dependency discovery](#cross-ticket-dependency-discovery) |
| Integration tokens | `GITHUB_TOKEN`, `JIRA_API_TOKEN`, `JIRA_PAT`, `REGISTRY_TOKEN` | The secrets named by `token_ref` in the tenant's `github.yaml` and `jira.yaml`, and the token of the tenant's registry identity, set in the tenant's settings file. See [Integration credentials](#integration-credentials) |
| Service tokens | `COORDINATION_SHARED_SECRET`, `MCP_GATEWAY_TOKEN` | The bearer tokens the coordination service and each tenant's MCP gateway require. `COORDINATION_SHARED_SECRET` is a platform setting, and each tenant sets its own `MCP_GATEWAY_TOKEN` in its settings file. Each service refuses to start while its token is empty, and `inv config-check` reports both. See [Local tenants](#local-tenants) |
| Webhook secrets | `GITHUB_WEBHOOK_SECRET`, `JIRA_WEBHOOK_SECRET` | A tenant's signing secrets for GitHub and Jira deliveries to the inbound webhook, set in the tenant's settings file. The platform holds no webhook signing secret. See [Inbound webhooks and CI](#inbound-webhooks-and-ci) |
| Slack escalation | `SLACK_WEBHOOK_URL`, `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_SIGNING_SECRET`, `ESCALATION_ACTION_KEY` | A tenant's own Slack app, which posts each parked run with the buttons that resolve it, and the key that signs those buttons, set in the tenant's settings file. Empty leaves Slack on `SLACK_WEBHOOK_URL` with no buttons. See [docs/slack-escalation.md](docs/slack-escalation.md) |
| Shared Slack app | `SLACK_SHARED_BOT_TOKEN`, `SLACK_SHARED_APP_TOKEN`, `SLACK_SHARED_SIGNING_SECRET` | The credentials of the deployment's shared Slack app, set in `config/local/platform.env`. The app itself is defined in `config/local/slack-shared-app.yaml`, copied from its `.example`. The bot token reaches only the `slack-poster` deployment, and the app-level token, for Socket Mode, and the signing secret, for the request URL, reach only the inbound webhook. See [The shared app](docs/slack-escalation.md#the-shared-app) |
| Alert email | `SMTP_HOST`, `SMTP_PORT`, `ALERT_EMAIL_FROM`, `ALERT_EMAIL_TO` | The SMTP relay, the sender, and the tenant recipients of alert email. The administrator recipients come from `platform-escalation.yaml`. See [Platform administrators](#platform-administrators) |
| Observability | `LANGFUSE_*`, `OTEL_EXPORTER_OTLP_ENDPOINT` | Defaults work locally |

The non-secret integration settings, including the repository and project allowlists, live in the tenant's YAML files under `config/local/tenants/<tenant>/` rather than in a settings file. See [Integration credentials](#integration-credentials). The platform gate selection lives in `config/local/gates.yaml`, which a tenant's own `gates.yaml` replaces, and a tenant's optional external gate engines live in its `gate_engine.yaml`. See [Configurable gates](#configurable-gates).

The tracked files under `config/platform` hold configuration the platform owns and every deployment shares, so they carry no `.example` template and are not edited per operator. `litellm-config.yaml` and `litellm_redaction.py` configure the LiteLLM gateway, and `rebar-review.toml` holds the rebar review model classes. `platform-escalation.yaml` is the exception, an operator-edited file copied from `config/platform/platform-escalation.yaml.example` and git-ignored, as [Platform administrators](#platform-administrators) describes. `config/local` holds the platform's operator-edited files, and `config/local/tenants/` holds each tenant's. Both are git-ignored and shipped as templates, the `.example` files of `config/local` for the platform, and the folder `config/local/tenants/tenant.example/` with the settings file `config/local/tenants/tenant.example.env` for a tenant. [docs/tenant-config.md](docs/tenant-config.md#platform-and-tenant-files) classifies each file.

### Platform administrators

A platform fault reaches the tenant as its effect and the statement that work resumes on its own, and its fix reaches the platform administrators that `config/platform/platform-escalation.yaml` names. Copy `config/platform/platform-escalation.yaml.example` to it, and set an administrator Slack channel under `administrators.slack.channel`, an administrator email list under `administrators.email`, or both. With only the email list set, the administrators receive email only, and with only the channel set, Slack only. The channel requires the shared Slack app, and `administrators.slack.allowlist` names who may press the buttons of an administrator post, in the forms of a tenant's `escalation.yaml`. `inv config-check`, every activity worker at start, and the Slack posting service at start refuse a file that names neither, and a missing file. A deployed process reads the file from the directory `PLATFORM_ENV_CONFIG_DIR` names. See [Platform administrators](docs/slack-escalation.md#platform-administrators).

Locally, the administrator email reaches Mailpit. Start it with `docker compose --profile verify up -d mailpit`, set `SMTP_HOST=host.docker.internal`, `SMTP_PORT=1025`, and `ALERT_EMAIL_FROM` in `config/local/platform.env`, list an address with a dotted domain under `administrators.email`, such as `admins@platform.test`, run `inv k8s-reload`, and read the messages at http://localhost:8025.

### Integration credentials

Non-secret integration config lives in the git-ignored YAML files of the tenant's folder, `config/local/tenants/<tenant>/`, and the secret tokens live in the tenant's settings file, `config/local/tenants/<tenant>.env`. The YAML never holds a secret. It names one with `token_ref`, and the platform reads the value from the environment variable of that name locally and from Secrets Manager in AWS.

For example, `github.yaml` sets `token_ref: GITHUB_TOKEN` and `<tenant>.env` sets `GITHUB_TOKEN=<your token>`. Do not paste a token into the YAML. Set it in the tenant's settings file under the key the config names. Every `token_ref` you use must have a matching key there. The repository list lives in `repositories.yaml` and the project allowlist in `jira.yaml`, so the settings file holds only the secrets.

### Source-control repositories

A tenant's `repositories.yaml`, `config/local/tenants/<tenant>/repositories.yaml` locally, lists every repository the tenant works on, and it is the repository authorization boundary. Every tenant bundle must hold one. The tenant template holds the committed copy, so a tenant created from it starts with the demo repositories. The file is git-ignored. Each entry names its source-control backend, so one installation can deliver to GitHub repositories and to local git folders together. The allowlist of the GitHub integration and the promotion policy's `allowed_repos` input are derived from this file. Repository intelligence serves and indexes each tenant's repositories from the `repositories.yaml` of that tenant's config bundle.

`defaults` sets `backend`, `default_branch`, and `index` for every entry that leaves them unset. An entry accepts these fields:

| Field | Meaning |
|---|---|
| `backend` | `github` or `local` |
| `default_branch` | The branch an execution bases its change on when the ticket declares no `base:` label |
| `index` | `true` makes repository intelligence index the checkout |
| `index_ref` | The ref repository intelligence indexes, the checkout's `HEAD` when unset |
| `path` | The checkout on the host, absolute or relative to the platform checkout. Required for `local`, and needed by the local stack for any indexed repository |
| `host`, `owner`, `token_ref` | Overrides of the `github.yaml` default identity, for a `github` repository only |

```yaml
config_version: 1

defaults:
  backend: github
  default_branch: main

repositories:
  agentic-demo-service:
    path: ../agentic-demo-service
    index: true
  legacy-core:
    host: enterprise
    owner: platform
  local-demo:
    backend: local
    path: ~/src/local-demo
```

Inside a container each checkout appears at `REPOSITORY_ROOT/<name>`, `/repos` locally and `/repositories` on ECS. `inv repos-compose` mounts each repository that names a `path`, read-write into the activity worker for a `local` repository so the worker can commit to it, and read-only everywhere else. Commands that run on the host, such as `inv operator-done`, use the `path` directly.

Repository intelligence and its index worker receive neither a settings file nor the `config/local` directory. They receive the settings the `x-repo-intelligence-env` anchor of `compose.yaml` lists, so a setting these services need is added there, and `compose.repositories.yaml` mounts each tenant's bundle directory read-only, without the signing keys or the tenant settings files. A bind mount of one file keeps the inode it was created with, so after editing a `repositories.yaml`, run `inv repos-compose`, then `docker compose -f compose.yaml -f compose.override.yaml -f compose.repositories.yaml up -d`. The generated file labels both services with `com.agentic-platform.registry-sha256`, the SHA-256 of the mounted registries, so the `up` recreates them when a registry changed. A `docker compose up` without `compose.repositories.yaml` starts both services with no registry.

The settings `SOURCE_CONTROL_BACKEND`, `SOURCE_CONTROL_LOCAL_ROOT`, `SOURCE_CONTROL_LOCAL_REPOS`, `REPO_INTELLIGENCE_REPOS`, `REPO_INTELLIGENCE_REPO_ROOT`, `REPO_INTELLIGENCE_COMMIT`, and `GITHUB_DEFAULT_BASE_BRANCH` are no longer read. A process that finds one of them in its environment or in a settings file refuses to start and names the `repositories.yaml` field that replaced it.

### GitHub source configuration

A tenant's `github.yaml`, `config/local/tenants/<tenant>/github.yaml` locally, holds the connection and identity used to reach each repository with backend `github`. The tenant template holds the committed copy. The file is git-ignored, so your edits never conflict with a repository update.

`hosts` names a connection once, its REST API base and its git base, and reuses it under a short key. `default` sets the host, owner, and token reference applied to every GitHub repository in `repositories.yaml`, and an entry there overrides any of the three for itself. A github.com repository that uses the default identity needs no override. Version 2 of the file moved the `allowlist` and `repositories` sections to `repositories.yaml`, and a file that still sets either is refused.

```yaml
config_version: 2

hosts:
  github-com:
    api_url: https://api.github.com
    git_base_url: https://github.com
  enterprise:
    api_url: https://ghe.example.com/api/v3
    git_base_url: https://ghe.example.com

default:
  host: github-com
  owner: agentic-demo
  token_ref: GITHUB_TOKEN
```

### Pull request base branch

Every execution opens its pull request against its repository's `default_branch` in `repositories.yaml`, which defaults to `main`. A ticket overrides that for itself with a `base:<branch>` label, so a change that only makes sense on top of an unmerged pull request can target that pull request's branch instead. Rebar tags and Jira labels both feed this, so the convention is the same on either backend.

```
base:alice/PLAT-482
```

The setting applies to every ticket that carries no `base:` label, so existing tickets are unaffected. Repeating one value is a duplicate and resolves to it.

A declaration that cannot be honoured holds the ticket and raises the same unroutable alert as a ticket that cannot be routed to a repository. That covers two cases, a declared branch that does not exist on the remote, and two `base:` labels naming different branches. Neither falls back to the default branch, because an execution rooted at the wrong branch would produce a pull request whose diff is not the one the ticket asked for.

### Jira source configuration

A tenant's `jira.yaml`, `config/local/tenants/<tenant>/jira.yaml` locally, maps each project to the site, account, token, and board used to reach it. The tenant template holds the committed copy. The file is git-ignored, so your edits never conflict with a repository update.

`allowlist` lists the projects the platform may reach and is the authorization boundary. `acceptance_field` names the Jira custom field that holds acceptance criteria, and an empty value skips it. `sites` names a connection once, its site url and an `auth_mode` of `cloud` or `datacenter`, and reuses it under a short key. `default` sets the site, account fields, token reference, and board applied to any allowlisted project you do not list under `projects`. A `projects` entry overrides the site, account, token, or board for one project, and anything it leaves unset inherits the default. A cloud identity carries an `email` and a `token_ref` for the API token, and a datacenter identity carries a `token_ref` for the PAT. `default_repo` names the repository the Jira intake reconciler targets when a ticket names none, and it must be in the GitHub allowlist. `intake_label` gates intake so only issues carrying that Jira label enter the platform, and an empty value admits every not-Done issue in the project. It resolves per project with the default as the fallback, the same as the board and `default_repo`.

`statuses` lists the board's available status names, and `flow` maps the two moves the platform drives, `work_started` on the work claim and `ready_for_review` on the draft pull request, onto concrete statuses. Every status in `flow` must appear in `statuses` or the config fails closed at load. Leave a `flow` stage unset to skip it. A board with no review status leaves `ready_for_review` unset, keeps the ticket in its `work_started` status, and relies on the pull request linkback as the review signal. The platform never invents a status and never advances a ticket to a terminal status such as Done.

```yaml
allowlist:
  - AGENTDEV

acceptance_field: ""

sites:
  cloud:
    url: https://your-org.atlassian.net
    auth_mode: cloud
  datacenter:
    url: https://jira.example.com
    auth_mode: datacenter

default:
  site: cloud
  email: agent@example.com
  token_ref: JIRA_API_TOKEN
  board: AGENTDEV
  default_repo: agentic-demo-service
  statuses: [Backlog, Selected for Development, In Progress, In Review, Done]
  flow:
    work_started: In Progress
    ready_for_review: In Review

projects:
  PLATFORM:
    site: datacenter
    token_ref: JIRA_PAT
    board: PLATFORM
    statuses: [Backlog, Selected for Development, In Progress, Done]
    flow:
      work_started: In Progress
```

### Integration delivery modes

`config/local/integrations.yaml` sets how each inbound integration is delivered. Copy the committed template with `cp config/local/integrations.yaml.example config/local/integrations.yaml` and edit the copy. A tenant's own `integrations.yaml` replaces it for that tenant. `modes` names the three integrations `pr_closed`, `jira_intake`, and `ci_status`, and gives each a mode of `polling`, `webhook`, or `hybrid`. `polling` reconciles on the level-triggered poll only, `webhook` accepts inbound deliveries only, and `hybrid` runs both with the poll as the fallback. `config_version` records the schema version of the file. Every inbound path is duplicate-safe through the coordination idempotency ledger, so a webhook and a poll for the same event converge on one outcome. The webhook reads each tenant's modes from that tenant's `integrations.yaml`, or from this file when the tenant has none, and answers a signed delivery with 503 until it has read the modes once, so the sender records the delivery as failed and can redeliver it.

### Ticket and source-control backends

The platform reads work from a ticket backend and delivers changes to a source-control backend. `TICKET_BACKEND` in `config/local/platform.env`, or in a tenant's settings file for that tenant, is `jira` (default) or `rebar`. Each repository in [`repositories.yaml`](#source-control-repositories) names its own source-control backend, `github` (default) or `local`. The two axes are orthogonal, so a rebar store can target GitHub and a Jira project can target a local folder.

`MAX_CONCURRENT_RUNS` caps the runs of one tenant in flight at once across every ticket source, because each tenant's worker counts and admits only its own tenant's executions, and excess candidates are deferred to a later intake pass. At the start of each pass the reconciler reclaims the slot of any non-terminal execution whose workflow is missing or closed, once the execution is older than `EXECUTION_ORPHAN_GRACE_SECONDS`, so a crashed run does not hold a slot forever. Each reclaimed execution raises an `orphan_reclaimed` alert that names `inv restart` and writes an `EXECUTION_ORPHAN_RECLAIMED` audit event. A run that fails on an error no outcome handles records its execution as `FAILED` and raises a `run_failed` alert itself, so the reconciler does not reclaim it.

With `MODEL_PATH_PROBE` on, which is the default and which the EKS overlay turns off, intake sends a one-token completion to LiteLLM with the planning model before it starts a run and reuses the answer for 50 seconds, so a pass with many candidates probes once and a pass with no candidate sends no model call. When the answer names a failing hop, intake defers every candidate with the reason `model_unavailable` and the hop, starts no run, and keeps the rebar watermark behind the deferred tickets so the next pass reads them again. A Jira ticket that a webhook delivery defers is picked up by the next poll pass, which lists every candidate. The hop is `credentials` for an expired or invalid AWS session, `bedrock_path` when LiteLLM cannot connect to the Bedrock endpoint, and `litellm` when the worker cannot reach LiteLLM. The first deferral of an outage sends one `model_path_unavailable` alert. The tenant's escalation channels receive the effect, the statement that work resumes on its own, and how to validate, with Acknowledge, Run validation, and Fix done in Slack, and its Jira or rebar comment lands on the deferred ticket that found the outage. The platform administrators receive the error and the fix, naming `inv aws-login`, `inv tunnel-start --detach`, or `inv k8s-reload` for the hop. The first pass whose probe answers again, or a Fix done click that finds the path healthy, resolves the alert, edits its posts, posts the recovery in their threads, and starts the deferred tickets. The `model_path_health` table records each tenant's open outage and the side-effect ledger records each alert, so repeated passes and a worker restart send no second alert. A model call that fails on one of these hops during a run fails at once as `ModelUnavailable` naming the hop, without retrying. When the call belongs to the plan stage, or LiteLLM is unreachable while the run records its manifest, the run parks as `model_unavailable` instead of failing. It keeps its gathered context and base commit, records its execution at `AWAITING_HUMAN`, and raises a `model_unavailable` alert, whose tenant message states the effect and whose administrator message names the restore command and `inv resume-parked --issue ISSUE`. An intake pass that finds a parked run for the tenant probes the path even with no candidate, with `MODEL_PATH_PROBE` on or off, and the first fresh probe that answers resumes the tenant's parked runs. With the probe off, intake defers no ticket, and a probe that fails while a run is parked raises the `model_path_unavailable` alert with its buttons. A resumed run repeats the stage that parked, the plan stage under a new plan child workflow without spending a dependency replan, and a second failure parks it again under a new park key. A run that started before the `model-path-park` patch, or before the `manifest-model-path-park` patch for a manifest park, fails as `run_failed`.

#### Rebar ticket backend

Set `TICKET_BACKEND=rebar` to track work in a git-backed rebar ticket store instead of Jira. Copy the tenant's template with `cp config/local/tenants/tenant.example/tickets.yaml.example config/local/tenants/<tenant>/tickets.yaml`, replace `<tenant>` in the copy with the tenant name, and edit it. Copy the platform's isolation file with `cp config/local/tickets_isolation.yaml.example config/local/tickets_isolation.yaml`. Both files are git-ignored and are required whenever a tenant selects the rebar backend. `inv config-check` reports whether it is current.

`backend.repo_root` points at the rebar store working tree. `backend.project` labels the ticket source, and `backend.default_repo` names the repository a ticket targets when it names none. `backend.status_flow` maps the platform's lifecycle stages `work_started`, `ready_for_review`, and `terminal` onto the store's own statuses, drawn from rebar's vocabulary of `idea`, `open`, `in_progress`, `closed`, `blocked`, `cancelled`, and `deleted`. The `poll` section runs change detection under an authenticated reader identity restricted to approved roles and redacts any field outside `allowed_fields`. The `store`, `roles`, and `provenance` sections, with the evidence and audit buckets and writer roles of the platform file `tickets_isolation.yaml`, keep the ticket store's object-store location and credentials separate from the evidence and audit stores, and the loader fails closed on any overlap. A tenant `tickets.yaml` that sets `isolation` is refused. See [docs/tickets-store-credentials.md](docs/tickets-store-credentials.md) for the credential fields and [docs/rebar-ticket-api.md](docs/rebar-ticket-api.md) for the store API the backend calls.

Seed the store from an operator-provided Excel export with `inv import-rebar-tickets --xlsx <path>`, which imports through rebar's own capability. Add `--reset` to wipe and re-initialize the store first, `--status` to import only selected statuses, and `--limit` to cap the count.

The `rebar-intake-<tenant>` schedule starts a draft-PR execution for each ready ticket in the tenant's store. The tenant's worker installs it at startup, `inv intake --schedule` installs it on demand, and `inv intake` runs one pass. `inv rebar-changes` reports new tickets, field changes, and status changes since the last intake pass. It reads the intake cursor without saving it, so a report never hides a ticket from the next intake pass.

The store can sync to S3 through the `git-remote-s3` helper, which the `review` extra installs. The `store` section of `tickets.yaml` names the bucket, the prefix, and two AWS profiles. `inv rebar-store-remote` points the store's git remote at the bucket so that it fetches under `reader_profile` and pushes under `writer_profile`. When the remote is an S3 URL, the activity worker validates the isolation rules of `tickets_isolation.yaml` and the remote at startup and refuses to start on a mismatch. A store with no remote stays local-only and skips the check.

Locally the store syncs to the `rebar-tickets` bucket in MinIO. Copy `config/local/rebar-store-aws-config.example` to `config/local/rebar-store-aws-config`, which defines both profiles against MinIO with the `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` values. Both local profiles use the MinIO root credentials, so the read and write split is enforced only in AWS. When the activity worker starts and `repo_root` holds no store, it creates one from the bucket with `rebar init`, which fetches every ticket the bucket holds, and selects the identity in `AUTHORSHIP_IDENTITY_ID`. A new workspace volume therefore starts with the tickets the bucket holds and needs no copy from the host. `inv rebar-store-remote` repairs a store whose remote differs from `tickets.yaml`, in a one-off pod because the worker refuses to start until the remote matches.

#### Local source-control backend

Set `backend: local` and `path` on a repository in `repositories.yaml` to deliver its changes to a git folder on disk instead of GitHub. `inv repos-sync` copies the repository into the cluster, and the local backend commits the change to an `agent/<task_id>` branch in that copy, performs no push, and opens no pull request. It commits a `SUMMARY.md`, a `change.patch`, and the run's pull record to `refs/agent-results/agent/<task_id>` beside the branch. A tenant worker started with `TENANT` set namespaces the branch under the tenant, so the branch becomes `agent/<tenant>/<task_id>` and its record lands on `refs/agent-results/agent/<tenant>/<task_id>`. `inv fetch-results` brings the agent branches and their results refs back into the checkout at `path`. Read the patch with `git show refs/agent-results/agent/<task_id>:change.patch`. The promotion policy does not require CI for a local repository, because the repository has no CI to report.

A local-backend run has no merge webhook, so an operator completes it. When the run reaches the promoted branch it parks at `AWAITING_PR_CLOSE`. Run `inv operator-done --workflow-id ID --repo REPO --branch agent/<task_id>`, or `--branch agent/<tenant>/<task_id>` for a tenant run, which runs `inv fetch-results` for the repository, verifies the published results in the host checkout, and signals completion, which advances the ticket to its terminal status. Add `--closed-unmerged` to complete as closed-unmerged rather than merged. `SOURCE_CONTROL_LOCAL_OPERATORS` is the comma-separated allowlist of operators authorized to run the command, matched against the operating system account, and the workflow id prints when the pipeline starts.

`inv operator-done` records each completion in a ledger under `SOURCE_CONTROL_LOCAL_ARTIFACTS_ROOT`, so a repeated command signals nothing. An empty value keeps the ledger in `.agent-workspaces/.agent-publish` inside the platform checkout, and a `/workspaces` prefix resolves to `.agent-workspaces`.

### Cross-ticket dependency discovery

Two tickets admitted together can turn out to depend on each other even when neither ticket declares it. Set `DEPENDENCY_DETECTION_ENABLED=true` to have a run detect during planning whether its change depends on another in-flight run, through file-impact overlap and unresolved-symbol references against the runs still in flight. On a hit the run records the dependency on the ticket store, pauses on a dependency checkpoint without holding compute, and resumes only once the blocking ticket reaches certified terminal completion. On resume it re-captures its base and re-plans against the updated tree, then re-verifies. A dependency-cycle guard fails a mutual dependency rather than looping, and `DEPENDENCY_REPLAN_ATTEMPTS` bounds the re-plan attempts before a run whose dependency stays unresolved fails with a recorded reason.

Detection is off by default, so a deployment that does not set the flag behaves exactly as before. Each run's predicted touch set is held in the platform database, so overlap detection is backend-neutral. Recording a dependency, reading a ticket's blockers, and reading its dependents are ticket-graph operations each backend supplies natively. The rebar backend uses its native links and is always graph-active. A Jira deployment uses issue links and is graph-active only for a project that configures `dependency_link_type` with the name of an existing Jira link type, for example `Blocks`, so the blocking issue blocks the dependent issue. A project that leaves it unset publishes its touch set but records nothing and pauses on nothing. Projects that share a repository must use the same link type.

### Rebar review gate models

`pyproject.toml` carries the `[tool.rebar.llm]` table that maps rebar's three model classes onto the same Bedrock Claude tiers as `config/platform/litellm-config.yaml`. No class declares a fallback leg, so a tier that cannot reach Claude fails once rebar exhausts its retry budget rather than answering from a different model family. The table widens that budget past rebar's default because there is no leg to fall to. `[tool.rebar.verify]` sits alongside it and carries the close and claim gate flags.

Both tables live in `pyproject.toml` because that is a tracked file rebar discovers on its own. A gate reads its config from an attested snapshot materialised with `git checkout-index`, which holds only tracked files, so an untracked project `rebar.toml` is invisible to it and rebar falls back to its built-in model-class defaults. Those point at direct Anthropic and cannot authenticate against this deployment, which surfaces as an authentication error for a provider the project never configured and leaves the gate returning `INDETERMINATE` rather than a verdict. A local `rebar.toml` also takes precedence over `pyproject.toml` in rebar's discovery walk, so one present in a working tree shadows these tables entirely. Do not create one.

`config/platform/rebar-review.toml` holds the same model classes for the two callers that name a config file by path rather than relying on discovery. The review worker manifest in `deploy/kubernetes` names it through `REBAR_LLM_CONFIG_FILE`, and `inv rebar-review-plan` and `inv rebar-review-code` name it for host runs. It layers over the discovered table with identical values, so the merge changes nothing. `tests/unit/test_rebar_review_config.py` asserts the two declarations stay equal.

Naming the file is now a convenience rather than a requirement, so `rebar review-plan`, `rebar review-code` and `rebar transition ... closed` all resolve the Bedrock classes when run directly.

## Tenants

Teams share one deployment as tenants. A tenant is a trust boundary, a set of credentials and everything that may see them, which are its tickets, its repositories, its config bundle, its images, and its workspace. Teams that share credentials share a tenant. One tenant may hold repositories in several languages, because the language of a repository is its runtime profile, not its tenant. Every run belongs to the tenant whose activity worker started it, and the platform has no default tenant.

Each tenant receives the names below, locally and in AWS.

| Item | Name |
| --- | --- |
| Activity worker namespace | `tenant-<tenant>` |
| Sandbox, gate, checks, and scanner pod namespace | `tenant-<tenant>-sandbox` |
| Review worker namespace | `tenant-<tenant>-review` locally |
| Temporal task queue | `<TEMPORAL_TASK_QUEUE>-<tenant>`, `agent-platform-<tenant>` by default |
| Intake and reap schedules | `<source>-intake-<tenant>` and `<REAP_SCHEDULE_ID>-<tenant>`, `orphan-reaper-<tenant>` by default |
| Workspace | `/tenants/<tenant>` in the tenant's worker |
| Config bundle | The directory `config/local/tenants/<tenant>/`, or `tenants/<tenant>/` of `TENANT_CONFIG_BUCKET` when that is set |
| Image prefix | `tenant_prefix` of the platform `image_policy.yaml`, `host.docker.internal:5001/tenants/<tenant>/` locally and `<name_prefix>/tenants/<tenant>/` in ECR |
| LiteLLM team | The team whose ID is the tenant name |
| Repository checkouts | `/tenants/<tenant>/repositories/<repo>`, which repository intelligence reads read-only |
| Repository index | `<index root>/<tenant>/<repo>@<commit>` in repository intelligence |
| Repository intelligence token | `REPO_INTELLIGENCE_TOKEN` in the tenant's worker, derived from `REPO_INTELLIGENCE_TOKEN_KEY` locally and read from the secret `<name_prefix>/tenants/<tenant>/repo-intelligence-token` in AWS, which rotates every 30 days when `create_secret_store` is set |
| MCP gateway | The `mcp-gateway` Deployment in `tenant-<tenant>`, which runs as the tenant's worker ServiceAccount |
| MCP gateway token | `MCP_GATEWAY_TOKEN` of the tenant's settings locally, and the secret `<name_prefix>/tenants/<tenant>/mcp-gateway-token` in AWS, which only the tenant's worker role and the operators in the tenant's `mcp_gateway_token_readers` read |
| Jira webhook path | `/webhook/jira/<tenant>` of the inbound webhook, verified with `JIRA_WEBHOOK_SECRET_<TENANT>` |
| GitHub webhook secret | `GITHUB_WEBHOOK_SECRET_<TENANT>` in the inbound webhook, which verifies the pull-request deliveries of the tenant's repositories |
| Review signing key | `REVIEW_SIGNING_KEY` of the tenant's settings file locally, which only the tenant's review worker receives and which `review-trust-root.yaml` must list as an active key of the tenant |

### Local tenants

The local tenants are the folders of `config/local/tenants/` that have a settings file beside them, so the folder `config/local/tenants/<tenant>/` and the file `config/local/tenants/<tenant>.env` make one tenant. The folder `tenant.example/` and the file `tenant.example.env` are the templates and name no tenant. A folder without its settings file, or a settings file without its folder, is refused, and the cluster render refuses to run without a tenant. Onboarding or offboarding a tenant changes no platform file. `inv k8s-reload` renders the three namespaces, an activity worker, a review worker, and a workspace for each tenant, gives every pod the tenant list as `TENANTS` and each tenant's pods their `TENANT`, and the workflow worker polls the task queue of each. With `TENANT_CONFIG_BUCKET` empty, each worker reads its config bundle from the directory `config/local/tenants/<tenant>/`. A host task that acts for one tenant, such as `inv repos-sync`, `inv rebar-changes`, `inv operator-done`, `inv tenant-config-validate`, and `inv tenant-config-publish`, takes `--tenant`, which may be omitted only when one local tenant exists. It reads `config/local/platform.env` and then `config/local/tenants/<tenant>.env`.

Repository intelligence answers a request only with the bearer token of a tenant, and only for that tenant's repositories. It answers 401 to a request without a known token and 403 to a request for another tenant's repository. Locally it derives each tenant's token from `REPO_INTELLIGENCE_TOKEN_KEY` of `config/local/platform.env`, and `inv k8s-reload` gives each tenant's worker its own token as `REPO_INTELLIGENCE_TOKEN` and withholds the key from every cluster pod. A host task such as `inv index-repo --local` sends the token of the tenant `--tenant` names. Each tenant's MCP gateway sends its own tenant's token.

To rotate the tokens locally, change `REPO_INTELLIGENCE_TOKEN_KEY` in `config/local/platform.env` and run `inv k8s-reload`. Its `docker compose up` recreates repository intelligence, which derives the tokens at startup, because its environment changed, and the cluster rollout restarts every tenant's worker and gateway with the new token. In AWS, repository intelligence reads the current and the previous version of each tenant's token secret through its task role and accepts both. It reads them again every `TENANT_CONFIG_REFRESH_SECONDS`, and at once when a request presents an unknown token, at most once every 10 seconds. A completed rotation restarts the tenant's activity worker and MCP gateway, which then present the new token, and a pod that has not restarted keeps its access with the previous one.

Each tenant reads its settings and credentials from `config/local/tenants/<tenant>.env` and its config bundle from `config/local/tenants/<tenant>/`, and no tenant reads another tenant's files or a platform copy of a tenant-only file. A tenant's worker receives the platform settings of `config/local/platform.env` with its own settings file applied over them, and none of the values another tenant's file sets. `config/local/platform.env` refuses every setting a tenant owns, which are `GITHUB_TOKEN`, `JIRA_API_TOKEN`, `JIRA_PAT`, `REGISTRY_TOKEN`, `SLACK_WEBHOOK_URL`, `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_SIGNING_SECRET`, `ESCALATION_ACTION_KEY`, `GITHUB_WEBHOOK_SECRET`, `JIRA_WEBHOOK_SECRET`, `MCP_GATEWAY_TOKEN`, `REVIEW_SIGNING_KEY`, and the `AUTHORSHIP_*` identity, and names the tenant's settings file as their location. A tenant's settings file may not set `REPO_INTELLIGENCE_TOKEN` or any `REPO_INTELLIGENCE_TOKEN_*` setting. `inv k8s-reload` refuses a tenant without its own `repositories.yaml`, a tenant without an `MCP_GATEWAY_TOKEN` of its own, a tenant without a `REVIEW_SIGNING_KEY` while `REVIEW_SIGNING_ENABLED` is true, and a platform `config/local/review-signing-key` file. With more than one tenant, it also refuses a rebar ticket store outside `/tenants/<tenant>/` or overlapping another tenant's bucket prefix, two tenants that share an `INTAKE_SCHEDULE_ID`, an `MCP_GATEWAY_TOKEN`, a `REVIEW_SIGNING_KEY`, a `SLACK_BOT_TOKEN`, a `SLACK_APP_TOKEN`, or an `ESCALATION_ACTION_KEY`, and two tenants whose config claims one resource. The tenant's MCP gateway receives the same settings Secret and config bundle as its worker.

Each tenant's review worker runs in `tenant-<tenant>-review` with `TENANT` set to the tenant and the tenant's config bundle, and mounts only the tenant's workspace, read-only at `/tenants/<tenant>`. It receives the tenant's settings without the tenant's integration credentials, MCP gateway token, and repository intelligence token, and with the tenant's `REGISTRY_TOKEN` when the tenant sets one, which its gate and scanner pods need on an external registry. It also receives the tenant's `REVIEW_SIGNING_KEY`, which no activity worker, MCP gateway, or sandbox pod receives. Its ServiceAccount is bound to the sandbox Role of `tenant-<tenant>-sandbox`, where it starts the tenant's gate and scanner pods. The platform namespace runs no review worker.

The steps below add the tenant `beta` beside `adp`. Both of beta's files under `config/local/tenants/` are git-ignored.

1. Copy the templates with `cp -R config/local/tenants/tenant.example config/local/tenants/beta` and `cp config/local/tenants/tenant.example.env config/local/tenants/beta.env`. Replace the entries of `beta/repositories.yaml` with beta's repository, such as `beta-web` with `backend: local` and `path` set to its checkout, add that repository's commands to `beta/checks.yaml`, and add the credentials beta needs, such as `GITHUB_TOKEN` for a `github` repository, to `beta.env`. Replace the `MCP_GATEWAY_TOKEN` placeholder in `beta.env` with the output of `openssl rand -hex 32`. Generate beta's review signing key with `ssh-keygen -t ed25519 -f /tmp/beta-review-key -N "" -C review-signer@beta -q`, set `REVIEW_SIGNING_KEY="<the contents of /tmp/beta-review-key>"` in `beta.env`, add the public key in `/tmp/beta-review-key.pub` to `config/local/review-trust-root.yaml` as a key whose `tenant` is `beta`, and delete both files. Set `GITHUB_WEBHOOK_SECRET` and `JIRA_WEBHOOK_SECRET` there when beta receives webhook deliveries. To run beta on the rebar backend, set `TICKET_BACKEND=rebar` in `beta.env`, rename `beta/tickets.yaml.example` to `beta/tickets.yaml`, and replace `<tenant>` in it with `beta`.
2. Validate the bundle, mount the beta checkout into repository intelligence, deploy the tenant, and give its review worker the AWS credentials with `inv tenant-config-validate --tenant beta && inv repos-compose && inv k8s-reload && inv aws-login`. The beta worker creates its rebar ticket store from the `beta/tickets/` prefix of the `rebar-tickets` bucket.
3. Generate beta's authoring key with `ssh-keygen -t ed25519 -f /tmp/beta-signing-key -N "" -C beta-agent -q`.
4. Mint beta's identity in its store with `kubectl -n tenant-beta exec deploy/activity-worker -c activity-worker -- python -c "from services.orchestration.authorship import create_authoring_identity; print(create_authoring_identity('beta-agent', 'agent-platform@users.noreply.invalid', '$(cat /tmp/beta-signing-key.pub)', repo_root='/tenants/beta/rebar-tickets'))"`. The email must be one that `poll.identity_roles` of `beta/tickets.yaml` maps to a reader role.
5. Select the identity in the store with `kubectl -n tenant-beta exec deploy/activity-worker -c activity-worker -- sh -c 'cd /tenants/beta/rebar-tickets && rebar identity use <identity id>'`. The intake poll reads tickets as the selected identity and is denied until one is selected.
6. Add `AUTHORSHIP_IDENTITY_ID=<identity id>` and `AUTHORSHIP_SIGNING_KEY="<the contents of /tmp/beta-signing-key>"` to `beta.env`, delete `/tmp/beta-signing-key` and `/tmp/beta-signing-key.pub`, and run `inv k8s-reload`. The worker re-selects the identity whenever it recreates the store.
7. Copy the beta checkout into its worker with `inv repos-sync --tenant beta`.
8. Create a ticket with `kubectl -n tenant-beta exec deploy/activity-worker -c activity-worker -- sh -c 'cd /tenants/beta/rebar-tickets && rebar create task "<title>" --repos beta-web -d "<description>"'`. The `rebar-intake-beta` schedule starts its run within a minute, and `inv rebar-changes --tenant beta --new` reads the store as beta's worker does.
9. Complete a run that reached `promote_pr` with `inv operator-done --tenant beta --workflow-id <workflow id> --repo beta-web --branch agent/beta/<ticket id>`.

To offboard beta, remove `config/local/tenants/beta/` and `config/local/tenants/beta.env`, and run `inv k8s-reload`, which renders no beta workloads.

### Tenants in AWS

The `tenants` map of the `private-bedrock` composition root creates each tenant's worker identity, secrets, image prefix, config bundle prefix and publisher role, signing profile, ticket store, and workspace access point. [Onboarding a tenant](infra/terraform/examples/private-bedrock/README.md#onboarding-a-tenant) is the procedure for a new tenant, and [cost attribution](infra/terraform/examples/private-bedrock/README.md#cost-attribution) splits the bill by the `tenant` tag. [docs/local-to-aws-mapping.md](docs/local-to-aws-mapping.md#tenants) maps each local tenant item to its AWS counterpart.

### Config bundles and runtime profiles

A tenant owns the config files that describe its work, which are `repositories.yaml`, `checks.yaml`, `gate_engine.yaml`, `github.yaml`, `jira.yaml`, `tickets.yaml`, `profiles.yaml`, `escalation.yaml`, and `image_exceptions.yaml`, and publishes them as a config bundle. The bundle may also hold `gates.yaml` and `integrations.yaml`, which replace the platform copies for the tenant, and `registries.yaml`, which extends the platform copy. Each worker checks its bundle source every `TENANT_CONFIG_REFRESH_SECONDS`, 60 by default. It validates a new bundle before it activates it, keeps the last valid bundle active when a new one fails, and alerts with the reasons. A run's first activity records the tenant and the version of each bundle file in the run's determinism manifest, and every later activity of the run reads that version. [docs/tenant-config.md](docs/tenant-config.md) documents the files, the validation, and every default.

Each repository in `repositories.yaml` may name a runtime profile, which selects its sandbox image, its default checks, and its gate overrides. The platform catalog in `config/platform/runtime-profiles.yaml` defines `python-fastapi`, `node-react`, `java-spring`, and `go-service`, whose images are written `catalog:agent-server-<variant>` and `catalog:checks-<language>` and resolve through `RUNTIME_IMAGES`. A tenant adds its own profiles in `profiles.yaml`. [docs/runtime-profiles.md](docs/runtime-profiles.md) describes the catalog, the profile fields, and how a tenant brings its own sandbox image.

### Image governance

Every image a tenant pod runs passes five layers, which are bundle validation against the platform `image_policy.yaml`, the ECR pull scope of the tenant's worker, the `agentic-dev-platform-tenant-images` admission policy on the tenant's sandbox namespace, buildah's `policy.json` inside each builder pod, and the Amazon Inspector scan gate with optional AWS Signer verification. A finding the scan gate refuses is accepted only by an entry of the platform's `platform/image_exceptions.yaml` or, for the tenant's own images, of the tenant's bundle `image_exceptions.yaml`. Locally the scan gate and the signature check are off. [docs/image-governance.md](docs/image-governance.md) describes each layer.

### Limits

| Limit | Set by | Default | Scope |
| --- | --- | --- | --- |
| Runs in flight | `MAX_CONCURRENT_RUNS` | 4 | Per tenant. A tenant's worker counts and admits only its tenant's executions, and defers the excess to a later intake pass |
| Sandbox namespace resources | `sandbox_quota` of the tenant's entry in AWS, rendered as a ResourceQuota | None | Every pod of the tenant's sandbox namespace together. No setting counts sandboxes alone, so the `pods` hard limit caps them with the other pods. The local render sets no quota |
| Per-run model budget | `RUN_MODEL_BUDGET_USD` | 10 | The virtual key LiteLLM issues for each run |
| Per-run key expiry | `RUN_MODEL_ACCESS_TTL_SECONDS` | 86400 | The same key, which the run deletes when it ends |
| Tenant model budget | `TENANT_MODEL_BUDGET_USD` over `TENANT_MODEL_BUDGET_DURATION` | 0 over `30d` | The tenant's LiteLLM team. 0 sets no budget. While it is spent, intake defers every ticket and running runs park at their next stage |
| Limit grant band | `LIMIT_GRANT_STEP_PERCENT`, `LIMIT_GRANT_PERIOD_PERCENT` | 25, 100 | The share of a configured limit one request, and all requests in a run or budget period, may add |
| Tenant rate limits | `TENANT_MODEL_RPM_LIMIT`, `TENANT_MODEL_TPM_LIMIT` | 0 | The tenant's LiteLLM team. 0 sets no limit |

A run that reaches a run limit parks, and a spent tenant model budget parks running runs at their next stage. The tenant's Slack alert offers Request increase over the amounts inside the grant band, and an administrator's Approve adds the amount to the limit for that run or budget period without a restart. A period grant expires at the period reset, which also resumes the parked runs. Park all jobs on the period alert defers intake until Resume jobs, and running runs finish. [slack-escalation.md](docs/slack-escalation.md#alert-buttons) describes the buttons.

In AWS a tenant entry's `settings` and `model_limits` set these values for the tenant's worker alone. [The cluster workloads](#the-cluster-workloads) describes how the worker issues the run key and maintains the team.

## Bedrock connectivity

`inv tunnel-start` and `inv connectivity-check` dispatch to the provider named by `BEDROCK_CONNECTIVITY_PROVIDER`. Every provider satisfies the same reachability contract, so the platform code runs unchanged when you swap providers. Every path terminates at a private endpoint, so inference stays inside the compliance boundary. There is no public-endpoint provider.

| Provider | Path | Required config |
| --- | --- | --- |
| `jumphost` (default) | SSM port-forward through an on-demand jump-host | `JUMPHOST_NAME`, `JUMPHOST_ENV`, `JUMPHOST_CONNECT_SCRIPT`, `JUMPHOST_SESSION_DURATION_SECONDS`, `JUMPHOST_KEEPALIVE_SECONDS` |
| `ssh-bastion` | SSH local forward through a bastion | `SSH_BASTION_TARGET` |
| `direct` | No tunnel. The caller originates inside the VPC | `BEDROCK_ENDPOINT_URL` optional |

`BEDROCK_ENDPOINT_URL` is the injected endpoint used by boto3 and the Bedrock model client. An empty value uses the default regional resolver. A project with no interface endpoint can apply the `infra/terraform/vpc-endpoints` module to provision one, or apply the `infra/terraform/examples/private-bedrock` composition to stand up the whole private path at once.

Set `AWS_USE_FIPS_ENDPOINT=true` in a deployed environment to select FIPS-validated service endpoints on every AWS SDK path, the native review Bedrock client, the LiteLLM gateway, the evidence object store, and the rebar ticket sync. The variable is wired into the worker and LiteLLM containers and read by botocore, so it covers all of them at once. Leave it false locally, because the tunnel and MinIO use custom endpoints that have no FIPS variant.

### Credentials in the cluster

LiteLLM and each tenant's review worker sign their Bedrock calls with credentials that `inv aws-login` writes to the `aws-credentials` Secret of the platform namespace and of each tenant's `tenant-<tenant>-review` namespace. Nothing under `~/.aws` is mounted into a pod. Each pod reads the Secret through `credential_process`, and the helper reports an expiry no later than 20 minutes ahead, so the AWS SDK rereads the Secret within that window. A renewal therefore reaches both pods without a restart, a few minutes after `inv aws-login` writes it.

`inv aws-login` resolves the credentials in one of three ways.

- When `AWS_LOGIN_COMMAND` is set, it runs that command attached to the terminal and reads credentials in the `credential_process` JSON format from its output. A Kion profile signs in through the browser and Okta this way with `AWS_LOGIN_COMMAND="kion favorite <name> --credential-process"`. Run `inv aws-login` again when the credentials near expiry.
- Otherwise it resolves `PLATFORM_AWS_PROFILE`, or `AWS_PROFILE` when that is empty, through the AWS SDK. An SSO profile whose session expired runs `aws sso login` first. A profile whose `~/.aws/credentials` entry carries a session token is copied as it is.
- A static access key, one with no session token, is exchanged for session credentials through `sts:GetSessionToken` lasting `AWS_LOGIN_SESSION_SECONDS`, 12 hours by default. Set `AWS_LOGIN_STATIC_PASSTHROUGH=true` to copy the key itself.

`inv smoke-test` reports when the credentials expire and fails once they have. The review worker logs a warning naming `inv aws-login` every five minutes once the credentials are within `AWS_CREDENTIALS_WARN_SECONDS` of their expiry. `PLATFORM_AWS_PROFILE` keeps the platform's profile pinned in `config/local/platform.env` when your shell exports another `AWS_PROFILE`. Host-side tooling such as `inv tunnel-start` keeps reading `AWS_PROFILE`.

#### Renewing the session with the host agent

`inv local-renew` checks the `aws-credentials` Secret of the platform namespace once. When the credentials are missing, expired, or within `AWS_CREDENTIALS_WARN_SECONDS` of their expiry, it renews them through the `inv aws-login` code path. When `BEDROCK_CONNECTIVITY_PROVIDER` is `jumphost` or `ssh-bastion` and no background tunnel is running, it starts one as `inv tunnel-start --detach` does. It prints one `[local-renew]` line for each check and exits non-zero only when a renewal or a tunnel start it attempted failed. `inv local-renew --watch` repeats the check every `--interval` seconds, 60 by default, until it is stopped, and a failed check does not stop it.

The renewal runs without a person only for a static access key, which it exchanges for `sts:GetSessionToken` credentials, or for an `AWS_LOGIN_COMMAND` that completes without a prompt. A profile that signs in through SSO needs `aws sso login` in a browser, so `inv local-renew` reports the profile and skips the renewal. Run `inv aws-login` at a terminal for that profile. A profile entry that carries a fixed session token is reported and skipped in the same way.

Each renewal, tunnel restart, and failure it cannot fix is reported on the open model path outage of every tenant. The agent writes the report to the `model_path_health` table through the published Postgres port, since it runs on the host, rewriting the `postgres:5432` address of `DATABASE_URL` to `localhost` and `POSTGRES_HOST_PORT`. The tenant's activity worker posts the report in the threads of the tenant and administrator alerts at its next intake pass, and then probes the model path past its cache, so a restarted tunnel resolves the alert with no click. A failure the agent cannot fix is posted once, and the alert keeps its manual fix, its validation, and Fix done.

On macOS, `inv local-renew-install` writes the LaunchAgent `~/Library/LaunchAgents/com.navapbc.agentic-dev-platform.local-renew.plist` and loads it with `launchctl bootstrap gui/<uid>`. The agent is a KeepAlive job that runs `uv run inv local-renew --watch --interval 60` from this checkout, so launchd starts it at login and restarts it after it exits. Pass `--interval <seconds>` to change the interval. The job's `PATH` holds the directories of `uv`, `kubectl`, `aws`, `docker`, and `session-manager-plugin` as they resolve at install time, so rerun the install after moving any of them. The agent appends its output to `~/Library/Logs/agentic-dev-platform-local-renew.log`. A tunnel the agent starts outlives a restart of the agent. `inv local-renew-uninstall` unloads the job and removes its plist. Rerun `inv local-renew-install` to replace a job an earlier release installed with a fixed interval.

On another host, keep `inv local-renew --watch` running under the host's service manager from the checkout, with the directories of `uv`, `kubectl`, and `aws` on its `PATH`, or add a crontab entry that runs `inv local-renew` every minute.

```
* * * * * cd /path/to/agentic-dev-platform && PATH=/usr/local/bin:/usr/bin:/bin uv run inv local-renew >> "$HOME/agentic-dev-platform-local-renew.log" 2>&1
```

### Reaching the private endpoint

The `vpc-endpoints` module provisions a `bedrock-runtime` interface endpoint that admits 443 only from the in-VPC subnet CIDRs you pass, with private DNS on. That means `bedrock-runtime.<region>.amazonaws.com` resolves to the endpoint's private IPs for any caller inside the VPC and is unreachable from outside it.

- From in-VPC compute (an EKS pod or an EC2 host in an allowed subnet): set `BEDROCK_CONNECTIVITY_PROVIDER=direct` and leave `BEDROCK_ENDPOINT_URL` empty. Private DNS routes the call over the endpoint. Attach the `bedrock-iam` module's `bedrock:InvokeModel` policy to the workload role.
- From a developer laptop: the private endpoint is not reachable directly, so forward through an in-VPC hop. Set `BEDROCK_CONNECTIVITY_PROVIDER=jumphost` for an SSM port-forward through a host in an allowed subnet, or `ssh-bastion` for an SSH local forward through a bastion, then run `inv tunnel-start` followed by `inv connectivity-check`. The hop resolves and originates the request inside the VPC.
- `inv connectivity-check` runs a TLS handshake to `bedrock-runtime` over the selected provider and reports the result, so use it to confirm any path.

### Provisioning modules

The AWS infrastructure is split into reusable Terraform modules under `infra/terraform`. `vpc-endpoints` owns the shared interface and gateway endpoints, `ecr` owns the jumphost image registry, `cloudtrail` owns the audit trail, `bedrock-iam` owns the `bedrock:InvokeModel` policy, `bedrock-jumphost-fargate` provisions an ephemeral ECS Exec hop to the private endpoint, and `evidence-store` provisions the S3 bucket for the evidence and audit object store under Object Lock. `egress` provides the outbound path through a NAT instance or a NAT Gateway, and `dns-firewall` limits the VPC to an allowlist of domains. The data tier is `aurora-postgresql` for the platform database, `elasticache` for the Valkey cache, `clickhouse-storage` for the ClickHouse file system, and `langfuse-blob-store` for the Langfuse upload bucket. `secret-store` holds the platform secrets in Secrets Manager, creates the per-service database roles through `inv db-bootstrap-roles`, and rotates the database and cache credentials. `tf-state` provisions the encrypted, versioned state bucket, and `access-logs` provisions the bucket that receives S3 server access logs from every other bucket. The `infra/terraform/bootstrap` root creates both once per account, and each composition root takes the access-log bucket name as its required `access_log_bucket`. Each is toggleable so an account reuses infrastructure it already has. The `infra/terraform/examples/private-bedrock` composition root wires them into one apply over a tiered network with public, application, management, and data subnets, keeps its state in the S3 backend, and works from zero or against an existing VPC through tfvars. After the apply, build and push the jumphost image with `inv publish-jumphost-image --tag v1` and attach the emitted `bedrock:InvokeModel` policy to the workload role. See [infra/terraform/examples/private-bedrock/README.md](infra/terraform/examples/private-bedrock/README.md).

### Evidence and audit object store

The review evidence and the audit events persist to Postgres by default. Setting `EVIDENCE_OBJECT_STORE_ENABLED=true` adds a write-once-read-many tier that persists each evidence and audit object to an S3-compatible store under Object Lock, so a record cannot be altered or deleted within its retention window, and the Postgres row records the object location. Provision the deployed bucket with the [evidence-store](infra/terraform/evidence-store) module, and set `EVIDENCE_OBJECT_STORE_ENDPOINT_URL`, `EVIDENCE_OBJECT_STORE_BUCKET`, the region, and the credentials in `config/local/platform.env`. In a deployed environment the credentials come from the workload role, so the access and secret keys stay empty. For a local MinIO opt-in, run `inv evidence-bucket-bootstrap` once to create the Object-Lock bucket with a default retention. The activity and review workers run a startup preflight that refuses to start when the store is enabled but the bucket is missing or unlocked.

`EVIDENCE_RETENTION_DAYS` sets how long every evidence and audit record is retained, in days. It defaults to 2555 days, which is seven years, satisfying the organization-defined AU-11 audit retention and exceeding the OMB M-21-31 floor. Adjust it in `config/local/platform.env` to your records-retention schedule. The value is written onto every stored record and applied as the S3 Object Lock retain-until window, and it is consumed by the evidence object-store sink, the audit object writer, and the `evidence-bucket-bootstrap` task. It applies to records written after it is set, since a stored object is immutable for its window.

Each record carries an evidence classification that selects its retention window. The recognized classifications are `standard`, `security`, and `audit`. Plan-review, code-review, and acceptance-verification verdicts and engine gate results are `standard`. Security-review verdicts and scanner findings are `security`. Audit events are `audit`. The classification is assigned by the producer and validated when the record is constructed, so an unknown value fails closed. `EVIDENCE_RETENTION_CLASSIFICATION_DAYS` overrides the baseline per classification through a comma-separated list of `classification:days` pairs, for example `security:3650,audit:3650`. Retention resolves to the record's own numeric retention when set, then the classification override, then `EVIDENCE_RETENTION_DAYS`, so a per-classification window overrides the baseline while an explicit numeric retention overrides both.

## Services and ports

`inv local-up` builds the images, runs the `db-migrate` task, applies the Temporal schemas and namespace, starts the services below, and waits up to ten minutes for every service to report healthy. It fails and names the service when one does not. Each long-running service declares a health check. The HTTP services answer `/health` or their own readiness endpoint, the Temporal workers and `repo-index-worker` refresh a heartbeat file that `python -m services.healthcheck heartbeat` checks for freshness, and `opa`, `otel-collector`, and `tempo` build from thin images that add a static loopback probe because their upstream images carry no shell or HTTP client. `temporal` builds the same way because its upstream image carries no Temporal CLI. Run `docker compose ps` to see each service's health. The four backing databases `agent_platform`, `temporal`, `temporal_visibility`, and `langfuse` are created in the one Postgres container.

| Service | Host port | Role |
| --- | --- | --- |
| `postgres` | 5432 | Platform, Temporal, and Langfuse databases |
| `temporal` | 7233 | Durable workflow engine |
| `temporal-ui` | 3001 | Workflow inspection UI |
| `workflow-worker` | none | Temporal worker for workflows |
| `coordination-service` | 8130 | Claims, ordering, exactly-once, orphan reaping. Every mutating call needs the `COORDINATION_SHARED_SECRET` bearer token |
| `repo-intelligence` | 8120 | Context packages built from indexed repos |
| `repo-index-worker` | none | Reindexes each repo when its commit moves |
| `langfuse-web` | 3000 | LLM tracing and prompt UI |
| `langfuse-worker` | none | Langfuse ingestion and background jobs |
| `clickhouse` | none | Langfuse analytics store |
| `redis` | none | Valkey cache and Langfuse ingestion queue |
| `minio` | 9090, 9091 | Shared S3-compatible object store |
| `otel-collector` | 4317, 4318 | Telemetry pipeline. It keeps the exported platform log records, structlog audit events included, in rotated JSON files on the `otel-logs` volume, which `inv platform-logs` reads |

The one-shot services run under the `tasks` profile, so `up` never creates them. The `inv` tasks run them with `docker compose run --rm`, and Docker removes each container when its command exits.

| Service | Run with | Role |
| --- | --- | --- |
| `db-migrate` | `inv db-migrate`, `inv db-reset`, `inv local-up` | Applies the migrations |
| `schedule-bootstrap` | `inv schedules-install` | Removes the untenanted reap and intake schedules, which each tenant's worker replaces with its own |
| `temporal-admin-tools` | `inv local-up`, `inv temporal-upgrade` | Applies the Temporal schemas and registers the `default` namespace |

The workers and `coordination-service` check the schema revision at startup. While the database is behind the migrations their image carries, they wait and log `Run inv db-migrate` every 30 seconds. When the database holds a revision their image does not carry, as after a newer checkout migrated it, they exit.

The `registry` service runs under the `registry` profile. It is the local stand-in for ECR that the gate, checks, and scanner pods pull the gate engine, checks, semgrep, trivy, and osv-scanner images from, because buildah inside those pods pulls from a registry rather than from the Docker image store. `inv gate-engine-images` and `inv runtime-images` start it, push those images to it as `localhost:5001`, and write them as `host.docker.internal:5001` references with `GATE_REGISTRY_TLS_VERIFY=false`, which lets the pods pull from it over plain HTTP. `inv local-up` starts it before the cluster workloads, and its `registry-data` volume keeps the pushed images across restarts. `inv local-down`, `inv local-stop`, and `inv local-destroy` act on the `registry` and `verify` profiles as well, so they also stop the registry and Mailpit, and `inv local-destroy` removes the `registry-data` volume with the rest. `inv local-down` and `inv local-stop` also suspend the cluster's CronJobs, which the next `inv k8s-reload` or `inv k8s-deploy` resumes.

### The cluster workloads

LiteLLM and the inbound webhook run in the `agentic-dev-platform` namespace of the local cluster. Each tenant's activity worker and MCP gateway run in `tenant-<tenant>`, its review worker runs in `tenant-<tenant>-review`, and its sandbox, gate, checks, and scanner pods run in `tenant-<tenant>-sandbox`. No pod mounts a workstation directory. Each tenant's workspace is a hostPath PersistentVolume on the cluster node at `/var/lib/agentic-dev-platform/tenants/<tenant>`, which the tenant's worker mounts at `/tenants/<tenant>` and the tenant's review worker mounts there read-only. Every other input reaches the cluster at deploy time as an image, a ConfigMap, or a Secret, and repository data moves only when an `inv` task copies it through the Kubernetes API. The pods reach the Compose services on the ports Compose publishes, at `K8S_COMPOSE_ADDRESS`.

| Workload | Host port | Role |
| --- | --- | --- |
| `activity-worker` | none | Temporal worker for one tenant's activities, one per tenant in its `tenant-<tenant>` namespace. Creates the tenant's sandbox and gate pods and reaches each on its pod IP |
| `opa` | none | Policy decisions, a sidecar of the activity worker bound to its loopback |
| `review-worker` | none | Temporal worker for one tenant's review activities, one per tenant in its `tenant-<tenant>-review` namespace, reading the tenant's execution checkouts from the tenant's workspace, which it mounts read-only at `/tenants/<tenant>`, and signing verdicts with the tenant's `REVIEW_SIGNING_KEY` |
| `litellm` | 4000 | Single gateway to Bedrock, published through a `LoadBalancer` Service |
| `inbound-webhook` | 8140 | Webhook front door. See [Inbound webhooks and CI](#inbound-webhooks-and-ci) |
| `mcp-gateway` | none | Read-only MCP tool gateway, one per tenant in its `tenant-<tenant>` namespace, which reads with the tenant's credentials and allowlists and only the tenant's executions. Its Service is a ClusterIP Service, so reach it with `kubectl -n tenant-<tenant> port-forward svc/mcp-gateway 8150:80`. Every `/mcp` request needs `Authorization: Bearer <MCP_GATEWAY_TOKEN>` with the tenant's token, and the health paths answer without it. See [deploy/kubernetes/README.md](deploy/kubernetes/README.md#mcp-gateway-authentication) |

`inv k8s-reload` builds the platform and OPA images with the build command `inv publish-platform-images` uses, loads them into the cluster as `K8S_IMAGE_LOAD` names, renders `deploy/kubernetes/local` with the settings, config files, and policies of this checkout, and rolls every deployment. It rebuilds the Compose platform services with the same build identifier, so the cluster and Compose workers register as one Worker Deployment version. The Compose workflow worker runs workflow code from that image. To run it from the working tree while developing, set `COMPOSE_DEV_MOUNTS=true` in `config/local/platform.env`, which applies [`compose.dev-mounts.yaml`](compose.dev-mounts.yaml). The worker imports the modules a workflow passes through once at start and reads workflow modules again on each task, so restart it with `docker compose restart workflow-worker` after an edit, and leave the mounts off while a test runs on the stack. Run it after changing code or config. `inv k8s-deploy` applies the manifests for the last build without rebuilding, `inv k8s-delete` removes the workloads and keeps the workspace volume unless given `--volumes`, and `inv local-down` scales the workloads to zero.

Each tenant's workspace holds the tenant's execution checkouts under `/tenants/<tenant>/workspaces`, the copies of its local-backend repositories under `/tenants/<tenant>/repositories`, its local-mode gate engines under `/tenants/<tenant>/gate-engines`, and the rebar ticket store. `inv repos-sync` sends each local-backend repository of the tenant `--tenant` names to the tenant's activity worker as a git bundle over `kubectl exec`. It leaves out the `agent/*` branches and every commit the copy already holds, and only fast-forwards, so it adds commits and never replaces a branch the agent wrote. It sends each local-mode gate engine as its working tree, uncommitted edits included. Run it after committing to a local-backend repository or editing a local engine. A GitHub repository is cloned and pushed over HTTPS from the pod.

The `inv` tasks that operate on the worker's state, such as `inv intake`, `inv repair`, `inv gate`, `inv restart`, `inv tenant-jobs`, `inv limit-grant`, `inv index-repo`, `inv rebar-changes`, and `inv import-rebar-tickets`, run in the activity worker pod through `kubectl exec`. `--local` still runs them on the host. Each takes `--tenant`, which addresses that tenant's activity worker, or with `--local` runs the host command for that tenant, and which may be omitted only when one local tenant exists. `inv logs --service NAME` follows a cluster deployment's logs as well as a Compose service's, and for `activity-worker`, `mcp-gateway`, and `review-worker` it follows the deployment of the tenant `--tenant` names.

Under the `jumphost` and `ssh-bastion` providers, LiteLLM and the review worker each run a relay sidecar that forwards `bedrock-runtime.<region>.amazonaws.com:443` from the pod's loopback to the tunnel on the host, so TLS still verifies against the Bedrock certificate. Under `direct` no relay runs.

Sandbox, CI repair, and gate engine pods call LiteLLM with a virtual key issued for their run, never the master key. Before a stage starts such a pod, the activity worker creates the tenant's LiteLLM team with `TENANT_MODEL_BUDGET_USD` over `TENANT_MODEL_BUDGET_DURATION`, `TENANT_MODEL_RPM_LIMIT`, and `TENANT_MODEL_TPM_LIMIT`, or updates it to those limits, and issues the run key under that team with `RUN_MODEL_BUDGET_USD` and an expiry of `RUN_MODEL_ACCESS_TTL_SECONDS`. A zero value removes that limit from the team. Each read of the period budget, by intake, a run at a stage start, or `inv limit-grant`, brings the team to those limits too, so a budget set on an existing team takes its budget period while the budget is spent and no run issues a key. The worker derives the key value from the master key and the execution id, so the value is never stored or written to Temporal history, and a stage of a resumed run renews the same key. The run deletes the key when it ends, and the expiry removes a key whose run never ends. When LiteLLM refuses a call because the run or tenant budget is spent, the run stops with `run_model_budget_exceeded` or `tenant_model_budget_exceeded`, recorded as a `cap_breach` audit event. LiteLLM keeps the keys, teams, and spend in its own `litellm` Postgres database, which `inv local-up`, `inv k8s-reload`, and `inv k8s-deploy` create when it is missing and `inv db-reset` leaves in place.

Every model call names the tenant of its run with the tag `tenant:<tenant>`. The run key's metadata carries the tag, so LiteLLM adds it to every request a sandbox, CI repair, or gate engine pod makes with the key. Calls that the workers make with the master key add it themselves, in the request metadata of `invoke_model`, in the `x-litellm-tags` header of the rebar review and repair calls, in the LiteLLM `extra_body` of the coding conversation, and in `ANTHROPIC_CUSTOM_HEADERS` for a gate engine. A tenant's activity worker and review worker read the tenant from `TENANT`. The review worker polls only `agent-platform-review-<tenant>`, the review queue of its tenant, runs each review activity under the config bundle its run recorded, and refuses without retry a review activity whose run's execution record names another tenant. LiteLLM records the tag in its spend logs next to the tenant's team and passes it to Langfuse as a trace tag. The tenant also rides as trace metadata and as the `tenant` attribute of each span, which attributes the native Bedrock review generations that bypass LiteLLM. `inv cost-rollup` and `inv reconcile-usage` take `--tenant` to keep one tenant's executions, and without `--execution-id` they report every execution grouped by tenant.

The network policies of each tenant's sandbox namespace admit sandbox egress only to DNS and LiteLLM, and gate pod egress to DNS, LiteLLM, and addresses outside the cluster. The Docker Desktop cluster enforces them through the network policy controller built into its kindnet CNI, which `inv smoke-test` confirms from a probe pod. That controller fails open, so a pod's traffic passes for the first two seconds or so after the pod starts, until its address reaches the controller, and passes whenever the controller itself is down. The activity worker sends a sandbox its first command only after the pod reports ready and the checkout is copied in.

Migrations only touch the platform's own `agent_platform` schema. The `temporal-admin-tools` task applies the Temporal schemas, and Langfuse manages its own. Langfuse v4 runs as `langfuse-web` and `langfuse-worker` backed by ClickHouse, Valkey, and the shared MinIO object store, reusing the `langfuse` Postgres database.

### Temporal server

`compose.yaml` runs Temporal server 1.32.2 and Temporal UI 2.58.1, built from source on Amazon Linux 2023 by `docker/temporal.Dockerfile`, `docker/temporal-admin-tools.Dockerfile`, and `docker/temporal-ui.Dockerfile` as the [temporal-control-plane README](infra/terraform/temporal-control-plane/README.md#images) describes. The server reads its dynamic configuration from `config/platform/temporal-dynamicconfig.yaml`. The `temporal-admin-tools` task applies the schemas to the `temporal` and `temporal_visibility` databases and registers the `default` namespace with a 24-hour retention. `inv local-up` runs the schema step before the server starts and the namespace step before the workers start, and both steps leave a current database unchanged.

Temporal upgrades only between consecutive minor releases, each from the highest patch of the current minor, and each server must run before the next schema change. A stack started before v0.3.0 runs server 1.29.7, and `inv local-up` refuses its database until it is upgraded. Upgrade it once, then start the stack.

```
inv temporal-upgrade && inv local-up
```

`inv temporal-upgrade` starts Postgres, reads the schema versions, and backs up both databases with `pg_dump` to `~/temporal-backup/<UTC time>`, or to `--backup-dir`. It then applies the 1.30.8 schema and starts server 1.30.8, does the same for 1.31.4, and finishes on 1.32.2, waiting for each server to report healthy before the next step. The 1.30.8 and 1.31.4 steps run the upstream server and admin-tools images through a Compose override file, and the last step builds the images from source. Executions in flight continue on the upgraded server. The schema change is one-way, so changing the image tags back does not restore a 1.29.7 server.

Restoring means checking out the previous version, recreating both databases from the backup, and starting the stack. `pg_restore --clean` leaves behind the tables a newer schema added, so the command drops and recreates each database first. Run it from the previous checkout with `BACKUP` set to the backup directory.

```
docker compose stop temporal temporal-ui workflow-worker activity-worker review-worker && for db in temporal temporal_visibility; do docker compose exec -T postgres sh -c "dropdb -U \"\$POSTGRES_USER\" --force $db && createdb -U \"\$POSTGRES_USER\" $db && pg_restore -U \"\$POSTGRES_USER\" -d $db" < "$BACKUP/$db.dump"; done && docker compose up -d
```

### Langfuse backing services

`compose.yaml` pins Langfuse 4.59.0, ClickHouse 26.9.19.9, and Valkey 9.1.2 by digest. The three versions move together. ClickHouse supports a stable release line for about three months, so each ClickHouse bump needs a Langfuse release that writes to it. Langfuse 4.15.0 fails every trace insert on ClickHouse 26.8 and 26.9, and Langfuse 4.59.0 is verified against 26.9. Valkey 9.1 is the ElastiCache engine the AWS data tier runs.

The cache service keeps the name `redis` and the volume `langfuse-redis-data`, so Langfuse's `REDIS_HOST` and the queued jobs carry over. Valkey runs with the default user disabled and one RBAC user, `REDIS_USERNAME`, which defaults to `langfuse`, with the password in `REDIS_AUTH` and the access string `on ~* +@all` that Langfuse requires. `maxmemory-policy noeviction` keeps queued jobs from being evicted. The local cache does not use TLS. In AWS, ElastiCache requires TLS, and Langfuse sets `REDIS_TLS_ENABLED=true`. The RBAC user, the access string, and the eviction policy are the same in both.

Moving an existing checkout to these versions takes a backup, a pull, a one-time cleanup, and an `inv local-up`. The first start rewrites the cache snapshot in the Valkey format, which Redis cannot read, upgrades the ClickHouse data in place, and applies the Langfuse Postgres and ClickHouse migrations. None of these steps can be reversed by changing the image tags back, so take the backup first. Stopping the cache writes its snapshot to disk before the copy:

```
mkdir -p "$HOME/langfuse-backup" && docker compose stop langfuse-web langfuse-worker redis clickhouse && docker run --rm -v agentic-dev-platform_langfuse-redis-data:/cache:ro -v agentic-dev-platform_langfuse-clickhouse-data:/clickhouse:ro -v "$HOME/langfuse-backup":/dst alpine:3.24 sh -c 'cp -p /cache/dump.rdb /dst/cache-dump.rdb && tar -czf /dst/clickhouse-data.tgz -C /clickhouse .' && docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc langfuse' > "$HOME/langfuse-backup/langfuse.dump"
```

Then pull, remove the exited one-shot containers an earlier `up` left behind, upgrade the Temporal databases as [Temporal server](#temporal-server) describes, and start the stack.

```
git pull && docker compose rm -f db-migrate schedule-bootstrap && inv temporal-upgrade && inv local-up
```

No settings change is needed, because `REDIS_USERNAME` defaults in `compose.yaml` and `REDIS_AUTH` already exists. Valkey loads the Redis snapshot through `--rdb-version-check relaxed`, which stays in place through v0.3.x and is removed in v0.4.0.

Restoring means checking out the previous version, restoring the cache snapshot, recreating the ClickHouse volume from the archive, and restoring the `langfuse` database, then starting the stack. Run these from the previous checkout:

```
docker compose stop langfuse-web langfuse-worker redis clickhouse && docker run --rm -v agentic-dev-platform_langfuse-redis-data:/data -v "$HOME/langfuse-backup":/src:ro alpine:3.24 cp -p /src/cache-dump.rdb /data/dump.rdb
```

```
docker compose rm -f clickhouse && docker volume rm agentic-dev-platform_langfuse-clickhouse-data && docker volume create agentic-dev-platform_langfuse-clickhouse-data && docker run --rm -v agentic-dev-platform_langfuse-clickhouse-data:/dst -v "$HOME/langfuse-backup":/src:ro alpine:3.24 sh -c 'tar -xzf /src/clickhouse-data.tgz -C /dst && chown -R 101:101 /dst'
```

```
docker compose up -d --wait postgres && docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" --clean --if-exists -d langfuse' < "$HOME/langfuse-backup/langfuse.dump" && docker compose up -d
```

Without a cache backup, delete `dump.rdb` from the `langfuse-redis-data` volume instead. Redis then starts empty and Langfuse loses only the ingestion jobs queued at that moment.

The local cache refuses password-only clients. Connect with `docker compose exec redis sh -c 'valkey-cli --no-auth-warning --user "$REDIS_USERNAME" --pass "$REDIS_AUTH"'`, which reads both values from the container environment.

Migrations are applied only through the `db-migrate` task, which `inv db-migrate`, `inv db-reset`, and `inv local-up` run. The container mounts the working-tree migrations, so the applied scripts always match the checkout without an image rebuild. Running `alembic upgrade`, `downgrade`, or `stamp` directly on the host is refused, because a host run can advance the database past the revisions the container carries and leave the two out of sync. The guard covers the alembic command line. Authoring commands such as `alembic revision --autogenerate` still run on the host.

A deployed environment has no working-tree mount, so its `db-migrate` image carries the migrations baked in at build time. Rebuild or repull the `db-migrate` image whenever `database/migrations` changes, so the deployed container applies the current scripts.

## Inbound webhooks and CI

The inbound front door receives Jira, pull-request, and CI deliveries. It runs in the `agentic-dev-platform` namespace of the local Kubernetes cluster, and `inv local-up` deploys it with each tenant's MCP gateway. See [The cluster workloads](#the-cluster-workloads). The front door listens on `localhost:8140` and serves `/webhook/jira`, `/webhook/pr`, and `/webhook/ci`. Forward GitHub pull-request events to it during a demo with `inv webhook-setup`, and remove the forwards with `inv webhook-teardown`.

The webhook serves every tenant `TENANTS` names, which the render derives from the local tenants and the deploy from the Terraform `tenants` map. It reads each tenant's `repositories.yaml` and `jira.yaml` from the tenant's config bundle, and reads them again every `TENANT_CONFIG_REFRESH_SECONDS`. In the names below, `<TENANT>` is the tenant name in upper case.

- A pull-request delivery to `/webhook/pr` belongs to the tenant whose `GITHUB_WEBHOOK_SECRET_<TENANT>` signs it, among the tenants whose `repositories.yaml` lists the repository as a `github` repository. It signals the execution recorded under that tenant for the task, and an execution recorded without a tenant matches no tenant. Two tenants may list the same repository, and GitHub sends one delivery per webhook installed on it, each signed with the installing tenant's secret, so the webhook routes each delivery to the tenant whose secret verifies it. A delivery that no claimant's secret verifies is refused, and a delivery that more than one claimant's secret verifies is refused and the tenants are logged, because tenants that share a secret can forge each other's deliveries.
- Each tenant receives Jira deliveries at `/webhook/jira/<tenant>`, verified with `JIRA_WEBHOOK_SECRET_<TENANT>` and admitted only for a project in the allowlist of that tenant's `jira.yaml`. The webhook starts `JiraIssueIntakeWorkflow` on the tenant's task queue, and the tenant's activity worker reads the issue with the tenant's Jira credentials, so the webhook holds no Jira credential.
- With one tenant, `/webhook/jira` is the same route as `/webhook/jira/<tenant>`, and `/webhook/slack` is the same route as `/webhook/slack/<tenant>`. Neither serves once a second tenant is added, so point Jira and each Slack app at the route that names the tenant. The webhook verifies every delivery with the secrets of one tenant, whatever the tenant count, and the platform holds no webhook signing secret.
- A tenant whose `escalation.yaml` selects the `webhook` Slack transport receives its Slack clicks at `/webhook/slack/<tenant>`, verified with `SLACK_SIGNING_SECRET_<TENANT>` and the tenant's action key `ESCALATION_ACTION_KEY_<TENANT>`. A `socket` tenant receives its clicks in its activity worker and needs no route. See [docs/slack-escalation.md](docs/slack-escalation.md).

Locally, `inv k8s-reload` gives the webhook the Secret `inbound-webhook-tenants`, which holds only each tenant's `GITHUB_WEBHOOK_SECRET_<TENANT>`, `JIRA_WEBHOOK_SECRET_<TENANT>`, `SLACK_SIGNING_SECRET_<TENANT>`, and `ESCALATION_ACTION_KEY_<TENANT>`. It takes them from the unsuffixed settings in `config/local/tenants/<tenant>.env`, which no other file supplies, and refuses two tenants that share a value. The webhook reads the secrets when its pod starts. To rotate one, change it in the settings file and run `inv k8s-deploy`, which restarts the webhook when a secret changed. In AWS, each tenant's secrets are `<name_prefix>/tenants/<tenant>/github-webhook-secret` and `<name_prefix>/tenants/<tenant>/jira-webhook-secret`, encrypted with the tenant's KMS key and readable only by the webhook's role, and the webhook reads each tenant's routing files from `tenants/<tenant>/` of the config bucket. Terraform creates the secrets without a value, and `inv eks-deploy` leaves out a secret without a value, so the webhook refuses the tenant's deliveries until an operator stores them. The webhook also reads each tenant's `<name_prefix>/tenants/<tenant>/slack-signing-secret` and `<name_prefix>/tenants/<tenant>/escalation-action-key`, because the tenant's worker signs its Slack actions with that tenant's key.

Local CI runs under the Compose `ci` profile, which `inv local-up` does not start. Bring up Jenkins with `docker compose --profile ci up -d jenkins`, reachable at `localhost:8080`. The job checks out the target branch, runs the repository Jenkinsfile, and notifies `/webhook/ci` on completion. A parked CI wait resumes on that notification to the same result the poll would produce, and the poller stays the fallback.

## Security scanning

`inv sast` stages the files git tracks or would track, so ignored files such as `config/local/platform.env` stay out of every report, and scans them with Semgrep, Bandit, Trivy, and gitleaks. gitleaks also scans every commit reachable from the checked-out commit, so local refs that CI does not clone, such as stashes or agent checkpoints, stay out of the scan, and pip-audit checks every package version and hash that `uv.lock` pins, which is the set CI and both images install, against OSV, including the OpenSSF malicious-package records. The scan also lists every locked release younger than seven days with its PyPI provenance attestation, for the reviewer, without failing on it. The scan needs Docker and uv. Bandit scans the shipped code and leaves out `tests/`. Semgrep, Trivy, and gitleaks run from the digest-pinned images the platform gates use. Reports land in `.sast/`, and the CI `sast` job uploads them as an artifact.

The scan fails on any finding that [security/sast-accepted.yaml](security/sast-accepted.yaml) does not accept, and on any accepted entry that no longer matches a finding. Fix a finding in the code first. Add a register entry only when no code change can clear it, and record why in its `justification`. An entry matches on the tool, the rule, the path, and the normalized source line, so it survives a line move but not an edit to the flagged line. A secret finding matches on a digest of the line, or on the commit fingerprint for a history finding, so the register never holds the matched value.

## Verifying the stack

`inv smoke-test` checks the database and the `agent_platform` schema, the LiteLLM and Langfuse health endpoints, that each cluster deployment is ready, OPA on the activity worker's loopback through `kubectl exec`, the expiry of the cluster's AWS credentials, whether the cluster enforces the network policies of each tenant's sandbox namespace, probed from a pod running the agent-server image, and a Bedrock inference round trip through LiteLLM. `inv durability-proof` shows a workflow surviving a worker restart. `inv workflow-status` lists recent Temporal executions.

### Validating the deployment

`inv deployment-validate` runs the deployment validation inside the cluster of the current kube context, locally or in EKS, prints its report, and exits 1 when a check fails. Name exactly one scope:

- `--platform` runs the platform checks.
- `--all-tenants` runs the platform checks and the validation of every tenant.
- `--tenant <tenant>` runs the platform checks and the validation of that tenant.

`--post` posts each validated tenant's report to its Slack channel, and that post is the tenant's Slack post check. Without it the validation posts no message. `--context` names a kubectl context other than the current one.

The task creates a Job from the template of the `deployment-validate` CronJob in the platform namespace and waits for it. The kubectl user needs `get` on `cronjobs`, `create` and `get` on `jobs`, and `get` on `pods` and `pods/log` in that namespace. The Job runs the platform image as the `deployment-validate` service account. It calls each model alias LiteLLM's `/v1/models` lists with a one-token completion and names a failing hop from LiteLLM's answer. It checks the AWS identity LiteLLM signs Bedrock calls with, the database schema against the migration head of the image, Temporal, and a workflow poller and an activity poller on each tenant's task queue. Locally the Job mounts the `aws-credentials` Secret, so it reports the expiry of the session `inv aws-login` stored and the identity STS names for it. In EKS it reports whether Bedrock accepts a call LiteLLM signs with its Pod Identity role.

For each tenant in scope, the Job starts `TenantValidationWorkflow` on the tenant's task queue, whose activity runs in the tenant's activity worker with the tenant's own settings and credentials. It checks the tenant's active config bundle and the latest published one, Slack `auth.test` for a tenant on its own app, a search of each Jira project or a read of the rebar store, each GitHub repository with its token and the token's expiry from the `github-authentication-token-expiration` header, and the checkout of each local repository. A GitHub token within 7 days of its expiry fails. The tenant's report shows the model path, Temporal, and the database schema as one pass or fail line each, with no platform detail and nothing of another tenant. Each failing check names its cause, the fix for the deployment posture, and how to confirm the fix.

The CronJob runs `--all-tenants --alert-failures` every day at 14:00 UTC. Each tenant whose validation fails sends one alert listing its failing checks to its own escalation channels, and a passing tenant sends none. A platform failure reaches each tenant as a failing dependency line. A tenant whose activity worker does not take the validation within a minute appears only in the Job's report, because only that worker holds the tenant's channels. Read the last scheduled report with `kubectl -n agentic-dev-platform logs job/<job>`, where `kubectl -n agentic-dev-platform get jobs` lists the Jobs.

`inv k8s-reload` and `inv k8s-deploy` run the `--all-tenants` validation after the rollout and print its failures without failing the deploy. `inv eks-deploy` does the same in the eks-deployer task, whose log carries the failures. The EKS operator path is in the [AWS overlay](deploy/kubernetes/README.md#the-aws-overlay).

## Worker builds

`inv local-up` derives a build identifier of the form `<release version>.<UTC timestamp>`, for example `0.3.0.20261028093000`, from a digest of the sources the worker image is built from, and passes it to `docker compose build` as the `AGENT_BUILD_ID` build argument. The Dockerfile bakes it into the image as an environment variable, so every environment that runs the image reports the build it was built as, including a Kubernetes or ECS deployment that never runs `inv local-up`. A build whose sources have not changed finds its identifier in `.build-id.json` and reuses it, so a rebuild of unchanged sources consumes no new version. An `AGENT_BUILD_ID` line in `config/local/platform.env` overrides the baked identifier, so remove one left from an earlier checkout.

Host tasks read `.build-id.json` for the identifier the last build recorded, so a parked execution records the build that parked it and `inv resume-parked` compares against the build now deployed. `services/orchestration/suspension.py` orders two identifiers by the digit runs it reads out of them, so the timestamp suffix is what makes a later build rank above an earlier one. A commit SHA would not.

The workers register as a Temporal Worker Deployment named by `WORKER_DEPLOYMENT_NAME`, with the default versioning behaviour `PINNED`. Each execution stays on the deployment version that started it for its whole life, so a deploy mid-run replays that execution on its own build in place of failing it on a non-determinism error. A pinned execution therefore only makes progress while workers on its own version keep polling. Stop them, and its next workflow task has nowhere to run and the execution stalls until they return or something repins it. A deployment version spans every task queue its workers poll, so a pinned execution runs its review activities on the review worker of its own version rather than the newest one. Once a worker polls, it makes its version the current one, which routes executions that start afterwards to it. A worker restarted on a superseded build leaves the newer version current and goes on draining the executions pinned to its own.

`inv resume-parked` repins each execution it resumes to the current deployment version before it signals, because a signal alone leaves the execution on the build that parked it, which is the build it parked to escape. Set `WORKER_VERSIONING_ENABLED=false` and the repin is skipped along with the rest of versioning.

Replacing the workers is what strands a pinned execution, and `inv local-up` does exactly that whenever the sources have changed. A draft pull request run waits on plan approval, pull request approval, and pull request close, so it can sit open for days across several rebuilds. `inv local-up` and `inv k8s-reload` therefore replay each parked execution pinned to the outgoing build with the checkout's workflows, let through those that replay, and refuse to replace the workers while an execution has a step in flight or cannot replay. Let the running ones finish, decide the parked ones with Redo or Reject, or pass `--force` to replace the workers and leave them waiting for a worker on their own build. Reaching Temporal for that check is best effort, so a first run against a stopped stack reports what it could not read and carries on.

### Parked runs and releases

A tenant's activity worker on the current slot sweeps the tenant's parked runs once its build becomes the deployment's current version, waiting up to 10 minutes. Each run on an older build moves onto the new build when it replays the run's history, its decision post refreshes so it can offer Redo, a moved code defect park resumes, and the park post's thread gets one reply naming the build and whether the run continues on it or stays on its old build. The administrators get one summary per tenant per build. A worker restarted on the same build, such as the off-hours wake, sends nothing.

A gate park offers Redo on the current version beside Approve and Reject once the build or the tenant's config bundle differs from the ones the park was made on. Redo moves the run onto the current build and the tenant's active config bundle, reruns the parked stage, keeps the earlier output the release does not invalidate, and parks again in a new post. At the plan gate the same plan parks again with no model call. A run that cannot move, or whose plan or implementation a release invalidates after the plan gate, restarts as one new run seeded with its plan, which parks at the plan gate on the current build. `inv gate --issue ISSUE --gate GATE --redo` sends the same decision.

`config/platform/release-floor.yaml` declares the builds a release makes unsafe. Append an entry, never edit one, with `minimum_build` set to `<package version>.<UTC YYYYmmddHHMMSS>` at the time you write it, a `reason`, an `advisory` the team's thread reply and refused Approve show, and an optional `invalidates` list of `plan`, `implementation`, `review`, or `gates`, each for every build below the floor or, as `{stage: gates, digests: [sha256:...]}`, for runs whose scanner evidence names one of those image digests. An Approve on a run whose build is below the floor, or whose output an entry invalidates, is refused with Redo and Reject offered. The run checks the floor of the build it runs on after each Approve too, and parks again with Redo offered when the floor invalidates the output it rests on.

`inv aws-release` and `inv eks-deploy` check each release from the new platform image before any worker moves. A parked run on an older build that the new build cannot replay stops the release and is named, and `--accept-unreplayable` keeps it on its build's drain slot, where Redo restarts it from its plan. A release whose floor is lower than the floor the last completed deploy recorded in the `agentic-platform-release` config map stops unless `--accept-lower-floor` is passed, and a build below the floor it carries never deploys. A deploy that changes a runner image setting such as `SEMGREP_IMAGE` restarts the kept drain slots.

Worker Deployments replace Worker Versioning V1, the build-id compatibility sets that Temporal server 1.28.0 deprecates, 1.31.0 sunsets, and 1.33 removes. They need no dynamic config entries, so `config/platform/temporal-dynamicconfig.yaml` carries none.

A version the server keeps counts against the per-deployment version ceiling. Run `inv prune-worker-versions` to delete every version the server reports as drained, which is every version with no execution left pinned to it. The server refuses to delete a version whose task queues still have pollers, so a version whose workers are still running stays for the next pass, which the task reports. A worker that cannot make its version current exits with the server's reason.

Versioning pins the executions that start under it and nothing earlier. Drain the executions already in flight once, before the first deploy that runs versioned workers. Set `WORKER_VERSIONING_ENABLED=false` to run unversioned.

## Everyday commands

Run `inv --list` for the full set. The common tasks are below.

| Task | Purpose |
| --- | --- |
| `inv local-up`, `inv local-down` | Build, migrate, and start the stack, or stop it with volumes preserved |
| `inv repos-compose` | Write `compose.repositories.yaml`, which mounts each tenant's bundle directory and each tenant's repositories that name a `path` read-only into repository intelligence, the repositories at `/tenants/<tenant>/repositories/<name>`. Run it after editing a `repositories.yaml`. See [Source-control repositories](#source-control-repositories) |
| `inv k8s-reload`, `inv k8s-deploy`, `inv k8s-delete [--volumes]` | Rebuild and roll the cluster workloads, apply the manifests for the last build, or remove the workloads |
| `inv aws-login` | Sign in when needed and write the AWS credentials to the cluster |
| `inv repos-sync [--repo NAME]`, `inv fetch-results [--repo NAME]` | Copy the local-backend repositories and local gate engines into the cluster, or bring the agent branches and their results back |
| `inv gate-engine-images` | Build the example gate engines on the hardened base, push them to the local `registry` service, and write the digest-pinned `GATE_ENGINE_IMAGES` and `GATE_REGISTRY_TLS_VERIFY` settings for image-mode gates into `config/local/platform.env` |
| `inv runtime-images` | Build the catalog sandbox images and the buildah builder into the local cluster, push the checks, semgrep, trivy, and osv-scanner images to the local `registry` service, and write the digest-pinned `RUNTIME_IMAGES`, `OPENHANDS_AGENT_SERVER_IMAGE`, `GATE_ENGINE_BUILDER_IMAGE`, `SEMGREP_IMAGE`, `TRIVY_IMAGE`, and `OSV_SCANNER_IMAGE` into `config/local/platform.env` |
| `inv image-scan --image REF` | Scan images the local Docker holds with the Amazon Inspector SBOM generator and Scan API, pushing nothing. See [image governance](docs/image-governance.md) |
| `inv logs [--service NAME] [--tenant NAME]` | Follow logs for the stack or one service. `activity-worker` and `mcp-gateway` follow the deployment of the tenant `--tenant` names |
| `inv platform-logs [--match TEXT]` | Print the platform log records the collector stored, which outlive a pod or container replacement |
| `inv cost-rollup [--execution-id ID] [--tenant NAME]` | Print one execution's per-stage cost, token, and budget rollup with its tenant, or every execution's totals with a per-tenant summary when `--execution-id` is omitted. `--tenant` keeps only the executions recorded under that tenant |
| `inv reconcile-usage [--execution-id ID] [--tenant NAME]` | Compare the Langfuse generations with the recorded usage of one execution, or of every execution with a per-tenant summary. `--tenant` keeps only that tenant's executions and generations. Exits 2 when any execution disagrees |
| `inv db-migrate`, `inv db-reset` | Apply migrations, or rebuild the schema then migrate |
| `inv temporal-upgrade` | Back up the Temporal databases and upgrade them one minor release at a time |
| `inv schedules-install` | Remove the untenanted reap and intake schedules, which each tenant's worker replaces with its own |
| `inv seed` | Load allowlisted seed data |
| `inv smoke-test`, `inv connectivity-check` | Health and Bedrock path checks |
| `inv test` | Run the pytest suite |
| `inv ci` | Run lint, the format check, the hermetic test tiers, and the evaluation gate as CI does |
| `inv sast` | Run the SAST, secret, misconfiguration, and dependency scans against the accepted-findings register. Needs Docker |
| `inv terraform-test` | Run `terraform test` in each Terraform module that has a `tests` directory, as CI does. Needs Terraform 1.11 or later |
| `inv tunnel-start`, `inv tunnel-stop`, `inv tunnel-status` | Manage the Bedrock connectivity tunnel |
| `inv cbm-build [--source PATH] [--ref TAG]` | Build and vendor the `codebase-memory-mcp` binary, cloning upstream by default |
| `inv reap [--apply]` | Reap expired orphan artifacts, dry-run by default |
| `inv resume-parked [--issue ISSUE\|--workflow-id ID] [--tenant NAME]` | Repin every execution parked for a newer agent build to the current build and signal it to retry. With `--issue` or `--workflow-id`, resume the tenant's run parked on the model path, in the activity worker pod or with `--local` on the host |
| `inv tenant-jobs --pause\|--resume [--tenant NAME]` | Pause or resume the tenant's jobs as Park all jobs and Resume jobs do in Slack, audited with the operator as the actor. Resume triggers the tenant's intake schedule. Add `--local` to run on the host instead of the activity worker pod |
| `inv limit-grant --request --limit NAME --amount N [--execution-id ID --usage N] [--tenant NAME]` | Request a limit increase inside the platform band, as Request increase does in Slack. A run limit needs `--execution-id` and `--usage`, and a period request reads the spend from the tenant's budget. Add `--local` to run on the host instead of the activity worker pod |
| `inv limit-grant --approve\|--deny --request-id ID [--tenant NAME]` | Approve or deny the pending request whose ID the administrators' alert shows, as Approve and Deny do in Slack, editing that alert and resuming the runs a grant releases |
| `inv prune-worker-versions` | Delete the drained versions of the Temporal worker deployment |
| `inv scrub-workspaces [--root PATH]` | Rewrite every execution workspace remote URL that carries a credential an earlier release persisted. Add `--local` to run on the host instead of the activity worker pod |
| `inv intake [--source jira\|rebar] [--schedule]` | Reconcile ticket intake into runs, single pass by default. `--source` defaults to `TICKET_BACKEND` and must match it. Add `--local` to run on the host instead of the activity worker pod |
| `inv rebar-changes [--new] [--field-changes] [--status-changes]` | Report rebar ticket changes since the last intake pass without starting work or moving the intake cursor |
| `inv import-rebar-tickets --xlsx PATH [--reset] [--status S] [--limit N]` | Seed the rebar ticket store from a Jira xlsx export |
| `inv rebar-review-plan --ticket ID [--gate-ref REF]` | Run rebar's plan-review gate against the platform tier config |
| `inv rebar-review-code --base REF --head REF` | Run rebar's code-review gate against the platform tier config |
| `inv operator-done --workflow-id ID --repo REPO --branch BRANCH [--closed-unmerged]` | Fetch a local source-control run's results, verify them, and signal the workflow |
| `inv publish-jumphost-image --tag TAG` | Build, scan, push, and sign the jumphost base image in the account ECR repository |
| `inv temporal-certs generate --out DIR`, `inv temporal-certs put --dir DIR [--import-to-acm]` | Issue self-signed Temporal TLS certificates, or check a certificate directory and write it to Secrets Manager |
| `inv eks-deploy [--command "restart DEPLOYMENT..."]` | Run the eks-deployer task, which deploys the EKS workloads from inside the VPC, or restarts the named deployments, where `tenant-workers` names every tenant's activity worker and `mcp-gateway` every tenant's MCP gateway, or with `--command check-policies` lists the pods no NetworkPolicy selects |
| `inv tenant-verify-aws [--context CTX] [--outputs FILE] [--repo T=R] [--only GROUPS]` | Check the AWS tenant boundary with read-only calls and print PASS, FAIL, or SKIP for each check. See [Verifying the tenant boundary in AWS](#verifying-the-tenant-boundary-in-aws) |
| `inv webhook-certs issue --dir DIR [--name NAME]`, `inv webhook-certs import --dir DIR` | Issue a self-signed certificate for the inbound webhook load balancer, or import it into ACM for `eks_webhook_certificate_arn` |
| `inv mcp-gateway-certs issue --dir DIR [--domain DOMAIN]`, `inv mcp-gateway-certs import --dir DIR` | Sign the MCP gateway certificate for `*.<eks_mcp_gateway_domain>` with the platform CA in DIR, or import it into ACM for `eks_mcp_gateway_certificate_arn`, never into the webhook certificate |
| `inv publish-platform-images` | Build the platform, repository-intelligence, collector, TLS sidecar, eks-deployer, OPA, and buildah images and the example gate engine images, copy the pinned Langfuse, ClickHouse, LiteLLM, OpenHands agent-server, semgrep, trivy, and osv-scanner images, scan each with Amazon Inspector before the push, push those without a blocking finding to ECR, sign the catalog images, and write their references to `images.auto.tfvars.json` |
| `inv aws-release [--var-file FILE] [--yes] [--allow-sleep-window]` | Plan the composition root with the published images, apply it after confirmation, run `inv db-bootstrap-roles`, and run `inv platform-deploy`. It refuses to start, and to deploy after the apply, while the off-hours sleep runs within the hour |
| `inv aws-destroy [--var-file FILE] [--plan-only] [--delete-images] [--delete-stores]` | Destroy the composition root after the account ID is typed, keeping the bootstrap root, the images, and the ticket stores |
| `inv temporal-deploy` | Apply the Temporal schema, replace the server tasks with its current task definition, register the namespace, and replace the UI tasks |
| `inv temporal-ui` | Forward `localhost:8443`, or `--port`, to the Temporal UI load balancer through the jump-host |
| `inv eks-api` | Forward `localhost:9443`, or `--port`, to the private EKS API through the jump-host, and write the kubeconfig of `--context agentic-platform-eks` |
| `inv publish-temporal-images [--arch arm64\|amd64]` | Build and push the Temporal server and admin-tools images, skipping an image whose tag is already pushed |
| `inv approve-pr --workflow-id ID [--reject] [--pr-closed] [--merged]` | Release an approval or PR-close pause on a running workflow |
| `inv gate --issue KEY --gate NAME [--approve\|--reject]` | Resolve a configured human-intervention gate parked at `AWAITING_HUMAN` |
| `inv worktree-new --path DIR --branch BRANCH [--create]` | Add a git worktree and give it a virtualenv the worktree owns |
| `inv worktree-check [--repair]` | Report worktrees that share or lack a virtualenv, and provision them with `--repair` |

See [Recovering a stuck intake](#recovering-a-stuck-intake) for the retry, repair, and restart commands that drive a ticket after a failure.

## Recovering a stuck intake

The Jira intake reconciler turns a labeled ticket into a draft-PR execution on each pass, and the rebar reconciler does the same for a ready ticket in the store. `inv intake` runs one pass from the source `TICKET_BACKEND` names, and `inv intake --schedule` installs its recurring Temporal schedule for the tenant `--tenant` names, `jira-intake-<tenant>` or `rebar-intake-<tenant>`. Installing one removes the tenant's schedule for the other source and the untenanted `jira-intake` and `rebar-intake` schedules, so each tenant runs one intake schedule. `INTAKE_SCHEDULE_ID` overrides the schedule name. When an execution fails, or a ticket needs another attempt, the commands below drive it without signalling Temporal by hand.

`inv intake --retry TICKET [--repo REPO]` clears the intake dedup for a failed ticket, marks its stale executions failed, and resets its sequence gate, so the next poll relaunches the ticket from a clean state. Add `--repo` to scope the retry to one repository when the ticket fanned out to several. The retry acts only on the rows the tenant of the worker it runs on recorded, so a ticket key that another tenant also uses keeps that tenant's intake records, executions, work claims, and sequence gate. It refuses while a workflow for the ticket is still running. Before it clears anything it records an `intake_retry` audit event, in the `audit_events` table and the audit object store, that lists each intake record, work claim, and stale execution it removes.

The two backends track admission differently, and the retry clears both cursors. Jira intake lists every open issue on each pass, so the side-effect ledger decides on its own whether a ticket is admitted again. The rebar poll instead compares each ticket against a per-ticket revision in `<repo_root>/.rebar-poll-watermark.json`, and a ticket whose revision is already recorded is reported as `rebar_poll_noop` rather than offered to intake. A retry or a restart therefore also releases the ticket from that file. The retry runs in a different process from the poll and against a shared mount whose advisory locks cannot be relied on, so it does not edit the watermark. It writes a marker file naming the ticket under `<repo_root>/.rebar-poll-releases/`, and the next pass drops the marked tickets as it loads the cursor. Each release writes its own uniquely named marker and a pass deletes only the markers it read, so a release that lands while a pass is in flight survives that pass and takes effect on the following one. Exclude `.rebar-poll-watermark.json`, `.rebar-poll-watermark.json.*.tmp`, and `.rebar-poll-releases/` from the ticket repository's version control.

Both commands read `backend.repo_root` from the tenant's `tickets.yaml`, which must be an absolute path. `inv restart` resolves it on the host and the poll resolves it inside the worker, so a relative path names a different store in each. The config load refuses a relative path for every consumer rather than leaving the mismatch to surface during an incident.

A release reports what it could not do rather than withholding the restart. It warns when the watermark file does not exist at the configured path, when the cursor no longer holds the ticket, when the rebar store cannot be read to check readiness, and when the store does not list the ticket as ready, because the next pass would then report the ticket blocked rather than start it. Clear its blockers or move it to an open status, then run the command again. The readiness check reads the rebar store through the same throttled fetch the store uses elsewhere, so it can refresh the tickets branch on the host.

When automated CI repair exhausts its attempts, the draft-PR workflow parks at the `AWAITING_HUMAN` state and posts a comment on the ticket. Read the failing Security, Test, or Lint stage in Jenkins to see what to change, then resolve the pause with one of the following.

`inv repair ISSUE --retry` re-runs CI and the automated repair loop on the current branch head. Use it after you push a fix to the branch, or when the failure was transient. It does not re-read the ticket or re-run the coding agent.

`inv repair ISSUE --abandon` ends the parked execution as human-abandoned. It leaves the draft PR open and re-runs nothing.

`inv restart ISSUE [--repo REPO]` abandons the parked execution and re-triggers intake in one step, so a corrected ticket relaunches a fresh execution with a new coding-agent implementation. It waits for the abandoned workflow to finalize before it clears the intake state. This is the usual command after you edit a ticket that failed.

Every decision records the operator identity in the audit trail. The identity is read from the operating system account that runs the command, not a flag, so it cannot be recorded under another name.

When the review and approval gates are enabled, a workflow instead pauses at `AWAITING_PR_APPROVAL` and `AWAITING_PR_CLOSE`. Release those with `inv approve-pr --workflow-id ID`, add `--reject` to reject the pull request, and pass `--pr-closed` with `--merged` to stand in for the GitHub PR-closed webhook. The workflow id prints when the pipeline starts. On the local source-control backend a run parks at `AWAITING_PR_CLOSE` on every run rather than only under the approval gate, because there is no merge webhook, and `inv operator-done` is what releases it. See [Local source-control backend](#local-source-control-backend).

Every alert that stops or parks a run ends with a `Next step:` line. While the tenant's Slack channel is enabled, the tenant's line names the buttons of the Slack post and no command. Without Slack, and in every administrator alert, the line names the command for the operators `DEPLOYMENT_POSTURE` names. `host`, the default, names the `inv` tasks above with the run's tenant. `deployed` names the `kubectl` command that runs the same step in the tenant's activity worker. [docs/operator-remedies.md](docs/operator-remedies.md) records the design and the guard that checks every rendered command.

## Configurable gates

The review and scan stages run a set of gates chosen from config, not a fixed sequence. `config/local/gates.yaml` names a shipped bundle with `profile` (`government` or `private`) and overrides individual gates by name, and a tenant's own `gates.yaml` replaces it for that tenant. Each gate entry sets `enabled`, `required`, an `after` list, an `on_block` response, and a `params` map, and `fail_fast` is set per stage. A bundle names the working default, and an explicit entry overrides one gate without restating the rest. The promotion policy is data-driven over the resulting gate verdicts, so enabling or disabling a gate changes the run without a policy edit. The policy's repository and project allowlists and its continuous-integration requirement follow the configured ticket and source-control backends, so a local source-control run that runs no continuous integration is not denied for a GitHub or Jira-specific check.

`gates.yaml` is required for any run that evaluates gates. Copy it from `gates.yaml.example` during setup. A run with reviews or policy enabled fails with a config-missing error until the file exists, and `inv config-check` reports it as not created. `gate_engine.yaml` is an optional tenant file, which the tenant template ships as `gate_engine.yaml.example`. With no `gate_engine.yaml`, no engine gate registers and the built-in rebar `security-review` gate stays the reviewer. Both operator files are git-ignored.

The tenant an activity worker serves, `TENANT`, owns `repositories.yaml`, `checks.yaml`, `gate_engine.yaml`, `github.yaml`, `jira.yaml`, `tickets.yaml`, and `profiles.yaml`, and may replace the platform `gates.yaml` with its own. Its config bundle, from `config/local/tenants/<tenant>/` or the tenant config bucket, is validated before it activates and is pinned for each run. [docs/tenant-config.md](docs/tenant-config.md) documents the classification of each file, the required content, and every default. `inv tenant-config-validate` and `inv tenant-config-publish` check and publish a bundle. Each repository may name a runtime profile, which selects its sandbox image, default checks, and gate overrides from the platform catalog or the tenant's `profiles.yaml`, as [docs/runtime-profiles.md](docs/runtime-profiles.md) describes.

The gate set is extended entirely through config, with one uniform mechanism for every external tool. A tool is never installed into the platform, it is named in config and run as a subprocess against a config-selected source.

- External gates. One or more external tools drive their own gates and the advisory test classifier through an invocation and output contract, configured as a list in the tenant's `gate_engine.yaml`. Each entry selects a source (`image`, `local`, `tag`, or `zip`) and an `output_format` of `sarif` or `review-json`, so a SARIF-emitting scanner such as Semgrep, Snyk, or SonarQube and a model-driven reviewer are added the same way, with no packaging and no code change. See [docs/gate-engine.md](docs/gate-engine.md), and [examples/gate-engines](examples/gate-engines) for a deterministic security scan and a test coverage review to copy. The path is inert until configured, so the built-in rebar `security-review` gate is the default reviewer.

A gate entry set to `on_block: pause_for_human` parks the run at `AWAITING_HUMAN` on a blocking verdict rather than failing closed, and a promotion condition the policy classifies as human review parks the same way. The reserved `plan` gate is a config-only human checkpoint on the reviewed plan, off in both bundles. Resolve any parked human gate with `inv gate --issue KEY --gate NAME --approve` or `--reject`. Approve continues the run, reject cancels it, and the operator identity is read from the operating system account.

## Demos

The demo tasks walk the platform in four acts. Each is an `inv` task with its own flags, listed under `inv --list`.

| Task | Act |
| --- | --- |
| `inv demo-durable-task`, `inv demo-durable-counter` | Durability through a worker restart |
| `inv demo-repo-intelligence` | A briefing pack of a repo's most relevant code |
| `inv demo-coordination` | Blocking double-work and duplicate side effects |
| `inv demo-draft-pr` | Opening a draft PR through the full stack |

## System components

The [architecture diagrams](docs/architecture.md) show how these components connect locally and in AWS.

| Component | Backed by | Built here |
| --- | --- | --- |
| Repository Intelligence | SCIP, Zoekt, LSP, ast-grep, coverage and build-metadata readers | The router, index worker, per-repo registry, and context package |
| Orchestration | Temporal, LangGraph | The workflows, budget caps, suspend and resume, and the write pipeline |
| Coordination | PostgreSQL | The whole component, claims, exactly-once effects, ordering, and reaping |
| Integration | Jira or rebar, GitHub or a local git folder, Jenkins, OPA | The adapters, backend selection, snapshot, recheck, and linkback |
| Review | rebar as a library | The kernel wrapper, verdict and attestation logic, and the gate |
| Agent runtime | OpenHands, LiteLLM to Bedrock | The spend and time caps, request tagging, and connectivity options |

## Repository layout

```text
config/            services/          repository_indexes/  adapters/
schemas/           database/          observability/       openhands/
fixtures/          scripts/           tests/               docker/
```

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `inv repos-compose` reports repository checkouts not found | A repository in `repositories.yaml` names a `path` with no checkout behind it. Clone it there, correct the `path`, or remove the entry |
| `inv connectivity-check` fails | The Bedrock path is not open. Confirm `BEDROCK_CONNECTIVITY_PROVIDER` and its keys, then rerun `inv tunnel-start` |
| Smoke test reports a database failure | Migrations have not run. Apply them with `inv db-migrate` |
| Container build fails resolving `nava-rebar` | The PyPI index is unreachable. Confirm network access to install the `review` extra |
| A cluster deployment does not become ready | Read its logs with `inv logs --service NAME`. A worker that cannot reach a Compose service names the address. Confirm compose publishes the port and that `K8S_COMPOSE_ADDRESS` reaches the host from a pod |
| `inv smoke-test` reports expired AWS credentials, or LiteLLM returns an expired-token error | Run `inv aws-login`. The pods read the new credentials within a few minutes without a restart |
| Intake defers every ticket with `model_unavailable` | The model path probe names a failing hop. Run the command the `model_path_unavailable` alert names, `inv aws-login` for `credentials`, `inv tunnel-start --detach` for `bedrock_path`, or `inv k8s-reload` for `litellm`. The next intake pass starts the deferred tickets |
| A ticket is stuck at `AWAITING_HUMAN` | CI repair exhausted and the workflow parked. Fix the branch and run `inv repair ISSUE --retry`, or edit the ticket and run `inv restart ISSUE` |
| A ticket is at `AWAITING_HUMAN` after a `model_unavailable` alert | A plan stage model call found the model path unavailable and the run parked. Run the restore command the alert names. The next intake pass resumes the run, or `inv resume-parked --issue ISSUE` resumes it at once |

## License

This project is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for the license text and [NOTICE](NOTICE) for the copyright notice and third-party components.
