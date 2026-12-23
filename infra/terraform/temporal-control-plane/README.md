# temporal-control-plane

Module that provisions the OSS Temporal control plane on the platform ECS cluster. Nothing is created unless `create_temporal_control_plane = true`.

## What it provisions

- ECR repositories `<name_prefix>/temporal-server`, `<name_prefix>/temporal-admin-tools`, and `<name_prefix>/temporal-ui` through the [ecr](../ecr) module, each with immutable tags, scan on push, KMS encryption, and a 14-day expiry for untagged images. `kms_key_arn` applies one key to both, and empty creates one key per repository.
- A KMS key, `alias/<name_prefix>-temporal`, and the TLS secrets `<name_prefix>/temporal/tls-ca`, `<name_prefix>/temporal/tls-internode`, `<name_prefix>/temporal/tls-frontend` unless the frontend comes from ACM, and `<name_prefix>/temporal/tls-ui` with the UI. Each secret policy denies `GetSecretValue` to every principal outside `tls_secret_readers` and the task execution roles that inject the secret.
- With `server_image` and `admin_tools_image` set, the server ECS service on `cluster_arn` in the application tier behind an internal NLB on port 7233 for the frontend and port 7236 for the internal frontend, the admin-tools task definition for the schema and namespace actions, the server task role, their execution roles, security groups, and KMS-encrypted log groups under `/aws/ecs/<name_prefix>-temporal/`.
- With `ui_image` also set, the UI ECS service in the management tier at a count of zero, which `inv temporal-ui` starts on demand. Its tasks admit port 8080 from `ui_allowed_cidr_blocks` and the members of `ui_operator_security_group_ids` only, and no load balancer fronts them.
- With the server deployed, the `<name_prefix>-temporal-lb-logs-<account>` bucket, which receives the NLB access logs under `frontend/`. Load balancer log delivery requires S3-managed encryption, so the bucket uses SSE-S3, denies requests without TLS, expires logs after `load_balancer_log_retention_days`, and sends its own server access logs to `access_log_bucket`. The NLB writes access logs for TLS listeners only, so it writes none when the frontend certificate comes from secrets and the listener is TCP.
- With an ACM certificate to track, an EventBridge rule on its `ACM Certificate Approaching Expiration` and `ACM Certificate Expired` events and a KMS-encrypted SNS topic, `certificate_expiry_topic_arn`, for the operators to subscribe to.

## TLS certificates

The frontend presents a certificate to the workers, and the Temporal services authenticate each other over mutual TLS with the internode certificate, which the admin-tools task and the UI also present to the internal frontend. Each certificate comes from one of three sources.

| Source | Frontend | Internode |
|---|---|---|
| Generated | `inv temporal-certs generate --out DIR` issues a self-signed CA and both pairs | Same |
| Your PKI | Your PEM files in a directory, under the file names below | Same |
| ACM | Set `frontend_acm_certificate_arn`, and the NLB presents that certificate, issued by ACM or imported into it. No frontend secret is created | Import it with `inv temporal-certs put --import-to-acm`, or import it yourself, and set `internode_acm_certificate_arn` to track its expiry. The server still reads it from Secrets Manager |

Switching the frontend between secrets and ACM replaces the NLB listener and target group and changes the server task definition, so the frontend is unavailable from the apply until `put` and `inv temporal-deploy` complete.

`frontend_server_name` and `internode_server_name` default to the names `generate` issues. Set them to the names on certificates from your PKI or ACM. Clients verify the frontend against `frontend_server_name`, the server tasks verify each other against `internode_server_name`, the operator's browser verifies the UI against `ui_server_name`, and `put` refuses a certificate that does not carry its name. Behind an ACM frontend the server reaches its own frontend over the internode certificate.

ACM never returns the private key of an imported certificate, and the internode certificate must reach the server process, so ACM tracks the internode certificate and Secrets Manager serves it.

