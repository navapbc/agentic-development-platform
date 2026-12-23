---
title: ADP-160 Review Findings - Plan
type: fix
date: 2026-12-21
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# ADP-160 Review Findings - Plan

## Goal Capsule

- **Objective:** An operator can upgrade an existing v0.2.x installation to v0.3.0 in place, release without one tenant's unfinished onboarding blocking it, and rely on the tenant isolation proofs having run before a change ships, so navapbc/Navantic#1 can merge into `v0.3.0`.
- **Means:** Fix the eleven findings the independent review of navapbc/Navantic#1 confirmed, each with a test that fails without the fix, on the `ADP-160` branch (KTD1 to KTD10).
- **Authority:** Requirements own product behavior. Key Technical Decisions own mechanism. A unit's Approach overrides neither. AGENTS.md rules apply throughout, including migrations only through `inv db-migrate` and no `git commit` or `git push` by the executor.
- **Execution profile:** One PR. All units land on `ADP-160` and ship through the open navapbc/Navantic#1. Commits use the Jira key `ADP-160`. The executor stages nothing unless asked and hands the user the `git add` commands and commit message.
- **Stop conditions:** Stop and report when a fix would change a workflow's recorded commands without a `workflow.patched` gate, when evidence shows a session-settled decision cannot work, when a fix needs a database change on a host outside the `db-migrate` container, or when a re-review raises a P1 finding outside findings #1 to #11.
- **Finishes and ships:** The executor implements and verifies. The user commits, pushes, and merges.

---

## Product Contract

### Summary

Close the eleven confirmed findings of the ADP-160 review. Also correct the tenant backfill instructions and add the step that stops v0.2.x writers before the migration, the two deployment notes that belong to the migration fix. Residual risks and maintainability observations from the review stay out of scope.

### Problem Frame

The review of navapbc/Navantic#1 returned Not ready with three P1 and eight P2 findings, all confirmed by an independent validator. Migration 0030 adds NOT NULL tenant columns with no backfill, so any database that holds v0.2.x rows fails the upgrade and rolls back every revision from 0017. One tenant whose onboarding has not reached its Temporal namespace makes the pinned-execution check fail every release. The row-level security and tenant role proofs skip whenever Postgres is unreachable, and `inv ci` reports green while they skip. The remaining findings let an operator lose audit evidence on a rollback, leave a local rebar store on plain HTTP against a TLS-only MinIO, keep the ECS platform asleep when a node group wake fails, leave an isolation check scanning Terraform bindings that no longer exist, strip refusal reasons from MCP tool errors, abandon a limit-parked run on a CLI retry, keep a raised tenant budget past its period, and leave the broker service-key route without access tests.

### Requirements

**Upgrade path**

- R1. `inv db-migrate` upgrades a database that holds v0.2.x rows, including executions with a NULL tenant, through 0031 without error, and every row it touches ends with a non-NULL tenant.
- R2. Downgrading 0030 refuses, before any DDL, when `platform_audit_events` holds a row or an `audit_events` row has a non-NULL `location`.
- R3. The tenant backfill instructions run in AWS through a connection in the `platform_service` group and locally as the Compose Postgres superuser. They move only pre-tenancy run data, meaning executions with an empty tenant and the rows of those executions, and leave every other empty-tenant row with the platform tenant.
- R4. The upgrade instructions for AWS stop the v0.2.x writers before the migration runs and restore them only after the v0.3.0 services roll.
- R5. `inv local-up` and `inv k8s-reload` refuse a `config/local/rebar-store-aws-config` whose `endpoint_url` uses `http://`, naming the file and the `https://` value, and the 0.3.0 Breaking changes list the change.

**Release and off-hours operation**

- R6. The pinned-execution check skips a tenant namespace that does not exist, names it in its output, and still fails on every other Temporal error.
- R7. A node group wake failure no longer prevents the ECS foundation services and services from starting. The run still reports the node group failure and keeps the node group's recorded size.

**Tenant isolation verification**

