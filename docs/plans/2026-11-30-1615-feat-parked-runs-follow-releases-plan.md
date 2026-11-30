---
title: Parked Runs Follow Releases - Plan
type: feat
date: 2026-11-30
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Parked Runs Follow Releases - Plan

## Goal Capsule

- **Objective:** When a release fixes a defect, every team with a run parked for a human decision learns that the fix reached the run, picks it up at its next decision without rejecting and restarting, and redoes the parked stage plus only the earlier work the release marks as affected. A run left on a build the release declares unsafe cannot be approved on that build.
- **Means:** a release sweep in each tenant's activity worker (KTD1), a Redo gate decision (KTD4), a committed release floor (KTD7), and deploy safeguards (KTD11).
- **Authority:** the Product Contract wins on behavior, the Key Technical Decisions win on mechanism, and a unit overrides neither.
- **Execution profile:** one pull request, landing as further commits on PR 88 (`ADP-160` into `v0.3.0`). Every workflow change is guarded by a patch marker with a pre-patch replay test.
- **Stop conditions:** stop and ask when an existing parked run on AWS or the local stack would fail replay on the new build, or when a change would alter a recorded decision on an existing park.
- **Finisher:** the implementing agent builds and verifies locally, and the user commits, pushes, and approves the AWS release.

---

## Product Contract

### Summary

A tenant's activity worker that starts on a new build sweeps that tenant's parked runs once. It moves each run onto the new build when the build replays the run's history, and it replies in the park post's thread to say the fix applies at the next decision. Gate posts gain a third decision, Redo on the current version, which reruns the parked stage on the newest build with the tenant's current config bundle and keeps the earlier output the release does not invalidate. A committed release floor names the builds that are unsafe, and the deploy refuses a release that cannot replay a parked run unless the operator accepts that the run stays on its old build.

### Problem Frame

A run that parks at a human gate keeps the build it parked on until someone decides, and it keeps the tenant config bundle it started with for its whole life. A Slack or CLI decision already moves the run onto the newest build when that build replays its history, but nobody is told, the output the parked stage produced is never revisited, and a run the new build cannot replay continues on the old build without the fix. The only remedy today is for an administrator to tell every team to reject and restart, which discards plans, charges model spend against run and tenant limits a second time, and does not scale across tenants. Release verification on 2026-11-30 hit this directly, because ADSER-37 and ADSER-38 parked at the plan gate on a build and bundle that a later fix replaced.

### Requirements

**Notification**

- R1. A tenant's parked runs each receive one thread reply on their park post per new build, naming the build and whether the run continues on it at the next decision, stays on its old build, or must be redone.
- R2. The administrators receive one summary per tenant per build that lists the runs the sweep moved, could not move, and marked for redo, and no summary when the tenant had no parked runs.

**Redo decision**

- R3. A gate park offers Redo on the current version beside Approve and Reject whenever the current build or the tenant's active config bundle differs from the ones the park was made on.
- R4. Redo moves the run onto the newest build and the tenant's active config bundle, reruns the parked stage, keeps every earlier result the release does not invalidate, parks again under a new park key with a new post, and marks the old post superseded.
- R5. At the plan gate, Redo keeps the plan text and spends no model call, and it regenerates the plan only when the release invalidates the plan.
- R6. `inv gate --redo` applies the same decision to one named park as the Slack button does.
- R7. Redo is admitted by the same allowlist kind and records the same approval basis as Approve and Reject, and a Redo with model cost passes the tenant's period budget hold first.

**Release floor**

- R8. A committed release file names the minimum safe worker build, a reason, an advisory for tenants, and the results that earlier builds or runner image digests invalidate.
- R9. CI refuses a release file whose floor is lowered, whose version prefix is newer than the package version, whose floor timestamp is later than the commit, or whose entry has no reason.
- R10. A run whose pinned build is below the floor and cannot move to the current build cannot be approved from Slack, the CLI, or a post that still shows Approve, and it is offered Redo and Reject.
- R11. A parked run whose recorded output came from an invalidated build or runner image digest is marked for redo, and its Redo reruns from the earliest invalidated stage at or before the park, except that a plan or implementation invalidation found after the plan gate restarts the ticket as R12 describes.
- R12. A run that cannot move, or whose plan or implementation is invalidated after the plan gate, gets a Redo that restarts the ticket as a new run seeded with the old run's plan, context, and base commit, which spends no planning model call unless the release invalidates the plan.

**Deploy safeguards**

- R13. A deploy refuses a release whose build cannot replay a live parked run and lists those runs, unless the operator passes `--accept-unreplayable`, in which case the runs stay on their old build's drain worker.
- R14. A deploy that changes runner image settings restarts the drain worker slots, so runs on older builds use the new images.
- R15. A deploy refuses a release whose floor is lower than the floor of the build it replaces, unless the operator passes `--accept-lower-floor`.

### Key Decisions

