# Roadmap

This roadmap groups the remaining platform work into versions. The authoritative, code-verified feature list and per-feature detail live in the [remaining-work roadmap plan](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md). Each version below names its theme, its goal, and its features with an effort estimate in hours of uninterrupted work. Effort ranges carry the confidence the source plan recorded.

Every v0.2.0 feature and every v0.3.0 feature planned before the Jira board has a dedicated implementation plan. The v0.3.0 features added from the Jira board name their ticket. Later versions link to their entry in the roadmap plan until their plans are written.

The platform follows semantic versioning. A release that adds features or breaking changes raises the minor version, and a release of backward-compatible fixes raises the patch version.

Remaining estimated scope is roughly 65 to 69 hours across the 12 features of v0.5.0 and v0.6.0. The v0.4.0 features are not estimated yet.

## v0.1.0 Pluggable ticket and source-control backends

Status. Shipped. Delivered as commits ADEVX-95, ADEVX-96, and ADEVX-97.
Goal. A deployment can track work in a non-Jira tracker and target a non-GitHub source control, and a deployment that configures neither behaves exactly as today. This version also stands up the rebar S3 and MinIO object store that later versions build on, bounds concurrent runs with a platform admission cap, and re-grounds a run when it discovers a cross-ticket dependency during planning.

| Feature | Effort | Detail |
|---|---|---|
| Pluggable ticket-tracker and source-control backends | 32-48h (low) | [plan](docs/plans/2026-09-02-2022-feat-pluggable-ticket-source-control-backends-plan.md) |
| Cross-ticket dependency discovery and re-plan | 16-24h (low) | [plan](docs/plans/2026-09-03-1417-feat-cross-ticket-dependency-discovery-plan.md) |
| Cross-ticket dependency discovery on Jira | 12-20h (low) | [plan](docs/plans/2026-09-11-1410-feat-jira-dependency-backend-plan.md) |

## v0.2.0 rebar review integration

Status. Shipped. Delivered as commits ADEVX-99, ADEVX-100, ADEVX-101, and ADEVX-103.
Goal. The rebar review gates run on the native Bedrock path with per-leg failover and signed verdicts, and the review path's remaining rebar-dependent gaps are closed. Authored-identity signing depends on the object store introduced in v0.1.0.

| Feature | Effort | Detail |
|---|---|---|
| Native Bedrock review path | 6h | [plan](docs/plans/2026-09-02-2042-feat-native-bedrock-review-path-plan.md) |
| Signed review verdicts | 8h | [plan](docs/plans/2026-09-11-2100-feat-signed-review-verdicts-plan.md) |
| Acceptance-gate live validation | 3-6h (medium) | [plan](docs/plans/2026-09-11-2110-feat-acceptance-gate-live-validation-plan.md) |
| Authored-identity signing | 8-16h (low) | [plan](docs/plans/2026-09-11-2120-feat-authored-identity-signing-plan.md) |

Version effort. 25-36h.

Sequencing. Native Bedrock review path first, since it settles the review path and stands up the dedicated review worker the later features build on. Signed review verdicts next, mounting its signing key on that review worker. Acceptance-gate live validation after, so it validates the settled review path. Authored-identity signing last, since it carries the most uncertainty and gates on its own coupling evaluation.

## v0.3.0 AWS transition and FedRAMP readiness

Status. Release candidate, merged into the `v0.3.0` branch. v0.3.0 is the FedRAMP Medium readiness release. The hosting account holds a FedRAMP Medium authorization, so the platform inherits the controls AWS owns and implements the configuration and provisioning controls on top. The scope was expanded from a design-only release to provision the production infrastructure the platform-owned controls require.

Delivered, as the 0.3.0 section of the [changelog](CHANGELOG.md) records, are the local-to-AWS mapping, the schema contracts, the WORM evidence and audit store, the full evidence artifact coverage, the hardening design, the control inheritance matrix, the evidence retention configuration and classification mapping, the AWS security baseline, the data tier with its tiered network, egress path, and remote state, the secret store with per-service database roles and credential rotation, the rebar ticket store bucket, the ECS Fargate services, the platform image builds in CI, the platform ECS cluster, the Temporal control plane, the local Temporal server upgrade, the sandbox teardown, the per-environment repository file, the activity worker and its services in the local cluster, the MCP gateway client authentication, the operator alert remedies, the observability terraform, the off-hours scale-down of the EKS deployments, the jump-host residual hardening, the reaping of leaked OpenHands sandbox pods, the tenant scoping of work claims and the sequence gate, and the evidence artifact deduplication per execution.

The EKS cluster, the multi-tenant runtime profiles, the image vulnerability remediation with the validated Go FIPS module, the Slack escalation channel, and the connectivity and sandbox confirmations of ADP-92 are delivered and verified in the AWS sandbox through ADP-168 and the v0.3.0 release verification.

