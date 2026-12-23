# secret-store

Reusable module that holds the platform's secret material in AWS Secrets Manager. Every secret is encrypted with a dedicated KMS key, is readable only by the roles passed in for it, and is rotated on a schedule where the target system can accept a new value without a release. Nothing is created unless `create_secret_store = true`.

## What it provisions

- A KMS key with yearly automatic key rotation that encrypts the secrets, the rotation function environment, and the rotation function logs.
- One Secrets Manager secret per entry in the catalog below, named `<name_prefix>/<group>/<secret>`.
- A resource policy on every secret, including the cache user secret from the `elasticache` module. It allows `GetSecretValue` for the roles in `secret_readers` and denies it to every other principal except the secret's rotation function.
- With `create_database_credentials`, one credential secret per service role, a PostgreSQL rotation function, and the role bootstrap that runs through the same function.
- With `rotate_elasticache_user`, an ElastiCache rotation function attached to the cache user secret.
- With `rotated_token_secrets`, a token rotation function for plain-text bearer tokens that other modules own, such as each tenant's repository intelligence token.
- With `restart_services`, an SSM Automation document and one EventBridge rule per secret that redeploy the ECS services that read the secret.
- With `restart_eks`, an SSM Automation document and EventBridge rules that restart the EKS deployments that read a secret of this module or, through `restart_eks.external_secrets`, a secret of another module, and with `restart_eks.tenant_secrets` two rules that cover every secret under `<name_prefix>/tenants/`.

## Secret catalog

Generated secrets get a random value from Terraform on the first apply. Terraform writes the value through the write-only `secret_string_wo` argument from an ephemeral resource, so the value never enters the plan or state. Passwords come from the Secrets Manager `GetRandomPassword` API. The 64-character hex key comes from `random_bytes`.

| Key | Group | Consumer setting | Rotation |
|---|---|---|---|
| `litellm_master_key` | generated | `LITELLM_MASTER_KEY`, `REBAR_LLM_API_KEY` | Manual, by generation |
| `model_key_derivation_secret` | generated | `MODEL_KEY_DERIVATION_SECRET`, read by the tenant broker alone | Manual, by generation, which changes every run key and tenant service key |
| `slack_platform_action_key` | generated | `SLACK_PLATFORM_ACTION_KEY`, read by the inbound webhook and the tenant-admin management plane alone | Manual, by generation, which voids the buttons of every open administrator post |
| `langfuse_nextauth_secret` | generated | `NEXTAUTH_SECRET` | Manual, by generation |
| `langfuse_salt` | generated | `SALT` | Manual, by generation |
| `langfuse_encryption_key` | generated | `ENCRYPTION_KEY` | None, see below |
| `langfuse_public_key` | generated | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_INIT_PROJECT_PUBLIC_KEY` | Manual, by generation |
| `langfuse_secret_key` | generated | `LANGFUSE_SECRET_KEY`, `LANGFUSE_INIT_PROJECT_SECRET_KEY` | Manual, by generation |
| `langfuse_admin_password` | generated | `LANGFUSE_INIT_USER_PASSWORD` | In the Langfuse UI, see below |
| `clickhouse_password` | generated | `CLICKHOUSE_PASSWORD` | Manual, by generation |
| `github_token` | external | `GITHUB_TOKEN` | At the issuer |
| `jira_api_token` | external | `JIRA_API_TOKEN` | At the issuer |
| `jira_pat` | external | `JIRA_PAT` | At the issuer |
| `slack_webhook_url` | external | `SLACK_WEBHOOK_URL` | At the issuer |
| `slack_shared_bot_token` | external | `SLACK_SHARED_BOT_TOKEN` | At the issuer |
| `slack_shared_signing_secret` | external | `SLACK_SHARED_SIGNING_SECRET` | At the issuer |
| `slack_shared_app_token` | external | `SLACK_SHARED_APP_TOKEN` | At the issuer |
| `slack_poster_tls` | external | `SLACK_POSTER_TLS_CERTIFICATE` and `SLACK_POSTER_TLS_KEY`, the `certificate` and `private_key` of its JSON | `inv slack-poster-certs issue` and `put` before the 397-day expiry |
| `litellm_tls` | external | LiteLLM's `SSL_CERTFILE_PATH` and `SSL_KEYFILE_PATH` files, the `certificate` and `private_key` of its JSON | `inv litellm-certs issue` and `put` before the 397-day expiry |
| `tenant_broker_tls` | external | `TENANT_BROKER_TLS_CERTIFICATE` and `TENANT_BROKER_TLS_KEY`, the `certificate` and `private_key` of its JSON | A platform CA certificate for `tenant-broker.agentic-dev-platform.svc.cluster.local`, written before its expiry |
| `coordination_tls` | external | `COORDINATION_TLS_CERTIFICATE` and `COORDINATION_TLS_KEY`, the `certificate` and `private_key` of its JSON | A platform CA certificate for `coordination.agentic-dev-platform.svc.cluster.local` from `inv coordination-certs`, written before its expiry |
| `authorship_signing_key` | external | `AUTHORSHIP_SIGNING_KEY` | With an identity key change |
| `registry_token` | external | `REGISTRY_BOT_TOKEN`, the token of the external registry's read-only bot user, read by the tenant broker alone | At the issuer |
| `database_platform_migrator` | database | `ALEMBIC_DATABASE_URL` user and password | Automatic |
| `database_platform_app` | database | `DATABASE_URL` user and password | Automatic |
| `database_temporal` | database | Temporal `POSTGRES_USER` and `POSTGRES_PWD` | Automatic |
| `database_langfuse` | database | Langfuse `DATABASE_URL` user and password | Automatic |
| `database_litellm` | database | LiteLLM `DATABASE_USERNAME` and `DATABASE_PASSWORD` | Automatic |
| `database_monitor` | database | The off-hours check's Data API credential for `pg_stat_activity` | Automatic |
| `elasticache_user` | the `elasticache` module | `REDIS_USERNAME` and `REDIS_AUTH` | Automatic |

External secrets are created empty. Set each one before the first deployment that reads it, for example `aws secretsmanager put-secret-value --secret-id agentic-platform/external/github-token --secret-string file://token.txt`. ECS cannot start a task that references a secret with no value.