- **Thread reply per run per build.** (session-settled: user-directed — chosen over a post edit or silence for compatible builds: teams see each release in the post they already watch.) Governs R1.
- **Redo is a third gate decision.** (session-settled: user-directed — chosen over a separate rerun button: the choice belongs with the decision a team is already making.) Governs R3, R4.
- **The config bundle stays pinned and is offered through Redo.** (session-settled: user-directed — chosen over adopting the newer bundle automatically at a decision: a run's config changes only when a person asks.) Governs R3, R4.
- **Keep the plan where possible.** (session-settled: user-directed — chosen over replanning on every Redo: a replan charges model spend against the run and tenant limits.) Governs R5, R12.
- **Unsafe builds are declared in a committed file.** (session-settled: user-approved — chosen over an administrator command at deploy time: the declaration ships and is reviewed with the code that fixes the defect.) Governs R8, R9.
- **Runner images keep their own content hashes and need no floor.** (session-settled: user-approved — chosen over one version for every image: a fix to one runner image rebuilds only that image, and a worker reads image references at each activity.) Governs R11, R14.
- **The deploy refuses a release that cannot replay a parked run.** (session-settled: user-directed — chosen over relying on drains alone: a missed patch guard is found before rollout, not by a stuck run.) Governs R13.

### Acceptance Examples

- AE1. **Covers R3, R5.** Given ADSER-38 parked at the plan gate before the tenant added a failing `checks.yaml`, when the next build is deployed, its post thread names the build and its gate shows Redo, and a Redo click re-parks the same plan under the new bundle with no planning model call, so a later Approve runs the failing checks.
- AE2. **Covers R1, R2.** Given two parked adp runs and one parked beta run, when a compatible build deploys, each run gets one thread reply, the administrators get one adp summary naming two moved runs, and a second worker pod of the same build sends nothing more.
- AE3. **Covers R10, R12.** Given a run parked on build B that build C cannot replay, a deploy of C with `--accept-unreplayable` and a floor above B, when the team clicks Approve on the old post, the click is refused with Redo and Reject offered, and a Redo starts one new run seeded with the plan that parks at the plan gate on C.
- AE4. **Covers R11.** Given a run parked at the policy gate whose review scanner gate recorded semgrep digest D, and a release whose floor entry invalidates digest D for the gates stage, when the team clicks Redo, the review gates rerun with the current semgrep image and the policy gate parks again, while the plan and the implementation are kept.

### Scope Boundaries

- Repair, limit, model path, and dependency parks keep their own retry and resume paths and get only the sweep's move and thread reply. Redo is offered on gate parks only.
- New runs are unchanged. They start on the current build and pin the active bundle, as today.
- Runner images get no version list and no per-image floor.
- **Considered and not built:** a dispatcher that reads the newest floor from the platform database. The dispatcher applies the floor of its own image, and the inbound webhook deploys in the same release as the workers, so the gap lasts only for a rollout. Evidence that the webhook and workers deploy on separate schedules would change this.
- **Considered and not built:** recording at park time the highest floor the parking build carried, to keep runs on a rebuilt defective commit below the floor. The rollback guard (KTD14) already refuses such a build unless the operator overrides it. A release cut from a branch without the fix that lands after a floor entry would change this.
- **Considered and not built:** a third worker slot so releases can land while unmovable runs are undecided. The deploy refuses instead and names the runs, because a third slot adds a standing old-build worker for a rare case. Repeated blocked releases in practice would change this.

### Deferred to Follow-Up Work

- Retiring `inv resume-parked`'s manual newer-build sweep once the release sweep has run in AWS for a release cycle.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **The sweep runs in each tenant's activity worker after its build becomes current.** It starts as a background task in `_start_current_slot_services` (`services/orchestration/worker.py`), so the drain slot never sweeps, and it polls the worker deployment until the current version equals its own build before it moves anything, because `repin_if_replayable` refuses to move a run unless the caller's build is current. It skips every run whose park was made on its own build, so a worker restart on the same build, such as the off-hours wake, sends nothing. It runs the same way locally and in AWS. (session-settled: user-approved — chosen over a separate deploy step: one code path for every posture.)
- KTD2. **The sweep is deduplicated per run, not per sweep.** Each reply is a side-effect ledger row keyed by tenant, run, and build, and the summary is one row keyed by tenant and build. A single claim for the whole sweep would expire after 300 seconds on a long sweep and let a second pod repeat every reply. The sweep re-reads each run's park key before replying, so a run decided after the listing gets no stale reply.
- KTD3. **`repin_if_replayable` reports an outcome, not a bool.** The outcomes are moved, already current, busy with an activity or child in flight, cannot replay with the replay error, and versioning off. The sweep and the summary need the difference, and existing callers keep treating moved as true.
- KTD4. **Redo is its own workflow update on the park's update ID.** A new `apply_redo_decision` update, not a third value of `apply_gate_decision`, because an older build reads any non-affirmative value of that update as Reject. Redo records into the same gate decision slot `apply_gate_decision` checks, so the first decision wins whichever update or path sends it, and both the dispatcher and `inv gate` send the per-park `update_id`. An older build answers the unknown update with an error the dispatcher reports as not waiting.
- KTD5. **The Redo branch is guarded where a Redo is handled, not where the park opens.** The park's wait accepts a recorded Redo decision with no patch check, and the workflow evaluates `_patched_at(_REDO_DECISION_PATCH, <park ordinal>)` only after the wait returns with a Redo, and in the button refresh path when it computes visibility. A park that opened before the patch replays its opening with no marker, so a check at park open would never offer Redo on the runs already parked at release time, ADSER-38 among them.
- KTD6. **Redo visibility is computed by an activity.** At park time and at each button refresh, an activity compares the build the park was made on with the current build and the run's pinned bundle with the tenant's active bundle. Bundles have no order, so "newer" means "different". The dispatcher rechecks at click time and answers a Redo with nothing to adopt with a reply that the run is current.
- KTD7. **The floor is an append-only list of timestamp floors in `config/platform/release-floor.yaml`.** A build ID is the package version plus the UTC time the image was built, and it is minted after the commit, so an entry's `minimum_build` means every build minted before that moment is below the floor. The author stamps an entry with the UTC time the entry is written, before any build carries it, and the deploy refuses a build that is below a floor it carries itself (U8). The list is append-only, so CI checks monotonicity from the file alone despite the shallow CI checkout, and entries from earlier package versions stay valid after a version bump. `config/platform` is a build source, so a floor edit mints a build that carries it. (session-settled: user-approved — chosen over naming the fixing build: the fixing build ID does not exist at commit time.)
- KTD8. **Invalidations are stage-scoped.** An entry's `invalidates` names `plan`, `implementation`, `review`, or `gates`, either for every build below its floor or for exact runner image digests. `gates` covers the review stage's scanner gates and the commit stage's `dependency_scan`. Redo reruns from the earliest invalidated stage at or before the park, and a plan or implementation invalidation found at a park after the plan gate becomes a Redo restart (KTD10).
- KTD9. **Each scanner gate records the exact image reference it ran.** Digests have no order, so a digest invalidation matches exact references only. A subprocess scanner run records an explicit `subprocess` reference, which no digest entry matches. Only gate evidence that predates this change, and so has no reference field, counts as affected, because rerunning a scan costs less than trusting one from a known-bad image. (session-settled: user-approved — chosen over "older than digest" entries: digests cannot be compared.)
- KTD10. **A Redo that cannot rerun in place restarts the ticket from history.** This covers a run that cannot move, whether or not it is below the floor, and a run whose plan or implementation is invalidated after the plan gate. The dispatcher forwards the restart to the token's tenant worker through the `AlertActionWorkflow` path the Restart run action uses, so every store it touches is scoped to that tenant. The seed (plan text, context package, base commit, and the plan review verdict and evidence) is decoded from the old run's history with `fetch_history`, which needs no worker on the old build. The old run is ended by terminate, and its execution is settled `CANCELLED` and its work claim and intake record released outside the workflow, because local stacks have no drain worker to run a reject. The restart extends `restart_task` in `services/orchestration/task_restart.py` and claims its ledger reference, so a Redo, a second Redo, and an administrator Restart start one run between them. (session-settled: user-directed — chosen over a restart from scratch: the plan is kept to avoid model spend.)
- KTD11. **The replay refusal runs in the new image before slots are planned.** In AWS, `platform_deploy.deploy` runs a one-shot task on the new task definition that replays every live parked run and refuses when one fails, before `plan_slots`. Locally, `_refuse_to_strand` replays parked runs with the host checkout and passes those that replay. The AWS check fails closed when Temporal is unreachable, and the local check keeps its best-effort behavior for a stopped stack. (session-settled: user-directed — chosen over drains alone: this partly reverses KTD1 of `docs/plans/2026-11-26-2133-fix-run-recovery-gaps-plan.md`, which kept drains and did not refuse, and drains still serve running runs and accepted parked runs.)
- KTD12. **The next release refuses while accepted runs are undecided.** Workers run in two slots, so a release after an `--accept-unreplayable` deploy finds both slots holding pinned runs. The deploy refuses and names the drain runs to decide, and the administrator summary of the accepting build says so.
- KTD13. **Image setting changes restart drains.** The deploy compares the rendered image settings with the live drain's and restarts a changed drain slot through the existing `restart` in `scripts/eks_deploy_task.py`. The activity worker's termination grace period already lets in-flight activities finish before the old pod exits.
- KTD14. **The rollback guard compares the two images' floors.** The deploy reads the highest floor of the outgoing build and of the new build, each from its own image, and refuses when the new one is lower, because a rebuilt older commit mints a later build ID that would otherwise pull runs off the fixed build. An outgoing image without the floor file, or whose image is gone, counts as having no floor.
- KTD15. **Rerun stages take a redo ordinal in their audit and evidence IDs.** Stage event IDs are fixed today and duplicates are dropped, so a rerun stage appends the redo ordinal, and readers of a run's review and policy evidence select the newest ordinal.
- KTD16. **Bundle adoption changes the pin key, carried in a Temporal header.** A Redo records a new pin under the new park key. A workflow outbound interceptor registered with `TenantConfigInterceptor` adds the pin epoch as a header to every activity and child workflow start, the inbound activity interceptor keys its cache on the execution and that header, and `recorded_config_bundle` resolves the pin recorded for that epoch. A header changes no activity input type and does not affect replay.

### High-Level Technical Design

The release sweep, per tenant per build:

```mermaid
sequenceDiagram
  participant W as Tenant activity worker (build N)
  participant T as Temporal
  participant DB as Platform database
  participant S as Slack posting service
  W->>T: poll deployment until current build is N
  W->>DB: list parked runs (AWAITING_HUMAN or suspended_flows)
  loop each parked run not parked on build N, serial
    W->>T: repin_if_replayable
    T-->>W: moved, current, busy, or cannot replay
    alt moved or current
      W->>T: suspension_state (park key)
      W->>T: refresh_park_buttons, so the post can show Redo
    else stays on its build
      W->>DB: park key from suspended_flows or HUMAN_INTERVENTION_REQUESTED
    end
    alt code defect park and moved
      W->>T: resume signal NEWER_BUILD
    end
    W->>DB: ledger row (tenant, run, build)
    W->>S: thread reply, with Redo and Reject for an unmovable gate park
  end
  W->>DB: ledger row (tenant, build)
  W->>S: administrator summary
```

Redo at a gate park:

```mermaid
stateDiagram-v2
  [*] --> Parked
  Parked --> Approved: apply_gate_decision approve
  Parked --> Rejected: apply_gate_decision reject
  Parked --> Redoing: apply_redo_decision
  Redoing --> RerunFromStage: run can move, and no plan or implementation invalidated after the plan gate
  Redoing --> RestartSeeded: run cannot move, or plan or implementation invalidated after the plan gate
  RerunFromStage --> Parked: new park key, new post, old post superseded
  RestartSeeded --> [*]: old run terminated, new run starts at plan gate
  Approved --> [*]
  Rejected --> [*]
```

Which stage a Redo reruns, by park and invalidation:

| Park | Nothing invalidated | `gates` invalidated | `review` invalidated | `plan` or `implementation` invalidated |
|---|---|---|---|---|
| plan gate | re-park the same plan | re-park the same plan | re-park the same plan | `plan` starts a new plan child, and `implementation` re-parks the same plan |
| review gate | rerun review | rerun dependency preparation when a `dependency_scan` reference matches, else rerun review | rerun review | Redo restart |
| policy gate | rerun policy | rerun dependency preparation when a `dependency_scan` reference matches, else rerun review, then policy | rerun review, then policy | Redo restart |
| commit `lockfile`, `dependency_scan` | rerun dependency preparation | rerun dependency preparation | rerun dependency preparation | Redo restart |
| commit `file_claim`, `workflow_files` | retry the commit | retry the commit | retry the commit | Redo restart |

### Assumptions

- The inbound webhook and the tenant activity workers deploy in the same release, so a dispatcher's own floor is the release's floor except during a rollout.
- A tenant whose Slack channel is disabled receives no thread reply and learns of a move through `inv` output and the administrators.

---

## Implementation Units

### U1. Release floor file, loader, and CI checks

- **Goal:** a committed release file that the platform reads and CI validates.
- **Requirements:** R8, R9 (KTD7, KTD8).
- **Dependencies:** none.
- **Files:**
  - `config/platform/release-floor.yaml` (new, with an empty `floors:` list)
  - `services/orchestration/release_floor.py` (new)
  - `services/integration/credentials.py`
  - `tests/unit/test_release_floor.py` (new)
- **Approach:**
  1. Parse the file through `load_platform_config` with `config_version: 1`, refusing an entry without `minimum_build`, `reason`, and `advisory`, or with an unknown `invalidates` stage.
  2. Expose the highest floor, whether a build is below it with `is_newer_build`, and the invalidations that apply to a build or a recorded image reference.
  3. Register the version in `_CURRENT_CONFIG_VERSIONS`.
- **Patterns to follow:** `services/integration/runtime_profiles.py` for a committed platform catalog, and `services/orchestration/platform_escalation.py` for refusals with a reason.
- **Test scenarios:**
  - An empty list has no floor, and every build is above it.
  - A build minted one second before an entry's stamp is below the floor, and one minted at the stamp is not.
  - An entry without `reason` is refused, naming the entry.
  - An `invalidates` entry naming an unknown stage is refused.
  - A digest invalidation matches the exact image reference and not another tag of the same repository.
  - The committed file passes the CI checks: entries are in ascending order, no entry's version prefix is newer than `pyproject.toml`'s version, and no stamp is later than the HEAD commit time.
  - An entry with an older version prefix still passes after the package version is bumped.
- **Verification:** the committed file loads, and the CI test refuses a hand-made lowered floor.

### U2. Scanner gates record their image reference

- **Goal:** each scanner run records the exact image it used, so a digest invalidation can find the runs it affects.
- **Requirements:** R11 (KTD9).
- **Dependencies:** none.
- **Files:**
  - `services/orchestration/gates/scanner_pod.py`
  - `services/orchestration/gates/builtin.py`
  - `services/orchestration/temporal_activities/lockfile.py`
  - `tests/unit/test_scanner_pod.py`
  - `tests/unit/test_gate_contract.py`
- **Approach:**
  1. Return the pod's image reference with each scanner result, and carry it into the gate result's evidence for the review stage's scanner gates.
  2. Record it for the commit stage's `dependency_scan` as well.
  3. A subprocess scanner records the explicit `subprocess` reference (KTD9).
- **Patterns to follow:** the existing evidence fields on scanner gate results in `services/orchestration/gates/builtin.py`.
- **Test scenarios:**
  - A semgrep pod run records `semgrep_image` with its digest in the gate result.
  - The `dependency_scan` gate records the trivy and osv-scanner references.
  - A subprocess run records the `subprocess` reference, and no digest entry matches it.
  - Gate evidence without a reference field counts as affected by a digest entry.
- **Verification:** a gate result from a pod run carries the reference in its evidence.

### U3. Repin outcomes and the replay check

- **Goal:** callers can tell a moved run from one that cannot replay, and a deploy can replay every parked run against a build.
- **Requirements:** R1, R2, R13 (KTD3, KTD11).
- **Dependencies:** none.
- **Files:**
  - `services/orchestration/worker_versioning.py`
  - `services/integration/slack/dispatcher.py`
  - `services/orchestration/parks.py`
  - `scripts/replay_parked.py` (new)
  - `tests/unit/test_worker.py`
  - `tests/unit/test_replay_parked.py` (new)
- **Approach:**
  1. Return an outcome type from `repin_if_replayable` carrying the replay error, and update its callers to read the moved outcome.
  2. Add a replay function that lists a tenant-agnostic set of live parked runs and replays each with this process's `WORKFLOWS`, without moving them.
  3. Add `scripts/replay_parked.py`, which prints the runs that fail and exits non-zero, and fails closed when Temporal is unreachable.
- **Patterns to follow:** the replay and history recheck in `repin_if_replayable`, and the exit-code contract of `scripts/pinned_executions.py`.
- **Test scenarios:**
  - A run with a pending activity reports busy and is not moved.
  - A history the build cannot replay reports cannot replay with the replay error text.
  - A run already pinned to the current build reports current, and the dispatcher still applies its decision.
  - The replay script exits non-zero and names the run when one parked run fails replay.
  - The replay script exits non-zero when Temporal is unreachable.
- **Verification:** dispatcher and resume callers behave as before for moved runs.

### U4. Redo decision surfaces and the floor check on Approve

- **Goal:** gate posts, the dispatcher, and `inv gate` offer and route Redo, and no path approves a below-floor run that cannot move.
- **Requirements:** R3, R6, R7, R10 (KTD4, KTD5, KTD6).
- **Dependencies:** U1, U3.
- **Files:**
  - `services/orchestration/temporal_workflows/draft_pull_request.py`
  - `services/orchestration/temporal_workflows/park_buttons.py`
  - `services/orchestration/remedies.py`
  - `services/operator_remedy.py`
  - `services/integration/slack/messages.py`
  - `services/integration/slack/tokens.py`
  - `services/integration/slack/dispatcher.py`
  - `services/orchestration/gate_decision.py`
  - `scripts/gate_decision.py`
  - `tasks/__init__.py`
  - `tests/unit/test_slack_dispatcher.py`
  - `tests/unit/test_slack_messages.py`
  - `tests/unit/test_gate_decision.py`
  - `tests/unit/test_draft_pull_request_workflow.py`
- **Approach:**
  1. Add a `redo` action to the gate kind's token actions, a `REDO_GATE` remedy step with its button, and `REDONE` and `SUPERSEDED_BY_REDO` post states.
  2. Let the park's wait accept a recorded Redo decision with no patch check, and evaluate `_REDO_DECISION_PATCH` per park only after the wait returns with a Redo, and in the refresh path when it asks the visibility activity whether Redo applies (KTD5). Include the Redo step in the remedy of each refreshed post.
  3. Add `apply_redo_decision`, validated against the waiting park, recording into the gate decision slot `apply_gate_decision` checks (KTD4).
  4. In the dispatcher, recheck visibility at click time. For Approve, read the run's pinned build as Temporal describes it after the repin attempt, and refuse whenever that pin is below the floor, including when the repin raised, reported busy, or the run could not be described. Reply with Redo and Reject buttons signed by the current build.
  5. Change `inv gate` to target one park key through `resume_park` with the dispatcher's per-park `update_id`, add `--redo`, and apply the same floor check to `--approve`.
  6. Send a Reject on a run whose pinned build has no polling worker through the terminate-and-release path of U6, recording the rejection outside the workflow.
- **Patterns to follow:** `resume_park` in `services/orchestration/parks.py` for a keyed CLI decision, and `_patched_at` in `draft_pull_request.py` for a per-point patch.
- **Test scenarios:**
  - A park made on the current build and bundle shows Approve and Reject only.
  - A park whose bundle differs from the tenant's active bundle shows Redo.
  - A Redo click and an Approve click on one park apply only the first, and the second reports it.
  - A Redo sent to a run on a build without the update is reported as not waiting and never rejects the gate.
  - An Approve on a below-floor run that cannot move is refused, and the reply carries Redo and Reject.
  - An Approve on a below-floor run whose repin raises is refused.
  - A history parked before `_REDO_DECISION_PATCH`, moved to the new build, offers Redo after a refresh and accepts it.
  - A Reject on a run whose build has no polling worker ends the run `CANCELLED` and releases its claim.
  - `inv gate --approve` on that run is refused with the same reason.
  - `inv gate --redo` sends the keyed update, with the per-park update ID, to the one park the issue waits on, and a later Slack Approve on the same park reports the Redo.
  - A user outside the gate allowlist is refused Redo as for Approve.
  - A history recorded before `_REDO_DECISION_PATCH` replays on the new build.
- **Verification:** the Slack and CLI paths give the same outcome for each decision.

### U5. Redo execution: bundle adoption and stage reruns

- **Goal:** a Redo on a run that can move reruns from the right stage on the current build and bundle and parks again.
- **Requirements:** R4, R5, R11 (KTD8, KTD15, KTD16).
- **Dependencies:** U1, U2, U4.
- **Files:**
  - `services/orchestration/temporal_workflows/draft_pull_request.py`
  - `services/orchestration/tenant_pinning.py`
  - `services/orchestration/worker.py`
  - `services/orchestration/temporal_activities/manifest.py`
  - `services/coordination/manifest.py`
  - `services/orchestration/temporal_activities/persistence.py`
  - `tests/unit/test_draft_pull_request_workflow.py`
  - `tests/unit/test_tenant_pinning.py`
- **Approach:**
  1. On Redo, run an adoption activity that records the tenant's active bundle as a new pin under the new park key and returns the pin epoch.
  2. Add a workflow outbound interceptor beside `TenantConfigInterceptor` that sends the pin epoch as a header on every activity and child workflow start, and key the activity pin cache on the execution and that header (KTD16).
  3. Look up the release's invalidations for the run's build and recorded image references, and rerun from the earliest invalidated stage at or before the park, per the stage table in the High-Level Technical Design.
  4. Append the redo ordinal to stage audit and evidence IDs, and select the newest ordinal where a run's review and policy evidence is read.
  5. Pass the rerun through `_hold_at_period_budget` before any stage with model cost.
- **Patterns to follow:** the plan stage loop in `_produce_plan` that reruns the plan child under a new child ID after a model path park.
- **Test scenarios:**
  - Covers AE1. A plan gate Redo re-parks the same plan text, starts no plan child, and the next activity reads the adopted bundle.
  - A plan gate Redo with `invalidates: [plan]` starts one new plan child and parks its plan.
  - Covers AE4. A policy gate Redo with a matching digest invalidation reruns the review scanner gates and then policy, keeping the plan and the commit.
  - A review gate Redo with no invalidation reruns review only, and the rerun's `REVIEW_COMPLETED` events are recorded beside the first ones.
  - A worker that cached the old pin runs the next activity under the adopted bundle.
  - A commit-stage checks activity after the Redo reads the adopted bundle's `checks.yaml`.
  - A policy gate Redo with a matching trivy digest reruns dependency preparation, then review and policy.
  - A Redo while the tenant's period budget is spent parks at the budget hold instead of rerunning review.
  - The old park's post is marked superseded, and the new park's post carries a new park key.
- **Verification:** a Redo produces exactly one new park and no duplicate audit rows.

### U6. Redo restart for runs that cannot rerun in place

- **Goal:** a Redo on a run that cannot move, or whose plan or implementation is invalidated after the plan gate, restarts the ticket as one new run seeded with its plan.
- **Requirements:** R10, R12 (KTD10).
- **Dependencies:** U3, U4.
- **Files:**
  - `services/orchestration/task_restart.py`
  - `services/orchestration/intake_runtime.py`
  - `services/orchestration/intake_reconciler.py`
  - `services/orchestration/temporal_workflows/draft_pull_request.py`
  - `services/orchestration/alert_actions.py`
  - `services/integration/slack/dispatcher.py`
  - `tests/unit/test_task_restart.py`
- **Approach:**
  1. In the dispatcher, forward the restart to the token's tenant worker through the `AlertActionWorkflow` path the Restart run action uses, and audit the Redo with the clicking actor and approval basis under the restart ledger reference.
  2. In the tenant worker, extend `restart_task` with a seeded, terminate-based variant that claims its existing ledger reference.
  3. Decode the plan text, context package, base commit, and the plan review verdict and evidence from the old run's history.
  4. Terminate the old run, persist its execution as `CANCELLED`, and release its work claim and intake record through the existing `retry_intake` release.
  5. Start a new run through `TemporalStarter` with new defaulted seed fields on `DraftPullRequestInput`, which skip planning, re-record the seeded plan review verdict and evidence under the new execution, and park the seeded plan at the plan gate on the current build.
  6. When the release invalidates the plan, start the new run without a seed.
- **Patterns to follow:** `restart_task` in `services/orchestration/task_restart.py`, and the forwarded Restart run action in `services/orchestration/alert_actions.py`.
- **Test scenarios:**
  - Covers AE3. A Redo on an unmovable below-floor run terminates it and starts one seeded run that parks at the plan gate with the same plan text.
  - Two Redo clicks and an administrator Restart on the same run start one run between them.
  - The seeded run's branch claim succeeds because the old claim was released first.
  - With `invalidates: [plan]`, the new run plans from the start.
  - A movable policy gate run with `invalidates: [implementation]` restarts as a seeded run.
  - An unmovable run above the floor whose bundle differs restarts as a seeded run on Redo.
  - A Redo through the inbound webhook for tenant A releases no tenant B intake record for the same issue key.
  - The orphan reconciler sends no reclaimed alert for the terminated run.
  - The seeded run passes the policy stage with the re-recorded plan review evidence.
  - The next intake pass does not start a third run for the ticket.
- **Verification:** the old execution ends `CANCELLED`, and the new execution records the seed's base commit.

### U7. Release sweep and notifications

- **Goal:** each tenant's parked runs move to a new build on their own, and teams and administrators are told.
- **Requirements:** R1, R2, R10, R11 (KTD1, KTD2, KTD12).
- **Dependencies:** U1, U3, U4.
- **Files:**
  - `services/orchestration/release_sweep.py` (new)
  - `services/orchestration/worker.py`
  - `services/orchestration/notifications.py`
  - `services/orchestration/parks.py`
  - `tests/unit/test_release_sweep.py` (new)
  - `tests/unit/test_worker.py`
- **Approach:**
  1. Start the sweep from `_start_current_slot_services`, after polling the deployment until this build is current, with a bound that logs and gives up.
  2. List the tenant's parked runs from `AWAITING_HUMAN` executions and `suspended_flows` rows, skipping runs whose park was made on this build.
  3. For each run, serially and honoring Retry-After, repin it first. On a moved or current outcome, confirm the park through `suspension_state` and send `refresh_park_buttons` so the post can show Redo. For a run that stays on its build, read the park key from its `suspended_flows` row or newest `HUMAN_INTERVENTION_REQUESTED` event.
  4. Resume a code defect park on a move, and post one thread reply under a ledger row keyed by tenant, run, and build. A gate park that cannot move gets Redo and Reject buttons in the reply, and other parks get the reply only.
  5. Find the park post from the newest `alert_delivery` or `park_buttons_delivery` ledger result for the execution.
  6. Send one administrator summary per tenant and build, which names any run held on a drain and states that the next release waits on it.
- **Patterns to follow:** `resume_each` in `services/orchestration/parks.py`, `post_thread_reply` in `services/orchestration/notifications.py`, and `alert_platform_failures` in `services/validation/platform.py`.
- **Test scenarios:**
  - Covers AE2. Two parked runs get one reply each and the administrators one summary naming both as moved.
  - A second sweep of the same build sends nothing.
  - A run decided between the listing and its reply gets no reply.
  - A code defect park is resumed after a move.
  - A run that cannot replay is listed as unmovable with its error, and its reply carries Redo and Reject when it is below the floor.
  - A tenant with no parked runs gets no summary.
  - A restarted worker of the same build sends nothing for a run parked on that build.
  - A repair park below the floor gets a reply without buttons.
  - With versioning on and no worker left on the old build, an unmovable run still gets its reply from the park key in the database.
  - The drain slot does not run the sweep.
  - A worker whose build never becomes current within the bound logs and sends nothing.
- **Verification:** after a reload, every parked run's post thread has one reply naming the build.

### U8. Deploy safeguards

- **Goal:** a deploy refuses a release that would strand or downgrade parked runs, and runner image fixes reach drains.
- **Requirements:** R13, R14, R15 (KTD11, KTD12, KTD13, KTD14).
- **Dependencies:** U1, U3.
- **Files:**
  - `scripts/platform_deploy.py`
  - `scripts/aws_release.py`
  - `scripts/eks_deploy_task.py`
  - `tasks/__init__.py`
  - `tests/unit/test_platform_deploy.py`
  - `tests/unit/test_eks_deploy.py`
  - `tests/unit/test_tasks.py`
- **Approach:**
  1. Run `scripts/replay_parked.py` and the floor reader as one-shot tasks on the new task definition in `platform_deploy.deploy` before `plan_slots`, read the replay task's log stream after a refusal to print the run IDs, and read the outgoing build's floor from its own task definition with an exit code that means no floor file.
  2. Refuse a build that is below a floor it carries itself (KTD7).
  3. Add `--accept-unreplayable` and `--accept-lower-floor` to `inv aws-release` and pass them through.
  4. Make the slot refusal name the drain runs to decide when both slots hold pinned runs.
  5. In `eks_deploy_task`, restart a drain slot through `restart` when the rendered image settings differ from the live drain's (KTD13).
  6. Locally, let `_refuse_to_strand` pass parked runs the host checkout replays, and treat `--accept-unreplayable` as `--force` for the rest.
- **Patterns to follow:** `pinned_runs` and `refuse_stranded` in `scripts/platform_deploy.py`, and `restart` in `scripts/eks_deploy_task.py`.
- **Test scenarios:**
  - A release whose build cannot replay a parked run is refused and prints the run ID read from the task's log stream.
  - The same release with `--accept-unreplayable` proceeds and keeps the run on the drain.
  - A release after an accepting release, with its drain run undecided, is refused and names the run.
  - A release whose floor is lower than the outgoing build's is refused unless `--accept-lower-floor` is passed.
  - A changed `SEMGREP_IMAGE` restarts the drain slot, and an unchanged one leaves it running.
  - An outgoing image without the floor file counts as no floor, and the deploy proceeds.
  - A build below a floor it carries is refused.
  - A local reload passes a parked run the checkout replays and refuses one it cannot replay without `--force`.
  - The AWS replay check refuses when Temporal is unreachable.
- **Verification:** the deploy refusals print the runs and the flag that overrides them.

### U9. Documentation and release verification rows

- **Goal:** operators, tenants, and release verification cover the new behavior.
- **Requirements:** R1 to R15.
- **Dependencies:** U4, U5, U6, U7, U8.
- **Files:**
  - `README.md`
  - `CHANGELOG.md`
  - `docs/operator-remedies.md`
  - `docs/slack-escalation.md`
  - `docs/release-verification.md`
  - `docs/plans/2026-11-26-2133-fix-run-recovery-gaps-plan.md`
- **Approach:**
  1. Document the sweep, Redo, the release floor and how to raise it, and the two deploy overrides.
  2. Add section 4 rows for the release sweep, Redo at the plan gate, Redo restart, and the deploy refusal.
  3. Add a pointer in the run-recovery plan's KTD1 to KTD11 here.
- **Patterns to follow:** the section 4 table rows in `docs/release-verification.md`.
- **Test expectation:** none, documentation only.
- **Verification:** each new flag and decision appears in the README and the runbook.

---

## Verification Contract

| Gate | Command or check | Applies to |
|---|---|---|
| Lint and format | `uv run ruff check .` and `uv run ruff format --check .` | every unit |
| Unit, end-to-end, and integration tests | `uv run --no-sync inv ci` | every unit |
| Security scan | `uv run --no-sync inv sast` | every unit |
| Terraform and Go | `uv run --no-sync inv terraform-test` and `uv run --no-sync inv go-test` | U8 |
| Scope check | `gitnexus detect-changes -r agentic-development-platform` before the commit message | every unit |
| Local release check | `inv local-up` on the stack holding ADSER-37 and ADSER-38, then Redo on ADSER-38 in Slack | U4, U5, U7 |
| AWS release check | `inv aws-release`, then the new section 4 rows in the AWS session | U7, U8 |

## Definition of Done

- Every requirement is covered by a unit's test scenarios, and every workflow change has a pre-patch replay test.
- ADSER-38 is redone from Slack on the local stack without a Reject, re-parks with the same plan, and runs the failing `checks.yaml` after Approve.
- The full Verification Contract passes, and `gitnexus detect-changes` shows only the expected symbols.
- No abandoned-attempt code, temporary diagnostics, or scratch files remain in the diff.

---

## Deferred / Open Questions

### From 2026-11-30 review

- **Should a park whose recorded output an invalidation covers refuse Approve?** Today R10 refuses Approve only for a below-floor run that cannot move, and R11 only marks an invalidated park for redo, so a team can still approve a policy gate whose scan ran on a digest the release declared invalid, and the run then commits on that result. Refusing Approve on such a park, from Slack and `inv gate`, evaluated at click time and offering Redo and Reject instead, enforces the invalidation but removes a team's option to accept the risk. The answer changes R10, U4's dispatcher and CLI checks, and AE4.