Moved out of v0.3.0 are second-person approval of image vulnerability exceptions (ADP-197) and CI on self-hosted runners (ADP-201), both in v0.4.0, and the end-to-end verification of release provenance signing (ADP-191), held because a private repository on the GitHub Free plan cannot hold the release tag ruleset the signing workflow requires. GitHub Actions is off on the platform repository until ADP-201 lands. Until then the platform images are published from the release host with `inv publish-platform-images`, and the daily image rescan and catalog provenance signing do not run.

Goal. The platform is technically FedRAMP Medium ready. It has documented local-to-AWS mappings, a control inheritance and shared-responsibility matrix, committed audit and evidence contracts, an S3-backed WORM evidence and audit store, and terraform that provisions the data tier, secret store, container-platform services, Temporal control plane, observability, and the rebar ticket bucket with encryption, least privilege, backups, and private networking, plus a hardened AWS security baseline. Organizational and operational control families remain the deploying organization's responsibility, recorded in the inheritance matrix.

| Feature | Effort | Detail |
|---|---|---|
| Local-to-AWS mapping document | 2-3h | [plan](docs/plans/2026-09-14-1855-feat-local-to-aws-mapping-plan.md) |
| Audit and evidence schema contracts | 3-4h | [plan](docs/plans/2026-09-14-1856-feat-audit-evidence-schema-contracts-plan.md) |
| S3-backed WORM evidence and audit store | 8-10h | [plan](docs/plans/2026-09-14-1857-feat-s3-worm-evidence-audit-store-plan.md) |
| FedRAMP Medium hardening design | 6-8h | [plan](docs/plans/2026-09-14-1858-feat-fedramp-medium-hardening-design-plan.md) |
| FedRAMP control inheritance and shared-responsibility matrix | 4-6h | [plan](docs/plans/2026-09-14-2145-feat-fedramp-control-inheritance-matrix-plan.md) |
| Evidence retention configuration | 2h | [plan](docs/plans/2026-09-14-1859-feat-evidence-retention-configuration-plan.md) |
| Evidence retention classification mapping | 3-4h | [plan](docs/plans/2026-09-14-2147-feat-evidence-retention-classification-mapping-plan.md) |
| AWS security baseline hardening | 4-6h | [plan](docs/plans/2026-09-14-2146-feat-aws-security-baseline-hardening-plan.md) |
| Data and cache tier terraform | 24-32h | [plan](docs/plans/2026-09-14-2148-feat-data-cache-tier-terraform-plan.md) |
| Secret store terraform | 8-13h | [plan](docs/plans/2026-09-14-2149-feat-secret-store-terraform-plan.md) |
| Rebar ticket store bucket terraform | 16-21h | [plan](docs/plans/2026-09-14-2150-feat-rebar-ticket-store-bucket-terraform-plan.md) |
| ECS Fargate services for the platform containers | 28-41h (low) | Jira ADP-136, a sub-task of ADP-61, delivered through ADP-154 to ADP-159. [plan](docs/plans/2026-09-14-2151-feat-container-platform-services-terraform-plan.md) |
| Platform image builds in CI | 6-10h | Jira ADP-162, a sub-task of ADP-61. Builds and publishes the images in GitHub Actions through the same `inv` tasks a developer runs. |
| EKS cluster for the pod-orchestrating workloads | 59-85h (low) | Jira ADP-137, ADP-164, ADP-165, ADP-166, ADP-167, ADP-169, ADP-170, and ADP-168, sub-tasks of ADP-61 for the cluster module, the composition wiring, the images, the production overlay, the in-VPC deploy task, the registry provider for the gate pods, the example gate engines, and the verification. [plan](docs/plans/2026-09-14-2151-feat-container-platform-services-terraform-plan.md) |
| Multi-tenant runtime profiles | 82-112h | Jira ADP-171 with sub-tasks ADP-172 to ADP-180 for tenants, config bundles, runtime profiles, worker pools, image governance, per-run model keys, attribution, verification, and image remediation. ADP-168 runs its ticket through a tenant and verifies the two-tenant stop conditions. [plan](docs/plans/2026-11-08-1600-feat-multi-tenant-runtime-profiles-plan.md) |
| Image vulnerability remediation | 97-151h (low) | Jira ADP-180, a sub-task of ADP-171 that blocks ADP-168, with ADP-153 folded in. Moves every image to Amazon Linux 2023, replaces the Atlassian CLI with a Jira Cloud REST client, builds third-party software from source when its release carries a finding, builds Temporal with the validated Go FIPS module, hardens every image to the CIS benchmark, and rescans the newest release tag daily, until the publish scan and the ECR scan report no HIGH or CRITICAL finding with no exception. [plan](docs/plans/2026-11-12-1500-feat-image-vulnerability-remediation-plan.md) |
| Sandbox teardown | 2-4h | Jira ADP-163, a sub-task of ADP-61. Destroys the composition root and keeps the bootstrap, to stop the sandbox's standing cost between work sessions. |
| Local Temporal server upgrade to 1.32.1 | 6-10h | Jira ADP-138. [plan](docs/plans/2026-10-30-1330-feat-temporal-server-upgrade-plan.md) |
| Platform ECS cluster | 3-5h | Jira ADP-145. The shared cluster the platform owns for the Temporal control plane, the ECS services, and other teams. |
| Temporal control plane terraform | 15-21h | Jira ADP-97. [plan](docs/plans/2026-09-14-2152-feat-temporal-control-plane-terraform-plan.md) |
| Off-hours Temporal scale-down and database pause | 5-8h | Jira ADP-146. ADP-159 delivered the ECS sleep and wake. This extends it to the EKS deployments that connect to Aurora. |
| Validated Go FIPS 140-3 module for the Temporal server and UI | Counted in ADP-180 | Jira ADP-153, delivered by ADP-180. Builds the server, admin-tools, and UI binaries from source with `GOFIPS140` set to a CMVP-validated module version. |
| Observability terraform | 3-5h | Jira ADP-95. Adds Managed Grafana and a query role on the Prometheus workspace that ADP-158 provisions. [plan](docs/plans/2026-09-14-2153-feat-observability-terraform-plan.md) |
| Source control repositories in one file | 8-12h | Jira ADP-161. Moves the repository list into `repositories.yaml` and selects GitHub or a local repository per repository. |
| Activity worker, review worker, LiteLLM, and OPA in the local cluster | 16-24h | Jira ADP-139, after ADP-161. Moves data in and out of the cluster through `inv` tasks over the Kubernetes API with no host mounts, and refreshes AWS credentials in place through `inv aws-login`. Also removes `langgraph-service`. |
| Private-endpoint jump-host residual hardening | 2-4h | Jira ADP-104. Publishes the jump-host image through the Inspector and CIS scans and reviews its roles for least privilege. [plan](docs/plans/2026-09-14-1900-feat-jumphost-residual-hardening-plan.md) |
| Full evidence artifact coverage | 4-6h | [plan](docs/plans/2026-09-14-1901-feat-full-evidence-artifact-coverage-plan.md) |
| Remaining connectivity and sandbox confirmations | 3-6h (low) | Jira ADP-92. [plan](docs/plans/2026-09-14-1902-feat-connectivity-sandbox-confirmations-plan.md) |
| MCP gateway client authentication | 3-5h | Jira ADP-140 |
| Leaked OpenHands sandbox pods | 3-5h | Jira ADP-141 |
| Slack escalation channel with approve, reject, retry, and abandon actions | 28-42h (low) | Jira ADP-160. Posts each park to the tenant's Slack app with the buttons that resolve it, over Socket Mode or a request URL, on commercial Slack or GovSlack. [plan](docs/plans/2026-11-06-1000-feat-slack-escalation-channel-plan.md) |
| Operator alert remedies that name a next step | 4-8h (low) | Jira ADP-24. Every human-intervention alert renders a structured remedy for the posture of the operators who read it, and the Slack channel presents its decisions as buttons. [decision](docs/operator-remedies.md) |
| Tenant scoping of work claims and the sequence gate | 5-8h | Jira ADP-183. Adds a tenant column to `work_claims` and `sequence_gate`, so two tenants that submit the same ticket key keep separate claims and sequence counters. |
| Evidence artifact deduplication per execution | 3-5h | Jira ADP-184. Moves the `evidence_artifacts` unique constraint from `content_hash` to `(execution_id, content_hash)` and records the tenant on each row. |

