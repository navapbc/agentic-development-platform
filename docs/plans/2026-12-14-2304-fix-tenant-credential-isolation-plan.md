---
title: Tenant Credential Isolation and Platform Tenant Management - Plan
type: fix
date: 2026-12-14
deepened: 2026-12-14
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Tenant Credential Isolation and Platform Tenant Management - Plan

## Goal Capsule

- **Objective.** A tenant cannot affect another tenant, the platform, or its own limits, approvals, disable state, or audit trail, and platform administrators manage every tenant from Slack without a workstation, with no secret passing through Slack or GitHub.
- **Means.** Tenant workloads keep only tenant-scoped credentials and call platform-held authority through services that derive the tenant from verified identity (KTD2, KTD3), and an ECS management plane runs all tenant administration (KTD12).
- **Authority.** The Product Contract below wins on behavior. Key Technical Decisions win on mechanism. Units never override either.
- **Stop conditions.** Stop and report when a unit would need to hand any platform credential to a tenant namespace or tenant role, when an AWS or Temporal capability the plan assumes (Assumptions) is unavailable, or when the regression check cannot express a requirement.
- **Execution profile.** One PR, built unit by unit. No consumers run this version, so adp and beta are destroyed and re-onboarded and nothing migrates in place. Pushes to this repository are on hold, so commits stay local until the user releases them.
- **Who finishes.** `ce-work` implements and verifies locally. The user runs every commit and the AWS steps the deploy checklist lists.

---

## Product Contract

### Summary

Tenant workers stop holding the LiteLLM master key, the shared platform database role, the coordination and attestation secrets, the shared Langfuse keys, and unscoped Temporal, evidence, and metadata access. Each tenant gets its own database role under row-level security, its own Temporal namespace behind a server authorizer, and LiteLLM keys bound to its team. Two platform services in the cluster, a tenant broker and the coordination service, hold the platform authority tenants used to hold and answer only for the tenant the caller's verified identity names. A management plane on ECS runs onboarding, update, disable, enable, remove, purge, and limit grant decisions as platform workflows that administrators start from Slack. Tenants upload their configuration and secrets to their own S3 prefix through a platform-created per-tenant upload role that trusts the principals named at onboarding, and publish images from their own project repository CI. A regression check fails the build when a platform credential reaches a tenant again.

### Problem Frame

Tenant workloads run platform code that performs platform-level work in-process, so they were handed platform credentials. The activity worker mounts `litellm_master_key`, `database_platform_app`, `coordination_shared_secret`, and `review_attestation_secret` (`infra/terraform/examples/private-bedrock/tenants.tf`), and the triage gate engine inherits that environment as a subprocess (`services/orchestration/gates/gate_engine.py`). With those, a tenant can raise any tenant's LiteLLM budget, approve its own limit grants, delete its disable marker, rewrite audit events, add itself to the platform administrator approver groups, act as any tenant toward coordination, forge unsigned review attestations, pre-write another tenant's Object Lock evidence keys, publish shared Langfuse prompts, and signal or terminate any tenant's workflows in the shared Temporal namespace. Administrator decisions also execute inside the tenant's own worker, because the inbound webhook forwards an administrator's click to the tenant task queue (`services/orchestration/alert_actions.py`). Administrators cannot run workstation commands, and nothing on the platform side can reach EKS-resident services such as LiteLLM, so there is no platform place to move this authority today. Several plan security reviews missed this.

### Requirements

**Isolation**
- R1. No tenant namespace, pod, process, or tenant IAM role holds or can obtain a platform credential, including the LiteLLM master key, any platform database role, the coordination or attestation secrets, platform Langfuse keys, platform KMS keys, or Temporal access beyond its own namespace.
- R2. Every credential a tenant holds reaches only that tenant's data and resources: its database rows, its Temporal namespace, its LiteLLM team, and its own S3 prefixes, ECR prefix, and Signer profile.
- R3. A platform service that acts for a tenant derives that tenant from the caller's verified workload identity and ignores any tenant named in the request.
- R4. Every model call a tenant makes, inside or outside a run, spends against that tenant's team budget, a run key cannot exceed its run budget, and both limits hold under concurrent requests.
- R5. Platform-owned state is writable only by platform identities. That covers limit grant decisions, disable markers, administrator approver groups, audit records of platform actions, review trust root changes, and the review verdict verification result.
- R6. Tenant-supplied code, such as gate engines and sandbox images, runs with no credential beyond the run's own model key.

**Administration**
- R7. Platform administrators onboard, update, disable, enable, remove, and purge tenants, and approve or deny limit grants, from the administrators' Slack channel, with no secret passing through Slack and no workstation command required.
- R8. The administrator's only onboarding inputs are the tenant name and the tenant's upload identity, the IAM user and role ARNs the tenant's upload role trusts and the source identities allowed for principals in other AWS accounts. Everything else comes from the tenant's uploaded configuration.
- R9. Remove and purge require a platform-configured number of distinct administrators, 2 by default in AWS and 1 in the local stack, and record every approver and the required count.
- R10. Every administrator action executes in the platform management plane under platform identities and is audited with the administrator's identity.
- R11. An engineering fallback command starts the same platform-side operation and records the operator's verified AWS identity.

**Tenant configuration and secrets**
- R12. In AWS, a tenant's configuration bundle and secrets file reach the platform only by upload to the tenant's own S3 prefix by the people its upload identity admits, encrypted with the tenant's KMS key. Neither passes through GitHub or Slack.
- R13. The platform validates each uploaded bundle before activating it, an invalid bundle never becomes active, and the tenant learns the result.
- R14. The platform imports an uploaded secrets file into Secrets Manager under the tenant's path and deletes the uploaded object.
- R15. In the local stack, a tenant's configuration and secrets come from `config/local/tenants/<tenant>/` and `config/local/tenants/<tenant>.env`.

**Tenant images**
- R16. A tenant's project repository CI can push and sign the tenant's images without a second repository once the tenant's configuration opts that repository in. The platform verifies the tenant controls the repository and that no other tenant claims it, admits the first 50 repositories per tenant without administrator approval, and requires administrator approval for each one after that.
- R17. A tenant's images are signed only with that tenant's own Signer profile, and pull-time scan, digest, and signature verification is unchanged.

**Assurance**
- R18. A check in renders, Terraform tests, and CI fails when any platform credential, platform secret path, platform key, platform database grant, or cross-tenant Temporal permission reaches a tenant namespace or tenant role. It allows only listed tenant credentials, so a new credential fails until it is classified.
- R19. The local stack enforces the same isolation boundaries, with local substitutes where an AWS mechanism has no local equivalent.
- R20. adp and beta run as tenants onboarded through the management plane, and no Terraform configuration defines a tenant.

### Acceptance Examples

- AE1. Covers R1, R18. Given a render of any tenant's namespaces, when the check runs, then no container env, envFrom source, volume, or SecretProviderClass object names a platform secret, and a deliberately added `LITELLM_MASTER_KEY` fails the check with the namespace and key named.
- AE2. Covers R2. Given adp's database role, when it selects from `limit_grants`, then it sees only adp's rows, and an `UPDATE` setting `state='approved'` fails.
- AE3. Covers R3. Given a coordination request from beta's activity worker that names `tenant: adp`, when the service handles it, then the claim is recorded for beta.
- AE4. Covers R2. Given beta's Temporal identity, when it signals a workflow in the `tenant-adp` namespace or sends `tenant_lifecycle` in its own namespace, then the server refuses both.
- AE5. Covers R7, R9. Given one administrator approves removing beta in AWS with the default setting, when the request is checked, then removal waits for a second, different administrator and the audit records both.
- AE6. Covers R12, R14. Given a person beta's upload identity admits uploads `secrets.env`, when the management plane processes it, then each listed key becomes a Secrets Manager value under beta's path and the uploaded object no longer exists.
- AE7. Covers R16. Given beta's bundle opts in a repository its `GITHUB_TOKEN` can push to and no tenant claims, when the bundle activates, then that repository's publishing workflow can assume beta's CI role on an allowed ref, and a 51st repository waits for administrator approval.
- AE8. Covers R4, R6. Given a tenant gate engine runs for a run, when it reads its environment, then it finds only the run key, and a request beyond the run budget fails.

### Key Decisions