- R8. The row-level security and tenant database role tests fail, rather than skip, when `REQUIRE_POSTGRES` is set and the database is unreachable, predates 0031, or the role cannot create the test roles. `inv ci` sets it.
- R9. The tenant isolation check verifies that every Pod Identity `RoleSpec` the management plane creates binds a namespace and service account of the same tenant, and no longer claims coverage from Terraform tenant bindings.
- R10. Tests prove that `/v1/service-key` returns a tenant principal's own key whatever tenant its body names, returns the named tenant's key to the management plane, and refuses a workflow token, and that the key and team deletion routes refuse a tenant principal.

**Limit parks and grants**

- R11. A retry decision cannot abandon a run parked at a limit. The CLI retry skips limit-parked runs and the update path refuses a retry there with a reason.
- R12. A period grant that raised the tenant budget reverts at its expiry even when resuming its parked runs failed and nobody pressed Approve again.

**Agent tools**

- R13. An MCP gateway tool that refuses a request returns the refusal reason to the MCP client as a tool error.

### Scope Boundaries

- The review's residual risks, including run keys not bound to a team, the shared registry bot user, the Temporal activity-token namespace check, the startup-only webhook routes, and first-come claim markers, are not part of this plan.
- The maintainability observations the review moved to residual risks, such as the size of `scripts/eks_deploy_task.py` and `tasks/__init__.py` and the duplicated certificate tasks, are not part of this plan.
- The three row-level security testing gaps (a tenant re-tenanting its own row, `tenant_own_mapping`, `platform_readonly` writes) and the base-history workflow replay gap are not part of this plan.
- A Postgres-backed integration run in GitHub Actions is not part of this plan, because Actions is disabled until ADP-201.

#### Deferred to Follow-Up Work

- ADP-201: give the self-hosted CI runners a migrated Postgres and remove the `REQUIRE_POSTGRES=0` override from `.github/workflows/ci.yml` (KTD3).

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Rows written before tenancy get the empty tenant.** 0030 sets every NULL `executions.tenant` to `''` and backfills each new tenant column from its execution, falling back to `''`, which `services/orchestration/execution_tenant.py` already treats as the platform tenant. (session-settled: user-approved. Chosen over an operator-named tenant at migration time, because it matches the convention of 0014 and 0015 and needs no migration input.) Governs R1, R3.
- KTD2. **Correct 0030 in place.** v0.3.0 is unreleased, and a database already at `0031_row_level_security`, such as the AWS sandbox, never runs 0030 again, so editing the revision changes only the populated-upgrade path. (session-settled: user-approved. Chosen over a new 0032 migration, because a new revision cannot run before the failing 0030.)
- KTD3. **`inv ci` requires Postgres.** `inv ci` sets `REQUIRE_POSTGRES=1` and resolves `ALEMBIC_DATABASE_URL` from `config/local/platform.env`, which `scripts.local_secrets` writes with the superuser credentials, so a local run without the database fails. `.github/workflows/ci.yml` sets `REQUIRE_POSTGRES=0` until ADP-201 provides a database. (session-settled: user-approved. Chosen over a separate task or flag for the database tests, because the gate the user runs before every commit then runs the proofs.)
- KTD4. **The wake starts node groups first and awaits them before the EKS deployments.** `ScaleUpNodeGroups` becomes a start step that resizes and returns, and a new await step placed immediately before `ScaleUpDeployments` polls `eks:DescribeNodegroup` until each recorded node group is `ACTIVE` at its recorded size, forgets the ones that reached it, and fails naming the others. Steps share no results, so the await step reads state rather than update IDs, which needs no new IAM action and no new SSM record. (session-settled: user-approved. Chosen over moving the whole step after StartServices, because nodes keep booting while Temporal starts.)
- KTD5. **The limit-park retry fix stays out of workflow history.** `_validate_repair_decision` refuses `retry=True` at a waiting or announced `LIMIT_REACHED` park, and `PostgresRepairDecisionStore.parked_workflow_ids` excludes runs whose suspended flow reason is `LIMIT_REACHED` when the decision is a retry, joined as `services/orchestration/limit_parks.py` joins. An abandon still reaches a limit-parked run, because `inv repair --abandon` is the remedy a limit park prints. A rejected update writes no history and the signal is never sent, so no patch is needed, which is lower risk than a patch-gated change to `submit_repair_decision`.
- KTD6. **The grant expiry fix is patch-gated.** `LimitDecisionOutcome` gains a `granted` flag that `_granted` sets on both the success and the failed-resume path. Behind a new `workflow.patched` gate, the workflow records the expiry whenever `granted` is true and its run waits until `applied` or `granted`, so a Deny, a run-scope grant, and a period grant whose resume failed all end the wait, and only a recorded expiry leads to the revert. Changing the wait predicate alters the timer commands of a history with a failed first resume, so the gate is required.
- KTD7. **The rebar endpoint refusal lives in `scripts/local_tls.py` `problems()`.** `inv local-up` and `inv k8s-reload` already run it through `_require_local_tls`, so the refusal reaches the operator before any render, and a render-time refusal would duplicate it.
- KTD8. **Only deliberate refusals reach the client.** The gateway wraps each registered tool so that `ConfigError` and the GitHub mediator's `RepoNotAllowedError` re-raise as the mcp 2 `ToolError` with their message. Every other exception keeps the opaque `Error executing tool` result, so internal failures still disclose nothing.
- KTD9. **The isolation check reads `ROLE_SPECS` directly.** A new `role_spec_findings` section, modeled on `management_plane_findings` and taking the specs as a parameter, replaces the tenant-namespace branches of `_pod_identity_findings`. It imports `services.tenant_admin.aws` inside the function to keep the check's import cost. The branch that refuses an unreadable namespace in Terraform stays, because it still guards platform bindings.
- KTD10. **Migration data tests use the SQLite stand-in.** Host Alembic is refused by `database/migrations/env.py` and AGENTS.md, so the 0030 tests follow `tests/unit/test_claim_tenant_migration.py` and `tests/unit/test_audit_event_id_migration.py`. The proof against a populated Postgres is the Populated upgrade gate of the Verification Contract, which runs the v0.2.1 upgrade of `docs/release-verification.md` section 2.