`inv temporal-certs put --dir DIR` writes a directory to the secrets. The directory holds `ca.pem`, `internode.pem`, `internode-key.pem`, `frontend.pem` and `frontend-key.pem` unless the frontend comes from ACM, and `ui.pem` and `ui-key.pem` with the UI. `ca.pem` may hold the whole chain. Before it writes anything, `put` checks that each certificate verifies against `ca.pem`, that each key belongs to its certificate, that the internode certificate carries both the server and client authentication usages, that each certificate carries its configured server name, and that no certificate has expired. It writes the CA bundle after the leaf certificates, so a failed write leaves the bundle unchanged, and the error names the secrets it wrote. Run `put` again before `inv temporal-deploy`. It refuses frontend files when the frontend comes from ACM, refuses a directory without the UI pair when the control plane runs the UI, and refuses an internode certificate that differs from the one `internode_acm_certificate_arn` tracks. `--import-to-acm` re-imports into that ARN, or imports a new certificate and prints the ARN to set.

`generate` refuses a directory inside the repository and refuses to replace existing files without `--force`. It writes P-384 keys and certificates with mode 0600. The frontend certificate names `frontend.temporal.internal`, and the internode certificate `internode.temporal.internal`, unless `--frontend-name` and `--internode-name` set others. `--ui-name NAME` also issues the UI certificate, which must name `ui_server_name`, `temporal-ui.temporal.internal` by default. The CA key stays in the directory so the operator can issue again. Keep it offline.

Certificate material never passes through Terraform, so a plan or apply needs no key and the Terraform state holds none. A rotation is a `put` followed by `inv temporal-deploy`. A rotation to a new CA briefly runs server tasks that trust different CAs side by side, so first `put` a `ca.pem` that holds the old and the new CA with the old leaf certificates and deploy, then `put` the new leaf certificates and deploy again.

## Server

Each server task runs every Temporal service, so `server_count` tasks form one cluster through their membership ports. The task starts through `/etc/temporal/platform-start.sh`, which writes the injected TLS material and the dynamic configuration to files in a task volume, removes them from the environment, and execs the upstream entrypoint with `/etc/temporal/platform-config.yaml`. That file is the configuration template of the release tag the image builds, with the frontend listener reading its own client authentication setting. The internode listeners require a client certificate from the CA, and the frontend requires none. The root filesystem is read-only, and a container that runs before the main one opens the task volume to the image's unprivileged user.

The server connects to Aurora as the `temporal` role with TLS and host verification against the RDS CA bundle, and creates `num_history_shards` shards on first start, 512 by default. Temporal refuses a different count afterwards. `dynamic_config` sets Temporal dynamic configuration and refuses the Worker Versioning V1 keys. The ECS health check requests `/api/v1/system-info`, which the authorizer admits without a token, over HTTPS on port 7243 and verifies it against the CA.

## Authorization

The server image runs `docker/temporal-server`, upstream's server `main` with a ClaimMapper and an Authorizer that no setting turns off. Every caller of the frontend presents a bearer token for the `temporal` audience:

| Caller | Token | Verified by | Claim |
|---|---|---|---|
| Pod | Projected service account token | The TokenReview API of `token_review`, through the server task role's access entry | `tenant-<t>` and `tenant-<t>-review` service accounts map to tenant `t`, and the `agentic-dev-platform` service accounts map to the platform |
| Platform ECS task or Lambda function | AWS outbound web identity token | The keys `web_identity_issuer` publishes | The platform, when its role is one of `platform_role_arns` |
| Local Compose service or workstation command | Local issuer token | `LOCAL_IDENTITY_ISSUER_KEY` | The platform |

A verified token is kept until it expires, so polls and heartbeats do not repeat the review. The Authorizer admits a platform claim to every API in every namespace. It admits a tenant claim only to the allowlist in `authorizer.go`, only in `tenant-<t>`, never with a platform-only signal or update name, and never while the namespace data carries `agentic.disabled=true`. The server runs the internal frontend on port 7236, which admits callers by the internode client certificate and skips the authorizer, so the server's own system worker, the admin-tools task, and the UI keep working.

