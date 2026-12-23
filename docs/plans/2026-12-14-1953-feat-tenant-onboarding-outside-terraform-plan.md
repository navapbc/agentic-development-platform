---
title: Tenant Lifecycle Outside Terraform - Plan
type: feat
date: 2026-12-14
deepened: 2026-12-14
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
ticket: ADP-194
---

# Tenant Lifecycle Outside Terraform - Plan

> **Superseded.** [Tenant Credential Isolation and Platform Tenant Management](2026-12-14-2304-fix-tenant-credential-isolation-plan.md) replaces this plan. It keeps this plan's registry, deployer, runtime readers, workflow checkpoints, and platform-only limits, runs tenant onboarding as management plane workflows started from Slack, and drops this plan's Terraform handoff, migration, and config repository. Read this plan as background only.

## Goal Capsule

**Objective.** Platform administrators onboard, update, disable, re-enable, remove, and purge AWS tenants with `inv tenant-*` commands that write a tenant registry in S3 and converge AWS and Kubernetes resources, with no Terraform change or apply per tenant.

**Why now.** Tenant onboarding through `var.tenants` requires a Terraform change and a platform apply per tenant, gives no disable path, and lets per-tenant `model_limits` and `sandbox_quota` raise spend and capacity without platform approval.

**Non-negotiables.**
- Spend, grant band, and capacity limits are platform-only on AWS (R14).
- adp and beta move to the registry with zero resource replacement or deletion (R20).
- A disabled tenant never revives through a deploy or an off-hours wake (R21).
- A removed tenant name is never reusable (R12).

**Done when.** The Definition of Done holds, including a scratch tenant taken through every lifecycle state in the agentic-platform account.

## Product Contract

### Summary

A `tenant-*` command family replaces the `tenants` map in `infra/terraform/examples/private-bedrock`. Each tenant has one versioned registry record in the tenant config bucket. The command converges the tenant's IAM roles, KMS key, secrets, ticket store, Signer profile, EFS access point, and Pod Identity associations, then runs the EKS deploy. Platform Terraform keeps only platform resources and grants tenants access by naming convention and tags. Platform services read the registry at runtime. Disable parks a tenant without deleting anything, and remove deletes identities and permissions while keeping data until an explicit purge. All AWS tenant limits come from platform configuration.

### Problem Frame

Every AWS tenant is an entry in `var.tenants` (`infra/terraform/examples/private-bedrock/variables.tf` near line 865), so onboarding a tenant is a reviewed Terraform change plus a full platform apply that also touches shared resources. No state exists between "running" and "destroyed". The tenant entry carries `model_limits` and `sandbox_quota`, which `scripts/eks_render.py` applies after `settings`, so whoever edits the entry sets the tenant's spend and capacity without the limit grant approval path. Removing an entry destroys the tenant's data together with its identity, and nothing prevents a later tenant from taking the same name and inheriting retained prefixes, buckets, and index roots keyed by that name.

### Requirements

**Lifecycle commands**
- R1. A platform administrator onboards an AWS tenant with one command and no Terraform change or apply.
- R2. Every lifecycle command runs from an administrator workstation under platform admin credentials, and no tenant principal can read or write the registry.
- R3. The registry holds one versioned record per tenant at `platform/tenants/<t>.json` in the tenant config bucket, carrying desired state, observed state, and a lease.
- R4. The command refuses invalid input before any write, covering every validation Terraform performs today plus refusal of principal ARNs that name another tenant's or a platform role.
- R5. `config_repository`, `mcp_gateway_host`, and the ticket store bucket name are unique across all tenants, including removed ones.
- R6. Update changes an existing tenant's allowlisted settings and trust inputs, converges the affected AWS resources, and applies runtime fields through a deploy.

**Disable and enable**
- R7. Disable pauses intake and reap schedules, refuses new runs and webhook and Slack deliveries, scales tenant workloads and warm pools to zero, and keeps parked runs and every resource.
- R8. Disable suspends the tenant's external trust paths (config publisher, claims probe, image creation and signing, ticket store OIDC writer, MCP gateway token readers) and revokes sessions vended before the disable. Enable restores them.
- R9. A run in progress at disable finishes its current step within a bounded drain period, parks at the next stage transition, and resumes from that point after enable. Its sandbox pod is deleted.

**Remove and purge**
- R10. Remove is allowed only from disabled with zero tenant pods and zero open executions. It deletes identities, secrets, permissions, tenant namespaces, and the gateway DNS record, and keeps data.
- R11. An audited terminate step ends every open execution of a tenant being removed, each at its next stage checkpoint, with no run continuing to its end.
- R12. A removed tenant name is never reusable.
- R13. Purge deletes a removed tenant's retained data after the secret recovery window, keeps audit rows and Object Lock evidence, and schedules KMS key deletion.

**Limits and settings**
- R14. On AWS, spend limits, grant bands, and capacity (`MAX_CONCURRENT_RUNS`, `MAX_PARKED_RUNS`, `RUN_MODEL_ACCESS_TTL_SECONDS`, the sandbox quota) are set only by platform configuration, and per-tenant `model_limits` and `sandbox_quota` are refused.
- R15. A tenant raises a limit only through a limit grant that a platform administrator approves.
- R16. Tenant settings in a record pass the `TENANT_SETTINGS` allowlist in `scripts/config.py` at write and again at render.

**Operations**
- R17. Every lifecycle transition writes an application audit event from an in-VPC principal, in addition to CloudTrail management events.
- R18. Onboard, disable, enable, and remove take effect without a Terraform apply and without rolling platform pods.
- R19. adp and beta run under the platform limits after migration, with no conversion of prior per-tenant limits into grants.
- R20. adp and beta move to the registry with zero replacements and zero deletes in every Terraform plan of the migration.
- R21. No deploy, restart, or off-hours wake revives a disabled tenant, and a registry read failure never drops an active tenant.

### Acceptance Examples

- AE1. Covers R7, R21. Given adp is asleep under off-hours with the replica annotation set, when an administrator disables adp and the wake runs, then every adp deployment stays at zero replicas.
- AE2. Covers R12. Given tenant `gamma` was removed, when an administrator runs `inv tenant-create --tenant gamma`, then the command refuses before any write and names the tombstone version.
- AE3. Covers R5. Given two administrators onboard `delta` and `omega` concurrently with the same `config_repository`, then exactly one record is written and the other command refuses and names the owning tenant.
- AE4. Covers R9. Given a run is in the `implementation` stage when beta is disabled, when the implementation activity completes inside the drain period, then the run parks with reason `tenant_disabled` before `push_branch`, and after enable it resumes at `push_branch`.
- AE5. Covers R10, R11. Given disabled beta has two parked runs, when `inv tenant-remove --tenant beta` runs, then it refuses and lists both. After `inv tenant-terminate-runs --tenant beta`, each run ends at its next checkpoint with outcome `tenant_removed`, and the remove proceeds.
- AE6. Covers R14. Given a record or bundle that sets `model_limits` or `MAX_CONCURRENT_RUNS`, when the command validates it, then it refuses and names the platform-only key.