### High-Level Technical Design

The wake plan before and after KTD4. The await step sits before the only step that needs nodes, so a node failure no longer gates the ECS steps.

```mermaid
flowchart TB
  subgraph Before
    B1[ScaleUpNodeGroups resize and wait] --> B2[StartFoundationServices] --> B3[AwaitFoundationHealth] --> B4[StartServices] --> B5[ScaleUpDeployments]
  end
  subgraph After
    A1[StartNodeGroups resize only] --> A2[StartFoundationServices] --> A3[AwaitFoundationHealth] --> A4[StartServices] --> A5[AwaitNodeGroups poll and forget] --> A6[ScaleUpDeployments]
  end
```

The limit grant workflow under KTD6. A new history takes the patched branch. A replayed history recorded before the patch keeps the `applied` predicate.

```mermaid
flowchart TB
  D[decide update] --> O{outcome.granted}
  O -->|yes, patched| R[record expiry]
  O -->|no| N[no expiry]
  W[run waits on applied or granted when patched, applied otherwise] --> T{expiry recorded}
  T -->|yes| S[sleep to expiry, apply team limits]
  T -->|no| E[return]
```

### Assumptions

- The `platform_service` path for the tenant backfill in AWS is `kubectl exec` in a platform-namespace deployment that mounts `database_platform_app`, such as `deploy/inbound-webhook` in `agentic-dev-platform`, because no `inv` task runs an arbitrary command in the ECS `db-migrate` task.

### Sources

- Review run: `/tmp/compound-engineering-501/ce-code-review/20261221-154502-d5ca37f6`, findings #1 to #11 and the deployment checklist in `deployment-verification-agent.md`. Machine-local and best effort.
- Backfill pattern: `database/migrations/versions/0014_claim_tenant.py` and `0015_evidence_execution_scope.py`.
- Downgrade refusal pattern: `database/migrations/versions/0017_audit_event_id_length.py`.
- NOT_FOUND idiom: `scripts/reap.py` and `scripts/tenant_lifecycle_task.py`.
- Patch precedent: the `_*_PATCH` constants in `services/orchestration/temporal_workflows/draft_pull_request.py` and the patches in `services/tenant_admin/workflows.py`.
- mcp 2.3 `ToolError` import path `mcp.server.mcpserver.exceptions`, and tool wrapping in `tests/integration/test_mcp_gateway.py` `_CountingToolset`.

