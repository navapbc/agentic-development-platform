# Operating the platform

Everyday commands, security scanning, recovery, and troubleshooting.

## Everyday commands

Run `inv --list` for the full set. The common tasks are below.

| Task | Purpose |
| --- | --- |
| `inv local-up`, `inv local-down` | Build, migrate, and start the stack, or stop it with volumes preserved |
| `inv repos-compose` | Write `compose.repositories.yaml`, which mounts each tenant's bundle directory and each tenant's repositories that name a `path` read-only into repository intelligence, the repositories at `/tenants/<tenant>/repositories/<name>`. Run it after editing a `repositories.yaml`. See [Source-control repositories](../config/configuration.md#source-control-repositories) |
| `inv k8s-reload`, `inv k8s-deploy`, `inv k8s-delete [--volumes]` | Rebuild and roll the cluster workloads, apply the manifests for the last build, or remove the workloads |
| `inv aws-login` | Sign in when needed and write the AWS credentials to the cluster |
| `inv repos-sync [--repo NAME]`, `inv fetch-results [--repo NAME]` | Copy the local-backend repositories and local gate engines into the cluster, or bring the agent branches and their results back |
| `inv gate-engine-images` | Build the example gate engines on the hardened base, push them to the local `registry` service, and write the digest-pinned `GATE_ENGINE_IMAGES` and `GATE_REGISTRY_TLS_VERIFY=true` settings for image-mode gates into `config/local/platform.env` |
| `inv runtime-images` | Build the catalog sandbox images, the sandbox `tls-sidecar`, and the buildah builder into the local cluster, push the checks, semgrep, trivy, and osv-scanner images to the local `registry` service, and write the digest-pinned `RUNTIME_IMAGES`, `OPENHANDS_AGENT_SERVER_IMAGE`, `SANDBOX_TLS_SIDECAR_IMAGE`, `GATE_ENGINE_BUILDER_IMAGE`, `SEMGREP_IMAGE`, `TRIVY_IMAGE`, and `OSV_SCANNER_IMAGE` into `config/local/platform.env` |
| `inv image-scan --image REF` | Scan images the local Docker holds with the Amazon Inspector SBOM generator and Scan API, pushing nothing. See [image governance](../image-governance.md) |
| `inv image-mode-findings --component NAME` | List the findings of a component's pinned release that a build from source would fix, from scans of its release artifacts and its build inputs. See [build capacity](../images/reuse-and-publishing.md#build-capacity) |
| `inv logs [--service NAME] [--tenant NAME]` | Follow logs for the stack or one service. `activity-worker` and `mcp-gateway` follow the deployment of the tenant `--tenant` names |
| `inv platform-logs [--match TEXT]` | Print the platform log records the collector stored, which outlive a pod or container replacement |
| `inv cost-rollup [--execution-id ID] [--tenant NAME]` | Print one execution's per-stage cost, token, and budget rollup with its tenant, or every execution's totals with a per-tenant summary when `--execution-id` is omitted. `--tenant` keeps only the executions recorded under that tenant |
| `inv reconcile-usage [--execution-id ID] [--tenant NAME]` | Compare the Langfuse generations with the recorded usage of one execution, or of every execution with a per-tenant summary. `--tenant` keeps only that tenant's executions and generations. Exits 2 when any execution disagrees |
| `inv db-migrate`, `inv db-reset` | Apply migrations, or rebuild the schema then migrate |
| `inv temporal-upgrade` | Back up the Temporal databases and upgrade them one minor release at a time |
| `inv schedules-install` | Remove the untenanted reap and intake schedules, which each tenant's worker replaces with its own |
| `inv seed` | Load allowlisted seed data |
| `inv smoke-test`, `inv connectivity-check` | Health and Bedrock path checks |
| `inv test` | Run the pytest suite |
| `inv ci` | Run lint, the format check, the type check, the test tiers, and the evaluation gate as CI does. Needs the local stack running for the Postgres row-level security, tenant role, and tenant backfill tests, unless `REQUIRE_POSTGRES=0` is set, and its repository intelligence image for the Zoekt tests, unless `REQUIRE_ZOEKT=0` is set |
| `inv sast` | Run the SAST, secret, misconfiguration, and dependency scans against the accepted-findings register. Needs Docker |
| `inv terraform-test` | Run `terraform test` in each Terraform module that has a `tests` directory, as CI does. Needs Terraform 1.11 or later |
| `inv tunnel-start`, `inv tunnel-stop`, `inv tunnel-status` | Manage the Bedrock connectivity tunnel |
| `inv cbm-build [--source PATH] [--ref TAG]` | Build and vendor the `codebase-memory-mcp` binary, cloning upstream by default |
| `inv reap [--apply]` | Reap expired orphan artifacts, dry-run by default |
| `inv resume-parked [--issue ISSUE\|--workflow-id ID] [--tenant NAME]` | Repin every execution parked for a newer agent build to the current build and signal it to retry, from the host, each in its tenant's namespace. `--tenant` limits it to that tenant's executions. With `--issue` or `--workflow-id`, resume the tenant's run parked on the model path, in the activity worker pod or with `--local` on the host |
| `inv tenant-jobs --pause\|--resume [--tenant NAME]` | Pause or resume the tenant's jobs as Park all jobs and Resume jobs do in Slack, audited with the operator as the actor. Resume triggers the tenant's intake schedule. Add `--local` to run on the host instead of the activity worker pod |
| `inv limit-grant --request --limit NAME --amount N [--execution-id ID --usage N] [--tenant NAME]` | Request a limit increase inside the platform band, as Request increase does in Slack. A run limit needs `--execution-id` and `--usage`, and a period request reads the spend from the tenant's budget. Add `--local` to run on the host instead of the activity worker pod |
| `inv limit-grant --approve\|--deny --request-id ID [--tenant NAME]` | Approve or deny the pending request whose ID the administrators' alert shows, as Approve and Deny do in Slack, editing that alert and resuming the runs a grant releases |
| `inv prune-worker-versions` | Delete the drained versions of the Temporal worker deployment |
| `inv scrub-workspaces [--root PATH]` | Rewrite every execution workspace remote URL that carries a credential an earlier release persisted. Add `--local` to run on the host instead of the activity worker pod |
| `inv intake [--source jira\|rebar] [--schedule]` | Reconcile ticket intake into runs, single pass by default. `--source` defaults to `TICKET_BACKEND` and must match it. Add `--local` to run on the host instead of the activity worker pod |
| `inv rebar-changes [--new] [--field-changes] [--status-changes]` | Report rebar ticket changes since the last intake pass without starting work or moving the intake cursor |
| `inv import-rebar-tickets --xlsx PATH [--reset] [--status S] [--limit N]` | Seed the rebar ticket store from a Jira xlsx export |
| `inv rebar-review-plan --ticket ID [--gate-ref REF]` | Run rebar's plan-review gate against the platform tier config |
| `inv rebar-review-code --base REF --head REF` | Run rebar's code-review gate against the platform tier config |
| `inv operator-done --workflow-id ID --repo REPO --branch BRANCH [--closed-unmerged]` | Fetch a local source-control run's results, verify them, and signal the workflow |
| `inv publish-jumphost-image --tag TAG` | Build, scan, push, and sign the jumphost base image in the account ECR repository |
| `inv temporal-certs generate --out DIR`, `inv temporal-certs put --dir DIR [--import-to-acm]` | Issue self-signed Temporal TLS certificates, or check a certificate directory and write it to Secrets Manager |
| `inv eks-deploy [--command "restart DEPLOYMENT..."]` | Run the eks-deployer task, which deploys the EKS workloads from inside the VPC, or restarts the named deployments, where `tenant-workers` names every tenant's activity worker and `mcp-gateway` every tenant's MCP gateway, or with `--command check-policies` lists the pods no NetworkPolicy selects |
| `inv tenant-verify-aws [--context CTX] [--outputs FILE] [--repo T=R] [--only GROUPS]` | Check the AWS tenant boundary with read-only calls and print PASS, FAIL, or SKIP for each check. See [Verifying the tenant boundary in AWS](../setup/aws.md#verifying-the-tenant-boundary-in-aws) |
| `inv tenant-isolation-probe --tenant T [--other T2] [--context CTX] [--master-key-arn ARN]` | From inside the tenant's activity worker, attempt to read the LiteLLM master key, select other tenants' database rows, call a LiteLLM admin route, signal another tenant's Temporal namespace, and send the platform-only `tenant_lifecycle` signal. Prints one line per attempt and exits 1 unless every attempt is refused. |
| `inv webhook-certs issue --dir DIR [--name NAME]`, `inv webhook-certs import --dir DIR` | Issue a self-signed certificate for the inbound webhook load balancer, or import it into ACM for `eks_webhook_certificate_arn` |
| `inv mcp-gateway-certs issue --dir DIR [--domain DOMAIN]`, `inv mcp-gateway-certs import --dir DIR` | Sign the MCP gateway certificate for `*.<eks_mcp_gateway_domain>` with the platform CA in DIR, or import it into ACM for `eks_mcp_gateway_certificate_arn`, never into the webhook certificate |
| `inv publish-platform-images` | Build the platform, repository-intelligence, collector, TLS sidecar, eks-deployer, OPA, and buildah images and the example gate engine images, copy the pinned Langfuse, ClickHouse, LiteLLM, OpenHands agent-server, semgrep, trivy, and osv-scanner images, scan each with Amazon Inspector before the push, push those without a blocking finding to ECR, sign the catalog images, and write their references to `images.auto.tfvars.json` |
| `inv aws-release [--var-file FILE] [--yes] [--allow-sleep-window]` | Plan the composition root with the published images, apply it after confirmation, run `inv db-bootstrap-roles`, and run `inv platform-deploy`. It refuses to start, and to deploy after the apply, while the off-hours sleep runs within the hour |
| `inv aws-services-check [--region REGION]` | Name each ECS service of the platform cluster that runs fewer tasks than it wants, has a failed or unfinished rollout, or runs an older task definition revision than its newest. Run it after `inv aws-release` |
| `inv aws-destroy [--var-file FILE] [--plan-only] [--delete-images] [--delete-stores]` | Destroy the composition root after the account ID is typed, keeping the bootstrap root, the images, and the ticket stores |
| `inv temporal-deploy` | Apply the Temporal schema, replace the server tasks with its current task definition, register the namespace, and replace the UI tasks |
| `inv temporal-ui` | Start one Temporal UI task, forward `localhost:8443`, or `--port`, to it through the jump-host, and scale the UI back to zero when interrupted |
| `inv eks-api` | Forward `localhost:9443`, or `--port`, to the private EKS API through the jump-host, and write the kubeconfig of `--context agentic-platform-eks` |
| `inv publish-temporal-images [--arch arm64\|amd64]` | Build and push the Temporal server and admin-tools images, skipping an image whose tag is already pushed |
| `inv approve-pr --workflow-id ID [--reject] [--pr-closed] [--merged]` | Release an approval or PR-close pause on a running workflow |
| `inv gate --issue KEY --gate NAME [--approve\|--reject]` | Resolve a configured human-intervention gate parked at `AWAITING_HUMAN` |
| `inv worktree-new --path DIR --branch BRANCH [--create]` | Add a git worktree and give it a virtualenv the worktree owns |
| `inv worktree-check [--repair]` | Report worktrees that share or lack a virtualenv, and provision them with `--repair` |

See [Recovering a stuck intake](#recovering-a-stuck-intake) for the retry, repair, and restart commands that drive a ticket after a failure.

## Security scanning

`inv sast` stages the files git tracks or would track, so ignored files such as `config/local/platform.env` stay out of every report, and scans them with Semgrep, Bandit, Trivy, and gitleaks. gitleaks also scans every commit reachable from the checked-out commit, so local refs that CI does not clone, such as stashes or agent checkpoints, stay out of the scan, and pip-audit checks every package version and hash that `uv.lock` pins, which is the set CI and both images install, against OSV, including the OpenSSF malicious-package records. The scan also lists every locked release younger than seven days with its PyPI provenance attestation, for the reviewer, without failing on it. The scan needs Docker and uv. Bandit scans the shipped code and leaves out `tests/`. Semgrep, Trivy, and gitleaks run from the digest-pinned images the platform gates use. Reports land in `.sast/`, and the CI `sast` job uploads them as an artifact.

The scan fails on any finding that [security/sast-accepted.yaml](../../security/sast-accepted.yaml) does not accept, and on any accepted entry that no longer matches a finding. Fix every finding in the code, and never add a register entry. Each change that clears a finding removes its entry. The register keeps only the exceptions a third party imposes, each with its reason in its `justification` and in the documentation of the resource it covers, the git history findings that a history rewrite will clear, and the `uv-missing-dependency-cooldown` entry, which records the decision that `uv lock` applies no release-age cooldown, so a security release installs the day it is published. An entry matches on the tool, the rule, the path, and the normalized source line, so it survives a line move but not an edit to the flagged line. A secret finding matches on a digest of the line, or on the commit fingerprint for a history finding, so the register never holds the matched value.

A pip-audit advisory in a locked release that has no fixed release is accepted in [security/dependency-exceptions.yaml](../../security/dependency-exceptions.yaml) instead of the register. Each entry names the `advisory`, the `package`, and its locked `version`, with a `reason`, the `created` and `expires` dates, the `requester`, and the `approver`. An entry expires no more than `EXCEPTION_WINDOW_DAYS`, 30, after it was created, the same window as an image finding exception. The entry accepts the advisory only in that version and only through its `expires` day. The scan fails on an expired entry, on an entry whose `created` date is still ahead, on an entry whose advisory has a fixed release, and on an entry that matches no finding, so an upgrade of the package removes its entry, and an advisory that is still unfixed at expiry needs a new approved entry. The scan refuses an entry for a malicious package record, an OSV `MAL-` advisory, and refuses a `pip-audit` entry in the register. `inv sast` lists each accepted advisory with its expiry, requester, and approver.

## Recovering a stuck intake

The Jira intake reconciler turns a labeled ticket into a draft-PR execution on each pass, and the rebar reconciler does the same for a ready ticket in the store. `inv intake` runs one pass from the source `TICKET_BACKEND` names, and `inv intake --schedule` installs its recurring Temporal schedule for the tenant `--tenant` names, `jira-intake-<tenant>` or `rebar-intake-<tenant>`. Installing one removes the tenant's schedule for the other source and the untenanted `jira-intake` and `rebar-intake` schedules, so each tenant runs one intake schedule. `INTAKE_SCHEDULE_ID` overrides the schedule name. When an execution fails, or a ticket needs another attempt, the commands below drive it without signalling Temporal by hand.

`inv intake --retry TICKET [--repo REPO]` clears the intake dedup for a failed ticket, marks its stale executions failed, and resets its sequence gate, so the next poll relaunches the ticket from a clean state. Add `--repo` to scope the retry to one repository when the ticket fanned out to several. The retry acts only on the rows the tenant of the worker it runs on recorded, so a ticket key that another tenant also uses keeps that tenant's intake records, executions, work claims, and sequence gate. It refuses while a workflow for the ticket is still running. Before it clears anything it records an `intake_retry` audit event, in the `audit_events` table and the audit object store, that lists each intake record, work claim, and stale execution it removes.

The two backends track admission differently, and the retry clears both cursors. Jira intake lists every open issue on each pass, so the side-effect ledger decides on its own whether a ticket is admitted again. The rebar poll instead compares each ticket against a per-ticket revision in `<repo_root>/.rebar-poll-watermark.json`, and a ticket whose revision is already recorded is reported as `rebar_poll_noop` rather than offered to intake. A retry or a restart therefore also releases the ticket from that file. The retry runs in a different process from the poll and against a shared mount whose advisory locks cannot be relied on, so it does not edit the watermark. It writes a marker file naming the ticket under `<repo_root>/.rebar-poll-releases/`, and the next pass drops the marked tickets as it loads the cursor. Each release writes its own uniquely named marker and a pass deletes only the markers it read, so a release that lands while a pass is in flight survives that pass and takes effect on the following one. Exclude `.rebar-poll-watermark.json`, `.rebar-poll-watermark.json.*.tmp`, and `.rebar-poll-releases/` from the ticket repository's version control.

Both commands read `backend.repo_root` from the tenant's `tickets.yaml`, which must be an absolute path. `inv restart` resolves it on the host and the poll resolves it inside the worker, so a relative path names a different store in each. The config load refuses a relative path for every consumer rather than leaving the mismatch to surface during an incident.

A release reports what it could not do rather than withholding the restart. It warns when the watermark file does not exist at the configured path, when the cursor no longer holds the ticket, when the rebar store cannot be read to check readiness, and when the store does not list the ticket as ready, because the next pass would then report the ticket blocked rather than start it. Clear its blockers or move it to an open status, then run the command again. The readiness check reads the rebar store through the same throttled fetch the store uses elsewhere, so it can refresh the tickets branch on the host.

When automated CI repair exhausts its attempts, the draft-PR workflow parks at the `AWAITING_HUMAN` state and posts a comment on the ticket. Read the failing Security, Test, or Lint stage in Jenkins to see what to change, then resolve the pause with one of the following.

`inv repair ISSUE --retry` re-runs CI and the automated repair loop on the current branch head. Use it after you push a fix to the branch, or when the failure was transient. It does not re-read the ticket or re-run the coding agent.

`inv repair ISSUE --abandon` ends the parked execution as human-abandoned. It leaves the draft PR open and re-runs nothing.

`inv restart ISSUE [--repo REPO]` abandons the parked execution and re-triggers intake in one step, so a corrected ticket relaunches a fresh execution with a new coding-agent implementation. It waits for the abandoned workflow to finalize before it clears the intake state. This is the usual command after you edit a ticket that failed.

Every decision records the operator identity in the audit trail. The identity is read from the operating system account that runs the command, not a flag, so it cannot be recorded under another name.

When the review and approval gates are enabled, a workflow instead pauses at `AWAITING_PR_APPROVAL` and `AWAITING_PR_CLOSE`. Release those with `inv approve-pr --workflow-id ID`, add `--reject` to reject the pull request, and pass `--pr-closed` with `--merged` to stand in for the GitHub PR-closed webhook. The workflow id prints when the pipeline starts. On the local source-control backend a run parks at `AWAITING_PR_CLOSE` on every run rather than only under the approval gate, because there is no merge webhook, and `inv operator-done` is what releases it. See [Local source-control backend](../config/configuration.md#local-source-control-backend).

Every alert that stops or parks a run ends with a `Next step:` line. While the tenant's Slack channel is enabled, the tenant's line names the buttons of the Slack post and no command. Without Slack, and in every administrator alert, the line names the command for the operators `DEPLOYMENT_POSTURE` names. `host`, the default, names the `inv` tasks above with the run's tenant. `deployed` names the `kubectl` command that runs the same step in the tenant's activity worker. [docs/operator-remedies.md](../operator-remedies.md) records the design and the guard that checks every rendered command.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `inv repos-compose` reports repository checkouts not found | A repository in `repositories.yaml` names a `path` with no checkout behind it. Clone it there, correct the `path`, or remove the entry |
| `inv connectivity-check` fails | The Bedrock path is not open. Confirm `BEDROCK_CONNECTIVITY_PROVIDER` and its keys, then rerun `inv tunnel-start` |
| Smoke test reports a database failure | Migrations have not run. Apply them with `inv db-migrate` |
| Container build fails resolving `nava-rebar` | The PyPI index is unreachable. Confirm network access to install the `review` extra |
| A cluster deployment does not become ready | Read its logs with `inv logs --service NAME`. A worker that cannot reach a Compose service names the address. Confirm compose publishes the port and that `K8S_COMPOSE_ADDRESS` reaches the host from a pod |
| `inv smoke-test` reports expired AWS credentials, or LiteLLM returns an expired-token error | Run `inv aws-login`. The pods read the new credentials within a few minutes without a restart |
| Intake defers every ticket with `model_unavailable` | The model path probe names a failing hop. Run the command the `model_path_unavailable` alert names, `inv aws-login` for `credentials`, `inv tunnel-start --detach` for `bedrock_path`, or `inv k8s-reload` for `litellm`. The next intake pass starts the deferred tickets |
| A ticket is stuck at `AWAITING_HUMAN` | CI repair exhausted and the workflow parked. Fix the branch and run `inv repair ISSUE --retry`, or edit the ticket and run `inv restart ISSUE` |
| A ticket is at `AWAITING_HUMAN` after a `model_unavailable` alert | A plan stage model call found the model path unavailable and the run parked. Run the restore command the alert names. The next intake pass resumes the run, or `inv resume-parked --issue ISSUE` resumes it at once |