### Key Decisions

- KD1. A platform command onboards tenants with no Terraform change. Governs R1, R18. (session-settled: user-directed, chosen over keeping the Terraform `tenants` map and over per-tenant CloudFormation or other IaC, because onboarding must be as easy as possible.)
- KD2. The registry is one versioned S3 object per tenant in the tenant config bucket. Governs R3. (session-settled: user-directed, chosen over DynamoDB and Postgres, because the bucket already has versioning, KMS, and per-tenant deny policies.)
- KD3. Every spend, grant band, and capacity limit is platform-only, and a top-level platform limit setting replaces per-tenant `model_limits` and `sandbox_quota`. Governs R14, R15. (session-settled: user-directed, chosen over per-tenant capacity and over an operator override, because tenants must not overspend without a platform-approved grant.)
- KD4. Tenant settings use the deny-by-default allowlist as implemented in `scripts/config.py`. Governs R16. (session-settled: user-directed, chosen over a denylist.)
- KD5. Disable keeps parked runs and every resource, and suspends external trust paths with session revocation. Governs R7, R8. (session-settled: user-directed, chosen over leaving trust paths live, because a disabled account must not act.)
- KD6. Running runs finish their current step within a bounded drain, park at the next checkpoint, and the tenant then scales to zero with sandbox pods deleted. Governs R9. (session-settled: user-directed, chosen over an immediate scale to zero.)
- KD7. A removed name is never reusable, enforced by a tombstone. Governs R12. (session-settled: user-directed, chosen over reuse after purge, because audit and evidence stay keyed by the name.)
- KD8. Remove is refused while executions exist, and an audited terminate step ends them at a stage checkpoint rather than at the end of the run. Governs R10, R11. (session-settled: user-directed, chosen over auto-termination at remove.)
- KD9. Remove is allowed only after disable, deletes identity, secrets, and permissions, and retains data until purge. Governs R10, R13. (session-settled: user-directed.)
- KD10. A one-shot platform task inside the VPC, with its own role among the evidence writers, writes audit events and drives schedules and executions. Governs R17. (session-settled: user-directed, chosen over CloudTrail only.)
- KD11. Tenant-aware services read the registry at runtime. Governs R18. (session-settled: user-directed, chosen over `TENANTS` in `agentic-platform-env`, because a tenant change must not roll platform pods.)
- KD12. Migration converts no limits. Governs R19. (session-settled: user-directed, chosen over converting raised limits into grants.)
- KD13. adp and beta are adopted in place, never recreated. Governs R20. (session-settled: user-directed.)
- KD14. Commands run from an administrator workstation with platform admin credentials, and each change is audited. Governs R2, R17. (session-settled: user-directed.)
- KD15. The work ships under ADP-194 in v0.3.0. (session-settled: user-directed, chosen over a new ticket.)

### Scope Boundaries

**Non-goals**
- Self-service onboarding by tenants or any tenant-facing lifecycle API.
- Renaming a tenant.
- Tenants in AWS accounts other than the platform account.
- Per-tenant limit overrides of any kind outside limit grants.
- Changing the local stack's file-based tenants under `config/local/tenants`, apart from the shared allowlist already in place.

**Deferred to Follow-Up Work**
- Scheduled automatic purge after the recovery window. Purge stays an explicit command.
- A UI for the registry. `inv tenant-show` and `inv tenant-list` are the read surface.

### Success Criteria

- An administrator onboards a new tenant in the agentic-platform account with `inv tenant-create` and no Terraform change, and the tenant completes a ticket run end to end.
- Disable, enable, remove, terminate, and purge each complete against that tenant with the audit events and CloudTrail evidence R17 names.
- The migration plans for adp and beta show only `forget` actions for tenant addresses, and both tenants keep running through the cutover.
- `inv ci`, `inv sast`, and `inv terraform-test` pass.

## Planning Contract

### Key Technical Decisions