---

## Implementation Units

| Unit | Title | Key files | Depends on |
|---|---|---|---|
| U1 | Backfill and guard migration 0030 | `database/migrations/versions/0030_tenant_columns.py` | none |
| U2 | Correct the upgrade and backfill instructions | `docs/tenant-config.md`, `docs/release-verification.md` | U1 |
| U3 | Skip a missing tenant namespace in the pinned check | `scripts/pinned_executions.py` | none |
| U4 | Make the isolation proofs fail when they cannot run | `tests/integration/test_row_level_security.py`, `tasks/__init__.py` | none |
| U5 | Refuse a plain-HTTP rebar store endpoint | `scripts/local_tls.py` | none |
| U6 | Split the node group wake | `infra/terraform/off-hours/` | none |
| U7 | Check tenant Pod Identity bindings from ROLE_SPECS | `scripts/tenant_isolation_check.py` | none |
| U8 | Return MCP refusal reasons as tool errors | `services/integration/mcp_gateway/server.py` | none |
| U9 | Keep a retry from abandoning a limit-parked run | `draft_pull_request.py`, `repair_decision.py` | none |
| U10 | Revert a period grant after a failed resume | `services/tenant_admin/limit_grants.py` | none |
| U11 | Test the broker service-key and deletion routes | `tests/unit/test_tenant_broker.py` | none |

### U1. Backfill and guard migration 0030

- **Goal:** 0030 upgrades a populated database and refuses a downgrade that would drop audit evidence.
- **Requirements:** R1, R2. KTD1, KTD2, KTD10.
- **Dependencies:** none.
- **Files:**
  - `database/migrations/versions/0030_tenant_columns.py`
  - `tests/unit/test_schema.py`
  - `tests/unit/test_tenant_columns_migration.py` (new)
- **Approach:**
  1. Set `executions.tenant` to `''` where NULL, then require it.
  2. Add each tenant column nullable, backfill it from `executions` by `execution_id`, then set remaining NULLs to `''`, then require it, before any index or primary-key rebuild.
  3. Backfill `suspended_flows` through `executions.workflow_id` with a form that tolerates several executions per workflow, as `limit_parks.py` joins.
  4. Leave no `server_default` on the columns, so the migration matches `database/models/schema.py`.
  5. In `downgrade()`, count `platform_audit_events` rows and `audit_events` rows with a non-NULL `location`, and raise `RuntimeError` with the 0017 wording before any DDL when either is non-zero.
- **Patterns to follow:** `0014_claim_tenant.py` helpers `_add_nullable_tenant` and `_require_tenant`, and the 0017 downgrade check.
- **Test scenarios:**
  - An execution with a NULL tenant and one `task_snapshots`, `audit_events`, `usage_metrics`, `side_effects`, and `run_file_impact` row each upgrade with tenant `''`.
  - A child row of an execution with tenant `adp` upgrades with tenant `adp`.
  - A `suspended_flows` row whose workflow has two executions upgrades with that workflow's tenant.
  - A child row with no matching execution upgrades with tenant `''`.
  - The `test_schema.py` recording test asserts each column is added nullable and then required.
  - A downgrade with one `platform_audit_events` row raises `RuntimeError` and records no DDL.
  - A downgrade with an `audit_events` row holding a `location` raises `RuntimeError` and records no DDL.
  - A downgrade with neither proceeds.
  - The SQLite seam proves the backfilled values and the ordering of update before require. It cannot reproduce the Postgres NOT NULL error itself.
- **Verification:** The new tests fail on the current 0030 and pass after the change. `inv db-reset` on the local stack ends at `0031_row_level_security`.

### U2. Correct the upgrade and backfill instructions