Security groups:

| Group | Admits |
|---|---|
| client | Nothing. A workload attaches it to reach the frontend, and its egress allows port 7233 to the NLB |
| NLB | Port 7233 from the client group, and port 7236 from the admin-tools and UI groups |
| server | Ports 7233 and 7236 from the NLB, and ports 6933-6939 and 7233-7239 from other server tasks |
| admin-tools | Nothing. Its egress allows port 7236 to the NLB |
| UI | Port 8080 from `ui_allowed_cidr_blocks` and `ui_operator_security_group_ids`. The module adds egress on 8080 to the UI group to each operator group. Its egress allows port 7236 to the NLB |

Every task group reaches the VPC endpoints and S3 over 443, and the server and admin-tools groups reach the database CIDRs on 5432. The server group also reaches any address on 443, through the VPC's egress path, to fetch the signing keys of `web_identity_issuer` from its public host. DNS Firewall limits the names the task resolves.

## FIPS 140-3 mode

`fips_140_mode = true` sets `GODEBUG=fips140=on` in the server, admin-tools, and UI containers. Go then restricts their TLS and other cryptography to FIPS-approved algorithms, so the frontend, internode, and UI listeners refuse a client that offers only ChaCha20-Poly1305 or only X25519. The NLB enforces a FIPS policy on a TLS listener in either setting. Every Go binary in the three images is built with `GOFIPS140=v1.0.0`, which selects the CMVP-certified Go Cryptographic Module snapshot `v1.0.0-c2097c7c`, so FIPS mode runs on that module, and `go version -m` on a binary reports the setting. The server, the admin-tools actions, and the UI also start and serve under `GODEBUG=fips140=only`, which refuses every non-approved algorithm. Changing the setting registers new task definitions, so run `inv temporal-deploy` after the apply.

## Deploy

Terraform registers the task definitions and creates the server service at a count of zero, and it leaves the service's task definition, its load balancers, and its count to `inv temporal-deploy`. The load balancers name container ports of the task definition, so the deploy sets both in one update from the `deploy` output. The task runs the admin-tools `schema` action and stops unless it exits 0, replaces the server tasks with tasks of the task definition Terraform last registered at `server_count`, waits for them to settle, runs the `namespace` action, which registers the platform namespace, `namespace`, with `namespace_retention` through the internal frontend, and replaces any running UI task. A UI service at zero tasks is left as it is, because the next task `inv temporal-ui` starts reads the current task definition and secrets. A server version change therefore applies its schema before any server of that version starts. Run it after the first apply, after every apply that changes an image, and after `inv temporal-certs put`, because the server and the UI read the TLS secrets only when a task starts.

The `schema` action applies the schemas the admin-tools image carries, so `admin_tools_image` and `server_image` name the same Temporal release. When both references carry the release tag `inv publish-temporal-images` writes, a plan that names two releases fails validation.

The secret store redeploys the server after a rotation of the `temporal` role password when `server_service_arn` is in its `restart_services` for `database_temporal`, which the `private-bedrock` root sets.

### Upgrades

Temporal upgrades only between consecutive minor releases, from the highest patch of the running minor. The schema change is one-way, so take an Aurora snapshot of the cluster that holds the `temporal` and `temporal_visibility` databases before the deploy. Upgrade one release at a time:

1. Confirm that the server service runs the previous minor release. Server 1.33.0 upgrades only from 1.32. The tag of the server image in the service's task definition, which this command prints, starts with the release.

   ```
   aws ecs describe-task-definition --task-definition "$(aws ecs describe-services --cluster <cluster> --services <server service> --query 'services[0].taskDefinition' --output text)" --query "taskDefinition.containerDefinitions[?name=='server'].image" --output text
   ```