- KTD1. Tenant roles carry a permissions boundary and the tags `tenant=<t>`, `tenant-role=<class>`, and `tenant-config-reader`, and one shared ABAC policy grants tenant access by comparing `aws:ResourceTag/tenant` with `${aws:PrincipalTag/tenant}`. The role classes are `worker`, `review`, `verifier`, `publisher`, `claims-probe`, `image-creation`, and `ticket-store`, set only by the provisioner. The boundary denies IAM actions and changes to the `tenant` and `tenant-role` tags. Implements R2, R4.
- KTD2. Platform policies that enumerate tenants today switch to grants by name pattern and tag, applied before the handoff. Platform secret readers and the secret-store KMS key keep today's per-class reader map (`tenant_platform_secret_readers` in `infra/terraform/examples/private-bedrock/tenants.tf`): `worker` reads all four tenant platform secrets and `review` reads `database_platform_app` and `review_attestation_secret`, matched on the `tenant-role` principal tag plus an `aws:PrincipalArn` pattern on `<cluster>-tenant-*`. The other grants cover tenant secrets on `<prefix>/tenants/*`, the tenant KMS decrypt statement by alias pattern, Temporal CA readers, webhook and Slack poster KMS statements, evidence writers by role tag, and the EFS node mount scoped to the file system. The workspace file system policy `DenyOutsideTheAccessPoints` changes from an enumerated `AccessPointArn` list to a deny on any mount without an access point, keeping `ClientRootAccess` denied. Implements R1, R18.
- KTD3. Resources gated on tenant count move to an unconditional platform resource or a platform flag, so the gate stays true after the map empties. Affected in private-bedrock: config bucket, evidence store, transfer store, webhook and Slack poster policies, rotation Lambda permission, CloudTrail, publisher, and `tenants_guard`. Affected in `infra/terraform/container-services`: the shared `/tenants` access point (`workspace.tf` line 8) and the repository intelligence `/tenants` mount (`services.tf` line 16), both gated on `length(var.tenant_workspaces) > 0`. `TENANTS` in the ECS environments (`services.tf` lines 27 and 168) stops deriving from `tenant_workspaces`, and those services read the registry under KTD14. Implements R20.
- KTD4. The registry library in `scripts/tenant_registry.py` writes records with S3 `IfNoneMatch="*"` on create and `IfMatch=<etag>` on update. A lease field with holder and expiry serializes administrators, and `inv tenant-break-lease` clears it with an audit event. Uniqueness markers live at `platform/tenant-claims/<kind>/<sha256(value)>`, carry the owning tenant in their body, and are written with `IfNoneMatch="*"`. A marker owned by the same tenant counts as held, so a re-run converges. An update to a unique field writes a marker for the new value and keeps the old marker, so a value a tenant once held stays reserved to it. Implements R3, R5.
- KTD5. A record in state `removed` or `purged` is a tombstone. It stays in place, is never deleted, and keeps its uniqueness markers. Bucket versioning keeps record history, and the bucket policy denies `DeleteObject` on `platform/tenants/*` and `platform/tenant-claims/*` for every principal. Implements R12, R5.
- KTD6. Create order is uniqueness markers, record (`provisioning`), roles, KMS key, secrets, policies, Signer profile, ECR creation template, ticket store, EFS access point, Pod Identity associations, deploy. Markers come first so a losing concurrent create refuses before it writes a record. Roles precede the key because the key policy names the worker role (`infra/terraform/tenant/main.tf` lines 59 to 77). Each step adopts an existing resource by deterministic name, or by tag for the KMS key and EFS access point, and writes its identifier into the record. Implements R1, R5.
- KTD7. Generated values (MCP gateway token, repository intelligence token, escalation action key and fingerprint) are written only when the secret has no `AWSCURRENT` version. The key and fingerprint are written as a pair, and a missing fingerprint beside a present key fails with a repair command rather than reading the key on the workstation. Implements R1.
- KTD8. Disable suspends trust by attaching an inline deny-all policy `tenant-suspended` to the publisher, claims probe, image creation, and ticket store writer roles, and by adding a deny for tenant principals to the gateway token secret policy. After the zero-pod verification passes, disable writes an `aws:TokenIssueTime` deny on every tenant role with that verification time as the cutoff, so credentials vended during the drain are revoked too. Enable removes `tenant-suspended` and the gateway token deny and keeps the `TokenIssueTime` deny, because removing it would revive sessions revoked at disable. The next disable overwrites the cutoff. The Signer profile stays active because image creation cannot start a signing job while suspended, and Signer cancellation is irreversible. Chosen over deleting and recreating trust policies, because a deny statement is reversible without recomputing each trust document. Implements R8.
- KTD9. The deployer reads the registry with boto3 added to the deployer image and an IAM grant for `platform/tenants/*` and the bucket key. The task computes `--omit-secret` itself from the records it read. A Kubernetes `Lease` named `eks-deploy` in the platform namespace serializes deploys. The holder renews it while running, and a Lease past its duration may be taken over, so a killed deployer task does not block later deploys. Lifecycle commands wait on it before verifying. Chosen over a host-built tenant list, because off-hours and restart rules run with no workstation, and over an S3 deploy lock, because the deployer already holds cluster credentials. Implements R18, R21.
- KTD10. The render is state-aware. A disabled tenant renders replicas 0 for every tenant deployment, warm pools 0, and no off-hours annotation. `expand` excludes non-active tenants for `scale-up` and `restart`. On a registry read failure, `scale-up` restores only annotated deployments it finds in the cluster and `scale-down` alerts. Implements R7, R21.
- KTD11. The shared workflow worker polls the queues of active and disabled tenants, so parked runs keep receiving signals. The webhook, Slack poster, validation job, and sandbox template writer act on active tenants only. Implements R7, R9.
- KTD12. Tenant state reaches runs through a `tenant_lifecycle` workflow signal that the lifecycle task sends to every open execution on the tenant's task queues. The handler stores the state, and `DraftPullRequestWorkflow` acts on it at each `self._stage` transition and inside every suspension wait.
  - On disabled at a stage transition, the run parks with new `SuspendReason.TENANT_DISABLED` and `ResumeOn.TENANT_ENABLED`. The park waits in workflow code and schedules no activity, because the activity worker may already be at zero. The lifecycle task `signal` records the suspension state for each run it signals.
  - On removing at any point, the run cancels any in-flight child workflow or activity and closes with outcome `tenant_removed`, scheduling no activity. Its bookkeeping (work claim settlement, run model key deletion, execution state, audit) is done by the lifecycle task `terminate` under KTD13.
  - A run started on a build without the handler follows the repo's worker-versioning rules and must pass `scripts/replay_parked.py`.
  Chosen over a per-transition activity that reads the registry, because the tenant's activity worker is at zero while disabled and an activity there would never run. Implements R9, R11.
- KTD13. The lifecycle task is an ECS one-shot launched through the `platform_deploy.run_task` pattern used by `schedule-bootstrap`, with its own role added to the evidence writers. Its subcommands are `audit`, `pause-schedules`, `resume-schedules`, `signal`, `list-executions`, `terminate`, and `purge-data`. `terminate` performs the removal bookkeeping KTD12 assigns to it for every run it closes. `purge-data` mounts the workspace file system through the `/tenants` and repository index access points to delete `/tenants/<t>` and the tenant's index directory. Chosen over `kubectl exec` into a tenant worker, because the worker does not exist before onboarding or after disable. Implements R7, R11, R13, R17.
- KTD14. Repository intelligence on ECS and the shared workflow worker read the registry at runtime. Repository intelligence derives each token secret ARN from the `<prefix>/tenants/<t>/repo-intelligence-token` convention and gets IAM by pattern. The workflow worker re-reads its queue list on the registry refresh interval and starts a `Worker` for each new queue. Tenant Signer profiles move from `signatures.tenant_profiles` in `platform/image_policy.yaml` to the records, and the image policy reader merges them. Implements R18.
- KTD15. One EventBridge restart rule matches the `<prefix>/tenants/` secret prefix, and the deployer maps the secret name to the tenant and its deployments. Implements R18.
- KTD16. The CloudTrail data-event selector for ticket buckets uses `starts_with` on the `<prefix>-` bucket prefix plus an explicit list for the adp and beta bucket names. Implements R17.
- KTD17. Remove tears down Kubernetes and DNS through a deployer subcommand `teardown-tenant <t>`. It deletes the three tenant namespaces, the tenant's EFS PersistentVolumes, and the tenant's MCP gateway Route 53 record, which the deploy writes. Implements R10.
- KTD18. The Terraform handoff uses `removed { lifecycle { destroy = false } }` for whole tenant module blocks, and `terraform state rm` for tenant instances inside shared modules (the eks-cluster Pod Identity map and the container-services `aws_efs_access_point.tenant` instances), because Terraform 1.11.4 `removed` blocks cannot target an instance key. A JSON plan gate fails on any action other than `forget` for tenant addresses and on any create, delete, or replacement elsewhere, apart from `aws_ecs_task_definition` replacements that `skip_destroy` keeps non-destructive. Implements R20.
- KTD19. `var.tenants` stays for one release with a validation that refuses any entry, so an apply from a stale branch cannot recreate tenant resources. Implements R20.
- KTD20. AWS limits move to a top-level `model_limits` and `sandbox_quota` in the private-bedrock module, rendered into every tenant. The record schema and `eks_render` refuse per-tenant `model_limits`, `sandbox_quota`, and any setting outside `TENANT_SETTINGS`. Implements R14, R16.
- KTD21. The work ships as two ADP-194 PRs. PR 1 carries every unit except the handoff Terraform and keeps the tenant module, so runbook steps 1 to 5 apply from it against Terraform-built tenant outputs. PR 2 carries `migrations.tf`, the deletion of the tenant module and per-tenant blocks, the empty `local.tenants`, and the KTD19 refusal, and is the configuration applied at runbook step 6. Every registry reader takes the union of the Terraform-built tenants and the registry records by name, with the record winning for a name it holds, so writing one record never drops another tenant. Chosen over one PR, because Terraform refuses a `removed` block for a declared address and cannot gate one behind a variable. Implements R20, R21.