- **Goal:** The documented upgrade matches the corrected migration and runs the backfill through a platform connection.
- **Requirements:** R3, R4. KTD1.
- **Dependencies:** U1.
- **Files:**
  - `docs/tenant-config.md`
  - `docs/release-verification.md`
  - `CHANGELOG.md`
- **Approach:**
  1. Rewrite the tenant backfill section of `docs/tenant-config.md` per R3. It first moves the chosen executions from `tenant = ''` to the named tenant, then updates `orphan_artifacts`, `evidence_artifacts`, and each table 0030 adds a tenant to only where the row's `execution_id` names a moved execution, with `suspended_flows` joined through `workflow_id`, and skips a `run_file_impact` row whose `task_id` the named tenant already holds, which would collide with the rekeyed primary key. It runs locally through `docker compose exec postgres psql` and in AWS through `kubectl exec` in a platform-namespace deployment (Assumptions).
  2. Remove the statement that pre-upgrade executions keep a NULL tenant.
  3. Add to the upgrade section a step that scales the v0.2.x ECS writers to zero and then runs `inv aws-release`. State that the ECS services ignore `desired_count` in Terraform, so the apply leaves them at zero, and that the platform deploy runs `db-migrate` before it restores each service's count on the v0.3.0 task definition.
  4. Change release verification step 2.12 to expect the v0.2.1 executions with an empty tenant.
  5. Record the backfill change in the 0.3.0 Breaking changes entry that names the tenant list.
- **Patterns to follow:** the existing Before the upgrade and After the upgrade sections of `docs/tenant-config.md`.
- **Test scenarios:** Test expectation: none. The unit changes documentation only, and `tests/unit/test_docs_links.py` covers its links.
- **Verification:** Every command in the rewritten section names a role in `platform_service` or the local superuser, and the docs link test passes.

### U3. Skip a missing tenant namespace in the pinned check

- **Goal:** One tenant without a Temporal namespace no longer blocks a release.
- **Requirements:** R6.
- **Dependencies:** none.
- **Files:**
  - `scripts/pinned_executions.py`
  - `tests/unit/test_pinned_executions.py`
- **Approach:** In `entries()`, catch `temporalio.service.RPCError` per tenant namespace, print that the namespace does not exist yet and skip it on `RPCStatusCode.NOT_FOUND`, and re-raise every other status. The platform namespace keeps failing on NOT_FOUND.
- **Patterns to follow:** the NOT_FOUND idiom in `scripts/reap.py`.
- **Test scenarios:**
  - One tenant namespace raises NOT_FOUND, and the check lists the pinned runs of the platform and the other tenant and prints the skipped namespace.
  - One namespace raises `RPCStatusCode.UNAVAILABLE`, and the check raises.
  - The platform namespace raises NOT_FOUND, and the check raises.
- **Verification:** The NOT_FOUND test fails on the current code and passes after the change.

### U4. Make the isolation proofs fail when they cannot run

- **Goal:** `inv ci` cannot pass while the row-level security and tenant role tests skip.
- **Requirements:** R8. KTD3.
- **Dependencies:** none.
- **Files:**
  - `tests/integration/test_row_level_security.py`
  - `tests/integration/test_tenant_database_roles.py`
  - `tasks/__init__.py`
  - `.github/workflows/ci.yml`
  - `tests/unit/test_tasks.py`
  - `docs/setup/local.md`
- **Approach:**
  1. In both fixtures, turn each skip (connection failure, schema before 0031, role that cannot create roles) into `pytest.fail` with the same reason when `REQUIRE_POSTGRES` is `1`.
  2. Have `inv ci` default `REQUIRE_POSTGRES` to `1` when the environment leaves it unset, and, only when it is `1`, pass `ALEMBIC_DATABASE_URL` from `config/local/platform.env` for the pytest run with the TLS parameters the local Postgres requires.
  3. Set `REQUIRE_POSTGRES=0` in the `ci` job of `.github/workflows/ci.yml`.
  4. State in `docs/setup/local.md` that `inv ci` needs the local stack running.
