# Tenant config

Each tenant of a deployment owns the config files that describe its work and its credentials. Its people upload them as a bundle, the management plane validates and activates it, and the workers load the bundle at run time without a deploy. This document lists the files a tenant owns, which files are the platform's and which a tenant may replace or extend, what a bundle must contain, the default each file and key takes when it is absent, and how a run pins one version of the bundle. [tenants](../infra/terraform/examples/private-bedrock/README.md#tenants) in the `private-bedrock` README covers the AWS resources each tenant receives.

## Where a bundle comes from

`TENANT` names the tenant a process serves. Every process serves at least one tenant, and an activity worker refuses to start without `TENANT`, everywhere, because there is no default tenant. Locally, the tenants are the folders of `config/local/tenants/` with their settings files, and `inv k8s-reload` gives each tenant's pods their `TENANT` and every pod the list as `TENANTS`. In AWS the deploy sets `TENANT` on each tenant's worker from the tenant registry, and the platform services read the registry at runtime.

Each tenant's activity worker polls its own task queue, `<TEMPORAL_TASK_QUEUE>-<tenant>`, and the workflow worker polls the base queue and the queue of every tenant in `TENANTS`. A run starts on the queue of the tenant whose worker started it, so its activities run in that tenant's worker. When a tenant's worker starts, it installs its intake schedule, `<source>-intake-<tenant>`, and its reap schedule, `<REAP_SCHEDULE_ID>-<tenant>`, on its queue, and removes the untenanted schedules of the same name. When the ticket source cannot authenticate with the worker's credentials, for example a Jira `token_ref` without a value or a Jira Cloud site that refuses the account email and token, the intake schedule installs paused with the reason as its note, and the next worker start after the gap is fixed installs it running. In AWS, `inv eks-deploy --command "restart tenant-workers"` restarts every tenant worker after a secret is set. Each execution row records its tenant, and a worker counts, admits, and reconciles only its tenant's executions. The reap schedule reaps orphaned branches and pull requests only in the tenant's repositories. It also deletes each pod in the tenant's sandbox namespace whose `agentic-dev-platform/execution-id` label names an execution that has no record or has finished, and records a `SANDBOX_POD_REAPING` audit event for each such pod before it deletes the pod. It leaves a pod without that label, such as a gate pod, and a pod whose execution belongs to another tenant. A pod that fails to reap does not stop the pass, and the reap activity fails at the end of the pass so that Temporal retries it. Every sandbox pod also carries `activeDeadlineSeconds`, the sum of the 600-second ready wait, `OPENHANDS_MAX_WALL_CLOCK_SECONDS`, the 900-second patch extraction timeout, and a 900-second buffer for the copy-in and the overrun of the wall-clock cap, so the kubelet stops the containers of a pod that outlives its run whether or not a reap runs.

| Setting | Source of the bundle |
|---|---|
| `TENANT_CONFIG_BUCKET` set | The objects under `tenants/<TENANT>/` in that bucket, which the [tenant-config-store](../infra/terraform/tenant-config-store) module creates and the tenant-admin management plane writes when it activates an uploaded bundle |
| `TENANT_CONFIG_BUCKET` empty | The directory `tenants/<TENANT>/` of the platform config directory, `config/local/tenants/<TENANT>/` in a checkout |

A bundle is flat. It holds files named `<name>.yaml` at the top of its directory or prefix. A tenant worker whose bucket prefix holds no published bundle refuses to start and names the prefix.

## Platform and tenant files

The platform's config sits in `config/local/` in a checkout, and in the directory `PLATFORM_ENV_CONFIG_DIR` names in a deployed task, which the platform image fills from the files the operator writes into `container_config_dir`. Each tenant's config sits in its bundle, `config/local/tenants/<tenant>/` locally and `tenants/<tenant>/` of the tenant config bucket in AWS. No tenant is a home tenant, so no tenant reads another tenant's files or a platform copy of a tenant-only file. Each file belongs to one of the classes below.

| Class | Files | Where a process reads it |
|---|---|---|
| Tenant only | `repositories.yaml`, `checks.yaml`, `gate_engine.yaml`, `github.yaml`, `jira.yaml`, `profiles.yaml`, `escalation.yaml`, `tickets.yaml` without its `isolation` section, the tenant `image_exceptions.yaml`, `image_policy_tenant.yaml`, and the authoring key | The tenant's bundle alone, and the authoring key from the tenant's settings. A copy in the platform directory is refused by `inv k8s-reload`, `inv config-check`, and `inv tenant-config-validate`, which name the tenant's folder as its location, and in AWS by the Terraform plan over `container_config_dir` |
| Platform, replaceable by the tenant | `gates.yaml`, `integrations.yaml` | The tenant's bundle when it holds the file, and the platform directory otherwise. A tenant copy replaces the whole platform file, so a tenant `gates.yaml` that disables a core gate runs without it, and a tenant without one runs the platform's |
| Platform, extended by the tenant | `registries.yaml` | The platform file, with the tenant's entries merged over it by key, as [Registries](#registries) describes |
| Platform only | `image_policy.yaml`, `review-trust-root.yaml`, `slack-shared-app.yaml`, `rebar-store-aws-config`, `tickets_isolation.yaml`, the platform `image_exceptions.yaml`, and the tracked files under `config/platform/` | The platform directory alone. A bundle that holds one is refused |

`tickets_isolation.yaml` names the evidence and audit buckets and writer roles that no tenant's rebar ticket store may reuse. Validation compares each tenant's `tickets.yaml` with it and refuses a `tickets.yaml` that sets `isolation`. In AWS the operator writes `tickets_isolation.yaml` into `container_config_dir` beside the other platform files.