### High-Level Technical Design

*These diagrams show the intended shape for review. They are directional, not implementation specifications.*

**Record lifecycle.** The command writes `desired_state` first and records `observed_state` after convergence, so a failed step leaves a record the next run re-drives.

```mermaid
stateDiagram-v2
    [*] --> provisioning: create
    provisioning --> provisioning: create re-run converges
    provisioning --> removing: create --abandon
    provisioning --> active: converged, deployed, verified
    active --> active: update
    active --> disabled: disable
    disabled --> disabled: update (record written, rendered disabled until enable)
    disabled --> active: enable
    disabled --> removing: remove (zero pods, zero executions)
    removing --> removing: remove re-run converges
    removing --> removed: identity, secrets, permissions deleted
    removed --> purged: purge after recovery window
    removed --> [*]
    purged --> [*]
```

**Disable sequence.**

```mermaid
sequenceDiagram
    participant A as Administrator workstation
    participant R as Registry (S3)
    participant L as Lifecycle task (ECS)
    participant T as Temporal
    participant D as Deployer task (EKS)
    participant I as IAM
    A->>R: take lease, write desired_state=disabled (IfMatch)
    A->>L: audit start, pause-schedules, signal disabled
    L->>T: pause intake and reap schedules
    L->>T: signal tenant_lifecycle to open executions
    Note over T: runs park at next stage transition
    A->>A: wait longest reader refresh interval
    A->>L: signal disabled again (runs started during refresh)
    A->>A: wait drain period, poll parked count
    A->>I: attach tenant-suspended, gateway token deny
    A->>D: eks-deploy under Lease (replicas 0, annotation cleared, warm pools 0)
    D->>D: delete sandbox claims in tenant-<t>-sandbox
    A->>D: verify zero pods in tenant namespaces
    A->>I: write TokenIssueTime deny with verification time as cutoff
    A->>R: write observed_state=disabled, clear lease
    A->>L: audit complete
```

**Registry consumers.**

```mermaid
flowchart LR
    CLI[inv tenant-*] -->|write| REG[(platform/tenants/*.json)]
    REG --> DEP[eks-deployer render, off-hours, restart]
    REG --> WH[webhook and Slack poster]
    REG --> TW[sandbox template writer]
    REG --> WW[shared workflow worker queues]
    REG --> RI[repository intelligence ECS]
    REG --> IP[image policy reader]
    REG --> VJ[validation CronJob via render]
```

### Assumptions

- The ECS one-shot task reaches the Temporal frontend, as `schedule-bootstrap` does today.
- Open executions for a tenant are listable by task queue through Temporal visibility, as `services/orchestration/worker_versioning.py` lists pinned runs.
- S3 conditional writes (`IfNoneMatch`, `IfMatch`) are available on the tenant config bucket in us-east-1.

### Risks & Dependencies

| Risk | Mitigation |
| --- | --- |
| Migration order. If `DEPLOY_INPUTS` drops adp and beta before the deployer reads the registry, the next wake starts no tenant and the webhook refuses to start with an empty list. | Registry readers with the KTD21 union ship and run in production before any record is written (runbook steps 1 and 2). |
| A handoff apply fails after some `forget` actions. | Roll forward only. Take `terraform state pull` backups before the apply. |
| Off-hours, restart rules, or another administrator's apply interleave with the cutover. | Freeze window in the runbook, off-hours sleep disabled for the cutover, deploy `Lease` held. |
| IAM, KMS ABAC, and Pod Identity are eventually consistent. | Verification retries with bounded backoff before it fails a command. |
| Settings loading and the render carry a CRITICAL GitNexus blast radius. | Run `gitnexus impact` on each edited symbol, and run the full CI suites. |
| A stale per-tenant `sandbox` ResourceQuota stays after migration because the deploy does not prune. | The platform quota keeps the name `sandbox` so the render overwrites it. |
| Runs started on the build before U6 ships lack the `tenant_lifecycle` handler, so a disable soon after the release leaves them unparked. | `tenant-disable` and `tenant-remove` list open runs on pre-U6 builds and refuse until they move to a build with the handler under the existing parked-run release flow. |
| A tenant worker's Temporal client can send `tenant_lifecycle` to another tenant's runs. | Accepted for this work. The shared namespace has no Temporal authorizer, so any tenant client can already signal, cancel, or terminate any workflow, and the signal adds no capability beyond that. |
| Re-enable floods intake with the backlog collected while disabled. | Platform capacity limits bound concurrency. Documented in operations. |
| An activity still running at the drain deadline loses its worker when the tenant scales to zero. | Accepted. The activity times out on its heartbeat and Temporal retries it after enable, and its sandbox claim is deleted at disable and recreated by the retry. |
| A parked run resumed by a CI or review signal while disabled schedules work on a queue no activity worker polls. | The KTD12 check runs before the next stage, so the run parks again with `tenant_disabled` before scheduling stage work. |

### Migration Runbook Order