- **Patterns to follow:** the module-level environment switch in `tests/integration/test_object_store_evidence_worm.py`.
- **Test scenarios:**
  - With `REQUIRE_POSTGRES=1` and an unreachable URL, the row-level security fixture fails with the connection reason.
  - With `REQUIRE_POSTGRES=1` and a schema before 0031, the fixture fails with the schema reason.
  - With `REQUIRE_POSTGRES` unset and an unreachable URL, the fixture skips as before.
  - `inv ci` passes `REQUIRE_POSTGRES=1` and the `platform.env` migration URL to the pytest command.
  - `ci.yml` sets `REQUIRE_POSTGRES=0` for the `ci` job.
  - With `REQUIRE_POSTGRES=0` and no `config/local/platform.env`, `inv ci` passes `REQUIRE_POSTGRES=0` to pytest and reads no settings file.
- **Verification:** `inv ci` with the local stack running reports the row-level security and tenant role tests as passed, not skipped, and with the stack stopped it fails.

### U5. Refuse a plain-HTTP rebar store endpoint

- **Goal:** A workstation upgraded from v0.2 learns that its rebar store config needs `https://` before any tenant fails to reach MinIO.
- **Requirements:** R5. KTD7.
- **Dependencies:** none.
- **Files:**
  - `scripts/local_tls.py`
  - `tests/unit/test_local_tls.py`
  - `tests/unit/test_k8s_cluster.py`
  - `CHANGELOG.md`
- **Approach:**
  1. Add to `problems()` a check that reads `rebar-store-aws-config` from the platform config directory and reports each `endpoint_url` that starts with `http://`, naming the path and the `https://` value.
  2. Change `test_k8s_cluster.py` lines that write and expect `http://minio:9000` to `https://`.
  3. Add a Breaking changes bullet that the local MinIO serves TLS only and the file's `endpoint_url` must use `https://minio:9000`.
- **Patterns to follow:** `plaintext_settings` and the existing `problems()` messages in `scripts/local_tls.py`.
- **Test scenarios:**
  - A config with `endpoint_url = http://minio:9000` yields one problem naming the file and `https://minio:9000`.
  - A config with `https://minio:9000` yields no problem.
  - A missing config file yields no problem.
- **Verification:** The http test fails on the current code and passes after the change.

### U6. Split the node group wake

- **Goal:** A node group failure at wake no longer keeps Temporal and the ECS services at zero.
- **Requirements:** R7. KTD4.
- **Dependencies:** none.
- **Files:**
  - `infra/terraform/off-hours/main.tf`
  - `infra/terraform/off-hours/functions/scale.py`
  - `infra/terraform/off-hours/tests/off_hours.tftest.hcl`
  - `infra/terraform/off-hours/README.md`
  - `tests/unit/test_off_hours_scale.py`
- **Approach:**
  1. Replace `ScaleUpNodeGroups` with a start step that resizes each recorded node group and returns without waiting. A resize error for one group is logged and leaves its record, so the await step reports it after `StartServices`.
  2. Add an await step immediately before `ScaleUpDeployments` that polls `describe_nodegroup` until each recorded group is `ACTIVE` at its recorded size or its wait expires, forgets the groups that reached their size, and fails naming the rest.
  3. Keep each step's longest wait within the function timeout.
  4. Update the step table and test summary in the README and the step-order comment in `main.tf`.
- **Patterns to follow:** `wake_node_groups`, `_resize`, and `_forget` in `functions/scale.py`, and the existing wake-step tftest runs.
- **Test scenarios:**
  - The wake plan with node groups lists the start step first and the await step immediately before `ScaleUpDeployments`.
  - The wake plan without node groups is unchanged.
  - The start step calls `update_nodegroup_config` for each recorded group and keeps the record.
  - A start step whose `update_nodegroup_config` raises for one group returns without failing, and the await step later fails naming that group.
  - The await step forgets a group that is `ACTIVE` at its recorded size.
  - The await step fails naming a group that is `DEGRADED`, and keeps its record.
  - Each step's longest wait fits the function timeout.
- **Verification:** `inv terraform-test` passes the off-hours module, and the unit tests pass. After an apply, a manual wake in the sandbox completes every step.

### U7. Check tenant Pod Identity bindings from ROLE_SPECS

