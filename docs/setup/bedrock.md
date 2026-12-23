# Bedrock connectivity

Reach Amazon Bedrock from a workstation and from the cluster.

`inv tunnel-start` and `inv connectivity-check` dispatch to the provider named by `BEDROCK_CONNECTIVITY_PROVIDER`. Every provider satisfies the same reachability contract, so the platform code runs unchanged when you swap providers. Every path terminates at a private endpoint, so inference stays inside the compliance boundary. There is no public-endpoint provider.

| Provider | Path | Required config |
| --- | --- | --- |
| `jumphost` (default) | SSM port-forward through an on-demand jump-host | `JUMPHOST_NAME`, `JUMPHOST_ENV`, `JUMPHOST_CONNECT_SCRIPT`, `JUMPHOST_SESSION_DURATION_SECONDS`, `JUMPHOST_KEEPALIVE_SECONDS` |
| `ssh-bastion` | SSH local forward through a bastion | `SSH_BASTION_TARGET` |
| `direct` | No tunnel. The caller originates inside the VPC | `BEDROCK_ENDPOINT_URL` optional |

`BEDROCK_ENDPOINT_URL` is the injected endpoint used by boto3 and the Bedrock model client. An empty value uses the default regional resolver. A project with no interface endpoint can apply the `infra/terraform/vpc-endpoints` module to provision one, or apply the `infra/terraform/examples/private-bedrock` composition to stand up the whole private path at once.

Set `AWS_USE_FIPS_ENDPOINT=true` in a deployed environment to select FIPS-validated service endpoints on every AWS SDK path, the native review Bedrock client, the LiteLLM gateway, the evidence object store, and the rebar ticket sync. The variable is wired into the worker and LiteLLM containers and read by botocore, so it covers all of them at once. Leave it false locally, because the tunnel and MinIO use custom endpoints that have no FIPS variant.

### Credentials in the cluster

LiteLLM signs its Bedrock calls with credentials that `inv aws-login` writes to the `aws-credentials` Secret. No tenant pod mounts the Secret, and each tenant's review worker makes its model calls through LiteLLM with the run's key. Nothing under `~/.aws` is mounted into a pod. LiteLLM reads the Secret through `credential_process`, and the helper reports an expiry no later than 20 minutes ahead, so the AWS SDK rereads the Secret within that window. A renewal therefore reaches LiteLLM without a restart, a few minutes after `inv aws-login` writes it.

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

The AWS infrastructure is split into reusable Terraform modules under `infra/terraform`. `vpc-endpoints` owns the shared interface and gateway endpoints, `ecr` owns the jumphost image registry, `cloudtrail` owns the audit trail, `bedrock-iam` owns the `bedrock:InvokeModel` policy, `bedrock-jumphost-fargate` provisions an ephemeral ECS Exec hop to the private endpoint, and `evidence-store` provisions the S3 bucket for the evidence and audit object store under Object Lock. `egress` provides the outbound path through a NAT instance or a NAT Gateway, and `dns-firewall` limits the VPC to an allowlist of domains. The data tier is `aurora-postgresql` for the platform database, `elasticache` for the Valkey cache, `clickhouse-storage` for the ClickHouse file system, and `langfuse-blob-store` for the Langfuse upload bucket. `secret-store` holds the platform secrets in Secrets Manager, creates the per-service database roles through `inv db-bootstrap-roles`, and rotates the database and cache credentials. `tf-state` provisions the encrypted, versioned state bucket, and `access-logs` provisions the bucket that receives S3 server access logs from every other bucket. The `infra/terraform/bootstrap` root creates both once per account, and each composition root takes the access-log bucket name as its required `access_log_bucket`. Each is toggleable so an account reuses infrastructure it already has. The `infra/terraform/examples/private-bedrock` composition root wires them into one apply over a tiered network with public, application, management, and data subnets, keeps its state in the S3 backend, and works from zero or against an existing VPC through tfvars. After the apply, build and push the jumphost image with `inv publish-jumphost-image --tag v1` and attach the emitted `bedrock:InvokeModel` policy to the workload role. See [infra/terraform/examples/private-bedrock/README.md](../../infra/terraform/examples/private-bedrock/README.md).

### Evidence and audit object store

The review evidence and the audit events persist to Postgres by default. Setting `EVIDENCE_OBJECT_STORE_ENABLED=true` adds a write-once-read-many tier that persists each evidence and audit object to an S3-compatible store under Object Lock, so a record cannot be altered or deleted within its retention window, and the Postgres row records the object location. Provision the deployed bucket with the [evidence-store](../../infra/terraform/evidence-store) module, and set `EVIDENCE_OBJECT_STORE_ENDPOINT_URL`, `EVIDENCE_OBJECT_STORE_BUCKET`, the region, and the credentials in `config/local/platform.env`. In a deployed environment the credentials come from the workload role, so the access and secret keys stay empty. For a local MinIO opt-in, run `inv evidence-bucket-bootstrap` once to create the Object-Lock bucket with a default retention. The activity and review workers run a startup preflight that refuses to start when the store is enabled but the bucket is missing or unlocked.

`EVIDENCE_RETENTION_DAYS` sets how long every evidence and audit record is retained, in days. It defaults to 2555 days, which is seven years, satisfying the organization-defined AU-11 audit retention and exceeding the OMB M-21-31 floor. Adjust it in `config/local/platform.env` to your records-retention schedule. The value is written onto every stored record and applied as the S3 Object Lock retain-until window, and it is consumed by the evidence object-store sink, the audit object writer, and the `evidence-bucket-bootstrap` task. It applies to records written after it is set, since a stored object is immutable for its window.

Each record carries an evidence classification that selects its retention window. The recognized classifications are `standard`, `security`, and `audit`. Plan-review, code-review, and acceptance-verification verdicts and engine gate results are `standard`. Security-review verdicts and scanner findings are `security`. Audit events are `audit`. The classification is assigned by the producer and validated when the record is constructed, so an unknown value fails closed. `EVIDENCE_RETENTION_CLASSIFICATION_DAYS` overrides the baseline per classification through a comma-separated list of `classification:days` pairs, for example `security:3650,audit:3650`. Retention resolves to the record's own numeric retention when set, then the classification override, then `EVIDENCE_RETENTION_DAYS`, so a per-classification window overrides the baseline while an explicit numeric retention overrides both.