Steps 1 to 5 apply from PR 1 and step 6 from PR 2 (KTD21).

1. Apply platform Terraform from PR 1 with KTD2 convention grants, KTD3 gates, the bucket policy write exemption, deployer IAM, the lifecycle task, the restart rule, and the CloudTrail selector. Gate: no delete or replacement apart from `aws_ecs_task_definition` replacements under `skip_destroy`.
2. Deploy the platform release that carries the registry readers with the KTD21 union.
3. Freeze off-hours sleep and wake, secret restarts, other applies, and other deploys. Take `terraform state pull` backups.
4. Run `inv tenant-import --diff`, which renders deploy inputs from the would-be adp and beta records without writing them. Require no difference from the Terraform-built `DEPLOY_INPUTS` apart from the removed limit fields.
5. Run `inv tenant-import` to write the adp and beta records.
6. Merge PR 2 and set `tenants = {}` in the tfvars. Run `terraform state rm` for the shared-module tenant instances KTD18 names, then plan. Gate: `scripts/terraform_plan_gate.py` passes. Apply.
7. Run `inv tenant-import --adopt` to apply the boundary and the `tenant-role` tags to the adp and beta roles, which Terraform no longer manages. Run `inv eks-deploy` and `inv tenant-verify-aws` for both tenants.
8. Lift the freeze and work through the items in `aws-deploy-checklist.md`.

## Implementation Units

### Unit Index

| ID | Unit | Depends on | PR |
| --- | --- | --- | --- |
| U1 | Platform-only AWS limits | none | 1 |
| U2 | Tenant registry library | none | 1 |
| U3 | Platform Terraform conventions and gates | U2 | 1 |
| U4 | AWS tenant provisioner | U2, U3 | 1 |
| U5 | In-VPC lifecycle task | U3 | 1 |
| U6 | Workflow tenant-state checkpoints | none | 1 |
| U7 | Registry-aware deployer | U2, U3 | 1 |
| U8 | Runtime registry readers | U2, U3 | 1 |
| U9 | Lifecycle commands | U4, U5, U6, U7 | 1 |
| U10 | Registry import and verification | U1, U8, U9 | 1 |
| U11 | Documentation | U10, U12 | 2 |
| U12 | Terraform handoff | U10 | 2 |

**PR 1** carries U1 to U10. **PR 2** carries U12 and U11, and exists separately because Terraform refuses a `removed` block for an address PR 1 still declares (KTD21). Waits on: PR 1 deployed to the agentic-platform account and runbook steps 1 to 5 complete.

```mermaid
flowchart TB
    U1 --> U10
    U2 --> U3 --> U4 --> U9
    U3 --> U5 --> U9
    U6 --> U9
    U2 --> U7 --> U9
    U3 --> U7
    U2 --> U8 --> U10
    U3 --> U8
    U9 --> U10 --> U12 --> U11
```

### U1. Platform-only AWS limits

**Goal.** AWS tenants take spend, grant band, and capacity limits from platform configuration only.

**Requirements.** R14, R15, R16. KTD20.

**Dependencies.** None.

**Files.**
- `infra/terraform/examples/private-bedrock/variables.tf` (top-level `model_limits` and `sandbox_quota`, remove per-tenant fields)
- `infra/terraform/examples/private-bedrock/eks.tf`, `outputs.tf`
- `scripts/eks_render.py` (`tenant_specs` near lines 217 to 243)
- `scripts/tenant_render.py` (sandbox quota near lines 617 to 623)
- `tests/unit/test_eks_render.py`, `infra/terraform/examples/private-bedrock/tests/*.tftest.hcl`

**Approach.** Render the platform limits into every tenant's environment after the tenant's allowlisted settings. `tenant_specs` refuses any `settings` key that `tenant_may_set` rejects, using `refuse_platform_settings`.

**Patterns to follow.** `refuse_platform_settings` in `scripts/config.py`.

**Test scenarios.**
- A tenant entry with `model_limits` fails Terraform validation with a message naming the field.
- The render gives adp and beta the same `MAX_CONCURRENT_RUNS`, run budget, tenant budget, and TPM from the top-level values.
- A tenant `settings` entry of `MAX_PARKED_RUNS` makes the render fail and names the key.
- The sandbox quota renders as `sandbox` in every tenant sandbox namespace from the top-level value.

**Verification.** `inv ci` and `inv terraform-test` pass.

### U2. Tenant registry library

**Goal.** A library reads and writes tenant records with schema validation, conditional writes, a lease, tombstones, and uniqueness markers.

**Requirements.** R3, R4, R5, R12, R16. KTD4, KTD5.

**Dependencies.** None.

**Files.**
- `scripts/tenant_registry.py` (new)
- `tests/unit/test_tenant_registry.py` (new)

**Approach.** The record holds name, desired and observed state, generation, lease, allowlisted settings, `config_repository`, `mcp_gateway_host`, ticket store inputs, token readers, shared secret names, and the resource identifiers U4 records. Validation carries over the Terraform rules from `variables.tf` lines 865 to 937, `tenants.tf` lines 118 to 138, and `mcp-gateway-dns.tf` lines 20 to 43, adds the R4 principal ARN refusal, and refuses unknown fields. Readers get a `list_records()` that returns records by state, and a `merged_tenants()` that applies the KTD21 union with the Terraform-built list.

**Patterns to follow.** `services/integration/tenant_claims.py` near line 415 for `IfNoneMatch` markers. `FakeS3` in `tests/unit/test_tenant_claims_store.py`.

**Test scenarios.**
- Creating a record that exists fails on the precondition, and the second writer gets a refusal naming the holder.
- An update with a stale ETag fails and leaves the stored record unchanged.
- A lease held by another administrator blocks writes until expiry, and `break_lease` clears it and returns the prior holder.
- Creating `gamma` after `gamma` reached `removed` fails and names the tombstone version (AE2), and the same holds after `purged`.
- A second tenant claiming a `config_repository` already marked fails and names the owner (AE3), and a re-run by the owning tenant accepts its own marker.
- Names `default`, `A1`, and a 17-character name fail validation.
- A setting named `JIRA_TOKEN`, a setting outside `TENANT_SETTINGS`, and a `model_limits` field each fail and name the key (AE6).
- A ticket store operator ARN matching `<cluster>-tenant-<other>` fails.
- `merged_tenants()` with a registry holding only adp and a Terraform list of adp and beta returns both, with adp taken from the record.

**Verification.** `inv ci` passes.

### U3. Platform Terraform conventions and gates