- **Goal:** The isolation check covers the bindings the management plane creates, rather than Terraform bindings that no longer exist.
- **Requirements:** R9. KTD9.
- **Dependencies:** none.
- **Files:**
  - `scripts/tenant_isolation_check.py`
  - `tests/unit/test_tenant_isolation_check.py`
- **Approach:**
  1. Remove the tenant-namespace branches of `_pod_identity_findings` with `_TENANT_NAMESPACE` and `_tagged_for`, keep the unreadable-namespace refusal, and refuse any literal `tenant-` namespace in Terraform.
  2. Add `role_spec_findings(specs)` that formats each Pod Identity `RoleSpec` for a sample tenant and reports a namespace or service account outside that tenant's namespaces, and call it from `findings()`.
  3. Update the module docstring to name `ROLE_SPECS` as the source.
- **Patterns to follow:** `management_plane_findings` and `scripts/tenant_render.py` `worker_namespace`, `review_namespace`, and `sandbox_namespace`.
- **Test scenarios:**
  - The repository's `ROLE_SPECS` produce no finding.
  - A spec whose namespace template omits `{tenant}` produces a finding.
  - A spec that binds another tenant's namespace produces a finding.
  - A Terraform association with a literal `tenant-adp` namespace produces a finding.
  - The obsolete Terraform tenant-namespace cases are removed.
- **Verification:** The bad-spec tests fail on the current check and pass after the change, and the check still passes on the repository.

### U8. Return MCP refusal reasons as tool errors

- **Goal:** An agent sees why the gateway refused a tool call.
- **Requirements:** R13. KTD8.
- **Dependencies:** none.
- **Files:**
  - `services/integration/mcp_gateway/server.py`
  - `tests/integration/test_mcp_gateway.py`
- **Approach:** Register each catalog method through a `functools.wraps` wrapper that re-raises `ConfigError` and the GitHub mediator's `RepoNotAllowedError` as `mcp.server.mcpserver.exceptions.ToolError` with the original message.
- **Patterns to follow:** `_CountingToolset` in `tests/integration/test_mcp_gateway.py`.
- **Test scenarios:**
  - `jira_get_task` on a tenant without `jira.yaml` returns an error result whose text contains `has no jira.yaml`.
  - A GitHub tool on a repository outside the allowlist returns an error result naming the refusal.
  - A tool that raises an unexpected exception returns an error result without the exception text.
  - A successful call returns its result unchanged.
- **Verification:** The refusal-text tests fail on the current server and pass after the change.

### U9. Keep a retry from abandoning a limit-parked run

- **Goal:** `inv repair --retry` no longer abandons a run waiting at a limit.
- **Requirements:** R11. KTD5.
- **Dependencies:** none.
- **Files:**
  - `services/orchestration/temporal_workflows/draft_pull_request.py`
  - `services/orchestration/repair_decision.py`
  - `tests/unit/test_draft_pull_request_workflow.py`
  - `tests/unit/test_repair_decision.py`
- **Approach:**
  1. In `_validate_repair_decision`, reject `retry=True` when the waiting or announced park is `LIMIT_REACHED`, with a reason that the run needs a limit grant.
  2. Have `resume_repair` pass `retry` to `PostgresRepairDecisionStore.parked_workflow_ids`, which excludes executions whose suspended flow reason is `LIMIT_REACHED` only when `retry` is true.
- **Patterns to follow:** the `suspended_flows` join in `services/orchestration/limit_parks.py` and `_await_limit_park` in the workflow tests.
- **Test scenarios:**
  - An `apply_repair_decision` update with `retry=True` at a limit park is rejected with the grant reason, and the run stays parked.
  - An `apply_repair_decision` update with `retry=False` at a limit park still abandons the run.
  - `parked_workflow_ids` for a retry returns a run parked for repair and omits a run parked at a limit.
  - `inv repair --abandon` still signals a run parked at a limit, and the run is abandoned.
  - A retry at a repair park is still accepted.
- **Verification:** The limit-park retry test fails on the current workflow and passes after the change, and the existing limit-park replay tests still pass.

### U10. Revert a period grant after a failed resume

