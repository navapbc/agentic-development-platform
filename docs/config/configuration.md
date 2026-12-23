# Platform and integration configuration

The platform settings, the integration credentials, and the source-control and ticket backends.

## Configuration

`config/local/platform.env` holds the platform settings, grouped by concern. The defaults in `config/local/platform.env.example` work for a local run except where a value is specific to your account or deployment. Each tenant's settings and credentials live in `config/local/tenants/<tenant>.env`, copied from `config/local/tenants/tenant.example.env`, and it holds only the tenant's own credentials, signing keys, and ticket source, which the table below places there. A tenant settings file that sets any other setting is refused, because every platform setting, the limits among them, applies to every tenant alike. The platform settings file refuses `TENANT`, `TENANTS`, and every setting the table below places in the tenant's settings file. See [Local tenants](tenants.md#local-tenants).

| Group | Keys | What to set |
| --- | --- | --- |
| Postgres | `POSTGRES_*`, `DATABASE_URL`, `ALEMBIC_DATABASE_URL`, `DATABASE_IAM_AUTH` | Defaults work locally. Both URLs target the `postgres` service, and a host-run task rewrites the address to the published port. `ALEMBIC_DATABASE_URL` connects as the `POSTGRES_USER` superuser, and `DATABASE_URL` as `platform_app`, a member of `platform_service`, with a password of its own. `DATABASE_IAM_AUTH=true` makes each new connection authenticate as the `DATABASE_URL` user or `PGUSER` with an Aurora IAM token, which AWS tenant pods use |
| Temporal | `TEMPORAL_HOST`, `TEMPORAL_TASK_QUEUE`, `TEMPORAL_TLS_CA`, `TEMPORAL_TLS_SERVER_NAME`, `TEMPORAL_TOKEN_FILE`, `TEMPORAL_WEB_IDENTITY_AUDIENCE`, `LOCAL_IDENTITY_ISSUER_KEY` | Every client sets `TEMPORAL_TLS_CA` to the CA bundle, inline or as a file path, and `TEMPORAL_TLS_SERVER_NAME` to the name on the frontend certificate. Locally `inv local-up` issues the frontend certificate from the local CA, and the server name is `temporal`. A server name alone verifies against the system trust store, as for a public ACM certificate. A process with `TENANT` connects to the namespace `tenant-<tenant>`, and a platform process to `platform`. The server refuses every call without a token. A pod presents the projected token at `TEMPORAL_TOKEN_FILE`, an ECS task the web identity token STS issues for `TEMPORAL_WEB_IDENTITY_AUDIENCE`, and a local Compose service or workstation command a token signed with `LOCAL_IDENTITY_ISSUER_KEY` |
| Bedrock | `AWS_PROFILE`, `PLATFORM_AWS_PROFILE`, `AWS_REGION`, `BEDROCK_CONNECTIVITY_PROVIDER`, `BEDROCK_ENDPOINT_URL`, provider keys | Set your profile and provider. See [Bedrock connectivity](../setup/bedrock.md#bedrock-connectivity) |
| Cluster credentials | `AWS_LOGIN_COMMAND`, `AWS_LOGIN_SESSION_SECONDS`, `AWS_LOGIN_STATIC_PASSTHROUGH`, `AWS_CREDENTIALS_WARN_SECONDS` | How `inv aws-login` obtains the credentials it copies into the cluster. See [Credentials in the cluster](../setup/bedrock.md#credentials-in-the-cluster) |
| Local publish | `LOCAL_PUBLISH_MAX_AGE_HOURS`, `PUBLISH_BUILD_JOBS` | Hours after which the host agent posts once that the daily local publish run stopped, 0 by default, which turns the alert off. The most image builds `inv publish-platform-images` runs at once, `auto` by default, which allows half the Docker host's CPUs and starts each build only within the host's memory and disk margins. See [Image reuse and local publishing](../images/reuse-and-publishing.md#scheduling-the-run) and [Build capacity](../images/reuse-and-publishing.md#build-capacity) |
| Cluster | `K8S_CONTEXT`, `K8S_NAMESPACE`, `K8S_COMPOSE_ADDRESS`, `K8S_IMAGE_LOAD`, `K8S_IMAGE_LOAD_TARGET` | The cluster, the namespace, the address pods reach Compose on, and how images reach the cluster. Defaults suit Docker Desktop. See [The cluster workloads](../operations/services.md#the-cluster-workloads) |
| LiteLLM | `LITELLM_BASE_URL`, `LITELLM_MASTER_KEY`, `RUN_MODEL_BUDGET_USD`, `RUN_MODEL_ACCESS_TTL_SECONDS`, `TENANT_MODEL_BUDGET_USD`, `TENANT_MODEL_BUDGET_DURATION`, `TENANT_MODEL_RPM_LIMIT`, `TENANT_MODEL_TPM_LIMIT` | Set a local master key. The model limits apply to the per-run keys pods receive. See [The cluster workloads](../operations/services.md#the-cluster-workloads) |
| Review (rebar) | `REBAR_LLM_*` | Point at LiteLLM |
| Review signing | `REVIEW_SIGNING_KEY`, `REVIEW_TRUST_ROOT_PATH` | Every review verdict is signed. Each tenant sets its own `REVIEW_SIGNING_KEY` in its settings file, a key the trust root lists as an active key of the tenant. Provision the keys and the trust root. The workflow worker reads the trust root too, to verify each verdict. See [docs/review-verdict-signing.md](../review-verdict-signing.md) |
| Authorship signing | `AUTHORSHIP_SIGNING_ENABLED`, `AUTHORSHIP_IDENTITY_ID`, `AUTHORSHIP_SIGNING_KEY_PATH` or `AUTHORSHIP_SIGNING_KEY` | On by default, active only on the rebar backend with an identity set. Jira does not participate. The identity and the key belong in the tenant's settings file. See [docs/authored-identity-signing.md](../authored-identity-signing.md) |
| Backends | `TICKET_BACKEND`, `REPOSITORY_ROOT`, `SOURCE_CONTROL_LOCAL_*` | Select the ticket backend, where repository checkouts appear in a container, and the local backend's artifacts and operators. Each repository's source-control backend is set in `repositories.yaml`. See [Ticket and source-control backends](#ticket-and-source-control-backends) |
| Admission | `MAX_CONCURRENT_RUNS`, `MAX_PARKED_RUNS`, `EXECUTION_ORPHAN_GRACE_SECONDS`, `MODEL_PATH_PROBE` | Cap on the tenant's working runs, cap on its runs parked for a person, the grace window before a dead run's slot is reclaimed, and the model path probe that defers intake while the model path is down. Defaults work locally. See [Limits](tenants.md#limits) |
| Dependency discovery | `DEPENDENCY_DETECTION_ENABLED`, `DEPENDENCY_REPLAN_ATTEMPTS` | Enable cross-ticket dependency discovery and set the re-plan attempt cap. Defaults to off. See [Cross-ticket dependency discovery](#cross-ticket-dependency-discovery) |
| Integration tokens | `GITHUB_TOKEN`, `JIRA_API_TOKEN`, `JIRA_PAT` | The secrets named by `token_ref` in the tenant's `github.yaml` and `jira.yaml`, set in the tenant's settings file. See [Integration credentials](#integration-credentials) |
| Service tokens | `MCP_GATEWAY_TOKEN` | The bearer token each tenant's MCP gateway requires, which each tenant sets in its settings file. The gateway refuses to start while it is empty, and `inv config-check` reports it. The coordination service takes no setting, because it verifies each caller's projected service account token. See [Local tenants](tenants.md#local-tenants) |
| Webhook secrets | `GITHUB_WEBHOOK_SECRET`, `JIRA_WEBHOOK_SECRET` | A tenant's signing secrets for GitHub and Jira deliveries to the inbound webhook, set in the tenant's settings file. The platform holds no webhook signing secret. See [Inbound webhooks and CI](../operations/webhooks.md#inbound-webhooks-and-ci) |
| Slack escalation | `SLACK_WEBHOOK_URL`, `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_SIGNING_SECRET`, `ESCALATION_ACTION_KEY` | A tenant's own Slack app, which posts each parked run with the buttons that resolve it, and the key that signs those buttons, set in the tenant's settings file. Empty leaves Slack on `SLACK_WEBHOOK_URL` with no buttons. See [docs/slack-escalation.md](../slack-escalation.md) |
| Shared Slack app | `SLACK_SHARED_BOT_TOKEN`, `SLACK_SHARED_APP_TOKEN`, `SLACK_SHARED_SIGNING_SECRET` | The credentials of the deployment's shared Slack app, set in `config/local/platform.env`. The app itself is defined in `config/local/slack-shared-app.yaml`, copied from its `.example`. The bot token reaches only the `slack-poster` deployment, and the app-level token, for Socket Mode, and the signing secret, for the request URL, reach only the inbound webhook. See [The shared app](../slack-escalation.md#the-shared-app) |
| Alert email | `ALERT_EMAIL_TRANSPORT`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_STARTTLS`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `ALERT_EMAIL_FROM`, `ALERT_EMAIL_TO` | `ALERT_EMAIL_TRANSPORT` is `smtp`, the default, or `sns`. Over SMTP these name the relay, whether the connection upgrades with STARTTLS and verifies the relay certificate, the login, which comes from the secret store, the sender, and the tenant recipients. Over SNS the tenant's `ALERT_EMAIL_TO` names the subscribers of its alert topic. The administrator recipients come from `platform-escalation.yaml`. See [Alert email in AWS](#alert-email-in-aws) and [Platform administrators](#platform-administrators) |
| Management plane | `TENANT_DESTRUCTION_APPROVERS`, `TENANT_BROKER_URL`, `TENANT_BROKER_CA_FILE`, `TENANT_ADMIN_REGISTRY_ROOT`, `TENANT_ADMIN_AWS` | `TENANT_DESTRUCTION_APPROVERS` is the number of distinct platform administrators who approve a tenant removal or purge before the `tenant-admin` management plane runs it, 2 by default and 1 in `platform.env.example`. A tenant's settings file may not set it. The management plane reaches the tenant broker at `TENANT_BROKER_URL` and verifies it with `TENANT_BROKER_CA_FILE` when set. The workflow worker reads run budgets from the broker with the same two settings. Locally the `tenant-admin` and `workflow-worker` Compose services set both, and the `tenant-admin` service keeps the tenant registry under `TENANT_ADMIN_REGISTRY_ROOT`. In AWS the container-services module writes `TENANT_ADMIN_AWS`, the facts the management plane creates each tenant's resources against |
| Administrator actions | `SLACK_PLATFORM_ACTION_KEY` | The key that signs the buttons of administrator posts and the onboarding form of the `/adp-tenant` command. Only the inbound webhook and the `tenant-admin` management plane hold it, in AWS from the secret store's generated `slack_platform_action_key`, so a tenant cannot mint an administrator decision. A tenant's settings file may not set it. Without it the webhook refuses every administrator action. The administrator registry, `platform/administrators.json` in the tenant config bucket and under `TENANT_ADMIN_REGISTRY_ROOT` locally, maps each administrator ID to `slack_user_ids`, `principal_arns`, and `local_users`, and approvals of a removal or purge count by that ID |
| Observability | `LANGFUSE_*`, `OTEL_EXPORTER_OTLP_ENDPOINT` | Defaults work locally |

The non-secret integration settings, including the repository and project allowlists, live in the tenant's YAML files under `config/local/tenants/<tenant>/` rather than in a settings file. See [Integration credentials](#integration-credentials). The platform gate selection lives in `config/local/gates.yaml`, which a tenant's own `gates.yaml` replaces, and a tenant's optional external gate engines live in its `gate_engine.yaml`. See [Configurable gates](gates.md#configurable-gates).

The tracked files under `config/platform` hold configuration the platform owns and every deployment shares, so they carry no `.example` template and are not edited per operator. `litellm-config.yaml` and `litellm_redaction.py` configure the LiteLLM gateway, and `rebar-review.toml` holds the rebar review model classes. `platform-escalation.yaml` is the exception, an operator-edited file copied from `config/platform/platform-escalation.yaml.example` and git-ignored, as [Platform administrators](#platform-administrators) describes. `config/local` holds the platform's operator-edited files, and `config/local/tenants/` holds each tenant's. Both are git-ignored and shipped as templates, the `.example` files of `config/local` for the platform, and the folder `config/local/tenants/tenant.example/` with the settings file `config/local/tenants/tenant.example.env` for a tenant. [docs/tenant-config.md](../tenant-config.md#platform-and-tenant-files) classifies each file.

### Platform administrators

A platform fault reaches the tenant as its effect and the statement that work resumes on its own, and its fix reaches the platform administrators that `config/platform/platform-escalation.yaml` names. Copy `config/platform/platform-escalation.yaml.example` to it, and set an administrator Slack channel under `administrators.slack.channel`, an administrator email list under `administrators.email`, or both. With only the email list set, the administrators receive email only, and with only the channel set, Slack only. The channel requires the shared Slack app, and `administrators.slack.allowlist` names who may press the buttons of an administrator post, in the forms of a tenant's `escalation.yaml`. `inv config-check`, every activity worker at start, and the Slack posting service at start refuse a file that names neither, and a missing file. A deployed process reads the file from the directory `PLATFORM_ENV_CONFIG_DIR` names. See [Platform administrators](../slack-escalation.md#platform-administrators).

Locally, the administrator email reaches Mailpit. Start it with `docker compose --profile verify up -d mailpit`, set `SMTP_HOST=host.docker.internal`, `SMTP_PORT=1025`, and `ALERT_EMAIL_FROM` in `config/local/platform.env`, list an address with a dotted domain under `administrators.email`, such as `admins@platform.test`, run `inv k8s-reload`, and read the messages at http://localhost:8025.

An SMTP relay outside the trust boundary needs `SMTP_STARTTLS=true` and a login. Without them the platform sends in plain text and unauthenticated, which suits only a relay inside the trust boundary, such as Mailpit locally.

### Alert email in AWS

In AWS alert email publishes to SNS topics, so no mail domain, relay, or stored credential is needed. SNS sends from `no-reply@sns.amazonaws.com`, which passes DMARC, and each recipient confirms the subscription email once before it receives alerts. The `private-bedrock` root sets `ALERT_EMAIL_TRANSPORT=sns` and `ADMIN_ALERT_TOPIC_ARN` for every platform task and pod when tenants are enabled, and reaches SNS through its `sns-fips` interface endpoint, or `sns` without FIPS endpoints.

- The administrator topic, `<name_prefix>-admin-alerts`, is subscribed to `administrators.email` of `platform-escalation.yaml` in `container_config_dir`. Add or remove an address there and apply the root. The management plane, the workflow worker, the schedule bootstrap, and deployment-validate may publish to it. No tenant role may, so an administrator alert a tenant's activity worker raises reaches the administrators through the Slack posting service alone.
- Each tenant's topic, `<name_prefix>-tenant-<tenant>-alerts`, carries the tenant tag, and its policy denies every other tenant's roles. Onboarding creates it, and `inv tenant-update --tenant <tenant> --setting ALERT_EMAIL_TO=<address>,<address>` creates it for a tenant onboarded earlier and subscribes each address, unsubscribing a confirmed address the setting no longer names. Only the tenant's activity worker may publish to it, and only when the tenant's `escalation.yaml` enables the `email` channel. A purge deletes it.
- Both topics are encrypted with the SNS key `alias/aws/sns`.
- `inv deployment-validate` reports the subscribers of each tenant's topic as `Alert email` and of the administrator topic as `Administrator email`, confirmed and pending alike, and fails a topic with no subscriber.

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
| `ci_only` | `true` makes the entry a GitHub repository that carries only the tenant's CI bindings, the `image_publishing` and `ticket_sync` sections of `github.yaml` |

A `ci_only` entry is no coding target. Intake holds a ticket that names it and alerts with that reason, and the platform never clones, indexes, pushes to, or opens a pull request against it. The sandbox template writer, repository intelligence, and the inbound webhook leave it out. It takes `owner`, `host`, and `token_ref`, uses the `github` backend, ignores the `index` and `profile` of `defaults`, and refuses `backend: local`, `profile`, `index: true`, `index_ref`, `path`, and `default_branch`. A CI binding reads its numeric repository ID through the GitHub API with the tenant's `GITHUB_TOKEN` and binds it once that token may read it, with no push check.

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

`image_publishing` opts project repositories in to pushing and signing the tenant's images from their own CI in AWS. `repositories` names `github` repositories of `repositories.yaml` on github.com that use `token_ref: GITHUB_TOKEN`, and `refs` names the `refs/heads/<branch>` or `refs/tags/<tag>` patterns whose `agentic-image-publish.yml` runs may publish. The management plane verifies that the tenant's `GITHUB_TOKEN` may push to each repository and that no other tenant claims it, binds the first 50 to the tenant's CI role, and holds each later one for a platform administrator's approval. [Tenant config](../tenant-config.md#githubyaml) describes the binding.

```yaml
image_publishing:
  refs: [refs/heads/main]
  repositories: [agentic-demo-service]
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

`MAX_CONCURRENT_RUNS` caps the working runs of one tenant at once across every ticket source, because each tenant's worker counts and admits only its own tenant's executions, and excess candidates are deferred to a later intake pass. A run parked for a person, whose execution is at `AWAITING_HUMAN`, holds no slot, so parked plan gates and failed checks do not stop new tickets from starting. A parked run that a person approves resumes at once and counts toward the cap again, so the tenant can briefly run more than `MAX_CONCURRENT_RUNS` runs. `MAX_PARKED_RUNS`, 8 by default, bounds the parked runs instead. While the tenant has that many parked runs, intake defers every candidate with the reason `parked_run_cap` and sends one `Parked runs reached MAX_PARKED_RUNS` alert to the tenant's escalation channels. The alert lists each parked run with its ticket, the time it parked, and a link to its Slack park post when one was recorded. The `parked_run_caps` table records the open episode and the side-effect ledger records its alert, so repeated passes and a worker restart send no second alert. The episode closes when the parked runs drop below the cap, and the next time they reach it sends a new alert. `MAX_PARKED_RUNS=0` turns the cap off. At the start of each pass the reconciler reclaims the slot of any non-terminal execution whose workflow is missing or closed, once the execution is older than `EXECUTION_ORPHAN_GRACE_SECONDS`, so a crashed run does not hold a slot forever. Each reclaimed execution raises an `orphan_reclaimed` alert that names `inv restart` and writes an `EXECUTION_ORPHAN_RECLAIMED` audit event. A run that fails on an error no outcome handles records its execution as `FAILED` and raises a `run_failed` alert itself, so the reconciler does not reclaim it.

With `MODEL_PATH_PROBE` on, which is the default and which the EKS overlay turns off, intake sends a one-token completion to LiteLLM with the planning model before it starts a run and reuses the answer for 50 seconds, so a pass with many candidates probes once and a pass with no candidate sends no model call. When the answer names a failing hop, intake defers every candidate with the reason `model_unavailable` and the hop, starts no run, and keeps the rebar watermark behind the deferred tickets so the next pass reads them again. A Jira ticket that a webhook delivery defers is picked up by the next poll pass, which lists every candidate. The hop is `credentials` for an expired or invalid AWS session, `bedrock_path` when LiteLLM cannot connect to the Bedrock endpoint, and `litellm` when the worker cannot reach LiteLLM. The first deferral of an outage sends one `model_path_unavailable` alert. The tenant's escalation channels receive the effect, the statement that work resumes on its own, and how to validate, with Acknowledge, Run validation, and Fix done in Slack, and its Jira or rebar comment lands on the deferred ticket that found the outage. The platform administrators receive the error and the fix, naming `inv aws-login`, `inv tunnel-start --detach`, or `inv k8s-reload` for the hop. The first pass whose probe answers again, or a Fix done click that finds the path healthy, resolves the alert, edits its posts, posts the recovery in their threads, and starts the deferred tickets. The `model_path_health` table records each tenant's open outage and the side-effect ledger records each alert, so repeated passes and a worker restart send no second alert. A model call that fails on one of these hops during a run fails at once as `ModelUnavailable` naming the hop, without retrying. When the call belongs to the plan stage, or LiteLLM is unreachable while the run records its manifest, the run parks as `model_unavailable` instead of failing. It keeps its gathered context and base commit, records its execution at `AWAITING_HUMAN`, and raises a `model_unavailable` alert, whose tenant message states the effect and whose administrator message names the restore command and `inv resume-parked --issue ISSUE`. An intake pass that finds a parked run for the tenant probes the path even with no candidate, with `MODEL_PATH_PROBE` on or off, and the first fresh probe that answers resumes the tenant's parked runs. With the probe off, intake defers no ticket, and a probe that fails while a run is parked raises the `model_path_unavailable` alert with its buttons. A resumed run repeats the stage that parked, the plan stage under a new plan child workflow without spending a dependency replan, and a second failure parks it again under a new park key. A run that started before the `model-path-park` patch, or before the `manifest-model-path-park` patch for a manifest park, fails as `run_failed`.

#### Rebar ticket backend

Set `TICKET_BACKEND=rebar` to track work in a git-backed rebar ticket store instead of Jira. Copy the tenant's template with `cp config/local/tenants/tenant.example/tickets.yaml.example config/local/tenants/<tenant>/tickets.yaml`, replace `<tenant>` in the copy with the tenant name, and edit it. Copy the platform's isolation file with `cp config/local/tickets_isolation.yaml.example config/local/tickets_isolation.yaml`. Both files are git-ignored and are required whenever a tenant selects the rebar backend. `inv config-check` reports whether it is current.

`backend.repo_root` points at the rebar store working tree. `backend.project` labels the ticket source, and `backend.default_repo` names the repository a ticket targets when it names none. `backend.status_flow` maps the platform's lifecycle stages `work_started`, `ready_for_review`, and `terminal` onto the store's own statuses, drawn from rebar's vocabulary of `idea`, `open`, `in_progress`, `closed`, `blocked`, `cancelled`, and `deleted`. The `poll` section runs change detection under an authenticated reader identity restricted to approved roles and redacts any field outside `allowed_fields`. The `store`, `roles`, and `provenance` sections, with the evidence and audit buckets and writer roles of the platform file `tickets_isolation.yaml`, keep the ticket store's object-store location and credentials separate from the evidence and audit stores, and the loader fails closed on any overlap. A tenant `tickets.yaml` that sets `isolation` is refused. See [docs/tickets-store-credentials.md](../tickets-store-credentials.md) for the credential fields and [docs/rebar-ticket-api.md](../rebar-ticket-api.md) for the store API the backend calls.

Seed the store from an operator-provided Excel export with `inv import-rebar-tickets --xlsx <path>`, which imports through rebar's own capability. Add `--reset` to wipe and re-initialize the store first, `--status` to import only selected statuses, and `--limit` to cap the count.

The `rebar-intake-<tenant>` schedule starts a draft-PR execution for each ready ticket in the tenant's store. The tenant's worker installs it at startup, `inv intake --schedule` installs it on demand, and `inv intake` runs one pass. `inv rebar-changes` reports new tickets, field changes, and status changes since the last intake pass. It reads the intake cursor without saving it, so a report never hides a ticket from the next intake pass.

The store can sync to S3 through the `git-remote-s3` helper, which the `review` extra installs. The `store` section of `tickets.yaml` names the bucket, the prefix, and two AWS profiles. `inv rebar-store-remote` points the store's git remote at the bucket so that it fetches under `reader_profile` and pushes under `writer_profile`. When the remote is an S3 URL, the activity worker validates the isolation rules of `tickets_isolation.yaml` and the remote at startup and refuses to start on a mismatch. A store with no remote stays local-only and skips the check.

Locally the store syncs to the prefix `tenants/<tenant>/tickets` of the `rebar-tickets` bucket in MinIO, the layout of the platform ticket bucket in AWS, and the render refuses a prefix outside `tenants/<tenant>/`. Copy `config/local/rebar-store-aws-config.example` to `config/local/rebar-store-aws-config`, which defines both profiles against MinIO with the `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` values. Both local profiles use the MinIO root credentials, so the read and write split is enforced only in AWS. When the activity worker starts and `repo_root` holds no store, it creates one from the bucket with `rebar init`, which fetches every ticket the bucket holds, and selects the identity in `AUTHORSHIP_IDENTITY_ID`. A new workspace volume therefore starts with the tickets the bucket holds and needs no copy from the host. `inv rebar-store-remote` repairs a store whose remote differs from `tickets.yaml`, in a one-off pod because the worker refuses to start until the remote matches.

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