**Goal.** Platform Terraform grants tenants access by convention and keeps every platform resource independent of `var.tenants`.

**Requirements.** R1, R2, R14, R17, R18, R20. KTD1, KTD2, KTD3, KTD5, KTD9, KTD13, KTD15, KTD16.

**Dependencies.** U2 (registry key layout).

**Files.**
- `infra/terraform/tenant-config-store/policies.tf` (registry write exemption near lines 145 to 160, delete deny, deployer and reader grants)
- `infra/terraform/examples/private-bedrock/tenants.tf`, `eks.tf`, `main.tf` (gates, CloudTrail selector)
- `infra/terraform/secret-store/` (reader patterns, `restart.tf` prefix rule)
- `infra/terraform/container-services/services.tf`, `services_iam.tf`, `workspace.tf` (KTD3 gates, `TENANTS` removal, repository intelligence by pattern, file system policy, lifecycle task definition and role)
- `infra/terraform/tenant-boundary/` (new module with the permissions boundary and shared ABAC policy)
- matching `tests/*.tftest.hcl`

**Approach.** Write the registry exemption for the platform admin role only. Add the lifecycle task role to the evidence writers. Grant the deployer role `s3:GetObject` and `s3:ListBucket` on `platform/tenants/*` and decrypt on the bucket key.

**Test scenarios.**
- With `tenants = {}` the plan still creates the config bucket, evidence store, publisher, and CloudTrail.
- The bucket policy denies `PutObject` on `platform/tenants/x.json` to a tenant reader role and allows it to the platform admin role.
- The bucket policy denies `DeleteObject` on `platform/tenants/*` to every principal.
- The secret reader policy matches `<prefix>/tenants/*` and no platform secret path.
- The boundary denies `iam:*` and `TagRole` on the `tenant` and `tenant-role` keys.
- A publisher role and a claims probe role tagged `tenant=<t>` are denied `litellm_master_key`, and a `review` role is denied it while allowed `database_platform_app`.
- With `tenant_workspaces = []` the plan keeps the shared `/tenants` access point and the repository intelligence `/tenants` mount.
- The workspace file system policy denies a mount with no access point and allows one through an access point outside Terraform.
- The restart rule pattern matches a tenant secret name and no platform secret name.

**Verification.** `inv terraform-test` and `inv sast` pass.

### U4. AWS tenant provisioner

**Goal.** A provisioner converges, suspends, resumes, deletes, and purges one tenant's AWS resources from its record.

**Requirements.** R1, R6, R8, R10, R13. KTD6, KTD7, KTD8.

**Dependencies.** U2, U3.

**Files.**
- `scripts/tenant_provision/` (new package with `converge.py`, `suspend.py`, `remove.py`, `purge.py`)
- `scripts/aws_destroy.py` (remove every registry tenant that is not removed, and delete the tenant config bucket policy before emptying the bucket)
- `tests/unit/test_tenant_provision.py` (new), `tests/unit/test_aws_destroy.py`

**Approach.** Each resource step is idempotent, treats `NoSuchEntity` and `ResourceNotFoundException` as done on delete, and records identifiers in the record. Remove detaches policies before `DeleteRole`, deletes secrets with the platform `secret_recovery_window_days` value from platform Terraform outputs and records the window and removal time, cancels the Signer profile, deletes the EFS access point and Pod Identity associations, and keeps the KMS key, ticket store, bundle prefix, ECR images, EFS data, and index root. Purge computes its earliest date from the recorded window and removal time, refuses before it, empties and deletes the ticket store, bundle prefix, claims, ECR repositories, and index root, runs the lifecycle task `purge-data` for Postgres, LiteLLM, and EFS data, and schedules key deletion with a 30-day window.

**Patterns to follow.** The `World` fake in `tests/unit/test_tenant_verify_aws.py`. The resource shapes in `infra/terraform/tenant/*.tf`.

**Test scenarios.**
- A converge of a new record creates roles, key, secrets, policies, Signer profile, ticket store, access point, and associations in KTD6 order and records every identifier.
- A converge after a crash between `CreateRole` and the record write adopts the existing role and records its ARN.
- A converge over an existing gateway token leaves the token value unchanged.
- An escalation key with no fingerprint fails with the repair command and reads no secret value.
- A KMS key policy step that runs before the worker role exists is not reachable, because the step order places roles first.
- An update that changes `config_repository` rewrites the publisher and claims probe trust, writes a marker for the new value, and keeps the old marker.
- Suspend attaches `tenant-suspended` to the four external trust roles and the gateway token deny, and resume removes those two and leaves the `TokenIssueTime` deny in place.
- Revoke writes the `TokenIssueTime` deny on every tenant role with the given cutoff, and a second revoke overwrites the cutoff.
- Remove deletes roles after detaching policies and leaves the KMS key and ticket bucket in place.
- Purge before the recorded window ends refuses and names the date it becomes allowed.
- `aws_destroy` with one active registry tenant removes that tenant before the Terraform destroy starts.

**Verification.** `inv ci` passes.

### U5. In-VPC lifecycle task

**Goal.** An ECS one-shot writes audit events and drives a tenant's schedules and executions.

**Requirements.** R7, R11, R13, R17. KTD12, KTD13.

**Dependencies.** U3 (task definition and role).

**Files.**
- `scripts/tenant_lifecycle_task.py` (new entrypoint)
- `scripts/platform_deploy.py` (reuse `run_task`)
- `scripts/intake.py` (`install_schedule` honors the disable marker)
- `services/orchestration/tenant_jobs.py` (resume path leaves a disabled tenant paused)
- `tests/unit/test_tenant_lifecycle_task.py` (new)

**Approach.** Subcommands per KTD13. `pause-schedules` writes a disable marker in Postgres that the tenant's Slack resume button cannot clear, and `install_schedule` in `scripts/intake.py` leaves a schedule paused while the marker exists. `signal` records the `tenant_disabled` suspension state for each run it signals. `terminate` signals `tenant_lifecycle=removing`, waits a bounded time for each run to close, and then performs the KTD12 bookkeeping for each closed run. `purge-data` deletes the tenant's operational Postgres rows, LiteLLM team, `/tenants/<t>`, and index directory, and keeps `audit_events` rows.

**Patterns to follow.** The `schedule-bootstrap` one-shot. `services/orchestration/tenant_jobs.py` near lines 626 to 638 for the pause row.