2. Run `inv publish-temporal-images` and set `temporal_server_image` and `temporal_admin_tools_image` to the two references it prints, which carry the same release.
3. Apply the `private-bedrock` root. Terraform registers the new server and admin-tools task definitions and leaves the running server tasks on their current task definition.
4. Run `inv temporal-deploy`. Its admin-tools `schema` task runs `temporal-sql-tool setup-schema -v 0.0` and `update-schema` against both databases while the previous servers keep serving, and the deploy stops unless that task exits 0. It then rolls the server service to the new task definition, waits for the service to settle, and registers the namespace.

For 1.32.3 to 1.33.0 the `schema` task leaves the `temporal` database at 1.19 and moves `temporal_visibility` from 1.14 to 1.15, which adds the `TemporalPriorityKey` and `TemporalFairnessKey` columns and creates their indexes with `CREATE INDEX CONCURRENTLY`. Server 1.33.0 refuses to start against a Visibility schema older than 1.15. Server 1.32.3 runs against 1.15, so the previous tasks keep serving through the roll. From 1.33.0 the internal frontend's HTTP port, 7246, uses the internode TLS settings, so it requires the internode client certificate. No task or load balancer reaches that port.

## UI

The UI runs Temporal UI 2.60.1. The authorizer of the public frontend admits no operator identity, so the UI connects to the internal frontend through the NLB on port 7236, presents the internode client certificate, and verifies the server against the CA under `internode_server_name`. Its execution role injects the CA, the internode certificate and key, and the UI certificate and key from `<name_prefix>/temporal/tls-ui`, and the start script writes them to files in the task volume and removes them from the environment. The UI serves HTTPS on port 8080 with the certificate the Temporal CA issued for `ui_server_name`, which `inv temporal-certs put` stores. Only the UI execution role reads that secret. `inv temporal-certs generate --ui-name NAME` issues the certificate from the generated CA. `--internal-name` issues the certificate of the container services' internal load balancer the same way.

The UI service runs no task until an operator opens it, so the UI costs nothing while it is closed. `inv temporal-ui` sets the service's count to one, waits up to five minutes for the task to run, reads the task's private address, and forwards `localhost:8443`, or `--port`, through a jumphost task to that address on port 8080. When the forward ends or is interrupted, it sets the count back to zero. Terraform ignores the count, and the off-hours sleep records and stops a UI task that is still running, which the wake then restores. Operators reach the tasks from a security group in `ui_operator_security_group_ids`, to which the module adds egress on 8080 to the UI group, or from a network in `ui_allowed_cidr_blocks`, such as a VPN client range. The `private-bedrock` root passes the jumphost task group. The browser verifies the UI certificate against `ui_server_name`, so map that name to `127.0.0.1` in `/etc/hosts`, trust the Temporal CA, and open `https://<ui_server_name>:8443`.

## Images

`docker/temporal.Dockerfile` builds the server image, `docker/temporal-admin-tools.Dockerfile` the admin-tools image, and `docker/temporal-ui.Dockerfile` the UI image, each on the hardened Amazon Linux 2023 base from the release tags in `docker/al2023/versions.env`, against the module versions each release's `go.mod` requires.

| Image | Source | Contents |
|---|---|---|
| server | `temporalio/temporal` `v1.33.0` and `docker/temporal-server` | `temporal-server` built from `docker/temporal-server`, the upstream entrypoint, the configuration template of the same tag with a separate frontend client-auth variable, the RDS CA bundle, the health probe, and the start script |
| admin-tools | `temporalio/temporal` `v1.33.0` and `temporalio/cli` `v1.11.0` | `temporal-sql-tool`, `tdbg`, the `temporal` CLI, the PostgreSQL schemas, the RDS CA bundle, and `docker/temporal-admin-tools.sh` |
| UI | `temporalio/ui-server` `v2.60.1`, which carries the built web assets | `ui-server`, its `docker.yaml` configuration, and the start script that writes the injected certificates to files |

The server and admin-tools images add the RDS global CA bundle at `/etc/ssl/rds-global-bundle.pem`. The build fetches the bundle from `RDS_CA_BUNDLE_URL` and fails unless its SHA-256 matches `RDS_CA_BUNDLE_SHA256`. Set both build arguments to use a regional or GovCloud bundle. RDS publishes a new bundle when it adds a CA, so a bundle bump updates the checksum in both Dockerfiles. The admin-tools image also carries `docker/temporal-admin-tools.sh` as its entrypoint, with `schema` as the default command and `namespace` as the other action.