Version effort. 465-686h.

## v0.4.0 Shared Slack app routing, review outage parking, image exception approval, and self-hosted CI

Status. Planned, after v0.3.0. Jira epic ADP-206.
Goal. Several deployments share one Slack app without misrouting its traffic, a model outage during review parks the run, a second administrator approves each image vulnerability exception, the exception list prunes itself, and CI runs on self-hosted runners without the organization's hosted minutes.

| Feature | Effort | Detail |
|---|---|---|
| One receiving deployment per shared Slack app | Not estimated | Jira ADP-204. A deployment on the shared app is post-only by default and opens Socket Mode only when its config enables receiving. A receiving deployment that finds more connections than its replicas closes its connection and alerts the administrators. |
| Review stage parking on a model path outage | Not estimated | Jira ADP-203. A review whose model legs all fail on the LiteLLM or Bedrock path parks and resumes, as implementation and CI repair do. |
| Administrator approval of image vulnerability exceptions | Not estimated | Jira ADP-197. A request posts to the administrator channel, and a second administrator approves it. `IMAGE_EXCEPTION_SELF_APPROVAL` allows self-approval for solo development and trial deployments. |
| Superseded image exception pruning and a scheduled review | Not estimated | Jira ADP-207. Prunes entries for digests no deployment runs and runs the daily review from the release host. |
| Slack approver refusal flows | Not estimated | Jira ADP-188. Verifies the allowlist refusals and the administrator approval on the local stack and in the AWS sandbox. |
| Self-hosted GitHub Actions runners | Not estimated | Jira ADP-201. Runs the workflows on ephemeral runners in the platform EKS cluster, retargets the OIDC trust to the platform repository, and runs the PostgreSQL-backed tests in CI. |
| Remove the filelock dependency override | 1h | Jira ADP-62. litellm 1.108.26 allows filelock 4, so `uv lock` keeps filelock 4.3.2 without the override. |