**Test scenarios.**
- `pause-schedules` pauses both the intake and the reap schedule, and the Slack resume path leaves them paused while the marker exists.
- A worker start for a disabled tenant does not unpause its schedules.
- `list-executions` returns only runs on the tenant's queues.
- `terminate` settles the work claim, writes execution state `tenant_removed`, deletes the run model key, and writes an audit row for each run it closed.
- `terminate` reports runs that did not close within the bound and exits non-zero.
- `audit` writes one `audit_events` row with actor, tenant, transition, and record version.
- `purge-data` removes the tenant's run rows, LiteLLM team, `/tenants/<t>`, and index directory, and leaves every `audit_events` row for the tenant.

**Verification.** `inv ci` passes.

### U6. Workflow tenant-state checkpoints

**Goal.** A run parks at its next stage transition when its tenant is disabled, and closes at its current point when its tenant is removed.

**Requirements.** R9, R11. KTD12.

**Dependencies.** None.

**Files.**
- `services/orchestration/suspension.py` (`SuspendReason.TENANT_DISABLED`, `ResumeOn.TENANT_ENABLED`)
- `services/orchestration/temporal_workflows/draft_pull_request.py` (signal handler, check at each `self._stage` assignment)
- `services/orchestration/temporal_workflows/suspendable.py`
- `tests/unit/test_draft_pull_request_workflow.py` or the existing workflow test module

**Approach.** One helper runs before every stage assignment, and every suspension wait condition also observes the stored state. Neither the `tenant_disabled` park nor the removal close schedules an activity (KTD12).

**Execution note.** Write the workflow tests first against the Temporal test environment, since the replay preflight depends on the signal shape.

**Test scenarios.**
- A disabled signal during `implementation` parks the run before `push_branch` with reason `tenant_disabled` (AE4).
- An enabled signal resumes the parked run at the stage it parked before.
- A removing signal closes a `tenant_disabled` parked run with outcome `tenant_removed` while no worker polls the tenant's activity queue.
- A removing signal closes a run parked for `awaiting_review` without waiting for its review.
- A removing signal cancels a run blocked inside the implementation child workflow after scale to zero and closes it.
- A run that receives no signal follows the unchanged stage sequence.
- A parked run from the prior build replays on the new build.

**Verification.** `inv ci` passes and `scripts/replay_parked.py` replays the existing fixtures.

### U7. Registry-aware deployer

**Goal.** The deployer renders and scales tenants from the registry and never revives a disabled tenant.

**Requirements.** R7, R10, R18, R21. KTD9, KTD10, KTD11, KTD17.

**Dependencies.** U2, U3.

**Files.**
- `scripts/eks_deploy_task.py` (inputs load near line 1365, rollout near lines 384 to 402, scale down and up near lines 1252 to 1295, `expand` near lines 1216 to 1223, new `teardown-tenant`)
- `scripts/eks_deploy.py` (drop host-side `--omit-secret` for tenants)
- `scripts/eks_render.py`, `scripts/tenant_render.py`
- `docker/eks-deployer/` (boto3)
- `tests/unit/test_eks_render.py`, `tests/unit/test_off_hours_scale.py`, deployer task tests

**Approach.** Read tenants through `merged_tenants()` at every command. Hold the `eks-deploy` Lease under KTD9 from before apply until the rollout ends.

**Test scenarios.**
- A disabled tenant renders replicas 0 on every tenant deployment and its warm pools, with no off-hours annotation (AE1).
- `scale-up` after a disable leaves the tenant at zero.
- `scale-up` with a registry read error restores annotated deployments and logs the failure.
- Two concurrent deploys serialize on the Lease, and a Lease past its duration is taken over.
- `teardown-tenant` deletes the three namespaces, the tenant PVs, and the tenant's gateway Route 53 record, and leaves other tenants untouched.
- An empty registry renders the `DEPLOY_INPUTS` tenants unchanged.

**Verification.** `inv ci` passes and a local `k8s_render` diff for adp shows only the limit changes from U1.

### U8. Runtime registry readers

**Goal.** Tenant-aware platform services learn tenant changes from the registry without a pod roll.

**Requirements.** R7, R18. KTD11, KTD14.

**Dependencies.** U2, U3.

**Files.**
- `services/orchestration/webhook/tenants.py` (bundle refresh loop)
- `services/orchestration/sandbox_template_writer.py` (near lines 183 to 193, scale disabled warm pools to zero, delete templates of removed tenants)
- `services/orchestration/task_queues.py` (`workflow_task_queues` from the registry)
- `services/orchestration/worker.py` (start a `Worker` for each new queue and add it to the heartbeat and shutdown sets)
- `scripts/validation_job.py` (near lines 61 to 66), `scripts/webhook_eks_render.py` (near lines 206 to 218)
- `services/repository_intelligence/token_secrets.py` and its tenant discovery
- `services/integration/image_policy.py` (merge tenant Signer profiles)
- tests beside each module, including `tests/unit/test_webhook_tenants.py`

**Approach.** Each reader reads through `merged_tenants()`, refreshes on its existing interval or the registry refresh interval, and keeps its last good list on a read failure, apart from repository intelligence, which drops a tenant whose record is no longer active.

**Test scenarios.**
- The webhook refuses a signed delivery for a tenant whose record turned disabled after one refresh.
- The workflow worker adds the queue of a newly onboarded tenant without a restart and keeps polling a disabled tenant's queue.
- The template writer scales a disabled tenant's warm pools to zero and deletes a removed tenant's templates.
- Repository intelligence rejects a removed tenant's token after one refresh.
- Image admission verifies a signature from a profile present only in the record.

**Verification.** `inv ci` passes.

### U9. Lifecycle commands

**Goal.** `inv tenant-*` commands drive each transition in order, with audit, verification, and resumable failure.

**Requirements.** R1, R2, R6 to R13, R17. KTD4, KTD6, KTD8, KTD12, KTD13.

**Dependencies.** U4, U5, U6, U7.

**Files.**
- `tasks/tenant_lifecycle.py` (new): `tenant-create`, `tenant-update`, `tenant-disable`, `tenant-enable`, `tenant-terminate-runs`, `tenant-remove`, `tenant-purge`, `tenant-show`, `tenant-list`, `tenant-break-lease`
- `tasks/__init__.py` (collection)
- `tests/unit/test_tenant_lifecycle_tasks.py` (new)

**Approach.** Every command takes the lease, writes desired state, converges, verifies, writes observed state, and releases the lease. A re-run re-drives every step and never short-circuits on desired state. `tenant-create` prints a readiness report naming unset secrets and the workloads they block. `tenant-disable` follows the disable sequence, including the second `signal` pass after the longest reader refresh interval, and takes `--drain-seconds`, defaulting to the platform activity start-to-close bound. Remove and purge require `--confirm <t>`.

