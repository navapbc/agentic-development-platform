# Services and ports

The services the stack runs, their ports, and the cluster workloads.

`inv local-up` builds the images, runs the `db-migrate` task, applies the Temporal schemas and namespace, starts the services below, and waits up to ten minutes for every service to report healthy. It fails and names the service when one does not. Each long-running service declares a health check. The HTTP services answer `/health` or their own readiness endpoint, the Temporal workers and `repo-index-worker` refresh a heartbeat file that `python -m services.healthcheck heartbeat` checks for freshness, and `opa`, `otel-collector`, and `tempo` build from thin images that add a static loopback probe because their upstream images carry no shell or HTTP client. `temporal` builds the same way because its upstream image carries no Temporal CLI. Run `docker compose ps` to see each service's health. The four backing databases `agent_platform`, `temporal`, `temporal_visibility`, and `langfuse` are created in the one Postgres container.

Every service serves TLS with a certificate of the local CA and refuses a plain connection, and each host port below binds `127.0.0.1` alone. See [Transport encryption](../setup/local.md#transport-encryption).

| Service | Host port | Role |
| --- | --- | --- |
| `postgres` | 5432 | Platform, Temporal, and Langfuse databases |
| `temporal` | 7233 | Durable workflow engine |
| `temporal-ui` | 3001 | Workflow inspection UI |
| `workflow-worker` | none | Temporal worker for workflows |
| `repo-intelligence` | 8120 | Context packages built from indexed repos |
| `repo-index-worker` | none | Reindexes each repo when its commit moves |
| `langfuse-web` | 3000 | LLM tracing and prompt UI |
| `langfuse-web-tls` | 3000, through `langfuse-web` | TLS proxy that shares the network namespace of `langfuse-web` and serves its published port |
| `clickhouse-migrate` | none | Applies the Langfuse ClickHouse migrations with certificate verification and exits before `langfuse-web` and `langfuse-worker` start |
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

The workers and the coordination service check the schema revision at startup. While the database is behind the migrations their image carries, they wait and log `Run inv db-migrate` every 30 seconds. When the database holds a revision their image does not carry, as after a newer checkout migrated it, they exit.

The `registry` service runs under the `registry` profile. It is the local stand-in for ECR that the gate, checks, and scanner pods pull the gate engine, checks, semgrep, trivy, and osv-scanner images from, because buildah inside those pods pulls from a registry rather than from the Docker image store. `inv gate-engine-images` and `inv runtime-images` start it, push those images to it as `localhost:5001`, and write them as `host.docker.internal:5001` references with `GATE_REGISTRY_TLS_VERIFY=true`. It serves TLS with a certificate of the local CA, which the pods verify with the CA of their `litellm-ca` ConfigMap. `inv local-up` starts it before the cluster workloads, and its `registry-data` volume keeps the pushed images across restarts. `inv local-down`, `inv local-stop`, and `inv local-destroy` act on the `registry` and `verify` profiles as well, so they also stop the registry and Mailpit, and `inv local-destroy` removes the `registry-data` volume with the rest. `inv local-down` and `inv local-stop` also suspend the cluster's CronJobs, which the next `inv k8s-reload` or `inv k8s-deploy` resumes.

### The cluster workloads

LiteLLM and the inbound webhook run in the `agentic-dev-platform` namespace of the local cluster. Each tenant's activity worker and MCP gateway run in `tenant-<tenant>`, its review worker runs in `tenant-<tenant>-review`, and its sandbox, gate, checks, and scanner pods run in `tenant-<tenant>-sandbox`. No pod mounts a workstation directory. Each tenant's workspace is a hostPath PersistentVolume on the cluster node at `/var/lib/agentic-dev-platform/tenants/<tenant>`, which the tenant's worker mounts at `/tenants/<tenant>` and the tenant's review worker mounts there read-only. Every other input reaches the cluster at deploy time as an image, a ConfigMap, or a Secret, and repository data moves only when an `inv` task copies it through the Kubernetes API. The pods reach the Compose services on the ports Compose publishes, at `K8S_COMPOSE_ADDRESS`.

| Workload | Host port | Role |
| --- | --- | --- |
| `activity-worker` | none | Temporal worker for one tenant's activities, one per tenant in its `tenant-<tenant>` namespace. Creates the tenant's sandbox and gate pods and reaches each on its pod IP, a sandbox over TLS on 8443 through its claim's headless Service name |
| `opa` | none | Policy decisions, a sidecar of the activity worker bound to its loopback |
| `review-worker` | none | Temporal worker for one tenant's review activities, one per tenant in its `tenant-<tenant>-review` namespace, reading the tenant's execution checkouts from the tenant's workspace, which it mounts read-only at `/tenants/<tenant>`, and signing verdicts with the tenant's `REVIEW_SIGNING_KEY` |
| `litellm` | 4000 | Single gateway to Bedrock, published through a `LoadBalancer` Service |
| `inbound-webhook` | 8140 | Webhook front door. See [Inbound webhooks and CI](webhooks.md#inbound-webhooks-and-ci) |
| `coordination` | none | Claims, ordering, exactly-once, and orphan reaping for each tenant, in the `agentic-dev-platform` namespace over HTTPS on 8130. Only a tenant's activity worker and MCP gateway call it, with the projected service account token their pod mounts for the `coordination` audience, and it answers each for the tenant that token names |
| `mcp-gateway` | none | Read-only MCP tool gateway, one per tenant in its `tenant-<tenant>` namespace, which reads with the tenant's credentials and allowlists and only the tenant's executions. Its Service is a ClusterIP Service, so reach it with `kubectl -n tenant-<tenant> port-forward svc/mcp-gateway 8150:80`. Every `/mcp` request needs `Authorization: Bearer <MCP_GATEWAY_TOKEN>` with the tenant's token, and the health paths answer without it. See [deploy/kubernetes/README.md](../../deploy/kubernetes/README.md#mcp-gateway-authentication) |

`inv k8s-reload` builds the platform and OPA images with the build command `inv publish-platform-images` uses, loads them into the cluster as `K8S_IMAGE_LOAD` names, renders `deploy/kubernetes/local` with the settings, config files, and policies of this checkout, and rolls every deployment. It rebuilds the Compose platform services with the same build identifier, so the cluster and Compose workers register as one Worker Deployment version. The Compose workflow worker runs workflow code from that image. To run it from the working tree while developing, set `COMPOSE_DEV_MOUNTS=true` in `config/local/platform.env`, which applies [`compose.dev-mounts.yaml`](../../compose.dev-mounts.yaml). The worker imports the modules a workflow passes through once at start and reads workflow modules again on each task, so restart it with `docker compose restart workflow-worker` after an edit, and leave the mounts off while a test runs on the stack. Run it after changing code or config. `inv k8s-deploy` applies the manifests for the last build without rebuilding, `inv k8s-delete` removes the workloads and keeps the workspace volume unless given `--volumes`, and `inv local-down` scales the workloads to zero. After the rollout it removes the host tags of the platform, OPA, and LiteLLM images of every build other than the new build and the outgoing one. Under `K8S_IMAGE_LOAD=shared` or `kind` it also removes those builds' images from each cluster node, except an image a container uses. It then removes the dangling images and prunes the BuildKit cache least recently used first down to 20 GB, so a stack that reloads often does not fill the Docker disk. `inv local-up` does the same.

Each tenant's workspace holds the tenant's execution checkouts under `/tenants/<tenant>/workspaces`, the copies of its local-backend repositories under `/tenants/<tenant>/repositories`, its local-mode gate engines under `/tenants/<tenant>/gate-engines`, and the rebar ticket store. `inv repos-sync` sends each local-backend repository of the tenant `--tenant` names to the tenant's activity worker as a git bundle over `kubectl exec`. It leaves out the `agent/*` branches and every commit the copy already holds, and only fast-forwards, so it adds commits and never replaces a branch the agent wrote. It sends each local-mode gate engine as its working tree, uncommitted edits included. Run it after committing to a local-backend repository or editing a local engine. A GitHub repository is cloned and pushed over HTTPS from the pod.

The `inv` tasks that operate on the worker's state, such as `inv intake`, `inv repair`, `inv gate`, `inv restart`, `inv tenant-jobs`, `inv limit-grant`, `inv index-repo`, `inv rebar-changes`, and `inv import-rebar-tickets`, run in the activity worker pod through `kubectl exec`. `--local` still runs them on the host. Each takes `--tenant`, which addresses that tenant's activity worker, or with `--local` runs the host command for that tenant, and which may be omitted only when one local tenant exists. `inv logs --service NAME` follows a cluster deployment's logs as well as a Compose service's, and for `activity-worker`, `mcp-gateway`, and `review-worker` it follows the deployment of the tenant `--tenant` names.

Under the `jumphost` and `ssh-bastion` providers, LiteLLM runs a relay sidecar that forwards `bedrock-runtime.<region>.amazonaws.com:443` from the pod's loopback to the tunnel on the host, so TLS still verifies against the Bedrock certificate. Under `direct` no relay runs.

Every model call a tenant makes presents a LiteLLM key the tenant broker issues, never the master key. A call that belongs to a run, from the activity worker, the review worker, a sandbox, or a gate engine pod, presents the run's key, and a call that belongs to no run, such as the model path probe, the CI repair analysis, and the model alias lookup, presents the tenant's service key. The broker issues the run key under the tenant's LiteLLM team with `RUN_MODEL_BUDGET_USD` and an expiry of `RUN_MODEL_ACCESS_TTL_SECONDS`, and creates the team with `TENANT_MODEL_BUDGET_USD` over `TENANT_MODEL_BUDGET_DURATION`, `TENANT_MODEL_RPM_LIMIT`, and `TENANT_MODEL_TPM_LIMIT` when the team does not exist. Only the management plane applies changed limits to an existing team, and a zero value removes that limit from the team. The broker derives each key value from `MODEL_KEY_DERIVATION_SECRET` and the execution id or the tenant, so the value is never stored or written to Temporal history, and a stage of a resumed run renews the same key. A gate engine pod, the test triage engine among them, receives the run key as a file of its job and never in its environment. A tenant's intake, runs, and `inv limit-grant` read the period budget through the broker, which reads the team in LiteLLM. The workflow worker reads a run's limits, with the limit grants applied, and the spend, model requests, and tokens LiteLLM logged for the run key through the broker, and holds the run to the larger of that usage and the usage the run's activities report. The run asks the broker to delete its key when it ends, and the expiry removes a key whose run never ends. When LiteLLM refuses a call because the run or tenant budget is spent, the run stops with `run_model_budget_exceeded` or `tenant_model_budget_exceeded`, recorded as a `cap_breach` audit event. LiteLLM keeps the keys, teams, and spend in its own `litellm` Postgres database, which `inv local-up`, `inv k8s-reload`, and `inv k8s-deploy` create when it is missing and `inv db-reset` leaves in place.

Every model call names the tenant of its run with the tag `tenant:<tenant>`. The run key's metadata carries the tag, so LiteLLM adds it to every request a sandbox, CI repair, or gate engine pod makes with the key. Calls that the workers make add it themselves too, in the request metadata of `invoke_model`, in the `x-litellm-tags` header of the rebar review and repair calls, in the LiteLLM `extra_body` of the coding conversation, and in `ANTHROPIC_CUSTOM_HEADERS` for a gate engine. A tenant's activity worker and review worker read the tenant from `TENANT`. The review worker polls only `agent-platform-review-<tenant>`, the review queue of its tenant, runs each review activity under the config bundle its run recorded, and refuses without retry a review activity whose run's execution record names another tenant. LiteLLM records the tag in its spend logs next to the tenant's team and passes it to Langfuse as a trace tag. The tenant also rides as trace metadata and as the `tenant` attribute of each span, which attributes the native Bedrock review generations that bypass LiteLLM. `inv cost-rollup` and `inv reconcile-usage` take `--tenant` to keep one tenant's executions, and without `--execution-id` they report every execution grouped by tenant.

The network policies of each tenant's sandbox namespace admit sandbox egress only to DNS and LiteLLM, and gate pod egress to DNS, LiteLLM, and addresses outside the cluster. The Docker Desktop cluster enforces them through the network policy controller built into its kindnet CNI, which `inv smoke-test` confirms from a probe pod. That controller fails open, so a pod's traffic passes for the first two seconds or so after the pod starts, until its address reaches the controller, and passes whenever the controller itself is down. The activity worker sends a sandbox its first command only after the pod reports ready and the checkout is copied in.

Migrations only touch the platform's own `agent_platform` schema. The `temporal-admin-tools` task applies the Temporal schemas, and Langfuse manages its own. Langfuse v4 runs as `langfuse-web` and `langfuse-worker` backed by ClickHouse, Valkey, and the shared MinIO object store, reusing the `langfuse` Postgres database.

### Temporal server

`compose.yaml` runs Temporal server 1.33.0 and Temporal UI 2.60.1, built from source on Amazon Linux 2023 by `docker/temporal.Dockerfile`, `docker/temporal-admin-tools.Dockerfile`, and `docker/temporal-ui.Dockerfile` as the [temporal-control-plane README](../../infra/terraform/temporal-control-plane/README.md#images) describes. The server reads its dynamic configuration from `config/platform/temporal-dynamicconfig.yaml`. The `temporal-admin-tools` task applies the schemas to the `temporal` and `temporal_visibility` databases and registers the `default` namespace with a 24-hour retention. `inv local-up` runs the schema step before the server starts and the namespace step before the workers start, and both steps leave a current database unchanged.

Temporal upgrades only between consecutive minor releases, each from the highest patch of the current minor, and each server must run before the next schema change. A stack started before v0.3.0 runs server 1.29.7, and a stack that ran server 1.32.3 holds the 1.14 Visibility schema, older than the 1.15 that server 1.33.0 requires. `inv local-up` refuses either database until it is upgraded. Upgrade it once, then start the stack.

```
inv temporal-upgrade && inv local-up
```

`inv temporal-upgrade` starts Postgres, reads the schema versions, and backs up both databases with `pg_dump` to `~/temporal-backup/<UTC time>`, or to `--backup-dir`. It then applies the 1.30.8 schema and starts server 1.30.8, does the same for 1.31.4 and 1.32.3, and finishes on 1.33.0, waiting for each server to report healthy before the next step. The 1.30.8, 1.31.4, and 1.32.3 steps run the upstream server and admin-tools images through a Compose override file, and the last step builds the images from source. Servers 1.31.4 and 1.32.3 share the default schema 1.19 and the Visibility schema 1.14, so a database at those versions runs the 1.32.3 step before 1.33.0. The 1.33.0 step runs `temporal-sql-tool update-schema` from the admin-tools image built at that release, which leaves the `temporal` database at 1.19 and moves `temporal_visibility` to 1.15, adding the `TemporalPriorityKey` and `TemporalFairnessKey` search attribute columns and their indexes, before server 1.33.0 starts. Executions in flight continue on the upgraded server. The schema change is one-way, so changing the image tags back does not restore a 1.29.7 server.

Restoring means checking out the previous version, recreating both databases from the backup, and starting the stack. `pg_restore --clean` leaves behind the tables a newer schema added, so the command drops and recreates each database first. Run it from the previous checkout with `BACKUP` set to the backup directory.

```
docker compose stop temporal temporal-ui workflow-worker activity-worker review-worker && for db in temporal temporal_visibility; do docker compose exec -T postgres sh -c "dropdb -U \"\$POSTGRES_USER\" --force $db && createdb -U \"\$POSTGRES_USER\" $db && pg_restore -U \"\$POSTGRES_USER\" -d $db" < "$BACKUP/$db.dump"; done && docker compose up -d
```

### Langfuse backing services

`compose.yaml` pins Langfuse 4.59.0, ClickHouse 26.9.19.9, and Valkey 9.1.2 by digest. The three versions move together. ClickHouse supports a stable release line for about three months, so each ClickHouse bump needs a Langfuse release that writes to it. Langfuse 4.15.0 fails every trace insert on ClickHouse 26.8 and 26.9, and Langfuse 4.59.0 is verified against 26.9. Valkey 9.1 is the ElastiCache engine the AWS data tier runs.

The cache service keeps the name `redis` and the volume `langfuse-redis-data`, so Langfuse's `REDIS_HOST` and the queued jobs carry over. Valkey runs with the default user disabled and one RBAC user, `REDIS_USERNAME`, which defaults to `langfuse`, with the password in `REDIS_AUTH` and the access string `on ~* +@all` that Langfuse requires. `maxmemory-policy noeviction` keeps queued jobs from being evicted. The local cache serves TLS alone with a certificate of the local CA, as ElastiCache requires TLS in AWS, and Langfuse sets `REDIS_TLS_ENABLED=true` in both. The RBAC user, the access string, and the eviction policy are the same in both.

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