Version effort. Not estimated.

## v0.5.0 Production serving and demo readiness

Status. Proposed. Ordering after v0.4.0 is a suggestion, not a dependency. Jira epic ADP-81.
Goal. The repository-intelligence service runs behind a production server boundary, prompts and database fixtures are committed and seedable, model calls carry their attribution headers and usage through rebar, and the JavaScript read path is proven with a dedicated corpus.

| Feature | Effort | Detail |
|---|---|---|
| Repository-intelligence production server boundary | 12h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| Prompt centralization | 4h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| Native rebar request headers | 3h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| Planner on the rebar runner | 6h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| Database seeds and reset | 5h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| JavaScript SCIP verification corpus | 6h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| Remove unwired feature code | 3h | Remove the functions that no runtime path calls, with their tests and docs: `rotate_identity_key` in `services/orchestration/authorship.py`, `should_resume` and `select_resumable` in `services/orchestration/suspension.py`, `available_models_from_litellm` in `services/orchestration/gates/model_resolver.py`, `ensure_status` and `post_comment` in `services/integration/jira/writes.py`, `admit_sequence` in `services/orchestration/coordination_client.py`, `active_key_ids` in `services/review/trust_root.py`, `repo_search_structural` in the ast-grep provider, and `suspend_for` in `services/orchestration/temporal_workflows/suspendable.py`. |
| Remove the manual rebar split-remote repair steps | 1h | Jira ADP-142. v0.3.0 pins `nava-rebar` 0.15.1, past the 0.14.0 release that resolves the multi-bundle repair remote with `git remote get-url --push` ([navapbc/rebar#145](https://github.com/navapbc/rebar/issues/145)). Confirm the repair against the local MinIO split remote and remove the manual repair steps from the `rebar-ticket-store` README. |
| Remove the cache snapshot compatibility flag | 1h | Drop `--rdb-version-check relaxed` from the `redis` service in `compose.yaml`. It exists only so Valkey can load a Redis 7.4 snapshot on the first start after upgrading to v0.3.0, and every local cache volume is in the Valkey format after that start. Remove the matching README and CHANGELOG notes. |

Version effort. 41h.

## v0.6.0 Runtime robustness and interactivity

Status. Proposed. Ordering after v0.5.0 is a suggestion, not a dependency. Jira epic ADP-67.
Goal. A material Jira change during a run pauses at a drift checkpoint, interactive surfaces render streamed responses, and the review finder is tuned for cost.

| Feature | Effort | Detail |
|---|---|---|
| Snapshot-drift handling | 14h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| Streaming inference and interactive surfaces | 6h | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |
| Single-turn finder tuning | 4-8h (medium) | [roadmap](docs/plans/2026-09-02-1801-feat-remaining-work-roadmap-plan.md) |

Version effort. 24-28h.

## Held, blocked on an external litellm release

This item unblocks on a litellm release that the `openhands-sdk` version range accepts and that carries a fix equivalent to [BerriAI/litellm#44178](https://github.com/BerriAI/litellm/pull/44178), which was closed without merging.

- Raise the litellm floor to the fixed release (Jira ADP-41). litellm declares `ReadOnly` items on TypedDict classes such as `OpenAIRealtimeInputAudioBufferSpeechEvent`, and pydantic emits a `UserWarning` when the OpenHands SDK imports litellm and builds their schemas. Confirm the warning is gone from `inv ci` output after the upgrade.

## Source of truth

Feature status in the roadmap plan is verified against committed code, not plan prose. When a feature ships, its status is derived from git rather than edited here. This file groups and sequences the work. The roadmap plan and the per-feature implementation plans under [docs/plans/](docs/plans) carry the detail.