The trust-root bundle holds only public keys and stays in configuration. The store holds no review signing key, because each tenant signs its review verdicts with its own key, which the tenant-admin management plane generates at `<name_prefix>/tenants/<tenant>/review-signing-key` when it onboards the tenant. The MinIO and evidence-store access keys are not provisioned, because the deployed workloads use their IAM roles.

## Access

`secret_readers` maps a secret key to the role or user ARNs that read it. For a secret that ECS injects into a task, pass the task execution role, because ECS reads the value when the task starts. The key policy lets those roles decrypt only through Secrets Manager. A secret with no readers denies `GetSecretValue` to everyone except its rotation function, which suits an external secret before its consumer exists. An operator still writes a value with `PutSecretValue`.

## Automatic rotation

The database and cache credentials rotate on `rotation_schedule_expression`, which defaults to `cron(0 6 ? 1/3 SUN#1 *)`. That is the first Sunday of January, April, July, and October at 06:00 UTC, so the interval is at most 92 days. Secrets Manager starts the rotation at some point in the `rotation_window`, which defaults to three hours. Enabling rotation does not rotate at once, so the first rotation waits for the schedule.

The rotation functions run in the management tier. They have no ingress, and their only egress is HTTPS to the shared interface endpoints. They reach Secrets Manager, the RDS Data API, and ElastiCache through the `secretsmanager`, `rds-data`, and `elasticache` endpoints, so they need no route to the internet and no path to the database or cache ports.

| Target | Mechanism | Effect on running consumers |
|---|---|---|
| PostgreSQL service roles | The function runs `ALTER ROLE ... PASSWORD` through the Data API as the RDS-managed master user. It sends a SCRAM-SHA-256 verifier, so the statement that `log_statement = ddl` writes to the cluster log carries no password. | Open connections stay open. A consumer that opens a new connection with the old password is refused until its restart. |
| ElastiCache user | The function calls `ModifyUser` with the current and the new password. The next rotation drops the older one. | Consumers keep connecting with either password until their restart. |
| Tokens in `rotated_token_secrets` | `rotation.token_handler` stages a random token of 48 letters and digits as `AWSPENDING` in `createSecret`, and keeps a pending version that already exists, so a retried step writes no second token. `setSecret` and `testSecret` do nothing, because no external system stores the token. `finishSecret` moves `AWSCURRENT` to the new version. | The service that checks the token accepts the `AWSCURRENT` and `AWSPREVIOUS` versions, so a client that holds the previous token keeps its access until the next rotation. |

The [off-hours](../off-hours) module scales the consumers to zero across the default rotation window, so a scheduled rotation finds no running consumer and none of its connections is refused. A rotation started while the consumers run refuses their new connections until the restart rule replaces their tasks, so put them to sleep first with the off-hours sleep document.