`platform-escalation.yaml` names the platform administrators. On a host it sits in `config/platform/`, and a copy in `config/local/` takes precedence. `inv k8s-reload` projects it into `/app/config/local` of the activity and review workers, the inbound webhook, the Slack posting service, and the `deployment-validate` CronJob. In AWS the operator writes it into `container_config_dir`, Terraform carries it in `environment_config` to the `platform-config` ConfigMap, and each pod reads it from `PLATFORM_ENV_CONFIG_DIR`. A change to it changes the `agentic-dev-platform/config-hash` annotation, so the next apply rolls the pods that read it.

The files a bundle may hold are listed below.

| File | What it holds |
|---|---|
| `repositories.yaml` | The tenant's repositories, their backend, default branch, and indexing |
| `checks.yaml` | Each repository's checks image, command, and fix command |
| `gates.yaml` | The gate bundle and the per-gate overrides a run evaluates, replacing the platform's |
| `integrations.yaml` | The delivery mode of each inbound integration, replacing the platform's |
| `gate_engine.yaml` | The external gate engines and their source or image |
| `registries.yaml` | The tenant's mirror and package entries on the platform's hosts |
| `github.yaml` | The GitHub hosts, the default owner, and the `token_ref` of each credential |
| `jira.yaml` | The Jira sites, projects, boards, flows, and the `token_ref` of each credential |
| `tickets.yaml` | The rebar ticket store, its status flow, its poll identity, and its S3 store |
| `escalation.yaml` | The tenant's alert channels and Slack settings |
| `profiles.yaml` | The tenant's own runtime profiles, beside the catalog's |
| `image_exceptions.yaml` | The scan findings the tenant accepts in its own images |
| `image_policy_tenant.yaml` | The image trust dimensions the tenant tightens, and the publisher of the tenant's own images, as [Image presets](images/presets.md#tightening-for-a-tenant) describes |

Because a replaceable or extended file that the bundle lacks is read from the platform directory, one platform file can serve every tenant, such as the aws-mode `registries.yaml` that Terraform generates. The required-content rules below apply to the effective config, the bundle together with those platform files.

Locally, the platform templates are the `.example` files of `config/local/`, and the tenant templates are the folder `config/local/tenants/tenant.example/` and the settings file `config/local/tenants/tenant.example.env`. `cp -R config/local/tenants/tenant.example config/local/tenants/<tenant>` and `cp config/local/tenants/tenant.example.env config/local/tenants/<tenant>.env` create a tenant. A tenant template whose name ends in `.example` is optional, and the tenant uses it by removing the suffix.

### Registries

`registries.yaml` splits by key between the platform file and the tenant's file.

- `mode` and `credential` are platform only, because they are bound to the ECR caches, the worker IAM, DNS Firewall, and the registry identity the tenant broker holds. A tenant file that sets either is refused.
- A tenant's `mirrors` and `packages` entries merge over the platform's entries by key, and only on a host the platform file names. A tenant entry on another host is refused with the host named.
- In `external` mode the platform file names the registry's read-only bot user in `credential.username`, and holds no other `credential` key. A platform file without it is refused at validation.
- The tenant broker alone holds the bot user's token, as `REGISTRY_BOT_TOKEN` of `config/local/platform.env` locally and from the `registry_token` secret in AWS. For each gate, checks, and scanner pod of a run, the activity worker asks the broker's `/v1/registry-tokens` route for a token for the run's execution. The broker refuses an execution of another tenant, and mints a token of the bot user through the Artifactory access token API of the mirror host, with the scope `applied-permissions/user`, a lifetime of `REGISTRY_ACCESS_TTL_SECONDS`, 900 seconds by default, and a description naming the tenant and the execution. No tenant holds a registry token, and `REGISTRY_TOKEN` is refused in every settings file.
- In `external` mode `inv k8s-reload` refuses a `config/local/platform.env` without `REGISTRY_BOT_TOKEN`, and `inv tenant-verify-aws` skips the registry check, because the pods hold no standing credential to probe.

### Onboarding a tenant in AWS

In AWS the tenant registry is the tenant list, and no Terraform configuration or platform file names a tenant. An administrator onboards a tenant with `/adp-tenant onboard` in the administrators' Slack channel or `inv tenant-onboard`, and the tenant-admin management plane records the tenant and creates its IAM roles, KMS key, secrets, webhook signing secrets, upload role, and isolation resources. The tenant's people then upload their secrets and their first bundle under the upload role before the tenant's worker first starts, because a worker whose prefix holds no published bundle refuses to start and names the prefix. [Onboarding a tenant](../infra/terraform/examples/private-bedrock/README.md#onboarding-a-tenant) lists each step.

## Validation

A worker validates a bundle before it activates it, and `inv tenant-config-validate` runs the same validation on a directory. A bundle is refused when any of the following holds.