- KD1. Tenants never hold platform-level access, with no exceptions. Governs R1, R2, R3, R4, R5, R6. (session-settled: user-directed, chosen over isolating only the LiteLLM master key and database credential first, because any platform authority in a tenant is a security hole.)
- KD2. Administrators work only from Slack, with a workstation command as an engineering fallback. Governs R7, R10, R11. (session-settled: user-directed, chosen over administrators running `inv` commands, because administrators cannot run them.)
- KD3. Tenant configuration lives only in S3, uploaded through a platform-created per-tenant upload role that trusts named IAM principals, with no GitHub config repository. Governs R8, R12, R13, R15. (session-settled: user-directed, chosen over a GitHub config repository with a publishing workflow and over a cross-account upload role or one-time upload links, because tenant config is kept out of Git and uploads are attributed to named people. The upload role trusting named principals replaced an Identity Center permission set because the platform may run in a managed sub-account of a company organization where Identity Center cannot be administered and approvals from the organization are unavailable, and clients may run the same way. Identity Center roles need an account principal and a permission-set grant from the organization, so they are refused. Identity Center and OIDC or SAML federation are deferred until a deployment can test them.)
- KD4. No secret passes through Slack or GitHub. Governs R7, R12, R14. (session-settled: user-directed, chosen over entering secrets in a Slack modal or uploading them from CI.)
- KD5. Remove and purge need a configurable number of distinct administrators, 2 in AWS and 1 locally. Governs R9. (session-settled: user-directed, chosen over a single administrator, because one compromised Slack account could destroy a tenant.)
- KD6. CI works from the tenant's project repository, opted in through tenant config with platform verification, automatic for 50 repositories and administrator-approved beyond. Governs R16. (session-settled: user-directed, chosen over a separate image repository, over administrator approval of every repository, and over a limit of 100, because tenants must not need two repositories and 50 keeps a margin under the IAM trust policy size limit.)
- KD7. Tenants keep signing their own images with their own Signer profile. Governs R17. (session-settled: user-directed, chosen over platform signing, because a tenant signature only satisfies its own prefix and platform signing adds a delay and a preflight service.)
- KD8. adp and beta are destroyed and re-onboarded, with no in-place migration and no credential rotation. Governs R20. (session-settled: user-directed, chosen over draining runs and rotating exposed credentials, because no consumer runs this version and no credential left the user's control.)
- KD9. The management plane runs on ECS. Governs R7, R10. (session-settled: user-approved, chosen over Lambda, because lifecycle steps wait on deploys, IAM propagation, and run drains beyond Lambda's 15 minute limit.)
- KD10. The tenant lifecycle plan `docs/plans/2026-12-14-1953-feat-tenant-onboarding-outside-terraform-plan.md` folds into this plan, keeping its registry, deployer, runtime readers, workflow checkpoints, and platform-only limits and dropping its Terraform handoff, migration, and config repository. Governs R7, R20. (session-settled: user-approved, chosen over finishing the lifecycle plan first, because its management surface assumed workstation commands.)

### Scope Boundaries

**Non-goals**
- Rotating platform credentials as an exposure response (KD8). The new derivation secret and new per-tenant credentials are created fresh.
- Changing the coding sandbox isolation, which already holds no worker secret and no service account token.
- Migrating in-flight runs or Temporal history from the `default` namespace.
- A web UI for administration.
- Restricting `ecr:GetAuthorizationToken` and `signer:GetRevocationStatus`, which AWS offers only on `*`. Image pulls stay bounded by repository grants, and revocation status is public verification data.

**Considered and not built**
- A shared Temporal namespace with a task-queue authorizer. Tenant code calls schedules, updates, queries, signals, and terminates by workflow ID, which an authorizer cannot map to a tenant without a lookup. Evidence that tenant code needed only activity APIs would change this.
- Moving every tenant database write behind a service API. Row-level security with per-tenant roles covers tenant-owned tables, and only platform decisions move behind services. A table that cannot carry a tenant column would change this.
- A dedicated Step Functions orchestrator. A platform Temporal namespace already provides durable workflows. A need to repair Temporal itself through the management plane would change this.

### Deferred to Follow-Up Work

- A CI identity for tenants on GitHub Enterprise Server or GHE.com beyond name-bound `sub` trust, which AWS does not evaluate `repository_id` for.
- Platform-side preflight of tenant sandbox images. The preflight stays advisory on the tenant's workstation or CI, and pull-time checks enforce scan, digest, and signature.

### Success Criteria

- Live probes from inside each tenant's worker, review worker, MCP gateway, and gate pod fail to read any platform secret, to see another tenant's database rows, to call LiteLLM admin routes, to signal another namespace, and to send a platform-only signal.
- An administrator onboards a tenant from Slack with only a name and an upload identity, the tenant uploads a bundle and secrets, and a ticket run completes end to end in AWS and locally.

---

## Planning Contract

### Key Technical Decisions

**Identity and trust**
- KTD1. Tenant workloads are tenant-controlled. Any check that runs inside a tenant process is advisory, and enforcement sits only at platform-held points, which are Postgres grants and row-level security, the Temporal authorizer, LiteLLM key and team budgets, IAM, and the platform services. Implements R1, R5, R6.
- KTD2. One workload identity verifier library, extracted from `services/slack_poster/auth.py`, serves every platform service. Pods present a projected service account token with a per-service audience, verified by TokenReview, which maps `system:serviceaccount:tenant-<t>:<workload>` to tenant `<t>`. ECS and Lambda platform callers present an AWS outbound web identity JWT from `sts:GetWebIdentityToken`, verified against the AWS issuer's JWKS, whose subject is the calling IAM role. The local stack's Compose services present tokens from a local issuer whose key exists only in the local platform env. The MCP gateway gets its own service account and Pod Identity role so identity never needs a pod name prefix. The AWS outbound issuer host joins the DNS firewall allowlist so verifiers can fetch its JWKS. The local stack generates its Postgres superuser password, LiteLLM master key, derivation secret, and local issuer key per install, and platform services refuse to start with any example value such as `change-me-locally`, because local pods can reach Compose services by address. Implements R3, R19.

**Platform authority tenants call**
- KTD3. A tenant broker runs in the `agentic-dev-platform` namespace, is the only workload that mounts `litellm_master_key`, and is the only LiteLLM admin caller. Its routes are:
  - issue or renew a run key
  - issue a tenant service key
  - read the caller's run and team budget
  - apply team limits, which management plane identities only may call
  - delete keys and teams, which management plane identities only may call
  - look up image scan status
  - fill the pull-through cache

  Budget and key reads use the master key scoped to the tenant the caller's identity names. Pods reach it through a ClusterIP Service and NetworkPolicy. The management plane reaches it through an internal NLB that admits only the management plane security group. Chosen over giving each tenant a LiteLLM team-admin key, because team-admin roles need a LiteLLM Enterprise licence and would still let a tenant raise its own budget. Implements R1, R3, R4.
- KTD4. Run keys derive from a dedicated `model_key_derivation_secret` held only by the broker, never from the master key, so a master key rotation does not change any run key. Every key the broker issues is scoped as follows:
  - **Team and routes.** It carries `team_id=<tenant>` and `allowed_routes: ["llm_api_routes"]`.
  - **Run keys.** The broker refuses an execution ID the database does not record for the caller's tenant.
  - **Tenant service key.** Each tenant gets one, issued at onboarding and stored in the tenant's secret path, for model calls with no execution ID. These are intake classification, the model path probe, CI repair, and alias resolution.
  - **Budget enforcement.** LiteLLM runs with `fail_closed_budget_enforcement` on.

  Implements R4.
- KTD5. The coordination service moves from ECS into the platform namespace on EKS, verifies callers with KTD2, takes the tenant from identity, and keys `side_effects` with a tenant column. `finalize_work_claim` and the sequencing writes from the activity worker and MCP gateway go through coordination or through the tenant's own database role under row-level security. Chosen over keeping coordination on ECS, because its only callers are pods, and on ECS it would need a new path to verify pod identity. Implements R3.
- KTD6. The triage gate engine stops running as an activity worker subprocess and runs as a gate pod with only the run key, as `scan` already does. Gate pods receive the run key through a per-pod Secret mounted as a file and deleted with the pod, not through pod env. Implements R6.

**Data isolation**
- KTD7. Each tenant has its own Postgres login role, with AWS connections authenticating through Aurora IAM database authentication on the tenant's worker role and local connections using a password from the tenant's local env. The schema enforces isolation as follows:
  - **Mapping.** A `tenant_db_roles(role_name, tenant)` table maps login roles to tenants.
  - **Policies.** Every tenant-keyed table has `FORCE ROW LEVEL SECURITY` and policies that compare the row's tenant with the tenant `tenant_db_roles` maps `current_user` to.
  - **Grants.** Grants sit on `NOLOGIN` group roles: `tenant_runtime` for tenant workers and `platform_service` and `platform_readonly` for platform processes.
  - **Platform-owned tables.** These are `limit_grants` decisions, `tenant_disables`, `_platform` approver groups, and a new `platform_audit_events`. Tenant roles get only `SELECT` on their own rows there, plus `INSERT` of `pending` limit grant requests under a `WITH CHECK` policy.
  - **Tenant audit rows.** Tenant roles hold only `SELECT` and `INSERT` on their own `audit_events` rows, so a tenant cannot rewrite its own trail.
  - **Role creation.** The bootstrap Lambda creates a `platform_admin` login, used only by the management plane's database activity, with `CREATEROLE` and `rds_iam` and `tenant_runtime` granted `WITH ADMIN OPTION` by the master user.

  `database/engine.py` gains an IAM token provider at connect time. The bootstrap Lambda's fixed `ROLE_KEYS` covers platform roles only, and the management plane creates tenant roles at onboarding. Chosen over one shared role that sets `app.tenant` per transaction, because a tenant controls its own session and could set another tenant's value. Implements R1, R2, R5.
- KTD8. Every table that lacks a tenant column gains one in the same migration that enables row-level security, because no data is migrated. That covers `task_snapshots`, `audit_events`, `side_effects`, `suspended_flows`, `usage_metrics`, and `run_file_impact`, and `executions.tenant` becomes `NOT NULL`. `run_file_impact` and `side_effects` move to composite keys that include the tenant. Administrator post columns move from `limit_grants` and `model_path_health` into a platform-owned `admin_posts` table. Implements R2, R5.
- KTD9. Evidence and audit objects move to `tenants/<t>/evidence/...` and `tenants/<t>/audit/...`. Tenant role policies condition writes on the `tenant` principal tag. Audit object reads use a stored `location` column like evidence already does. Platform audit events go to a `platform/audit/...` prefix that only platform roles write. Implements R2, R5.

**Temporal isolation**
- KTD10. Each tenant gets a `tenant-<t>` namespace, and governance runs in a `platform` namespace. The server image builds a custom `main` from `docker/temporal.Dockerfile` that registers a ClaimMapper and an Authorizer:
  - **Claim mapping.** The ClaimMapper verifies KTD2 tokens, sent as the client's authorization header, and caches each verified token until its expiry so polls and heartbeats do not repeat the review.
  - **Tenant identities.** The Authorizer admits a tenant identity only through an explicit API allowlist in its own namespace, and refuses every API the allowlist does not name. The allowlist is the tenant row of the authorization table below.
  - **Platform-only names.** The signal and update names `tenant_lifecycle`, the limit-resume trigger, and the review verification result are refused for tenant identities on `SignalWorkflowExecution`, `SignalWithStartWorkflowExecution`, `UpdateWorkflowExecution`, and `ExecuteMultiOperation`.
  - **Disable state.** Disable writes `agentic.disabled=true` into the tenant namespace's data, and the Authorizer refuses every tenant identity call to a namespace carrying it, read from the server's namespace registry cache.
  - **Platform identities.** It admits platform identities to every namespace.
  - **System worker.** The server deploys `internal-frontend` so its own system worker keeps working with an authorizer on.
  - **Shared workflow worker.** It runs one Temporal worker per tenant namespace plus the platform namespace, and reconciles that set from the tenant registry on the registry refresh interval.

  Chosen over a deny list, because Temporal task tokens are unsigned and any admitted API a tenant can aim at platform work, such as polling workflow tasks on the queue the platform worker shares, lets it run or complete platform logic. Implements R1, R2, R3.
- KTD11. Tenant clients obtain their Temporal token from a projected service account token with audience `temporal` and refresh it before expiry, and platform clients use their web identity JWT. The frontend keeps server TLS and stops relying on security group admission as identity. Implements R2, R3.

**Management plane**
- KTD12. The management plane is an ECS service, `tenant-admin`, that runs a Temporal worker on the `platform` namespace. Its activities run under per-purpose platform task roles. Every IAM role it creates carries the tenant permissions boundary and the `tenant` and `tenant-role` tags, which the boundary forbids changing. Workflows cover:
  - onboarding, update, disable, enable, remove, and purge
  - limit grant decisions
  - bundle activation
  - secrets import
  - CI binding reconciliation
  - the post-removal LiteLLM cleanup through the broker

  Lifecycle steps reuse `scripts/tenant_registry.py` as the state store and fold the `scripts/tenant_lifecycle_task.py` operations into activities. EKS changes go through the eks-deployer task under its `eks-deploy` Lease. Implements R7, R10.
- KTD13. The inbound webhook stays the single admission point for administrator clicks. Administrator posts and buttons are minted under a platform action key only the webhook and management plane hold. `_platform` approver groups are writable only by the webhook's platform role. The webhook re-checks the allowlist and starts the platform workflow, never a tenant-queue workflow. Onboarding opens a Slack modal that collects the tenant name, the trusted principal ARNs, and the allowed source identities, and refuses any other field. Remove and purge collect approvals until the configured count of distinct administrators is met. A platform-held administrator registry maps each administrator to a Slack user ID and to allowed AWS principal ARNs, and approvals count by administrator ID across Slack and the fallback, so one person counts once. The management plane posts to Slack through the Slack poster behind a second listener on the internal NLB, which verifies its web identity token through the KTD2 library. Implements R7, R8, R9.
- KTD14. `inv tenant-*` and `inv limit-grant` start the same platform workflows through a one-shot ECS task that receives a presigned `GetCallerIdentity` request and verifies the operator's identity before acting. The local equivalents start them directly against local Temporal. Implements R11.

**Tenant uploads and images**
- KTD15. The management plane creates one upload role per tenant at onboarding, `<prefix>-tenant-<t>-upload`, under the tenant boundary and tagged `tenant` and `tenant-role=upload`. Its trust policy names each trusted IAM user or role ARN directly as a principal, which in the platform account needs no other grant. A principal in another AWS account must also set an `sts:SourceIdentity` from the allowed list given at onboarding, so each upload is attributed to a person in CloudTrail. Onboarding refuses a wildcard, an account root, an Identity Center role, a platform-prefixed principal, a federated provider, an other-account principal without allowed source identities, and a trust policy over 2,048 characters. The role's inline policy admits only:
  - `s3:PutObject` under `tenants/<t>/uploads/`, with the tenant key required as the encryption key, and `kms:GenerateDataKey` on that key through S3
  - ECR push actions and `ecr:GetAuthorizationToken` for the tenant prefix
  - `signer:SignPayload` and `signer:GetSigningProfile` on the tenant's own Signer profile

  Bucket, key, and Signer policies identify the upload role by its tags and exact ARN. The role cannot read anything back. Upload events flow through EventBridge to an SQS queue the management plane consumes. The management plane validates a bundle with the existing tenant config validation and claims checks, then writes the active bundle under `tenants/<t>/` with a platform role. Tenant roles lose every write to the active prefix. Implements R12, R13, R14.
- KTD16. The management plane treats an uploaded `secrets.env` this way:
  - It accepts only keys in `TENANT_OWNED_SETTINGS` that are secrets.
  - It writes each to `<prefix>/tenants/<t>/<key>` in Secrets Manager.
  - It deletes the object by the version ID the S3 event names, so no noncurrent version remains, and a lifecycle rule on the uploads prefix expires current and noncurrent versions after one day as a backstop.
  - It reports refused keys to the tenant's channel by name only, never by value.

  Implements R14.
- KTD17. Each tenant gets a CI role, `<prefix>-tenant-<t>-ci`, with ECR push under its prefix and `signer:SignPayload` and `signer:GetSigningProfile` on its own profile. The role's trust is one statement for the GitHub OIDC provider whose conditions are:
  - `repository_id` equal to one of the tenant's bound repository IDs
  - `job_workflow_ref` matching `*/.github/workflows/agentic-image-publish.yml@<ref>` for each ref the tenant's config allows

  Every opted-in repository uses that one workflow file name, so the trust lists only numeric IDs and 50 bindings stay well under the default 2,048 character trust policy limit. On bundle activation the management plane:
  - resolves each opted-in repository to its `repository_id` with the tenant's `GITHUB_TOKEN`
  - confirms push permission
  - claims the repository for the tenant
  - rewrites the trust

  The first 50 bindings apply automatically, a constant in `services/tenant_admin/ci_bindings.py`. Each later binding waits for administrator approval in Slack and lands on an overflow role, `<prefix>-tenant-<t>-ci-<n>`, filled to the same 50. Activation reports each repository's role ARN to the tenant's channel. A reusable GitHub Action under `.github/actions/tenant-image-publish/` builds the image, runs the preflight, pushes, and signs. Chosen over one statement per repository and workflow pair, because each pair costs about 350 characters and fits only a handful per role. Implements R16, R17.
- KTD18. The GitHub config publisher role, the claims probe role, and their GitHub OIDC trusts are removed from `infra/terraform/tenant/publisher.tf`. The Signer profile trust moves to the upload role and the CI role. Implements R12, R17.

**Review, telemetry, and metadata**
- KTD19. `HmacAttestor` and `review_attestation_secret` are removed. Every tenant signs review verdicts with its own SSHSIG key. A platform verification workflow in the `platform` namespace, run by the shared workflow worker's platform-namespace worker, re-verifies each verdict from evidence and `review-trust-root.yaml` and delivers its result to the tenant run through the platform-only review verification update, which the run waits on before it advances. Trust root change records are written by the management plane. Implements R5.
- KTD20. Tenant pods export telemetry only to the platform collector, which holds the Langfuse keys. The collector's OTLP receiver requires a projected token with audience `telemetry`, and a processor overwrites the `tenant` resource attribute with the verified tenant before every exporter. Tenant pods load prompts from the release bundle's static prompts, and prompt publishing is a platform-only operation. Implements R1.
- KTD21. Tenant roles lose `inspector2:ListFindings`, `inspector2:ListCoverage`, and pull-through cache creation. The worker asks the broker for an image's scan status, and the broker fills the cache before a pull. Implements R1.

**Assurance and rollout**
- KTD22. The regression check is a default-deny inventory, `scripts/tenant_isolation_check.py`, run by `inv ci` and `inv terraform-test`. It lists every tenant credential the design allows and fails on anything else in three places:
  - **Renders.** In rendered AWS and local tenant manifests, every env, envFrom, volume, and SecretProviderClass object.
  - **IAM.** In Terraform plan JSON and in the management plane's templates, every tenant-tagged role statement, every permission set inline policy, every Pod Identity association whose namespace is a tenant namespace, which must name a role tagged for that tenant, and every resource policy statement that admits a tenant principal.
  - **Database.** In migrations, every grant to tenant group roles.

  `inv tenant-isolation-probe` runs the live negative probes the Success Criteria name from inside tenant pods. Implements R18.
- KTD23. adp and beta are removed from `var.tenants` and every per-tenant Terraform block, which leaves Terraform with no tenant definition. They are then onboarded through the management plane. The shared `default` namespace and the tenant use of `platform_app` are retired. Implements R20.
- KTD24. The remove and purge approver count is the platform setting `TENANT_DESTRUCTION_APPROVERS` in `scripts/config.py`, refused in tenant settings by the existing allowlist, with default 2 and the local `platform.env.example` value 1. Implements R9.
- KTD25. A run's limit values and usage come from platform sources. The workflow reads the run's limits, including approved grants, from the broker through a platform-namespace activity, and reads the run key's spend, call count, and token totals from LiteLLM through the broker, instead of the counts the tenant's implementation activity reports. Implements R4, R5.

### High-Level Technical Design

**Trust boundaries.** Tenant workloads reach platform authority only through platform services that verify identity.

```mermaid
flowchart TB
  subgraph Tenant["Tenant namespaces tenant-t"]
    AW[Activity worker]
    RW[Review worker]
    MCP[MCP gateway]
    GP[Gate and sandbox pods]
  end
  subgraph Platform["Platform namespace agentic-dev-platform"]
    TB[Tenant broker]
    CO[Coordination]
    WH[Inbound webhook]
    LL[LiteLLM]
    COL[Telemetry collector]
    SP[Slack poster]
  end
  subgraph ECS["Platform ECS"]
    MP[tenant-admin management plane]
    WW[Workflow worker]
  end
  T[(Temporal with authorizer)]
  DB[(Postgres with RLS)]
  S3[(Tenant config bucket)]
  AW -->|SA token| TB
  AW -->|SA token| CO
  AW -->|tenant role| DB
  AW -->|tenant namespace only| T
  RW -->|tenant role| DB
  AW --> COL
  GP -->|run key| LL
  TB -->|master key| LL
  WH -->|start platform workflow| T
  MP -->|web identity JWT via internal NLB| TB
  MP -->|web identity JWT via internal NLB| SP
  MP -->|platform roles| DB
  MP -->|platform namespace| T
  MP -->|platform role| S3
  WW -->|per-namespace workers| T
```

**Administrator action.** The webhook admits the click, and the management plane executes it.

```mermaid
sequenceDiagram
  participant A as Administrator
  participant S as Slack
  participant W as Inbound webhook
  participant T as Temporal platform namespace
  participant M as tenant-admin
  participant B as Tenant broker
  participant P as Slack poster
  A->>S: click Remove beta
  S->>W: signed interaction
  W->>W: verify Slack signature, platform action key, allowlist
  W->>T: record approval, start or signal TenantRemoveWorkflow
  T->>M: dispatch activities once approvals reach TENANT_DESTRUCTION_APPROVERS
  M->>B: delete beta keys and team (web identity JWT)
  M->>M: IAM, Secrets Manager, DB role, namespace, registry steps
  M->>P: post result to administrators and tenant channel (web identity JWT)
```

**Tenant upload.** Nothing a tenant uploads becomes active until the platform validates it.

```mermaid
sequenceDiagram
  participant P as Tenant person
  participant IC as Tenant upload role
  participant S3 as tenants/t/uploads/
  participant Q as EventBridge to SQS
  participant M as tenant-admin
  participant SM as Secrets Manager
  P->>IC: sign in with group membership
  IC->>S3: PutObject bundle.tar or secrets.env (tenant KMS key)
  S3->>Q: object created
  Q->>M: event
  alt bundle
    M->>M: validate, claims, CI bindings
    M->>S3: write active bundle under tenants/t/ (platform role)
  else secrets
    M->>SM: put allowed keys under tenant path
    M->>S3: delete upload
  end
  M->>P: result in tenant channel
```

**Temporal authorization.**

| Caller | Namespace | Admitted | Refused |
|---|---|---|---|
| Tenant `t` workload | `tenant-t` only, while not disabled | `PollActivityTaskQueue` on `agent-platform-t` and `agent-platform-review-t`, token-based `RespondActivityTaskCompleted`, `RespondActivityTaskFailed`, `RespondActivityTaskCanceled`, and `RecordActivityTaskHeartbeat` for tenant activity types, `StartWorkflowExecution`, `SignalWorkflowExecution`, `UpdateWorkflowExecution`, `QueryWorkflow`, `DescribeWorkflowExecution`, `GetWorkflowExecutionHistory`, `ListWorkflowExecutions`, `TerminateWorkflowExecution`, `UpdateWorkflowExecutionOptions`, schedule APIs, `DescribeNamespace`, `GetSystemInfo` | Every other API, including `PollWorkflowTaskQueue`, `RespondWorkflowTask*`, every `*ById` activity response, `ResetWorkflowExecution`, `StartBatchOperation`, activity pause, reset, and options APIs, namespace administration, platform-only signal and update names, and any call into a disabled namespace |
| Platform service or management plane | every namespace | All APIs its role needs | none |
| Server system worker | every namespace | Through `internal-frontend` | none |

### Assumptions

- IAM Identity Center is not assumed. The platform account may be a managed sub-account whose organization grants no approvals, so tenant uploads use platform-created roles that trust named IAM principals.
- Aurora IAM database authentication works for per-tenant login roles granted `rds_iam` on the existing cluster (`infra/terraform/aurora-postgresql/main.tf`).
- LiteLLM v1.113.3 honors `allowed_routes` and `fail_closed_budget_enforcement`.
- The Temporal server task on ECS can reach the private EKS API endpoint for TokenReview once the access entry and security group ingress in U8 exist.
- The Terraform AWS provider in the lock file (6.70.0) supports outbound web identity federation.
- Docker Desktop Kubernetes serves TokenReview and projected service account tokens for the local stack.

### Risks & Dependencies

| Risk | Mitigation |
|---|---|
| A custom Temporal server build must track upstream releases. | The custom `main` only registers options, the build reuses the pinned `TEMPORAL_VERSION`, and `inv go-test` covers the authorizer. |
| Turning on the authorizer can deny the server's own system worker. | `internal-frontend` ships in the same change and the local stack runs the same build. |
| Row-level security on hot tables adds per-row cost. | Policies compare a column to a cached `current_user` lookup with an index on `tenant` for every table, and the release validation reports slow queries. |
| Identity Center may be unavailable in a managed sub-account. | Uploads use platform-created roles that trust named IAM principals, which need no Identity Center and no approval from the organization. |
| Many components change in one PR. | Unit order keeps every unit green, and the regression check lists remaining violations until the last unit clears them. |
| Budget reservation under concurrency holds only while LiteLLM runs one replica or shares Redis across replicas. | LiteLLM stays at one replica until Redis is configured, and the release validation refuses more replicas without it. |
| The local stack hides AWS network gaps, as LiteLLM on `localhost` did. | Local Compose services reach the broker through its identity check, and the live AWS probes run before done. |

---

## Implementation Units

### Unit Index

| ID | Unit | Key files | Depends on |
|---|---|---|---|
| U1 | Isolation regression check | `scripts/tenant_isolation_check.py`, `tasks/__init__.py` | none |
| U2 | Workload identity library | `services/identity/`, `services/slack_poster/auth.py` | none |
| U3 | Tenant broker | `services/tenant_broker/`, `deploy/kubernetes/tenant-broker.yaml` | U2 |
| U4 | Tenant model calls through the broker | `services/orchestration/temporal_activities/bedrock.py`, `services/orchestration/gates/` | U3, U8 |
| U5 | Tenant-keyed schema and row-level security | `database/migrations/versions/`, `database/models/schema.py` | none |
| U6 | Per-tenant database roles and connections | `database/engine.py`, `infra/terraform/secret-store/functions/rotation.py` | U5 |
| U7 | Coordination in the platform namespace | `services/coordination/`, `deploy/kubernetes/coordination.yaml` | U2, U6 |
| U8 | Temporal namespaces and authorizer | `docker/temporal.Dockerfile`, `docker/temporal-server/`, `services/temporal_client.py` | U2 |
| U9 | Review verification and evidence layout | `services/review/`, `infra/terraform/tenant/evidence.tf` | U6, U8 |
| U10 | Telemetry and prompts without platform keys | `observability/telemetry.py`, `services/prompts/store.py` | none |
| U11 | Management plane and lifecycle workflows | `services/tenant_admin/`, `infra/terraform/container-services/` | U3, U6, U8 |
| U12 | Administrator actions from Slack | `services/orchestration/webhook/`, `services/integration/slack/` | U11 |
| U13 | Tenant uploads through a per-tenant upload identity | `services/tenant_admin/uploads.py`, `infra/terraform/tenant-config-store/` | U11 |
| U14 | Tenant CI image publishing | `services/tenant_admin/ci_bindings.py`, `.github/actions/tenant-image-publish/` | U12, U13 |
| U15 | Metadata and image admission scoping | `infra/terraform/examples/private-bedrock/image-governance.tf`, `infra/terraform/examples/private-bedrock/eks.tf` | U3 |
| U16 | Remove Terraform tenants, re-onboard, and verify | `infra/terraform/examples/private-bedrock/tenants.tf`, `scripts/tenant_verify_aws.py` | U1 to U15 |

```mermaid
flowchart TB
  U1 --> U16
  U2 --> U3 --> U4
  U8 --> U4
  U3 --> U15
  U2 --> U7
  U5 --> U6 --> U7
  U2 --> U8
  U6 --> U9
  U8 --> U9
  U3 --> U11
  U6 --> U11
  U8 --> U11
  U11 --> U12
  U11 --> U13 --> U14
  U12 --> U14
  U4 --> U16
  U7 --> U16
  U9 --> U16
  U10 --> U16
  U12 --> U16
  U14 --> U16
  U15 --> U16
```

### U1. Isolation regression check

**Goal.** A default-deny check fails whenever a platform credential, grant, key, or Temporal permission reaches a tenant namespace or tenant role.

**Requirements.** R18, R1. KTD1, KTD22.

**Dependencies.** None.

**Files.**
- `scripts/tenant_isolation_check.py` (new)
- `tasks/__init__.py` (wire into `inv ci` and `inv terraform-test`)
- `tests/unit/test_tenant_isolation_check.py` (new)

**Approach.**
1. Define the allowlist of tenant credentials: tenant-owned settings from `scripts/tenant_settings.py`, the tenant's own secret path, the tenant service key, run keys, and its own namespace token.
2. Scan rendered AWS and local tenant manifests from `scripts/eks_render.py` and `scripts/k8s_render.py`, tenant-tagged IAM statements in Terraform plan JSON and the management plane's policy templates, and grants to tenant group roles in migrations.
3. Ship a known-violations file listing today's findings. Each later unit deletes its entries, and U16 deletes the file.

**Execution note.** Land this first as a failing check whose known-violations list matches the audit, then shrink the list unit by unit.

**Patterns to follow.** `tests/unit/test_eks_render.py` render fixtures, `scripts/tenant_settings.py`.

**Test scenarios.**
- Covers AE1. A render with `LITELLM_MASTER_KEY` in a tenant worker env fails and names the namespace, workload, and key.
- A tenant SecretProviderClass object naming `database/platform-app` fails.
- A tenant-tagged role statement granting `secretsmanager:GetSecretValue` on a platform secret ARN fails.
- A migration granting `UPDATE` on `limit_grants` to `tenant_runtime` fails.
- A new env key absent from the allowlist fails until it is classified.
- A Pod Identity association binding `tenant-adp` to a role not tagged `tenant=adp` fails.
- A platform secret resource policy that admits tenant roles fails.
- A permission set inline policy granting a platform secret ARN fails.
- An entry in the known-violations list passes with a printed count of remaining violations.

**Verification.** `inv ci` runs the check and reports the audit's violations as known.

### U2. Workload identity library

**Goal.** Platform services verify pod and ECS callers with one library that yields a tenant or a platform principal.

**Requirements.** R3, R19. KTD2.

**Dependencies.** None.

**Files.**
- `services/identity/__init__.py`, `services/identity/kubernetes.py`, `services/identity/aws_web_identity.py`, `services/identity/local_issuer.py` (new)
- `services/slack_poster/auth.py` (use the library)
- `infra/terraform/examples/private-bedrock/main.tf` (outbound web identity federation), `infra/terraform/examples/private-bedrock/network.tf` (issuer host in the DNS firewall allowlist)
- `scripts/local_secrets.py` (new, generates local platform secrets per install), `compose.yaml`
- `deploy/kubernetes/mcp-gateway.yaml`, `scripts/tenant_render.py` (MCP gateway service account)
- `tests/unit/test_identity.py` (new), `tests/unit/test_slack_poster_auth.py`

**Approach.** Generalize `KubernetesTokenReview` and `WorkerIdentity` to a table of service accounts per namespace role. Add a verifier for AWS web identity JWTs that checks the issuer, audience, expiry, and role ARN against a configured platform role set. Add a local issuer that signs short-lived tokens with a key in the local platform env and a matching verifier. Each service declares its own audience.

**Patterns to follow.** `services/slack_poster/auth.py`, `scripts/eks_token.py`.

**Test scenarios.**
- A TokenReview for `system:serviceaccount:tenant-adp:activity-worker` with the service's audience yields tenant `adp`.
- A token whose review status lacks the audience is refused.
- A web identity JWT whose role ARN is the `tenant-admin` task role yields the platform principal `tenant-admin`.
- A web identity JWT signed by another key, expired, or for another audience is refused.
- The MCP gateway's own service account yields tenant `adp` with workload `mcp-gateway`.
- The Slack poster's existing identity tests still pass through the library.
- A platform service started with `LITELLM_MASTER_KEY=change-me-locally` refuses to start and names the setting.

**Verification.** The Slack poster runs unchanged on the library and the new verifiers pass their tests.

### U3. Tenant broker

**Goal.** One platform service holds the LiteLLM master key and answers tenants only for their own team and runs.

**Requirements.** R1, R3, R4. KTD3, KTD4.

**Dependencies.** U2.

**Files.**
- `services/tenant_broker/` (new server, routes, client)
- `services/integration/litellm_admin.py` (admin calls used only by the broker, derivation from the dedicated secret)
- `deploy/kubernetes/tenant-broker.yaml`, `deploy/kubernetes/aws/kustomization.yaml`, `deploy/kubernetes/aws/network-policies.yaml`, `deploy/kubernetes/local/kustomization.yaml`
- `infra/terraform/examples/private-bedrock/eks.tf`, `infra/terraform/secret-store/main.tf` (`model_key_derivation_secret`, broker Pod Identity, internal NLB admitting the management plane security group)
- `config/platform/litellm-config.yaml` (`fail_closed_budget_enforcement`)
- `tests/unit/test_tenant_broker.py` (new)

**Approach.** Routes issue or renew a run key, issue the tenant service key, read budgets, return image scan status, and fill the pull-through cache for the caller's tenant. Management-only routes apply team limits and delete keys and teams. Run key issue reads the execution's tenant from the database with the broker's platform role and refuses a mismatch. An alias conflict deletes the old key and issues a new one carrying the spent amount.

**Patterns to follow.** `services/slack_poster/server.py` for TLS, identity checks, and error codes.

**Test scenarios.**
- adp's worker requests a run key for an adp execution and receives a key with `team_id=adp` and `allowed_routes` of `llm_api_routes`.
- adp's worker requests a run key for a beta execution and is refused.
- A tenant identity calling apply team limits is refused, and the `tenant-admin` identity succeeds.
- A run key issued after a master key change matches the earlier derivation.
- A budget read returns only the caller's team spend.
- An image scan lookup returns the finding summary for an adp image and refuses a beta image.

**Verification.** The broker is the only workload that mounts the master key in rendered AWS and local manifests.

### U4. Tenant model calls through the broker

**Goal.** Tenant processes make model calls only with the tenant service key or a run key, and gate engines receive only the run key.

**Requirements.** R1, R4, R6. KTD4, KTD6, KTD25.

**Dependencies.** U3, U8.

**Files.**
- `services/orchestration/temporal_activities/bedrock.py`, `services/orchestration/model_path.py`, `services/model_gateway/llm_config.py`, `services/orchestration/langgraph/ci_repair.py`
- `services/orchestration/temporal_workflows/draft_pull_request.py` (limits and usage from platform sources)
- `services/orchestration/temporal_activities/implementation.py`, `services/orchestration/openhands_code_step.py`, `services/orchestration/tenant_jobs.py`, `services/orchestration/temporal_activities/limits.py`, `services/orchestration/temporal_activities/model_access.py`
- `services/orchestration/gates/gate_engine.py`, `services/orchestration/gates/pod_runner.py`, `services/orchestration/temporal_activities/gates.py`
- `deploy/kubernetes/aws/secret-provider-classes.yaml`, `scripts/eks_render.py`, `scripts/k8s_render.py`, `infra/terraform/examples/private-bedrock/tenants.tf`
- `tests/unit/test_bedrock_activities.py`, `tests/unit/test_gate_engine.py`, `tests/unit/test_litellm_admin.py`

**Approach.** Calls with an execution ID use the run key from the broker. Calls without one use the tenant service key. `read_run_limits` and the usage the budget check compares move to platform sources per KTD25. Budget reads and team limit application leave tenant code. The triage engine runs as a gate pod. Run keys reach gate pods through a per-pod Secret file. `litellm_master_key` and `REBAR_LLM_API_KEY` leave tenant mounts and the local tenant env.

**Execution note.** Start from failing tests that assert the absence of the master key in the worker environment and in gate pod specs.

**Patterns to follow.** The `scan` gate pod in `services/orchestration/gates/`.

**Test scenarios.**
- Covers AE8. A triage gate pod spec carries the run key as a mounted file and no env key with `KEY` or `SECRET` in its name.
- `invoke_model` with an execution ID sends the run key, and without one sends the tenant service key.
- The model path probe sends the tenant service key.
- A rendered adp worker has no `LITELLM_MASTER_KEY` and no `REBAR_LLM_API_KEY`.
- `read_period_budget` reads through the broker and makes no team update.
- A run whose implementation activity under-reports its call count still stops at `max_llm_calls`, because the workflow compares the call count the broker reads from LiteLLM.

**Verification.** U1's known violations for the master key are deleted and the check passes for them.

### U5. Tenant-keyed schema and row-level security

**Goal.** Every tenant-keyed row is visible and writable only to its tenant's role, and platform-owned state is writable only by platform roles.

**Requirements.** R2, R5. KTD7, KTD8.

**Dependencies.** None.

**Files.**
- `database/migrations/versions/0030_tenant_columns.py`, `database/migrations/versions/0031_row_level_security.py` (new, hand-written `op.execute` for roles, grants, and policies)
- `database/models/schema.py` (tenant columns, composite keys, `tenant_db_roles`, `admin_posts`, `platform_audit_events`)
- `services/orchestration/limit_grants.py`, `services/orchestration/model_path.py`, `services/orchestration/temporal_activities/persistence.py`, `services/coordination/idempotency.py`, `services/orchestration/file_impact_store.py`, `services/orchestration/suspension_store.py` (write tenant columns, move admin post columns)
- `tests/unit/test_schema.py`, `tests/integration/test_row_level_security.py` (new, against the local Postgres)

**Approach.** Add tenant columns to the six tables and make `executions.tenant` `NOT NULL` with no backfill, since databases are recreated. Create `tenant_runtime`, `platform_service`, and `platform_readonly` group roles and the `tenant_db_roles` mapping. Enable and force row-level security with policies keyed on the mapping. Grant tenants `SELECT` on their own platform-owned rows and `INSERT` of pending limit grant requests under `WITH CHECK`. Run migrations only through `inv db-migrate` or `inv db-reset`.

**Patterns to follow.** `database/migrations/versions/0028_tenant_disable.py` naming, the `_guard_host_apply` guard in `database/migrations/env.py`.

**Test scenarios.**
- Covers AE2. A login role mapped to adp selects `limit_grants` and sees only adp rows.
- Covers AE2. The adp role updating a limit grant to `approved` fails.
- The adp role inserting a pending limit grant for beta fails the `WITH CHECK`.
- The adp role deleting its `tenant_disables` row fails.
- The adp role writing `slack_approver_groups` with tenant `_platform` fails.
- Two tenants with the same issue key write `run_file_impact` rows without overwriting each other.
- The adp role updating or deleting one of its own `audit_events` rows fails.
- A `platform_service` role reads both tenants' executions.

**Verification.** `inv db-reset` applies the migrations in the `db-migrate` container and the integration tests pass against the local database.

### U6. Per-tenant database roles and connections

**Goal.** Each tenant process connects as its tenant's role and every platform process as a platform role.

**Requirements.** R1, R2, R19. KTD7.

**Dependencies.** U5.

**Files.**
- `database/engine.py` (IAM token provider, role per process)
- `infra/terraform/secret-store/functions/rotation.py`, `infra/terraform/secret-store/main.tf` (platform roles only)
- `infra/terraform/examples/private-bedrock/tenants.tf`, `infra/terraform/tenant-boundary/` (`rds-db:connect` for the tenant's own login role)
- `compose.yaml`, `scripts/k8s_render.py`, `config/local/platform.env.example`, `config/local/tenants/tenant.example.env` (local roles and passwords)
- `tests/unit/test_engine.py`, `tests/unit/test_k8s_render.py`

**Approach.** The engine selects IAM authentication when `DATABASE_IAM_AUTH` is set and builds a fresh token per connection. Local roles are created by the `db-migrate` container from the local env, and tenant pods receive only their own role's credentials. `DATABASE_URL` with credentials stops flowing through `agentic-platform-env`.

**Test scenarios.**
- With IAM authentication on, each new connection requests a token for the process's role.
- A rendered local adp worker carries adp's database role and no platform credentials.
- The local `db-migrate` run creates a login role per local tenant and maps it in `tenant_db_roles`.
- A tenant-tagged role statement grants `rds-db:connect` only on that tenant's database user.
- The `platform_admin` login creates a tenant login role, grants it `rds_iam` and `tenant_runtime`, and maps it, with no superuser involved.

**Verification.** U1's known violations for the database credential are deleted, and a local run completes with tenant workers on tenant roles.

### U7. Coordination in the platform namespace

**Goal.** Coordination answers only for the caller's tenant.

**Requirements.** R3, R5. KTD5.

**Dependencies.** U2, U6.

**Files.**
- `services/coordination/service.py`, `services/coordination/claims.py`, `services/coordination/idempotency.py`, `services/coordination/sequencing.py`
- `services/orchestration/coordination_client.py`, `services/orchestration/temporal_activities/implementation.py`, `services/orchestration/temporal_activities/pull_request.py`, `services/integration/mcp_gateway/tools.py`
- `deploy/kubernetes/coordination.yaml` (new), `infra/terraform/container-services/services.tf` (remove the ECS service), `compose.yaml`
- `tests/unit/test_coordination_service.py`

**Approach.** The service verifies a projected token with audience `coordination`, takes the tenant from identity, and drops the request tenant field. `coordination_shared_secret` is removed.

**Test scenarios.**
- Covers AE3. A request from beta naming adp records the claim for beta.
- A request without a valid token is refused with 401.
- `/claims/covering` returns only the caller's claims.
- A side effect key reserved by adp is not readable as a replay by beta.

**Verification.** The coordination secret is absent from every render and Terraform statement.

### U8. Temporal namespaces and authorizer

**Goal.** A tenant's Temporal identity reaches only its own namespace and cannot send governance signals.

**Requirements.** R1, R2, R3. KTD10, KTD11.

**Dependencies.** U2.

**Files.**
- `docker/temporal-server/main.go`, `docker/temporal-server/authorizer.go`, `docker/temporal-server/claim_mapper.go`, `docker/temporal-server/authorizer_test.go` (new)
- `docker/temporal.Dockerfile`, `docker/temporal-server-start.sh`, `docker/temporal-admin-tools.sh`, `scripts/temporal_deploy.py`, `infra/terraform/temporal-control-plane/` (internal frontend, namespaces)
- `infra/terraform/eks-cluster/` (access entry for the Temporal server task role bound to a ClusterRole that may only create tokenreviews, cluster endpoint ingress from the Temporal server security group)
- `services/temporal_client.py` (namespace per tenant, token refresh), `services/orchestration/task_queues.py`, `services/orchestration/worker.py` (one worker per namespace)
- `services/orchestration/webhook/server.py`, `services/orchestration/webhook/pr_events.py`, `services/orchestration/webhook/jira_events.py`, `scripts/tenant_lifecycle_task.py` (tenant namespace resolution)
- `compose.yaml` (local server on the same build, with a Docker Desktop kubeconfig limited to TokenReview for the local Temporal and coordination containers)
- `tests/unit/test_temporal_client.py`, `tests/unit/test_worker.py`

**Approach.** The custom `main` registers the ClaimMapper and Authorizer and otherwise mirrors upstream `cmd/server`. Platform-only signal and update names, and the tenant API allowlist, live in Go with a Python constant for the names that a unit test keeps equal. The workflow worker reconciles its per-namespace workers from the registry. Each tenant namespace and the `platform` namespace are created by the management plane at onboarding and by `inv temporal-deploy` for `platform`.

**Execution note.** Write the Go authorizer tests first, covering each row of the authorization table in the High-Level Technical Design.

**Test scenarios.**
- Covers AE4. A tenant beta claim signaling a workflow in `tenant-adp` is refused.
- Covers AE4. A tenant beta claim sending `tenant_lifecycle` in `tenant-beta` is refused.
- A tenant claim polling `agent-platform-adp` from beta is refused.
- A tenant claim calling namespace registration is refused.
- A tenant claim calling `PollWorkflowTaskQueue` on `agent-platform-adp` from adp is refused.
- A tenant claim calling `RespondActivityTaskCompletedById` is refused.
- A tenant claim sending `tenant_lifecycle` through `SignalWithStartWorkflowExecution` is refused.
- A tenant claim calling any API in a namespace whose data carries `agentic.disabled=true` is refused.
- A platform claim signals in any namespace.
- The Go and Python platform-only signal lists are equal.
- The workflow worker starts one worker per registry tenant namespace and the platform namespace, adds a worker when a tenant appears, and stops it when the tenant is removed.
- A second ClaimMapper call with the same token within its lifetime makes no new TokenReview.

**Verification.** `inv go-test` passes the authorizer tests and a local run completes in `tenant-<t>` with the authorizer on.

### U9. Review verification and evidence layout

**Goal.** No tenant can forge a review verdict or write another tenant's evidence.

**Requirements.** R2, R5. KTD9, KTD19.

**Dependencies.** U6, U8.

**Files.**
- `services/review/attestation.py`, `services/review/gate.py`, `services/review/evidence.py`, `services/orchestration/temporal_activities/review.py`, `services/orchestration/review_signing.py`
- `services/review/verifier.py` (new platform verification workflow and activity), `services/orchestration/worker.py` (platform-namespace registration)
- `infra/terraform/tenant/evidence.tf`, `infra/terraform/secret-store/main.tf`, `infra/terraform/examples/private-bedrock/tenants.tf`, `deploy/kubernetes/aws/secret-provider-classes.yaml`
- `scripts/tenant_verify_aws.py` (probe paths)
- `tests/unit/test_review_gate.py`, `tests/unit/test_signed_review.py`, `tests/unit/test_review_activities.py`

**Approach.** Delete `HmacAttestor`, its default, and `review_attestation_secret`. The run starts the verification workflow in the `platform` namespace through its platform worker and waits for the review verification update, per KTD19. A failed signature parks the run. Evidence and audit keys gain the tenant prefix, and audit rows store their object location.

**Test scenarios.**
- A verdict signed by adp's active key verifies, and the run advances.
- A verdict signed with an unknown key parks the run with reason `review_signature_invalid`.
- A tenant identity sending the review verification update is refused, and the run keeps waiting.
- An adp worker writing `tenants/beta/evidence/...` is refused by the policy condition.
- Audit reads resolve through the stored location.

**Verification.** The attestation secret is gone from every render, Terraform statement, and config example.

### U10. Telemetry and prompts without platform keys

**Goal.** Tenant pods neither hold Langfuse keys nor change shared prompts.

**Requirements.** R1. KTD20.

**Dependencies.** None.

**Files.**
- `observability/telemetry.py`, `services/prompts/store.py`
- `infra/terraform/container-services/collector-config.yaml.tftpl`, `deploy/kubernetes/` collector config (OTLP authenticator and tenant attribute processor)
- `infra/terraform/examples/private-bedrock/tenants.tf` (remove `direct_span_exports` keys from tenant roles), `scripts/k8s_render.py` (withhold Langfuse keys from tenant pods)
- `tests/unit/test_telemetry.py`, `tests/unit/test_prompt_store.py`

**Approach.** Tenant processes export only to the collector endpoint, and prompt loading in tenant processes reads the release bundle's static prompts.

**Test scenarios.**
- A tenant process with no Langfuse keys exports spans to the collector.
- The prompt store in a tenant process returns the static prompt and makes no Langfuse call.
- A rendered tenant pod has no Langfuse key.
- An OTLP export with no token is refused.
- A span from beta claiming `tenant=adp` is exported with `tenant=beta`.

**Verification.** U1's known violations for Langfuse are deleted.

### U11. Management plane and lifecycle workflows

**Goal.** Tenant onboarding, update, disable, enable, remove, and purge run as platform workflows on ECS.

**Requirements.** R7, R10, R20. KTD12, KTD24.

**Dependencies.** U3, U6, U8.

**Files.**
- `services/tenant_admin/` (new worker, workflows, activities for IAM, KMS, Secrets Manager, ECR, Signer, ticket store, EFS access point, Pod Identity, database role, Temporal namespace, LiteLLM team through the broker, eks-deployer launch)
- `scripts/tenant_registry.py`, `scripts/tenant_lifecycle_task.py` (operations become activities), `scripts/eks_deploy_task.py`
- `infra/terraform/container-services/services.tf`, `infra/terraform/container-services/services_iam.tf` (service, task roles, IAM create under the boundary condition)
- `compose.yaml` (local service)
- `tests/unit/test_tenant_admin_workflows.py`, `tests/unit/test_tenant_registry.py`

**Approach.** Each lifecycle workflow is one activity per resource that records identifiers in the registry record and is safe to re-run. Disable blocks at LiteLLM (team blocked), Postgres (role `NOLOGIN`), the Temporal authorizer (`agentic.disabled=true` in namespace data), and replica count before any signal. Onboarding finishes only after `DescribeTaskQueue` shows a workflow poller in the new namespace. Remove and purge gather approvals up to `TENANT_DESTRUCTION_APPROVERS`.

**Patterns to follow.** `scripts/tenant_registry.py` conditional writes, `scripts/eks_deploy_task.py` Lease, `services/orchestration/temporal_workflows/` versioning.

**Test scenarios.**
- Onboarding `gamma` creates each resource once and records it, and a re-run creates nothing new.
- Disable of beta blocks the LiteLLM team, sets the role `NOLOGIN`, and marks the namespace disabled before sending any signal.
- Covers AE5. Remove of beta with one approval waits, and a second distinct administrator releases it.
- The same administrator approving twice counts once.
- Purge before removal completes is refused.
- Every created IAM role carries the boundary and the `tenant` and `tenant-role` tags.
- Onboarding reports success only after a workflow poller appears in the new namespace.

**Verification.** A local onboarding of a scratch tenant through the workflow completes and the scratch tenant runs a ticket.

### U12. Administrator actions from Slack

**Goal.** Administrators start every tenant action from the administrators' channel, and only platform code decides it.

**Requirements.** R5, R7, R8, R9, R11. KTD13, KTD14.

**Dependencies.** U11.

**Files.**
- `services/orchestration/webhook/slack_events.py`, `services/integration/slack/dispatcher.py`, `services/integration/slack/approver_groups.py`, `services/orchestration/alert_actions.py`, `services/orchestration/limit_grants.py`, `services/orchestration/platform_escalation.py`
- `services/tenant_admin/limit_grants.py` (decision workflow), `services/tenant_admin/administrators.py` (administrator registry)
- `services/slack_poster/server.py`, `deploy/kubernetes/slack-poster.yaml`, `infra/terraform/examples/private-bedrock/slack_poster.tf` (management plane listener)
- `tasks/tenant_admin.py` (new `inv tenant-*`, `inv limit-grant` starting platform workflows), `tasks/operator.py`
- `tests/unit/test_slack_dispatcher.py`, `tests/unit/test_limit_grants.py`, `tests/unit/test_tenant_admin_tasks.py`

**Approach.** Administrator posts and buttons use the platform action key. A click starts or signals the platform workflow after the allowlist check, and the tenant queue no longer receives administrator decisions. The onboarding modal collects only the tenant name and the upload identity. The fallback commands launch the one-shot that verifies the presigned identity.

**Test scenarios.**
- An Approve click on a limit request starts the platform decision workflow, and no tenant-queue workflow starts.
- A click from a user outside the administrator allowlist is refused.
- A button minted with a tenant action key on an administrator post is refused.
- The onboarding modal refuses a field outside the tenant name and the upload identity inputs, and a mode whose inputs are missing.
- `inv limit-grant --approve` with an operator identity that fails verification is refused.
- One administrator approving a removal in Slack and again through the fallback counts once.
- The management plane posts a result through the Slack poster listener, and a post without a valid web identity token is refused.

**Verification.** Limit grant decisions and lifecycle actions run end to end locally from Slack and from the fallback command.

### U13. Tenant uploads through a per-tenant upload identity

**Goal.** A tenant's people upload configuration and secrets to its own prefix, and only validated content activates.

**Requirements.** R8, R12, R13, R14, R15. KTD15, KTD16, KTD18.

**Dependencies.** U11.

**Files.**
- `services/tenant_admin/uploads.py` (new, upload consumer and upload role trust)
- `scripts/tenant_config.py`, `tasks/tenant_config.py` (upload command for tenant people)
- `infra/terraform/tenant-config-store/policies.tf`, `infra/terraform/tenant-config-store/main.tf` (upload prefix, KMS condition, lifecycle expiry, EventBridge, SQS)
- `infra/terraform/tenant/publisher.tf` (remove publisher and claims probe)
- `tests/unit/test_tenant_uploads.py`, `infra/terraform/tenant-config-store/tests/tenant_config_store.tftest.hcl`

**Approach.** The management plane consumes SQS events, validates bundles with the existing validation and claims code, writes the active bundle with its platform role, imports secrets, deletes uploads, and posts results. Tenant people run `inv tenant-config-upload`, which assumes the tenant upload role from their own AWS session with their source identity. Locally the bundle folder stays the source.

**Test scenarios.**
- Covers AE6. An uploaded `secrets.env` with `GITHUB_TOKEN` and `JIRA_API_TOKEN` writes both to beta's secret path and deletes the object.
- A `secrets.env` with `LITELLM_MASTER_KEY` refuses that key by name and imports the rest.
- A bundle failing validation leaves the active bundle unchanged and posts the failure.
- An upload encrypted with another key is refused by the bucket policy.
- The upload role cannot read the active bundle or another tenant's prefix.
- Covers AE6. After import, listing object versions under the upload key returns none.
- The upload role carries the tenant permissions boundary, an other-account principal without allowed source identities is refused, and a wildcard, an account root, an Identity Center role, or a platform-prefixed principal is refused.

**Verification.** A local and AWS upload activates a bundle, and no tenant role can write the active prefix.

### U14. Tenant CI image publishing

**Goal.** A tenant's project repository CI pushes and signs the tenant's images without a second repository.

**Requirements.** R16, R17. KTD17.

**Dependencies.** U12, U13.

**Files.**
- `services/tenant_admin/ci_bindings.py` (new)
- `infra/terraform/examples/private-bedrock/main.tf` (GitHub OIDC provider reuse)
- `.github/actions/tenant-image-publish/action.yml` (new)
- `docs/images/custom-images.md`
- `tests/unit/test_ci_bindings.py`

**Approach.** Bundle activation reconciles bindings from the repositories the bundle opts in, per KTD17. Bindings beyond the automatic 50 raise an administrator approval request in Slack and land on an overflow role when approved.

**Test scenarios.**
- Covers AE7. A repository the tenant token can push to and no tenant claims is added to the CI role trust by `repository_id` and `job_workflow_ref`.
- A repository the token cannot push to is refused and reported.
- A repository claimed by another tenant is refused.
- The 51st binding waits for approval, and approval adds it to an overflow role.
- A trust policy generated for 50 bindings with two allowed refs is under 2,048 characters.
- Removing an opted-in repository from the bundle removes it from the trust and releases the claim.

**Verification.** The action pushes and signs a test image from a scratch repository in AWS, and the image passes pull-time verification.

### U15. Metadata and image admission scoping

**Goal.** Tenant roles hold no account-wide image metadata reads and no shared cache creation.

**Requirements.** R1. KTD21.

**Dependencies.** U3.

**Files.**
- `infra/terraform/examples/private-bedrock/image-governance.tf`, `infra/terraform/examples/private-bedrock/eks.tf`
- `services/orchestration/gates/image_admission.py`, `services/integration/image_policy.py`
- `tests/unit/test_image_governance.py`

**Approach.** The worker asks the broker for scan status and cache fill before creating a pod.

**Test scenarios.**
- A pod creation for an unscanned adp image is refused after the broker reports no scan.
- A tenant role plan carries no `inspector2` action and no `ecr:CreateRepository`.

**Verification.** U1's known violations for metadata reads are deleted.

### U16. Remove Terraform tenants, re-onboard, and verify

**Goal.** adp and beta run as management-plane tenants and the isolation probes pass in AWS and locally.

**Requirements.** R18, R19, R20. KTD22, KTD23.

**Dependencies.** U1 to U15.

**Files.**
- `infra/terraform/examples/private-bedrock/tenants.tf`, `variables.tf`, `eks.tf`, `container-services.tf`, `README.md`
- `scripts/tenant_verify_aws.py`, `tasks/__init__.py` (`inv tenant-isolation-probe`)
- `docs/architecture.md`, `docs/config/tenants.md`, `docs/tenant-config.md`, `docs/local-to-aws-mapping.md`, `docs/slack-escalation.md`, `docs/fedramp-medium-hardening-design.md`, `CHANGELOG.md`
- `docs/plans/2026-12-14-1953-feat-tenant-onboarding-outside-terraform-plan.md` (supersession notice)

**Approach.** Delete every per-tenant Terraform block and the `tenants` variable. Destroy adp and beta, onboard both from Slack, and run the probes. Delete the known-violations file. Record every AWS step in the deploy checklist.

**Test scenarios.**
- `inv tenant-isolation-probe` from adp's worker fails to read the master key, to select beta's rows, to call a LiteLLM admin route, to signal `tenant-beta`, and to send `tenant_lifecycle`.
- `terraform plan` with the removed tenants shows no tenant resource.
- The regression check passes with an empty known-violations list.

**Verification.** adp completes a ticket run end to end in AWS and locally after re-onboarding.

---

## Verification Contract

| Gate | Command or step | Applies |
|---|---|---|
| Unit and integration tests | `inv ci` | every unit |
| Static analysis | `inv sast` | every unit, no new register entries |
| Terraform | `inv terraform-test` | U2, U3, U4, U6, U7, U8, U9, U10, U11, U12, U13, U14, U15, U16 |
| Go | `inv go-test` | U8 |
| Isolation check | `scripts/tenant_isolation_check.py` through `inv ci`, with the known-violations list shrinking per unit | every unit |
| Migrations | `inv db-reset` in the `db-migrate` container | U5, U6 |
| Live probes | `inv tenant-isolation-probe` locally and in AWS | U16 |
| End to end | a ticket run for adp locally and in AWS after re-onboarding | U16 |
| Impact | `gitnexus impact` before each edited symbol and `gitnexus detect-changes -r agentic-development-platform` before handoff | every unit |

## Definition of Done

- R1 to R20 have passing tests or recorded live evidence, and AE1 to AE8 pass.
- The isolation check passes with no known violations.
- No tenant appears in Terraform, and adp and beta run from management-plane onboarding.
- `inv ci`, `inv sast`, `inv terraform-test`, and `inv go-test` pass.
- Every AWS step is in the deploy checklist.
- Abandoned-attempt code is removed from the diff.
- Commit messages are handed to the user.

## Open Questions

- Resolved. The platform account is a managed sub-account where Identity Center is not administered and organization approvals are unavailable, so uploads use roles that trust named IAM principals. Identity Center and OIDC or SAML federation are deferred.

## Sources

- Research dossiers in the session files folder `isolation-research/`: `authority-calls.md`, `db-matrix.md`, `management-plane.md`, `best-practices.md`, `spec-flow.md`.
- Temporal authorization: https://docs.temporal.io/self-hosted-guide/security and https://docs.temporal.io/references/service-configuration
- PostgreSQL row-level security: https://www.postgresql.org/docs/current/ddl-rowsecurity.html
- Aurora IAM database authentication: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/UsingWithRDS.IAMDBAuth.html
- LiteLLM virtual keys, route restrictions, and fail-closed budgets: https://docs.litellm.ai/docs/proxy/virtual_keys and https://docs.litellm.ai/docs/proxy/fail_closed_budgets
- AWS outbound web identity federation: https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound.html
- GitHub OIDC claims evaluated by AWS: https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_iam-condition-keys.html