`inv publish-temporal-images` builds the three images for `linux/arm64`, or `--arch amd64`, scans each with Amazon Inspector before the push as [image governance](../../../docs/image-governance.md) describes, and pushes the images that carry no HIGH or CRITICAL finding that `--exceptions` does not accept. Each tag is `<Temporal version>-<content hash>-<arch>`, where the hash covers the Dockerfile and every file it copies. An image whose tag is already in its repository is not rebuilt. The task prints each image reference with its digest, and exits 1 without printing them when it refuses an image.

The admin-tools task connects to Aurora with `SQL_TLS=true` and `SQL_TLS_CA_FILE=/etc/ssl/rds-global-bundle.pem`. `temporal-sql-tool` verifies the certificate against that bundle and the host name against `SQL_HOST`, so a connection to the cluster endpoint fails on any other CA.

## Outputs

| Output | Value |
|---|---|
| `endpoint` | `host:port` of the frontend NLB that clients dial. Empty until the images are set |
| `namespace` | The platform namespace, `platform` by default. Each tenant's runs use `tenant-<tenant>` |
| `server_task_role_arn` | Task role of the server, which the EKS access entry for TokenReview names. Null until the images are set |
| `server_security_group_id` | Security group of the server tasks, which the EKS API admits for TokenReview. Null until the images are set |
| `frontend_server_name` | Name clients verify the frontend certificate against, their `TEMPORAL_TLS_SERVER_NAME` |
| `internode_server_name` | Name on the internode certificate, which the server tasks verify each other against |
| `client_ca_secret_arn` | Secret clients inject as `TEMPORAL_TLS_CA`. Null when the frontend chains to a public root |
| `client_security_group_id` | Security group a workload attaches to reach the frontend. Null until the images are set |
| `server_service_arn` | Server ECS service, for `secret_restart_services`. Null until the images are set |
| `service_arns` | Server and UI ECS services, for the off-hours schedule. Empty until the images are set |
| `execution_role_arns` | Execution role of each task, keyed by `server`, `admin_tools`, and `ui` |
| `deploy` | Cluster, server service and count, task definitions, subnets, security groups, and UI service `inv temporal-deploy` reads. Null until the images are set |
| `ui` | Cluster, UI service, UI port, and UI certificate name that `inv temporal-ui` reads. Null without the UI |
| `server_repository_url`, `admin_tools_repository_url`, `ui_repository_url` | ECR repositories `inv publish-temporal-images` pushes to |
| `server_repository_name`, `admin_tools_repository_name` | Names of the server and admin-tools repositories |
| `frontend_certificate_source` | `acm` when the NLB presents `frontend_acm_certificate_arn`, otherwise `secrets` |
| `tls_ca_secret_arn`, `tls_internode_secret_arn`, `tls_frontend_secret_arn`, `tls_ui_secret_arn` | TLS secrets `inv temporal-certs put` writes. The frontend secret is null in ACM mode, and the UI secret is null without the UI |
| `frontend_acm_certificate_arn`, `internode_acm_certificate_arn` | ACM certificates the NLB presents or that track the internode expiry |
| `certificate_expiry_topic_arn` | SNS topic that receives the ACM expiry events. Null when no certificate is tracked |

## Tests

`tests/temporal_control_plane.tftest.hcl` and `tests/deployment.tftest.hcl` run the module against a mocked provider. They assert that no task definition holds a secret value or a writable root filesystem, that only the server reads the frontend key and only the UI reads the UI key, that the frontend admits the client group only, that the UI runs at a count of zero without a load balancer and admits the operator groups and networks on port 8080 only, that the frontend load balancer writes access logs, the ACM frontend listener, and the input checks. Run them with `inv terraform-test`, which CI also runs.