- It holds a file that is neither a tenant-only file nor a file the tenant may replace or extend.
- A file's `config_version` is older than the release expects.
- A file fails the loader the platform uses for it, for example an unknown gate, a malformed mirror, or a repository on the local backend without a path.
- `repositories.yaml` is absent from the effective config, or names no repository.
- `gates.yaml` is absent from the effective config.
- `gates.yaml` sets the `government` profile and `escalation.yaml` is absent.
- `escalation.yaml` is absent and the bundle it replaces holds one, since without the file the tenant's alerts go to every channel. A worker compares against its active bundle, and a worker that starts compares against the tenant's last activated bundle, which the `tenant_bundle_activations` table records. `inv tenant-config-validate` and `inv tenant-config-publish` compare against the bundle published to the bucket when a bucket and AWS credentials are present. A tenant that wants fewer channels lists them in `escalation.yaml`.
- `TICKET_BACKEND=rebar` and `tickets.yaml` is absent.
- `TICKET_BACKEND=jira` and `jira.yaml` is absent.
- A repository uses the `github` backend and `github.yaml` is absent.
- A repository names a runtime profile that neither the catalog nor `profiles.yaml` defines, a profile reuses a catalog name, a profile's catalog image is not published, or a profile's checks or gates do not parse or enable a gate that does not register.
- An image the effective config names, a profile's sandbox or checks image, a checks image, or a gate engine image, lacks an `@sha256:` digest where the effective image policy requires digests, or comes from a repository the platform's `image_policy.yaml` does not admit for the tenant. `image_policy.yaml` and the platform `image_exceptions.yaml` are platform files. See [image governance](image-governance.md) and [Image presets](images/presets.md).
- Where the effective image policy requires provenance, a catalog image lacks a provenance statement from the deployment's catalog publisher, as [Build provenance](images/provenance.md) describes. A registry fault during that check leaves the bundle unrecorded, and the worker retries it on the next refresh.
- A profile's sandbox image that is not a catalog image fails the sandbox preflight, or the preflight cannot run because the host has no Docker daemon or cannot pull the image. `inv config-check`, `inv k8s-reload`, `inv tenant-config-validate`, and `inv tenant-config-publish` run this check on the host, and a worker does not, as [Custom sandbox images](images/custom-images.md#the-preflight) describes.
- The bundle names a value another tenant claims, as [Claims](#claims) describes. `inv tenant-config-validate` checks every local tenant directory, and lists the bucket's claims when a bucket and AWS credentials are present.

The workers check the source every `TENANT_CONFIG_REFRESH_SECONDS`, 60 by default. A new bundle that passes validation becomes active for the runs that start after it. A new bundle that fails stays refused until its content changes. The last valid bundle stays active, and the workers alert over the Slack webhook and the alert email with every reason. A worker whose first bundle fails validation refuses to start.

When an activity worker activates the latest bundle of its source and that bundle's `escalation.yaml` differs from the tenant's last activated bundle in `channels` or in the `slack` fields `channel`, `organization_id`, `app`, `api_base_url`, `content`, `allowlist`, or `workspace_url`, it writes an `ESCALATION_CONFIG_CHANGED` audit event with the old and new values and both bundle IDs. It also sends a `Tenant alert destinations changed` alert to the platform administrators and to the Slack channel of the replaced bundle. Adding or removing the file counts as a change. The side-effect ledger keys each alert on the two bundle IDs and the time the replaced bundle was recorded, so the tenant's activity workers together send it once for each change, and a change made again after a revert is reported again. An alert that reaches none of its configured destinations, for example while the Slack posting service restarts, is sent again on the next refresh, and the activation is recorded once both alerts are sent. An activity worker that keeps an older bundle because the latest failed validation reports nothing, and one that cannot report the change keeps the earlier activation recorded and reports it on its next refresh. The review worker reports no change and reads the recorded activation only for the `escalation.yaml` refusal.

## Defaults

A file the effective config lacks, and a key a file omits, take the defaults below.

### repositories.yaml

Required. `defaults.backend` is `github`, `defaults.default_branch` is `main`, `defaults.index` is `false`, and `defaults.profile` is unset. Each repository inherits the defaults and may override them. A repository on the `local` backend needs a `path`. A repository without a `profile` runs in the platform's sandbox image with its `checks.yaml` entry and `gates.yaml` alone.

### checks.yaml

Optional. Absent, no repository has checks of its own, and a repository whose runtime profile has checks runs those. A repository on the `github` backend without an entry is held at intake, because the GitHub backend requires checks. A repository on the `local` backend without an entry skips the checks gate. An entry's `working_dir` is `/workspace`, its `timeout_minutes` is 15, and it has no `fix_command` unless it sets one. `lock_command` names the command that regenerates the lockfiles from the manifests with package scripts disabled, `lock_manifests` the manifests it reads, and `lockfiles` the files it writes. An entry that names no `lock_command` takes its profile's, as the [dependency step](runtime-profiles.md#the-dependency-step) describes.

### gates.yaml

Required. `profile` selects a shipped bundle, `private` or `government`. Both run `code-review`, `security-review`, `acceptance`, `semgrep`, and `trivy` as required gates, except that `private` runs `semgrep` advisory. `fail_fast` is off for the review and scanner stages. An entry under `gates` overrides one gate by name and leaves the rest of the bundle as it is.

### gate_engine.yaml

Optional. Absent, only the catalog engines `security-policy` and `test-policy` register, where `GATE_ENGINE_IMAGES` names their images, and a tenant entry may not reuse their names. An entry's `enabled` is `false`, `mode` is `local`, `output_format` is `review-json`, `tool` is `claude`, `on_unavailable` is `abort`, and `max_output_tokens` is 8192. An enabled entry must set `review_entrypoint`, and `classifier_entrypoint` is empty, which runs no classifier. An `image`-mode entry without an `image` runs the image `GATE_ENGINE_IMAGES` names for it. [gate-engine.md](gate-engine.md) describes every field.

### registries.yaml

Optional for a tenant. Absent from the platform directory, the gate, checks, and scanner pods pull images as written and install packages from their public indexes, which works on a workstation and fails in AWS, where DNS Firewall resolves no public registry. A tenant without its own file runs the platform's mirrors and packages. [Registries](#registries) describes the split, and [gate-engine.md](gate-engine.md#registries) the `aws` and `external` modes.

### github.yaml

Required when a repository uses the `github` backend. `default.host` names one of `hosts`, and `default.token_ref` names the variable holding the token, `GITHUB_TOKEN` in the template. A repository in `repositories.yaml` may override the host, owner, or `token_ref`.

`image_publishing` is optional and opts project repositories in to pushing and signing the tenant's images from their own CI. `repositories` names repositories of `repositories.yaml` with backend `github`, and `refs` names the `refs/heads/<branch>` or `refs/tags/<tag>` patterns whose `agentic-image-publish.yml` workflow runs may publish. A section that names repositories and no refs is refused. Each repository must be on github.com and use the tenant's `GITHUB_TOKEN`, because AWS reads the `repository_id` and `job_workflow_ref` claims only from GitHub's own token issuer and the platform verifies the repository with that token.

```yaml
image_publishing:
  refs: [refs/heads/main]
  repositories: [agentic-demo-service]
```

When the bundle activates, the management plane resolves each repository to its numeric ID with the tenant's `GITHUB_TOKEN`, confirms the token may push to it, claims the ID as a `github-repository` claim, and binds it to the tenant's CI role `<cluster>-tenant-<tenant>-ci`, whose trust admits that repository ID and the publish workflow at an allowed ref. A repository the token cannot push to, or that another tenant claims, is refused, and the upload result names each repository with the role it publishes through or why it is refused. A repository the bundle drops leaves the trust and its claim is released. The first 50 repositories bind without approval. Each later one waits for a platform administrator, who approves or denies it from the alert in the administrators' Slack channel, or with `inv ci-binding --tenant <tenant> --repository-id <id> --approve|--deny`, and an approved repository binds to an overflow role `<cluster>-tenant-<tenant>-ci-<n>`. A CI role pushes only under the tenant's image prefix and signs only with the tenant's own Signer profile. `inv tenant-config-claims report` lists no `github-repository` claim as a finding, because a bundle names a repository by name and the management plane holds its ID.

### jira.yaml

Required with `TICKET_BACKEND=jira`. `allowlist` names the projects intake reads. `default` is the identity of any allowlisted project without a `projects` entry. `intake_label` unset admits every issue in a project that is not Done. `dependency_link_type` unset turns off dependency recording for the project. `acceptance_field` empty reads no acceptance criteria field.

### tickets.yaml

Required with `TICKET_BACKEND=rebar`. `backend` names the store's `repo_root`, `project`, `default_repo`, and `status_flow`. `store`, `roles`, and `provenance` are optional together, and `isolation` is refused, because the platform's `tickets_isolation.yaml` holds it. Without `store`, the ticket store stays local to `repo_root` and syncs to no bucket. In AWS a bundle whose `tickets.yaml` has a `store` section activates with `store.bucket`, `store.prefix`, the two profiles, and `roles` set to the tenant's folder `tenants/<tenant>/tickets` of the platform ticket bucket and the reader and writer roles its registry record names, whatever the upload names there. `write_back.allowed_scopes` defaults to every write scope, `status`, `comment`, `approval`, and `link`.

### escalation.yaml

Optional until a bundle holds it, after which every later bundle of the tenant must hold it, and required when `gates.yaml` sets the `government` profile. Absent, an alert reaches every channel whose settings are present, the Jira comment, the email, and Slack through `SLACK_WEBHOOK_URL`. `channels` selects the channels, and a `slack` block names the tenant's Slack app, its transport, its channel, its allowlist, and its content level. Validation refuses a `slack.profile` other than the `gates.yaml` profile, and a `government` tenant whose Slack host is outside `approved_hosts` or whose content is `full`. [slack-escalation.md](slack-escalation.md) describes every field.

### profiles.yaml

Optional. Absent, the tenant uses the catalog profiles alone. A profile's `sandbox_image` empty runs the platform's sandbox image, `checks` absent leaves a repository without a `checks.yaml` entry with no checks, and `gates` absent applies no override. [runtime-profiles.md](runtime-profiles.md) describes the catalog and every field.

## Pinning a run

A run's first activity, `record_manifest`, records the tenant and the identity of the active bundle in the run's determinism manifest. The identity is the version of each file, the S3 version ID from the bucket or a content hash from a directory. Every later activity of the run reads that identity's copy, which the worker keeps in a local store under `<TENANT_CONFIG_STORE_ROOT>/<tenant>/`, or `$TMPDIR/tenant-config/<tenant>/` when that setting is empty, holding the 20 most recent bundles, and fetches again from the bucket's version history when it has been pruned. A bundle published while a run is in flight therefore changes nothing the run reads. An activity that runs before the manifest, such as intake, reads the bundle active when it starts. An activity of a run whose manifest names another tenant fails without a retry.

A directory source keeps no history. A run pinned to a directory bundle that has since changed reads its copy from the worker's store, and fails when the copy has been pruned or the store was lost. The local cluster sets `TENANT_CONFIG_STORE_ROOT` on each tenant's activity worker to `/tenants/<tenant>/.tenant-config` in the tenant's workspace, so the copies outlive a worker restart. The tenant's MCP gateway and review worker keep their stores under `$TMPDIR`, which a restart empties. The AWS renders leave the setting empty, because a worker fetches a pruned copy again from the bucket's version history. The activities that offer, adopt, and admit a Redo read the active bundle, so a gate park whose pinned copy is gone still offers Redo, which moves the run onto the active bundle, and an Approve on that park is refused with Redo offered. The activities that record the run's audit events and state, send and settle its alerts and decision posts, and delete its model key read the active bundle when the pinned copy is gone, so the run still records its decisions and failure. Every other activity of such a run fails.

## Uploading

```bash
inv tenant-config-validate --tenant adp --bundle-dir path/to/bundle --platform-dir <platform files>
inv tenant-config-upload --tenant adp --bundle-dir path/to/bundle --secrets path/to/adp.secrets.env --bucket <config bucket> --kms-key-arn <tenant key ARN> --role-arn <upload role ARN>
```

In AWS a tenant's people upload the bundle, and optionally a secrets file, under the tenant's upload role. The tenant-admin management plane creates the role `<cluster>-tenant-<tenant>-upload` at onboarding, tagged `tenant-role=upload`, under the tenant permissions boundary. Its trust policy admits only the IAM roles and users the onboarding names, narrowed to the onboarding's source identities when it names any, and onboarding refuses a wildcard, an account root, an IAM Identity Center role, a user of another account, and a role of another account without source identities. A principal of another account must therefore set one of the source identities, each of which names a person who uploads. The role writes only under `tenants/<tenant>/uploads/` of the config bucket with the tenant's key, pushes the tenant's images, signs with the tenant's Signer profile, and reads nothing.

`inv tenant-config-upload` assumes the upload role from the caller's AWS session with the source identity `--source-identity` names, by default the caller's IAM user name or role session name, so CloudTrail records the person behind every upload. It writes `bundle.json`, which maps each `<name>.yaml` file of the bundle to its text, and the `--secrets` file as `secrets.env`, each tagged `tenant-upload=1` and encrypted with the tenant's key. The command refuses a secrets file that sets any key the management plane does not import, names the refused keys, and uploads nothing. `--kms-key-arn` and `--role-arn` default to `TENANT_UPLOAD_KMS_KEY_ARN` and `TENANT_UPLOAD_ROLE_ARN` of the tenant's settings file. Without a bucket the command uploads nothing, because the local stack reads the bundle from `config/local/tenants/<tenant>/` and the secrets from `config/local/tenants/<tenant>.env`.

Each upload's Object Created event reaches the management plane through EventBridge and the SQS queue `TENANT_UPLOAD_QUEUE_URL` names, and the management plane starts one upload workflow per uploaded object version. It validates a bundle with the checks a worker runs and the claims of the other tenants, and only then publishes it under `tenants/<tenant>/` as the active bundle, so a bundle that fails validation leaves the active bundle unchanged. It writes each secret of a secrets file that the tenant owns to the tenant's Secrets Manager path, and refuses any other key by name, a platform setting among them, and any key without a value. It then deletes the uploaded version and posts the result, which names keys and never values, to the tenant's channel. The workers validate the bundle again before they activate it. An upload the management plane never processes expires after a day.

With `--platform-dir`, validation reads the platform settings from that directory's `platform.env` and the tenant's settings from its `tenants/<tenant>.env`, and never from the checkout's `config/local/platform.env`, so a workstation's own image references and ticket backend do not shape the validation of a deployed bundle. `inv tenant-config-env --platform-dir <dir>` writes both files, the environment and image settings the deployment gives its workers from the composition root's `eks` output and each tenant's `settings` from its record in the tenant registry, and holds no secret. Run it after each apply that changes the images and after each change of a tenant's settings, then validate with the same `--platform-dir` before an upload.

A `secrets.env` file sets these keys, and onboarding creates each secret empty under `<name_prefix>/tenants/<tenant>/` with the tenant's key.

| Key | Secret | Read by |
|---|---|---|
| `GITHUB_TOKEN` | `github-token` | The tenant's activity worker |
| `JIRA_API_TOKEN` | `jira-api-token` | The tenant's activity worker |
| `JIRA_PAT` | `jira-pat` | The tenant's activity worker |
| `AUTHORSHIP_SIGNING_KEY` | `authorship-signing-key` | The tenant's activity worker |
| `SLACK_WEBHOOK_URL` | `slack-webhook-url` | The tenant's activity worker |
| `SLACK_BOT_TOKEN` | `slack-bot-token` | The tenant's activity worker |
| `SLACK_APP_TOKEN` | `slack-app-token` | The tenant's activity worker |
| `GITHUB_WEBHOOK_SECRET` | `github-webhook-secret` | The inbound webhook, which verifies the tenant's GitHub deliveries with it |
| `JIRA_WEBHOOK_SECRET` | `jira-webhook-secret` | The inbound webhook, which verifies the tenant's Jira deliveries with it |

The EKS deploy mounts a webhook signing secret in the inbound webhook as `GITHUB_WEBHOOK_SECRET_<TENANT>` or `JIRA_WEBHOOK_SECRET_<TENANT>` once it holds a value, and leaves out one that is still empty. Run `inv eks-deploy` after the first upload of either key.

The management plane writes each active bundle file encrypted with the tenant's own key, which the tenant registry records, and the config bucket refuses a file under `tenants/` that names no key, a key of another account, or the bucket's own key. Only the tenant's roles and the platform services that read every tenant's bundle decrypt it.

`inv tenant-config-publish` validates a bundle and writes it under `tenants/<tenant>/` directly, as the management plane does on activation, so only a principal in the bucket's `admin_principals` can run it. In AWS it needs `--kms-key-arn`, the tenant's key, which encrypts every file.

## Claims

Some values may belong to only one tenant. Each is a claim, which the publish of the tenant's bundle records in the config bucket.

| Kind | Value | Contends with |
|---|---|---|
| `slack-channel` | The channel of a tenant on the shared Slack app | Every claim on that channel ID, of either Slack channel kind |
| `slack-own-channel` | The channel of a tenant on its own Slack app | `slack-channel` claims on that ID. Two tenants on their own apps may share a channel |
| `slack-app` | The app ID of a tenant's own Slack app | Every claim on that app ID |
| `jira-project` | `https://<site host>/<project key>/<intake label>`, for a tenant on the Jira backend | Every claim on that value, so two tenants share a project only under different intake labels |

A claim is the empty object `claims/<kind>/<digest>/<tenant>`, where the digest is SHA-256 over the kind and the value, and the publish keeps an index of each tenant's claims at `claims/_owners/<tenant>.json`. The publish writes the index with the new claims, creates each new marker with `If-None-Match`, and lists the value's digest prefix. The marker with the earliest `LastModified` holds the value. A publish whose marker is not the earliest deletes it and refuses the bundle, naming the kind, the value, and the holder. The holder's publish succeeds and warns that the other tenant also claims the value. Markers with the same `LastModified` refuse both. A failed publish leaves extra claims and never fewer.

The bucket policy lets only the administrators, the management plane among them, write and delete markers, and admits any other principal's claim listing only of one digest prefix ending in `/`. A principal therefore learns which tenant holds a value only when it already knows the value. At runtime, the inbound webhook and the Slack posting service serve the tenant holding the earliest marker on a channel, so a marker written outside the publish does not take a channel from its holder.

Locally, `inv k8s-reload` and `inv tenant-config-validate` refuse a value that two tenant directories name before anything deploys.

### Retained channels

A publish that drops a `slack-channel` claim keeps the marker and records the channel in the tenant's index under `retained`, with a release time of the publish time plus the `token_ttl_hours` of the `escalation.yaml` it replaces, 72 when that file sets none, plus twice `TENANT_CONFIG_REFRESH_SECONDS`. Until that time, every other tenant's publish of the channel is refused, and a click on a button in it is decided by the tenant that left it. A later publish that names the channel again returns it to a current claim with its first marker and precedence. The tenant's first publish after the release time deletes the marker and the index entry, and so does `inv tenant-config-claims sweep`, which an admin runs for a tenant that does not publish again. Other claim kinds are released at once.

`inv tenant-config-claims report` lists a retained channel inside its window with its release time and no finding, and reports one past its release time as a finding that names `sweep`. `inv tenant-config-claims sweep` releases every retained channel past its release time, whichever tenant retains it. `inv tenant-config-claims release` removes one retained channel and its index entry before its release time.

### Validation in CI

A tenant's CI runs `inv tenant-config-validate --platform-dir <platform files>` without a bucket, which checks the bundle against the platform files and prints that it skipped the claims probe and the claims-protocol check. The management plane checks the bundle against the claims of the other tenants when it activates the upload, and posts a refusal that names the holder of a contested value to the tenant's channel.

### Backfill and enforcement

Bundles published by a release before claims hold no markers, and a value with no marker belongs to no tenant. A tenant on its own app whose channel has no marker therefore loses that channel at runtime to a tenant on the shared app that publishes the same channel ID, because the shared tenant's marker is then the earliest. Run the backfill once, after the first deploy of this release and before any tenant publishes `app: shared`, so every published value is claimed by the tenant that already named it.

With `tenant_config_enforce_claims_protocol` set in the private-bedrock example, the bucket refuses a bundle upload that lacks the `claims-protocol=1` tag, which stops a publish from a release before claims. Turn it on after the backfill.

`tenant_config_claims_backfilled` writes `platform/claims-protocol.json`, and Terraform refuses it without `tenant_config_enforce_claims_protocol`. A new deployment sets both on its first apply, and an existing one sets them once `backfill` exits 0. While the object is absent, `inv tenant-config-validate --bucket` and `inv tenant-config-publish` refuse a bundle that names `app: shared` before any marker or file is written, and the inbound webhook and the Slack posting service refuse every tenant on the shared app and keep serving tenants on their own apps. Each reader has only `s3:GetObject` on the key, so S3 answers `AccessDenied` for an absent object, and the refusal names the object as absent or not readable by the role. A failed read other than those keeps the last answer, and before the first successful read the shared tenants are refused.

```bash
inv tenant-config-claims backfill --bucket <config bucket>
inv tenant-config-claims report --bucket <config bucket>
inv tenant-config-claims release --tenant beta --kind slack-channel --value C0123456789 --bucket <config bucket>
inv tenant-config-claims sweep --bucket <config bucket>
```

`backfill` claims every value of each published bundle and exits non-zero when two bundles already name one value, which it leaves unclaimed and reports. `report` lists the values two tenants claim, with the tenant whose marker holds each, and the claims no published bundle names. `release` removes one tenant's claim on a value. `sweep` releases the retained channels past their release time. All four run under an admin principal.

### A contested value

A claim goes to the first tenant that publishes it, so a tenant that publishes another tenant's channel or project first holds it, and the other tenant's publish is refused with a message that names the holder. Per-tenant action keys keep the holder from deciding the other tenant's runs, so the cost is that the other tenant's alerts cannot use the value. To resolve it:

1. Run `inv tenant-config-claims report --bucket <config bucket>`, which names the tenant whose marker holds the value.
2. Confirm which tenant owns the value. For a Slack channel, ask a workspace admin or a manager of the channel. For a Jira project, ask the project's admin.
3. If the holder does not own the value, have the holder's team remove it from its bundle and upload it again, or run `inv tenant-config-claims release --tenant <holder> --kind <kind> --value <value> --bucket <config bucket>`.
4. Have the owner's team upload its bundle again, which then claims the value.

### Removing or renaming a tenant

Delete the tenant's bundle under `tenants/<tenant>/`, run `inv tenant-config-claims report`, which then lists the tenant's markers as claims no published bundle names and its retained channels, and release each with `inv tenant-config-claims release`, retained channels included. A renamed tenant is a new tenant, so release the old name's claims before the new name's first publish.

An admin restore of an earlier object version under `tenants/` bypasses the claims, and with enforcement on, the restored object must carry the `claims-protocol=1` tag. Have the tenant upload the bundle again instead.

## Upgrading a v0.2.x database to v0.3.0

A v0.2.x database records executions, orphan artifacts, work claims, sequence gates, and evidence artifacts without a tenant. The migrations `0012_execution_tenant` and `0013_orphan_tenant` add the tenant column, leave `executions.tenant` NULL on every existing row, and set `orphan_artifacts.tenant` to the empty string on every existing row. The migration `0014_claim_tenant` adds a non-null tenant column to `work_claims` and `sequence_gate`. It copies the tenant of the owning execution onto each work claim, and a claim whose execution has no tenant or no longer exists receives the empty string. It copies each sequence gate row to every tenant that holds a work claim of the gate's task, because a workflow sequences from the version of its claim and only the tenant that keeps the claim continues above the gate. A gate row whose task has no claim receives the empty string, and a tenant that holds no claim of the task starts its gate from zero. The claim unique constraint becomes `(tenant, task_id, work_unit)` and the gate primary key becomes `(tenant, task_id)`. The migration `0015_evidence_execution_scope` adds a non-null tenant column to `evidence_artifacts`, copies the tenant of the owning execution onto each row, and gives a row whose execution has no tenant or no longer exists the empty string. It replaces the unique constraint on `content_hash` with one on `(execution_id, content_hash)`, so each execution holds its own row for evidence whose content another execution already recorded. The object store keys each evidence object written after the upgrade as `evidence/<execution_id>/<content_hash>`, and a row recorded before the upgrade keeps the object location it stored. The migration `0030_tenant_columns` sets the tenant of every execution that has none to the empty string and makes `executions.tenant` non-null. It adds a non-null tenant column to `task_snapshots`, `audit_events`, `suspended_flows`, `usage_metrics`, `side_effects`, and `run_file_impact`. It copies the tenant of the owning execution onto each row, matched by `execution_id` and, for `suspended_flows`, by `workflow_id`, and gives a row whose execution has no tenant or no longer exists the empty string. The primary keys of `side_effects` and `run_file_impact` become `(tenant, side_effect_key)` and `(tenant, task_id)`. The upgrade assigns none of these rows to a named tenant, because every execution it reads has a NULL tenant, so every row recorded before the upgrade carries the empty tenant, which the platform reads as the platform tenant.

v0.2.x shipped no platform database in AWS, so this upgrade applies to a Compose stack. A deployment in AWS starts at v0.3.0 and holds no row recorded before tenancy.

### Before the upgrade

1. Pause intake. Pause the intake schedule, which `INTAKE_SCHEDULE_ID` names and which is `jira-intake` by default, in the Temporal UI, at `localhost:3001` locally or through `inv temporal-ui` in AWS. Do not run `inv intake` until the upgrade is complete.
2. Let every in-flight run finish, or cancel its workflow in the Temporal UI. `inv workflow-status` lists the recent workflow executions.
3. Run `inv reap` to list the orphaned branches and pull requests whose TTL has passed, then `inv reap --apply` to delete them. The reaper deletes only orphans whose TTL has passed, so close any remaining agent branch or pull request in the repository host before the upgrade.
4. Record the upgrade time from the clock Postgres stamps rows with, `docker compose exec -T postgres date -u +%Y-%m-%dT%H:%M:%SZ`. The optional backfill moves only executions recorded before that time. Then stop every v0.2.x process that writes the database. Run `docker compose stop` and `kubectl -n agentic-dev-platform scale deployment inbound-webhook --replicas=0`. `inv db-migrate` applies the pending migrations in one transaction, and a v0.2.x writer that runs after it commits inserts rows without a tenant, which the non-null tenant columns refuse. `inv local-up` starts the v0.3.0 services after the migration and restores the webhook's replicas.

### Undoing the upgrade

Back up the database before the upgrade with `docker compose exec -T postgres sh -c 'pg_dumpall -U "$POSTGRES_USER"' > postgres.sql`, as [release verification](release-verification.md#1-back-up-the-current-stack) step 1.3 does. The migration `0030_tenant_columns` refuses to downgrade once `platform_audit_events` holds a row or an `audit_events` row carries an object location or a tenant, because audit events are append-only evidence and the downgrade drops those columns and that table. A tenant's first run writes such a row, and so does the optional backfill. After that, undo the upgrade by restoring the backup rather than by running a downgrade.

### After the upgrade

The rows recorded before the upgrade carry the empty tenant. Every tenant-scoped query matches its tenant exactly, so these executions do not count toward a tenant's `MAX_CONCURRENT_RUNS` limit, the reaper does not reclaim these orphan artifacts, and the MCP gateway evidence tools do not return the evidence of these executions. A pull request event for one of these executions resolves to no workflow, and the inbound webhook answers it as it answers any event without a workflow.

Work claims and sequence gates recorded before the upgrade carry the empty tenant. A tenant's run claims and sequences on rows of its own, so these rows block no tenant's run, and `inv intake --retry` on a tenant's worker neither releases nor resets them.

The intake idempotency records in `agent_platform.side_effects` name an issue and a repository without a tenant, and the intake of a tenant matches only records that name the tenant. Intake therefore treats a ticket it started before the upgrade as not started. Intake selects every ticket that carries the intake label and is not in a Done status, so before resuming intake, move each ticket whose run finished or was cancelled to a Done status or remove its intake label. An unroutable ticket that was alerted before the upgrade alerts once more for each tenant.

### Optional backfill

A one-time backfill assigns the executions recorded before the upgrade, which carry the empty tenant, to one tenant, together with the rows of those executions. It names the time recorded in Before the upgrade as `<upgrade time>`, so an execution the platform tenant records after the upgrade keeps the empty tenant. It consists of the following statements, which run in one transaction. The first collects the executions to move in a temporary table, and each update moves only rows of those executions. An orphan artifact names its execution, workflow, or task in `owning_workflow`, and a suspended flow names its workflow. An orphan named by a task that an execution recorded after the upgrade also holds stays with the platform tenant. The `side_effects` and `run_file_impact` statements skip a row whose key the tenant already holds, since the primary key includes the tenant, and such a row keeps the empty tenant. Every other row with the empty tenant, including `work_claims`, `sequence_gate`, and the intake idempotency records of `side_effects`, which name no execution, stays with the platform tenant, because no run of a named tenant reads it.

```sql
CREATE TEMP TABLE moved ON COMMIT DROP AS SELECT execution_id, workflow_id, task_id FROM agent_platform.executions WHERE tenant = '' AND created_at < '<upgrade time>';
UPDATE agent_platform.orphan_artifacts SET tenant = '<tenant>' WHERE tenant = '' AND owning_workflow IN (SELECT execution_id FROM moved UNION SELECT workflow_id FROM moved UNION SELECT task_id FROM moved WHERE task_id NOT IN (SELECT task_id FROM agent_platform.executions WHERE tenant = '' AND created_at >= '<upgrade time>'));
UPDATE agent_platform.evidence_artifacts SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.task_snapshots SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.audit_events SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.usage_metrics SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.suspended_flows SET tenant = '<tenant>' WHERE tenant = '' AND workflow_id IN (SELECT workflow_id FROM moved);
UPDATE agent_platform.side_effects AS effect SET tenant = '<tenant>' WHERE effect.tenant = '' AND effect.execution_id IN (SELECT execution_id FROM moved) AND NOT EXISTS (SELECT FROM agent_platform.side_effects AS held WHERE held.tenant = '<tenant>' AND held.side_effect_key = effect.side_effect_key);
UPDATE agent_platform.run_file_impact AS impact SET tenant = '<tenant>' WHERE impact.tenant = '' AND impact.execution_id IN (SELECT execution_id FROM moved) AND NOT EXISTS (SELECT FROM agent_platform.run_file_impact AS held WHERE held.tenant = '<tenant>' AND held.task_id = impact.task_id);
UPDATE agent_platform.executions SET tenant = '<tenant>' WHERE execution_id IN (SELECT execution_id FROM moved);
```

No `inv` task runs SQL against the platform database. Run the statements in the Compose `postgres` service, the database `inv db-migrate` migrates, as the Compose superuser, which row-level security does not restrict.

```bash
docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d agent_platform' <<'EOF'
BEGIN;
CREATE TEMP TABLE moved ON COMMIT DROP AS SELECT execution_id, workflow_id, task_id FROM agent_platform.executions WHERE tenant = '' AND created_at < '<upgrade time>';
UPDATE agent_platform.orphan_artifacts SET tenant = '<tenant>' WHERE tenant = '' AND owning_workflow IN (SELECT execution_id FROM moved UNION SELECT workflow_id FROM moved UNION SELECT task_id FROM moved WHERE task_id NOT IN (SELECT task_id FROM agent_platform.executions WHERE tenant = '' AND created_at >= '<upgrade time>'));
UPDATE agent_platform.evidence_artifacts SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.task_snapshots SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.audit_events SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.usage_metrics SET tenant = '<tenant>' WHERE tenant = '' AND execution_id IN (SELECT execution_id FROM moved);
UPDATE agent_platform.suspended_flows SET tenant = '<tenant>' WHERE tenant = '' AND workflow_id IN (SELECT workflow_id FROM moved);
UPDATE agent_platform.side_effects AS effect SET tenant = '<tenant>' WHERE effect.tenant = '' AND effect.execution_id IN (SELECT execution_id FROM moved) AND NOT EXISTS (SELECT FROM agent_platform.side_effects AS held WHERE held.tenant = '<tenant>' AND held.side_effect_key = effect.side_effect_key);
UPDATE agent_platform.run_file_impact AS impact SET tenant = '<tenant>' WHERE impact.tenant = '' AND impact.execution_id IN (SELECT execution_id FROM moved) AND NOT EXISTS (SELECT FROM agent_platform.run_file_impact AS held WHERE held.tenant = '<tenant>' AND held.task_id = impact.task_id);
UPDATE agent_platform.executions SET tenant = '<tenant>' WHERE execution_id IN (SELECT execution_id FROM moved);
COMMIT;
EOF
```

The backfill does not rewrite the intake idempotency records, so after it a ticket started before the upgrade still reads as not started to the tenant's intake. Pausing intake and finishing or cancelling every run before the upgrade is what keeps intake from starting a second run of such a ticket.