`rotated_token_secrets` lists name patterns of token secrets that other modules create, where `*` matches any characters, such as `agentic-platform/tenants/*/repo-intelligence-token`. The secrets exist outside this module, so the module that owns each secret attaches the function with its own rotation schedule and admits the function's role in the secret's resource policy. The `token_rotation` output names the function as `function_arn` and its role as `role_arn` for that module, and is null without `rotated_token_secrets`. The output depends on the Lambda permissions below, so a rotation the owning module attaches is created after Secrets Manager may invoke the function. The role's policy describes, reads, puts, and restages only the secrets whose ARN matches a pattern followed by the six random characters Secrets Manager appends, `<pattern>-??????`, and uses a KMS key only through Secrets Manager with a `kms:EncryptionContext:SecretARN` that matches the same ARNs. One Lambda permission per pattern admits Secrets Manager with that source ARN and the account as `source_account`. `rotation_function_arns` names the function under `token`.

The RDS-managed master secret rotates every seven days through RDS itself and is used only by the bootstrap and the rotation function.

## Role bootstrap

The PostgreSQL function also creates the service roles and databases when it is invoked with `{"action": "bootstrap"}`. Run it with `inv db-bootstrap-roles --function-name <role_bootstrap_function_name>` once after the first apply, before the first migration and before the first scheduled rotation. The bootstrap is idempotent and sets every role password to the current value of its secret, so it also repairs a role after a database restore. Run it again whenever the cluster is created anew, as after a destroy and apply, because the new cluster has none of the roles and every service login fails with `password authentication failed` until it runs. Run it again after an apply that adds a role, such as `litellm` or `monitor`, to a cluster that already exists, because the role and its database exist only after the bootstrap. `inv aws-release` runs it after each apply, before `inv platform-deploy`. The bootstrap refuses while a database role secret has a rotation in progress and names the role, because it would reset that role's password to the outgoing value, so run it again once the rotation finishes. A rotation that does not finish has failed. Fix the error in the rotation function's CloudWatch log, then start the rotation again with the `aws secretsmanager rotate-secret --secret-id <arn>` command the refusal names, which stages a new AWSPENDING version in place of the failed one.