- **Goal:** A raised tenant budget falls back at its expiry even when its runs never resumed.
- **Requirements:** R12. KTD6.
- **Dependencies:** none.
- **Files:**
  - `services/tenant_admin/limit_grants.py`
  - `tests/unit/test_limit_grants.py`
- **Approach:**
  1. Add `granted` to `LimitDecisionOutcome` and set it in `_granted` on both paths.
  2. Behind a new patch constant, have `decide` record the expiry when `granted` is true and have `run` wait until `applied` or `granted` (KTD6).
  3. Keep the unpatched branch identical to the current code.
- **Execution note:** Start with a failing time-skipping test that combines the failing resume and the 31-day sleep.
- **Patterns to follow:** the patches in `services/tenant_admin/workflows.py` and the patch-off replay test `test_a_run_without_the_limit_park_patch_stops_at_its_limit_and_replays`.
- **Test scenarios:**
  - A period grant whose resume fails and is never approved again applies the team limits a second time at expiry.
  - A period grant whose resume succeeds behaves as before.
  - A run-scope grant whose resume fails records no team-limit revert.
  - A denied request's workflow returns `decided` under the patch.
  - A history recorded with the patch off replays without nondeterminism.
- **Verification:** The failed-resume test fails on the current workflow and passes after the change.

### U11. Test the broker service-key and deletion routes

- **Goal:** A change that let one tenant mint another tenant's key, or a workflow token reach the route, fails a test.
- **Requirements:** R10.
- **Dependencies:** none.
- **Files:**
  - `tests/unit/test_tenant_broker.py`
- **Approach:** Add route-level tests through the existing `_service` and `_client` helpers.
- **Patterns to follow:** the refusal assertions on `BrokerRefused.status` and `.error` in `tests/unit/test_tenant_broker.py`.
- **Test scenarios:**
  - The adp worker requesting a service key for beta receives the adp team's key.
  - The management token requesting a service key for beta receives the beta team's key.
  - A workflow token receives 403 `management_only`.
  - The adp worker calling key deletion receives 403 `management_only`.
  - The adp worker calling team deletion receives 403 `management_only`.
- **Verification:** Swapping the tenant operands in `_service_key` or removing the `TENANT_OR_MANAGEMENT` admit makes a test fail.

---

## Verification Contract

| Gate | Command | Applies to |
|---|---|---|
| Unit, end-to-end, and integration tests, lint, isolation check | `inv ci`, with `inv local-up` running so the Postgres tests run (U4) | Every unit |
| Terraform tests and isolation check | `inv terraform-test` | U6, U7 |
| Static analysis | `inv sast` | Every unit |
| Go tests | `inv go-test` | Repository gate |
| Local migration | `inv db-reset`, then confirm the revision reads `0031_row_level_security` | U1 |
| Populated upgrade | `docs/release-verification.md` section 2 through step 2.12 on a workstation, from a v0.2.1 stack with finished and gate-parked runs | U1, U2 |
| AWS sandbox | `inv publish-platform-images`, `terraform apply` in `infra/terraform/examples/private-bedrock`, `inv platform-deploy`, `inv eks-deploy --command deploy`, `inv deployment-validate --all-tenants`, then a manual off-hours wake | U3, U6, U8, U9, U10 |

Run `inv ci`, `inv sast`, `inv terraform-test`, and `inv go-test` concurrently. Never run Alembic on the host.

---

## Definition of Done

- Each of R1 to R13 holds, and each unit's new tests fail without its change and pass with it.
- `inv ci` reports the row-level security and tenant role tests as passed, not skipped.
- The Populated upgrade gate reads `0031_row_level_security` at step 2.10 and reports the v0.2.1 executions with an empty tenant at step 2.12.
- `inv ci`, `inv sast`, `inv terraform-test`, and `inv go-test` pass at the final commit.
- The AWS sandbox runs the change, `deployment-validate` passes, and a manual wake completes every step.
- A re-review of navapbc/Navantic#1 confirms findings #1 to #11 closed.
- The PR description's Verification section names the final commit and these results.
- No abandoned-attempt code remains in the diff.