**Test scenarios.**
- `tenant-create` on a new name writes the record, converges, deploys, verifies, and ends with the record `active` and a readiness report listing unset secrets.
- `tenant-update --set` of an allowlisted setting writes a new generation and runs a deploy, and a disabled tenant's update writes the record without rendering it active.
- `tenant-disable` re-run after a failed deploy re-runs the deploy and the zero-pod check.
- `tenant-enable` on a removed tenant refuses.
- `tenant-remove` on an active tenant refuses and names disable as the next step.
- `tenant-remove` with open executions refuses and lists them (AE5).
- `tenant-create --abandon` moves the record to `removing` and deletes created resources in reverse order.
- Every transition invokes the lifecycle task `audit` at its start and at its completion, each with the record version.
- A run started after the first disable `signal` pass parks with reason `tenant_disabled` after the second pass.
- The `TokenIssueTime` cutoff that `tenant-disable` writes is not earlier than its zero-pod verification.

**Verification.** `inv ci` passes.

### U10. Registry import and verification

**Goal.** adp and beta records are imported and verified from the registry without changing Terraform ownership.

**Requirements.** R19, R20, R21. KTD21.

**Dependencies.** U1, U8, U9.

**Files.**
- `tasks/tenant_lifecycle.py` (`tenant-import`, `tenant-import --diff`, `tenant-import --adopt`)
- `scripts/tenant_verify_aws.py` (tenant list through `merged_tenants()`, checks for boundary, tags, suspension state)
- `docs/operations/tenant-migration.md` (new runbook following the Migration Runbook Order)
- `tests/unit/test_tenant_import.py` (new), `tests/unit/test_tenant_verify_aws.py`

**Approach.** Import reads Terraform outputs and tfvars and writes records in `active` state with every generated identifier. `--diff` renders from the would-be records without writing. `--adopt` applies the boundary and tags to existing roles and runs only after the handoff.

**Test scenarios.**
- Import of a fixture output set produces records that render deploy inputs identical to the fixture `DEPLOY_INPUTS` apart from limit fields.
- `--diff` writes no object to the registry.
- `--adopt` refuses while Terraform state still holds the tenant's roles.
- Verify reads tenants from the registry and fails a disabled tenant that has a running pod.
- Verify fails an active tenant whose roles still carry `tenant-suspended`.

**Verification.** `inv ci` passes, and runbook steps 1 to 5 complete against the agentic-platform account.

### U11. Documentation

**Goal.** Documentation describes the registry-based lifecycle and the platform-only limits.

**Requirements.** R1, R14, R17.

**Dependencies.** U10, U12.

**Files.**
- `infra/terraform/examples/private-bedrock/README.md`, `docs/config/tenants.md`, `docs/operations/everyday.md`, `docs/local-to-aws-mapping.md`, `docs/architecture.md`
- `CHANGELOG.md` (breaking entry under 0.3.0)

**Test expectation.** none, documentation only.

**Verification.** The docs name every `inv tenant-*` command and no longer describe `var.tenants`.

### U12. Terraform handoff

**Goal.** Terraform stops managing adp and beta tenant resources with zero replacement or deletion.

**Requirements.** R20. KTD18, KTD19, KTD21.

**Dependencies.** U10.

**Files.**
- `infra/terraform/examples/private-bedrock/migrations.tf` (new `removed` blocks)
- `infra/terraform/examples/private-bedrock/tenants.tf`, `container-services.tf`, `eks.tf` (delete the tenant module and per-tenant blocks, empty `local.tenants`)
- `infra/terraform/examples/private-bedrock/variables.tf` (KTD19 refusal)
- `scripts/terraform_plan_gate.py` (new JSON plan gate)
- `tests/unit/test_terraform_plan_gate.py` (new), matching `tests/*.tftest.hcl`

**Approach.** The plan gate takes the plan JSON and a tenant address prefix list and applies the KTD18 rule.

**Test scenarios.**
- The gate passes a plan with only `forget` for `module.tenant` and fails a plan with one `delete`.
- The gate passes an `aws_ecs_task_definition` replacement and fails any other replacement.
- `tenants = { adp = {...} }` fails validation.

**Verification.** `inv terraform-test` passes and runbook steps 6 and 7 complete against the agentic-platform account.

## Verification Contract

- `inv ci`, `inv sast`, and `inv terraform-test` pass in parallel. `inv go-test` runs only if Go changes.
- `gitnexus impact` runs on every edited symbol, and `gitnexus detect-changes -r agentic-development-platform` runs before handoff.
- Every Terraform plan in the runbook passes `scripts/terraform_plan_gate.py`.
- Live in the agentic-platform account with `--profile agentic-platform`, a scratch tenant named `adpscratch1` goes through create, a ticket run, disable during a run (AE4), enable, terminate, remove, and purge. The name stays burned afterwards by design.
- adp completes a ticket run after migration, and the local stack completes a ticket run end to end.
- Every AWS step is recorded in `aws-deploy-checklist.md`.

## Definition of Done

- R1 to R21 have passing tests or recorded live evidence.
- adp and beta run from registry records, and `var.tenants` refuses entries.
- The scratch tenant lifecycle completed with audit rows for each transition.
- All Verification Contract checks pass.
- The commit message for ADP-194 is handed to the user.

## Open Questions

- Per-tenant `shared_secrets` opt-in. Default: carry each shared secret as a principal tag `shared-secret-<name>=true` on tenant `worker` roles only, matched in the shared secret's resource policy together with the KTD2 `tenant-role` selector, with the tag key protected by the boundary. The alternative is dropping per-tenant shared secrets if neither adp nor beta uses them.
- Onboarding during the off-hours sleep window starts the tenant at night. Default: `tenant-create` renders the tenant asleep when the sleep window is active.

## Sources

- Research dossiers in the session files folder: `repo-research.md`, `best-practices.md`, `spec-flow.md`.
- `infra/terraform/tenant-config-store/policies.tf` lines 145 to 160, registry write deny.
- `scripts/eks_deploy_task.py` lines 1216 to 1295, off-hours `expand`, `scale_down`, `scale_up`.
- `services/orchestration/task_queues.py` lines 45 to 51, workflow worker queues.
- `services/orchestration/suspension.py` line 21, `SuspendReason`.
- `scripts/aws_destroy.py` line 326, existing `terraform state rm` use.
- AWS IAM condition keys reference for `aws:TokenIssueTime` and Pod Identity session tags.