| Role | Gets |
|---|---|
| `platform_migrator` | Owns the `agent_platform` schema and every table in it, and holds `CREATE` on the database. It is the only role with DDL rights on the platform schema. Membership in `platform_service`, because every platform table forces row-level security on its owner too. |
| `platform_app` | `CONNECT` on `agent_platform`, `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on the schema's tables, sequence use, and only `SELECT` on `alembic_version`, which the startup schema check reads. Membership in `platform_service`, whose row-level security policies admit every row. |
| `temporal` | Owns the `temporal` and `temporal_visibility` databases. Run the Temporal schema tool with `setup-schema` and `update-schema`, because the databases already exist. |
| `langfuse` | Owns the `langfuse` database, where its migrations run. |
| `litellm` | Owns the `litellm` database, where LiteLLM keeps its virtual keys, teams, budgets, and spend logs and runs its Prisma migrations at startup. |
| `monitor` | Membership in `pg_monitor`, which reads every session in `pg_stat_activity`. It owns no database and connects only to `postgres`, where the [off-hours](../off-hours) check reads the activity view through the Data API. |

The bootstrap also creates the `NOLOGIN` group roles the platform migrations grant to and whose row-level security policies they define, because the migrator cannot create roles. `tenant_runtime` holds each tenant login role, `platform_service` every platform login, and `platform_readonly` a platform login that only reads. Each group holds `CONNECT` on `agent_platform`. It creates `tenant_admin`, the management plane's login, with `CREATEROLE`, `NOSUPERUSER`, membership in `platform_service`, and `tenant_runtime` and `rds_iam` granted `WITH ADMIN OPTION`, so the management plane creates each tenant's login role, grants it `rds_iam` and `tenant_runtime`, and maps it in `agent_platform.tenant_db_roles` with no superuser. `tenant_admin` has no secret, because membership in `rds_iam` limits it to IAM database authentication. Run the bootstrap again on a cluster that predates these roles before the next `inv db-migrate`.

The bootstrap revokes `PUBLIC` access on each of these databases, so a role connects only to its own database. It runs `CREATE EXTENSION pgaudit` in each database. It pre-creates `agent_platform.alembic_version` as the migrator, so the application role never gains write access to it when Alembic later finds and uses the table. The bootstrap expects a cluster on which the platform migrations have not run as another role. It requires PostgreSQL 16 or later, because `tenant_admin` grants roles it holds `WITH ADMIN OPTION`.

## Restart after a change

Each service reads its secrets once, when its task starts. `restart_services` maps a secret key to up to five ECS service ARNs. For each listed secret, an EventBridge rule starts the restart automation on a `RotationSucceeded` event or on a `PutSecretValue` that does not stage a pending version, which is an operator update. The automation calls `UpdateService` with `forceNewDeployment`, so ECS starts tasks that read the new value before it stops the old ones. The rules read CloudTrail management events, so the account needs a trail that records them, such as the one the `cloudtrail` module creates.

`restart_eks` names a one-shot ECS task, such as the [eks-deployer](../eks-deployer), and maps a secret key to the EKS deployments that read it. For each listed secret, a separate EventBridge rule on the same events starts an automation that runs the task with `restart` and the deployment names, so the pods roll onto the new value. The rule is separate because an EventBridge rule takes at most five targets.

`restart_eks.external_secrets` restarts the EKS deployments that read a secret of another module, such as a tenant's repository intelligence token. Each entry is keyed by a name of 1 to 32 lowercase letters, digits, and underscores, starting with a letter, that names its rule, and holds the `secret_arn` and the `deployments`, each as `namespace/name`. For each entry, a `restart_eks_external` EventBridge rule starts the same automation on a `RotationSucceeded` event or an operator update of that secret, which runs the task with `restart` and the entry's deployments.

`restart_eks.tenant_secrets` adds the rules `<name_prefix>-tenant-secret-rotated-eks` and `<name_prefix>-tenant-secret-updated-eks`, which match a `RotationSucceeded` event and an operator `PutSecretValue` that stages no pending version for any secret whose ARN starts with `<name_prefix>/tenants/`. Each runs the task with `restart <secret ARN>`, and the deployer maps the secret to its tenant and the deployments that read it, so a tenant needs no rule of its own. The two event shapes carry the ARN at different paths, `detail.additionalEventData.SecretId` and `detail.responseElements.arn`, and an input path that matches nothing is left out of the target input, so each shape has its own rule.

## Manual rotation runbook

| Secret | Procedure |
|---|---|
| Database and cache credentials | `aws secretsmanager rotate-secret --secret-id <arn>`. The restart rule redeploys the consumers when the rotation succeeds. |
| Generated secrets | Increment the secret's entry in `generated_secret_versions` and apply. Terraform writes a new value as an operator update, so the restart rule redeploys the consumers. Rotating the Langfuse project keys requires the same keys in the Langfuse project. |
| Tokens in `rotated_token_secrets` | `aws secretsmanager rotate-secret --secret-id <arn>`. The external restart rule restarts the deployments `restart_eks.external_secrets` lists for the secret when the rotation succeeds. |
| External secrets | Issue the new token or webhook secret at GitHub, Jira, or Slack, then `aws secretsmanager put-secret-value`. Revoke the old one at the issuer after the consumers restart. |
| Signing keys | Add the new public key to the trust root or identity, write the private key with `put-secret-value`, then revoke the old key. |
| `langfuse_encryption_key` | Not rotated. Langfuse encrypts stored data with it and has no re-encryption path, so a new key makes stored data unreadable. |
| `langfuse_admin_password` | Langfuse reads it only to create the administrator on its first start against an empty database. Change the administrator password in the Langfuse UI, then write the new value with `aws secretsmanager put-secret-value` so the secret records it. A new generation alone does not change the password Langfuse holds. |

Rotate a credential at once, outside the schedule, when it may be exposed, when a person with access to it leaves or changes role, and when the membership of a group that shares it changes.

## FedRAMP Moderate

The schedule meets the organization-defined period that IA-5(f) asks for, and the event triggers above meet the change events of IA-5(f) and IA-5(i). These are service authenticators, not user memorized secrets, so the IA-5(1) guidance against forced periodic change does not apply. Encryption under a customer managed key with yearly key rotation and access limited per secret support IA-5(7), SC-12, SC-28, and AC-6.

## Usage

```hcl
module "secret_store" {
  source = "../secret-store"

  create_secret_store = true
  name_prefix         = "agentic-platform"
  region              = "us-east-1"

  create_database_credentials = true
  database_cluster_arn        = module.aurora_postgresql.cluster_arn
  database_master_secret_arn  = module.aurora_postgresql.master_user_secret_arn

  rotate_elasticache_user     = true
  elasticache_user_secret_arn = module.elasticache.user_secret_arn
  elasticache_user_arn        = module.elasticache.user_arn

  vpc_id                      = aws_vpc.this.id
  subnet_ids                  = aws_subnet.management[*].id
  endpoints_security_group_id = module.vpc_endpoints.security_group_id

  secret_readers = {
    database_temporal = [aws_iam_role.temporal_execution.arn]
  }
  restart_services = {
    database_temporal = [aws_ecs_service.temporal.id]
  }
}
```

The cluster needs `enable_data_api = true` on the `aurora-postgresql` module. Pass `kms_key_arn` to the `elasticache` module as `secret_kms_key_arn`, so the cache secret uses the same key.
