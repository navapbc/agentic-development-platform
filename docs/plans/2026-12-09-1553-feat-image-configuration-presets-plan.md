---
title: Image Configuration Presets - Plan
type: feat
date: 2026-12-09
topic: image-configuration-presets
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-brainstorm
execution: code
deepened: 2026-12-09
---

# Image Configuration Presets - Plan

## Goal Capsule

- **Objective:** Each deployment runs the image setup that suits it, from fast and permissive on a developer workstation to fully enforced in production. Production admits only catalog images whose build provenance traces to the deployment's trusted release workflow, whether that workflow runs on github.com or a GitHub Enterprise host. A broken custom image is refused with a list of what it lacks, and a new operator can set the platform up locally or in AWS by following the documentation step by step.
- **Means:** Per-dimension settings in the existing image policy with four named presets (KTD1), provenance signed through AWS Signer and Notation on release-only tags (KTD5, KTD6, KTD7, KTD14), published-image reuse and a local daily publish run (KTD11, KTD12), a sandbox image preflight (KTD10), and an indexed documentation section (KTD13).
- **Product authority:** This Product Contract. The four presets, their dimensions, and the trust rules below are settled. The Planning Contract decides how each is built, and the R wins on product behavior.
- **Execution profile:** One PR, the existing `ADP-160` branch and PR 88, released as v0.3.0. Units run in the dependency order of the Unit Index. Every commit message uses the `ADP-160` key.
- **Who finishes:** The executor implements and verifies every unit and hands over commit messages. The user runs every commit and every push. The post-hold checklist under Operational Notes runs after pushes to `agentic-development-platform` resume.
- **Stop conditions:** Stop and ask when the U1 registry check shows ECR cannot store or serve an attached provenance artifact, when a unit would need a push to `agentic-development-platform`, or when a change would alter image behavior for a deployment that sets no preset.
- **Open blockers:** None. Pushes to `agentic-development-platform` are on hold until this work is complete. The test repositories can be pushed.

---

## Product Contract

Product Contract preservation, changed: R9, R22, A6, F3, the preset table, and the attestation wording in R1, R11, and AE3 now name build provenance signed through AWS Signer by the deployment's catalog publisher in place of GitHub build provenance, so private repositories and GitHub Enterprise hosts are supported. R28 to R37 add catalog publisher trust, tenant provenance, release guards, and upgrade behavior. R23 is clarified to name ECR, since a reload copies images into the local registry. R3, R4, and R5 now order the trust dimensions only, with the low-churn image source a deployment setting outside that order. R16 adds the image push task, AE8 and the Terraform success criterion allow a declared self-hosted runner, and R38 adds Slack alerts from the local publish run.

### Summary

The platform gains one image policy model with four presets, named platform development, client development, staging, and production. A deployment selects a preset and a tenant may only tighten it. The development presets accept image tags, resolved per run, while production requires digests, signatures, and build provenance signed by the deployment's trusted release workflow. Workstations pull published low-churn images in place of compiling them, and a custom sandbox image is checked against a stated contract before any run uses it. The README becomes a short entry point to a documentation section that walks through local and AWS setup.

### Problem Frame

Images have one fixed setup today. Every image reference must carry an `@sha256:` digest in every environment, every local reload compiles every image, and the trust checks are either fully on in AWS or fully off on a workstation. Nothing checks build provenance anywhere.

That single setup costs each kind of user something different. A local `inv k8s-reload` takes 40 to 60 minutes, most of it compiling Langfuse and other images whose inputs rarely change. During the build the Docker VM runs short of CPU and memory, running pods fail their probes or are OOM-killed, and downloads time out. A client developer building a custom Java sandbox image on Colima had to reference it by a digest the cluster could not resolve, and found the sandbox requirements one failure at a time. Those requirements include the user ID, the read-only root filesystem, and the tools the platform runs in the pod, and no document states them. That client debugs through an LLM because the setup knowledge is spread across a 166 KB README and 18 topic documents with no index. Production, meanwhile, cannot require that an image came from the platform's own build pipeline.

Clients host code on github.com, GHE.com, and GitHub Enterprise Server, in public and private repositories. GitHub artifact attestations cover private repositories only on GitHub Enterprise Cloud and do not run on GitHub Enterprise Server, so a provenance check tied to them would leave some clients out.

The push hold on the platform repository adds a constraint. Only a workstation can publish platform images to ECR until pushes to that repository resume, so nothing the GitHub workflow produces can be relied on during this work.

### Key Decisions

- **Four presets cover every deployment.** Platform development, client development, staging, and production. Governs R2. (session-settled: user-approved, chosen over keeping one fixed setup for every environment, because the needs of speed, custom images, and enforcement conflict.)
- **Per-dimension settings in the existing image policy, with presets.** Governs R1, R3, R4, R5. (session-settled: user-directed, chosen over fixed named modes and over trust expressed by promoted repositories, because a promotion model does not cover a local setup with self-built images.)
- **One preset per deployment, tightened only.** Governs R3, R4. (session-settled: user-directed, chosen over an administrator-only setting and over per-tenant choice within bounds, because a tenant must not weaken a shared deployment.)
- **Tags resolve at each run's start.** Governs R6, R7. (session-settled: user-directed, chosen over resolution at bundle activation and at pod start, because it matches how Redo moves a parked run onto a new config bundle.)
- **Production trusts catalog provenance signed through AWS Signer by the deployment's catalog publisher.** Governs R9, R28, R33. (session-settled: user-directed, chosen over GitHub artifact attestations, because those need GitHub Enterprise Cloud for private repositories and do not run on GitHub Enterprise Server.)
- **The platform keeps no list of publishers.** Governs R28, R31. (session-settled: user-directed, chosen over a list of trusted publishers per tenant, because administrators would maintain every tenant's GitHub hosts and repositories.)
- **Tenant images keep the signature requirement and opt in to provenance.** Governs R30, R31, R32. (session-settled: user-directed, chosen over requiring tenant provenance in production, because the tenant signature already proves which repository published the image and tenant builds run in tenant CI.)
- **Release guards are enforced by IAM and a tag ruleset.** Governs R29, R34, R35. (session-settled: user-approved, chosen over documenting the self-hosted runner risk only, because IAM can enforce the runner type through a customized OIDC subject at low cost.)
- **Production waits for the first release with provenance.** Governs R36. (session-settled: user-approved, chosen over an administrator-signed backfill, because a backfill cannot show which workflow built the image.)
- **The low-churn image source is a deployment setting outside the tighten order.** Governs R3, R4, R5. (session-settled: user-approved, chosen over ordering local builds against published images, because the source governs how a workstation obtains images and not which images are trusted.)
- **Local publish failures and release guard drift post to Slack.** Governs R38. (session-settled: user-approved, chosen over the report and launchd log alone, because the daily guard check is the only detector outside the release workflow.)
- **A failing custom image is refused everywhere, and catalog extension is the documented default.** Governs R14, R15, R26. (session-settled: user-directed, chosen over warning in development and over warning everywhere, because a failing image fails every run later, after model spend.)
- **Published images replace local builds outright.** Governs R17. (session-settled: user-approved, chosen over a BuildKit layer cache in ECR, because a layer cache still runs every build on the workstation.)
- **The platform image stays a local build.** Governs R19. (session-settled: user-approved, chosen over pulling it, because it changes with every source edit.)
- **The local publish run selects from local tags.** Governs R20. (session-settled: user-approved, chosen over GitHub's newest stable tag, because local tags exist during the push hold and let a user limit the run to one version.)
- **Client development builds locally until the hosting work.** Governs R18. (session-settled: user-directed, chosen over pulling upstream public images and over early org-scoped ECR access, because the client cannot pull these changes during the hold.)
- **The README becomes an entry point to a documentation section.** Governs R24, R25. (session-settled: user-directed, chosen over growing the README, because it is already 166 KB.)
- **The model ships as one unit in v0.3.0.** No preset or capability ships alone, and the work lands on the `ADP-160` branch for v0.3.0. (session-settled: user-directed, chosen over landing part of the model first or in a later release, because the hold lasts until the work is done and v0.3.0 is the release this ticket targets.)

### Actors

- A1. Platform developer, who runs the platform on a workstation and changes its sources.
- A2. Client developer, who runs the platform locally for a client and builds custom sandbox images.
- A3. Platform administrator, who selects a deployment's preset and its catalog publisher.
- A4. Tenant, who publishes a config bundle, may tighten the preset, and may require provenance on its own images.
- A5. Local publisher, the scheduled run on one designated workstation.
- A6. Catalog publisher, the release workflow a deployment trusts for catalog provenance, by default the platform's GitHub publish workflow.

### Requirements

**Policy presets**

- R1. The image policy carries a setting for each image dimension: the reference form, the signature requirement, the provenance requirement, and the image source, alongside its existing signature and scan settings.
- R2. Four named presets ship, each defining every dimension as the preset table below shows.
- R3. A deployment selects exactly one preset and may override a trust dimension (reference form, signature, provenance, or scan gate) only in the stricter direction. It may set the low-churn image source either way.
- R4. A tenant's bundle may tighten any trust dimension, and a bundle that loosens one or sets the image source is refused with a message naming the dimension.
- R5. A staging or production deployment refuses a policy whose effective setting on any trust dimension is looser than its preset.
- R37. A deployment that sets no preset keeps today's image behavior on every dimension.

| Dimension | Platform development | Client development | Staging | Production |
| --- | --- | --- | --- | --- |
| Reference form | Tag or digest | Tag or digest | Tag or digest | Digest only |
| Signature | Not required | Not required | Required | Required |
| Provenance | Not required | Not required | Not required | Required for catalog images, and for tenant images whose bundle requires it |
| Low-churn image source | Published image when it matches, otherwise local build | Local build | Published images | Published images |
| Scan gate | Off | Off | On | On |

**Reference resolution**

- R6. Under a preset that allows tags, the platform resolves a tag to a digest when a run starts, records the digest in the run's manifest, and uses that digest for the run's life.
- R7. A parked run whose tag now resolves to a newer digest offers Redo, and Redo moves it onto that digest as it moves a run onto a new config bundle.
- R8. Every pod the platform creates names its image by digest, so pod admission keeps refusing a reference without one.

**Trust enforcement**

- R9. Under a preset that requires provenance, a catalog image runs only when it carries build provenance signed by the deployment's catalog publisher, and any other catalog image is refused with a message naming the image and the missing provenance.
- R10. Under a preset that requires a signature, an image without a valid AWS Signer signature is refused, as signature verification does today.
- R11. The development presets admit images without a signature or provenance.
- R28. Each deployment names one catalog publisher, meaning the repository, release workflow, refs, runner type, and signing profile its catalog provenance must come from, and the default is the platform's own publish workflow.
- R29. Only the catalog publisher's release workflow, running on a `v` tag, can sign catalog provenance.
- R33. Provenance signing and verification work for public and private repositories on github.com, GitHub Enterprise Cloud, GHE.com, and GitHub Enterprise Server.
- R36. Until a release carrying provenance exists, a production deployment refuses catalog images with a message naming v0.3.0 as the first such release, and no catalog image is given provenance after it was built.

**Tenant provenance**

- R30. Under the production preset, a tenant image requires the tenant's signature, and requires provenance only when the tenant's bundle requires it.
- R31. A tenant that requires provenance declares in its bundle the repository, workflow, and refs its provenance must name, and the platform keeps no list of tenant publishers or repositories.
- R32. The platform ships one reusable provenance step that the catalog publish workflow and tenant publish workflows call.

**Release guards**

- R34. The release workflow refuses to sign unless its repository restricts creating, updating, and deleting `v` tags, and signing requires a GitHub-hosted runner unless the publisher declares a self-hosted one.
- R35. An `inv` task applies and checks the GitHub settings the release guards need, for the platform repository and for any fork or mirror.
- R38. A failed local publish run or a drifted release guard check posts to the platform escalation Slack channel.

**Client images**

- R12. The sandbox image contract is stated in one place. It covers the agent server entrypoint, user ID 10001, a read-only root filesystem writable only at `/tmp` and `HOME`, the tools the platform runs in the pod (`sh`, `tar`, `git`, `curl`, `mktemp`), and tools installed at build time.
- R13. A catalog image satisfies the contract, and so does an image that extends a catalog image without changing its user, entrypoint, or tools.
- R14. A preflight tests a sandbox image against the contract and lists every unmet requirement.
- R15. A config that names a sandbox image failing the preflight is refused under every preset.
- R16. The preflight runs on the workstation during config checks, before a tenant publishes a bundle, and when the platform's push task pushes a sandbox image.

**Image supply**

- R17. Under platform development, `inv k8s-reload`, `inv local-up`, and `inv runtime-images` pull each low-churn image from the platform ECR when a published tag carries the content hash of the local sources, and build it locally otherwise.
- R18. A missing tag, absent AWS credentials, or an unreachable ECR falls back to a local build with a one-line note and never fails the reload. Client development always builds locally.
- R19. Low-churn images are every published image except the platform, OPA, and EKS deployer images.
- R20. A local publish run publishes and reports for one chosen ref, a pinned local tag or the newest local tag matching a pattern, never a branch. It mirrors the GitHub workflow's publish and report steps except provenance.
- R21. The local publish run can be scheduled daily on one designated workstation, using the AWS session the host agent renews.
- R22. Locally published images carry an AWS Signer signature from the non-production profile and no provenance, so staging admits them and production never does.
- R23. A reload never pushes an image to ECR, and only a local publish run pushes to ECR from a workstation. Copying an image into the local registry is not a push.

**Documentation**

- R24. The README is an entry point holding the overview, a quick start for local and AWS setup, and links into the documentation section.
- R25. A documentation section with an index carries the step-by-step local and AWS setup, catalog and custom images, the four presets, provenance and release guards, and every config file.
- R26. The custom image guide leads with extending a catalog image, shows a minimal extension, and states when an image not based on the catalog is justified.
- R27. A full review checks every documented step against the code, keeping content unless the review finds it wrong.

### Key Flows

- F1. Platform developer reload
  - **Trigger:** A1 runs `inv k8s-reload` after changing platform sources.
  - **Actors:** A1, A5
  - **Steps:** The reload computes each low-churn image's content hash, pulls each matching published image, builds the rest and the platform image, and rolls the cluster.
  - **Outcome:** Only changed images build.
  - **Covered by:** R17, R18, R19, R23
- F2. Client custom sandbox image
  - **Trigger:** A2 needs a Java sandbox with project-specific settings.
  - **Actors:** A2, A4
  - **Steps:** A2 extends the catalog Java image, references it by tag in a tenant profile, and runs config checks. The preflight passes or lists what is missing. A run resolves the tag at its start.
  - **Outcome:** A2 reaches a working run without hidden requirements.
  - **Covered by:** R6, R12, R13, R14, R15, R16, R26
- F3. Production refusal
  - **Trigger:** A3 deploys a production config naming a catalog image without the catalog publisher's provenance.
  - **Actors:** A3, A6
  - **Steps:** Validation refuses the config and names the image and the missing provenance.
  - **Outcome:** No catalog image without provenance runs in production.
  - **Covered by:** R5, R9, R36
- F4. Local daily publish
  - **Trigger:** The schedule fires on the designated workstation.
  - **Actors:** A5
  - **Steps:** The run selects its tag, publishes absent content tags with signatures, runs the upstream release check and exception review, and writes a report.
  - **Outcome:** ECR holds signed images for the chosen version, and reloads elsewhere pull them.
  - **Covered by:** R20, R21, R22
- F5. Catalog release
  - **Trigger:** A release admin pushes a `v` tag to the catalog publisher's repository.
  - **Actors:** A6
  - **Steps:** The publish workflow pushes the catalog images and calls the reusable provenance step. The step confirms the tag ruleset, assumes the signing role through the customized OIDC subject, and attaches and signs one provenance statement per image.
  - **Outcome:** Production deployments admit the release's catalog images.
  - **Covered by:** R29, R32, R34

### Acceptance Examples

- AE1. **Covers R6, R7.** Given a run started under client development with tag `adp-local-v1`, when the client rebuilds and pushes `adp-local-v1` while the run is parked, then the run keeps its recorded digest, its park offers Redo, and Redo moves it onto the new digest.
- AE2. **Covers R4.** Given a staging deployment, when a tenant publishes a bundle that sets the signature requirement to not required, then the bundle is refused with a message naming the signature dimension.
- AE3. **Covers R5.** Given a production deployment whose policy overrides provenance to not required, when the policy loads, then the deployment refuses it as looser than the production preset.
- AE4. **Covers R14, R15.** Given a sandbox image that leaves `USER root` set and lacks `git`, when config checks run, then the config is refused with both the user and the missing tool listed.
- AE5. **Covers R9, R22.** Given an image published by the local publish run and signed with AWS Signer, when a staging config names it, then it is admitted, and when a production config names it, then it is refused for missing provenance.
- AE6. **Covers R17, R18.** Given a reload with no AWS session, when it reaches a low-churn image, then it builds that image locally and prints one line saying why.
- AE7. **Covers R30, R31.** Given a production deployment, when a tenant that declares no provenance requirement names its own signed image, then the image is admitted, and when the tenant's bundle requires provenance from repository `client/app` and the image's provenance names another repository, then it is refused naming the repository field.
- AE8. **Covers R29, R34.** Given the provenance step running on `refs/heads/main`, or on a self-hosted runner for a catalog publisher that declares none, when it requests the signing role, then AWS refuses the role and no provenance is signed.

### Success Criteria

- A reload whose low-churn images are already published builds only the platform image and finishes in under 15 minutes.
- A reload causes no pod restarts or OOM kills.
- A clean Colima setup reaches a working Java run from the documentation alone with a catalog-based image.
- Unit tests prove that an enforcing preset refuses an image without provenance, with a clear message.
- Terraform tests prove the production signing role admits only the release workflow on a `v` tag from a GitHub-hosted runner, or from a self-hosted runner when the catalog publisher declares one.

### Scope Boundaries

**Deferred for later**

- Hosting images for other teams, through org-scoped ECR access, pull-through caches, or ECR Public, after v0.3.0.
- Cross-account provenance verification of catalog images, with the hosting work.
- Client development pulling published or upstream low-churn images.
- Trust expressed by promoted repositories, to revisit with the hosting work.
- A cluster admission controller, such as Kyverno or Ratify, verifying provenance at pod admission.
- Tenant-owned signing profiles in tenant AWS accounts, named in the tenant bundle.
- GitHub's attest job covering digests a local publish run already pushed.
- Bounding BuildKit parallelism with a dedicated builder.
- Investigating why no scheduled `publish-images` run is on record.
- Running production provenance signing from the platform repository, which the post-hold checklist covers once pushes resume.

**Outside this product's identity**

- A developer workstation as a source of build provenance.
- Pushing tags or code to the platform repository as part of this work.

### Dependencies / Assumptions

- The push hold on the platform repository lasts until this work is complete, and the user resumes those pushes only after it is. Pushes to the test repositories stay available for end-to-end runs.
- The local publish run needs a valid AWS session from the host agent, which is uninstalled since the release verification, and permission to sign with the platform's non-production Signer profile.
- Catalog provenance is verified in the AWS account that holds the catalog publisher's signing profile, as signatures are verified today.
- The 15-minute reload target is an assumption to confirm once reuse is measured.
- The client path is proven by a clean Colima setup run by the platform developer, because the client cannot pull the changes during the hold.

### Outstanding Questions

**Deferred to Implementation**

- The minimum GitHub Enterprise Server version that supports tag rulesets and OIDC subject customization, to be stated in the release guard docs.
- Which test repository and test signing role carry the U4 workflow run.

### Sources / Research

- `services/integration/image_policy.py` holds the digest rule, the signature verification switch, and the scan gate.
- `scripts/tenant_render.py` renders the `agentic-dev-platform-tenant-images` admission policy that requires a digest in every pod.
- `services/orchestration/gates/image_admission.py` runs the scan gate in the worker and builds the Notation trust policy, and `services/orchestration/gates/registry_auth.py` installs it in each gate, checks, and scanner pod and verifies before each pull.
- `docker/buildah.Dockerfile` builds Notation and the AWS Signer plugin into the builder image.
- `infra/terraform/examples/private-bedrock/variables.tf` and `image-governance.tf` give the pull pods the only outbound access to `verification.signer.<region>.amazonaws.com`, for the revocation check.
- `infra/terraform/github-image-publisher/main.tf` and `infra/terraform/tenant/publisher.tf` grant `signer:SignPayload` to the publisher roles, and `infra/terraform/tenant/signing.tf` creates one Signer profile per tenant.
- `infra/terraform/rebar-ticket-store/policies.tf` already pins a role to one workflow through `job_workflow_ref`.
- `docs/image-governance.md` describes the five enforcement layers and the workstation settings.
- `docs/runtime-profiles.md` describes catalog profiles and building a tenant image from a catalog image.
- `docker/agent-server.Dockerfile` builds the catalog sandbox images, including `agent-server-jvm` with Java 21, Maven, and Python.
- `openhands/runtime/provisioner.py` sets the sandbox user, read-only root filesystem, writable paths, and the commands the platform runs in the pod.
- `.github/workflows/publish-images.yml` publishes from the newest stable tag on schedule and attests with `actions/attest-build-provenance`.
- `scripts/publish_platform_images.py` builds content-hashed tags, defines `PUBLISH_GROUPS`, and signs with AWS Signer through its `Signer` class.
- `infra/terraform/ecr/main.tf` makes ECR tags immutable.
- `scripts/local_renew.py` installs the host agent as a launchd LaunchAgent.
- The upstream `ghcr.io/openhands/agent-server:latest-java` image, rebuilt on 2026-12-09, has no `python`, `python3`, or `mvn` and runs as user ID 10001.
- AWS STS evaluates GitHub claim keys such as `job_workflow_ref` and `repository_id` only for the `token.actions.githubusercontent.com` issuer, and does not evaluate `runner_environment` (https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_iam-condition-keys.html).
- GitHub's OIDC subject customization accepts `include_claim_keys` such as `job_workflow_ref` and `runner_environment`, replaces the whole `sub` format for the repository, and is available on GitHub Enterprise Server (https://docs.github.com/en/actions/reference/security/oidc).
- `GET /repos/{owner}/{repo}/rulesets` needs only Metadata read for installation tokens, so a workflow's own token can read tag rulesets, though GitHub returns `bypass_actors` only to callers with write access to the ruleset (https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps).
- AWS Signer has no additional charge for Amazon ECR and Amazon EKS use (https://docs.aws.amazon.com/signer/latest/developerguide/Welcome.html).
- ECR counts each signature and attached artifact against the images-per-repository quota and removes them within 24 hours of deleting their image (https://docs.aws.amazon.com/AmazonECR/latest/userguide/image-signing.html).

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Presets are a named table in `image_policy.py`, with tighten-only overrides.** `image_policy.yaml` gains `preset` and one key per dimension: `references`, `provenance.required`, `sources.low_churn`, the existing `signatures.verification` for the signature dimension, and the existing `scan.gate`. The preset table lives in `services/integration/image_policy.py`, the single source of truth, and Terraform writes only the preset name and deployment overrides into the generated policy. Strictness runs digest over tag, required over not required, and scan on over off. A tenant tightens through a new `image_policy_tenant.yaml` in `BUNDLE_ONLY_FILES`, because a bundle file named `image_policy.yaml` would replace the platform policy through `env_config_path`. `preset`, `sources.low_churn`, and `provenance.catalog_publisher` are deployment-only, so the tenant file naming any of them is refused, and `sources.low_churn` sits outside the strictness order, so a deployment may set it either way. `admit` accepts a tag when the effective policy allows tags, and `admit_images` still requires a digest after resolution. Governs R1, R2, R3, R4, R5. (session-settled: user-directed, chosen over fixed named modes and over trust expressed by promoted repositories, because a promotion model does not cover a local setup with self-built images.)
- KTD2. **A policy with no preset keeps today's values.** No preset means digest only, the existing `signatures.verification` and `scan.gate` values, no provenance, and local builds. `config/local/image_policy.yaml.example` sets `platform-development`, and the local setup page and the CHANGELOG tell existing workstations to add it to their gitignored `config/local/image_policy.yaml`. The private-bedrock example gains an `image_policy_preset` variable that defaults to null and writes no preset. Governs R37. (session-settled: user-approved, chosen over changing an existing deployment's image behavior on upgrade, because the upgrade must change nothing until an operator picks a preset.)
- KTD3. **Tag resolution runs in `record_manifest`, and the digests travel with the pin.** `record_manifest` in `services/orchestration/temporal_activities/manifest.py` already resolves models at run start, and it now also resolves every tagged reference that `configured_images` lists, through ECR for ECR hosts and the OCI distribution API for the local registry. The digests become an `image_digests` field of `DeterminismManifest`, which the store writes once with the pin, and a Redo adoption carries its new digests in the `CONFIG_BUNDLE_ADOPTED` event for the new pin epoch. `TenantConfigInterceptor` binds the digest map for the run's pin epoch in a context variable beside `pinned()`, and a lookup in `services/integration/image_resolution.py` returns the recorded digest for a configured reference. Every path that builds a pod spec or a pull list calls that lookup, because those paths read image settings directly today. A resolution failure is retryable, and exhausted retries fail the run at start naming the image. A run with no `image_digests`, started before the upgrade, uses its bundle's references, which are digests. Governs R6, R8. (session-settled: user-directed, chosen over resolution at bundle activation and at pod start, because it matches how Redo moves a parked run onto a new config bundle.)
- KTD4. **A separate image watch offers Redo when a parked run's tags move.** `watch_bundle_activations` acts only on bundle changes and `refresh_for_bundle` skips runs pinned to the active bundle, so a new `watch_image_tags` loop in `services/orchestration/release_sweep.py`, started from `services/orchestration/worker.py`, re-resolves the tagged references of gate parks every `image_watch_seconds`, which defaults to 300. It refreshes a park once per new digest set through the ledger as `image_sweep_refresh`, and `redo_offer` offers Redo when the re-resolved set differs from the recorded one. `adopt_redo` resolves again at adoption, so a tag that moved twice lands on its newest digest, and `AdoptRedoResult` gains a refusal field that leaves the run parked with the reason posted when resolution fails. Redo onto moved digests invalidates the stages the release floor's `invalidated_stages` names for the moved images, as a bundle adoption does. Governs R7.
- KTD5. **Provenance is an in-toto SLSA v1 statement attached to the image and signed with Notation.** The statement's subject is the single-architecture manifest digest the pod pulls, and its predicate records the builder ID from `job_workflow_ref`, the caller's `workflow_ref`, the repository and repository ID, the ref, the commit, and `runner_environment`. `scripts/provenance.py` reads those fields from the OIDC token the role assumption used, so the statement names what IAM checked. It pushes the statement as an OCI 1.1 artifact with artifact type `application/vnd.in-toto+json` and the image as its `subject`, through three OCI distribution API calls with the ECR token. The `Signer` then signs the artifact digest, and its existing already-signed check counts only a signature from the profile it is signing with. Chosen over the `oras` CLI, because adding a binary would widen the builder image's supply chain for three HTTP calls. Governs R9, R32, R33. (session-settled: user-directed, chosen over GitHub artifact attestations, because those need GitHub Enterprise Cloud for private repositories and do not run on GitHub Enterprise Server.)
- KTD6. **Each signing identity is a Signer profile bound to one IAM role whose trust pins the workflow.** `infra/terraform/github-image-publisher` gains a production Signer profile and a `provenance-signer` role. Its trust accepts only a customized `sub` built from `repo`, `context`, `job_workflow_ref`, and `runner_environment`, anchored at the publisher repository and requiring a `ref:refs/tags/v*` context, `sign-provenance.yml` on `refs/tags/v*`, and the runner type, because AWS evaluates neither `runner_environment` nor any GitHub claim key outside github.com. The role takes the OIDC provider and the runner type as inputs, defaulting to `token.actions.githubusercontent.com` and `github-hosted`, so a contained deployment's catalog publisher on a GitHub Enterprise host or a declared self-hosted runner gets a matching trust. Its ECR grant covers only the catalog repositories, since IAM cannot limit `ecr:PutImage` to untagged pushes. The publisher, image-exception, and rebar writer roles that trust the platform repository accept both the default and the customized subject during the template switch. The tenant publisher and claims probe roles gain an optional customized subject input for tenants on any issuer. Governs R29, R33, R34. (session-settled: user-directed, chosen over supporting github.com only, because one tenant may use github.com and GitHub Enterprise hosts in parallel.)
- KTD7. **The worker checks provenance fields, and each pull verifies the statement's signature under its own trust policy.** For each image whose provenance is required, `services/orchestration/gates/image_admission.py` pages through every in-toto referrer of the image and checks each one's subject digest and fields against the expected identity from KTD8, caching the field result by image and artifact digest. It hands the digests of at most 10 field-matching candidates and the expected profile to the pull path, which is `RegistrySetup.before_pull` in each gate, checks, and scanner pod and the sandbox `image-verify` pod. That path verifies the image as today and then runs `notation verify` on the candidates under a second Notation configuration whose trust policy names only the expected profile, because Notation allows a repository scope in only one policy per file. The image is admitted when one candidate verifies, the `image-verify` pod runs when provenance is required even when no signature is, and the revocation check stays in the pod on every pull. Bundle activation runs the field check for catalog images, refusing a config on a field failure and retrying without recording a rejection on a registry fault. `services/orchestration/gates/dockerfile_images.py` applies the same check to catalog images named in `FROM` lines. Governs R9, R10, R30, R36. (session-settled: user-approved, chosen over giving the worker outbound access to the Signer revocation endpoint, because only the pull pods hold that access today.)
- KTD8. **The expected identity comes from one deployment setting and each tenant's bundle.** `image_policy.yaml` gains the deployment-only `provenance.catalog_publisher` with the repository, repository ID, workflow, ref pattern, runner type, and profile ARN, defaulting to the platform's `sign-provenance.yml` on `refs/tags/v*`. A tenant that requires provenance declares the repository, the caller workflow and ref, and the reusable workflow and ref in `image_policy_tenant.yaml`, and the declaration applies only to the tenant's own images, verified with the tenant's existing profile. Every expected ref pattern is matched against both the statement's caller ref and the ref in its builder ID. Tenant provenance is as strong as the tenant publisher role's trust, since that role both signs and publishes the declaration, and the docs direct tenants that need more to pin the role with the customized subject from KTD6. Governs R28, R30, R31. (session-settled: user-directed, chosen over a list of trusted publishers per tenant, because administrators would maintain every tenant's GitHub hosts and repositories.)
- KTD9. **Signing runs in a reusable workflow that checks the tag ruleset first.** `.github/workflows/sign-provenance.yml` is a reusable workflow that `publish-images.yml` calls on `v` tags with `id-token: write`, so `job_workflow_ref` names it. It refuses to sign unless an active ruleset, including one inherited from the organization, targets `refs/tags/v*` with rules restricting creating, updating, and deleting those tags. GitHub returns a ruleset's bypass actors only to callers with write access to it, so the bypass actor check runs in `inv github-release-guards --check` with administrator credentials and not in the workflow. It then assumes the signing role and runs `scripts/provenance.py`. Tenant publish workflows call it with their own role and profile, and GitHub Enterprise Server tenants copy it. `inv github-release-guards --repo <owner>/<name>` applies the subject template and the ruleset through `gh api`, `--check` reports drift without writing, and the local daily publish report includes the check. Governs R32, R34, R35. (session-settled: user-approved, chosen over documenting the self-hosted runner risk only, because IAM can enforce the runner type through the customized subject at low cost.)
- KTD10. **The preflight runs the image under the pod's limits with the Docker CLI.** `scripts/image_preflight.py` uses the current Docker context, so it serves Docker Desktop and Colima alike. It inspects the configured user and entrypoint, runs the image read-only as user 10001 with tmpfs `/tmp` and `HOME`, checks each tool with `command -v`, and starts the entrypoint to probe its health endpoint within a timeout. It exits 1 listing every unmet requirement and exits 2 for an infrastructure failure such as a missing daemon or a failed pull. The contract lives in `openhands/runtime/sandbox_contract.py`, which `provisioner.py` also reads, and build-time tools are documented only. Worker bundle activation has no Docker daemon, so `scripts/config_check.py`, `scripts/tenant_config.py`, and a new `inv image-push` task are where R15 is enforced. `inv image-push` runs the preflight and pushes to the local registry only on exit 0, and a tag moved by any other push is not preflighted. Governs R12, R14, R15, R16. (session-settled: user-directed, chosen over warning in development and over warning everywhere, because a failing image fails every run later, after model spend.)
- KTD11. **Reuse pulls by content hash and falls back to a build.** Before building, the reload computes each low-churn image's `content_hash` and finds a published tag ending in `-{hash}-{arch}` through `published_platform_tag`, and it matches mirrored upstream images such as Langfuse and Trivy by their pin. A match is pulled and retagged as the local compose tag, and any miss or error builds locally with one printed line. `_compose_build` in `tasks/__init__.py` then builds only the services that had no match, by passing them explicitly. The low-churn set is `PUBLISH_GROUPS` minus the platform, OPA, and EKS deployer images, and client development skips the lookup. Governs R17, R18, R19, R23. (session-settled: user-approved, chosen over a BuildKit layer cache in ECR, because a layer cache still runs every build on the workstation.)
- KTD12. **The local publish run checks out the selected tag in a temporary worktree and publishes from it.** `scripts/local_publish.py` takes `--ref` or `--ref-pattern`, picks the newest matching local tag by version order, builds a Python environment in the worktree so `release_version()` reads that tag's version, and runs the publish and finalize stages with the non-production profile. It then runs `scripts/upstream_releases.py`, `scripts/exception_review.py`, and the report steps, which move from inline shell in `publish-images.yml` into a shared `scripts/publish_report.py`, and writes the report under `~/.adp/publish-reports/`. With no matching tag it publishes nothing and reports why. `inv local-publish-install` writes a launchd LaunchAgent on the pattern of `scripts/local_renew.py`, and failures surface in the report and the launchd log. A failed run or a drifted guard check also posts to the platform escalation Slack channel that `load_platform_escalation` reads, through the existing `services/integration/slack` client. Governs R20, R21, R22, R38. (session-settled: user-approved, chosen over GitHub's newest stable tag, because local tags exist during the push hold and let a user limit the run to one version.)
- KTD13. **Documentation moves into an indexed `docs/` tree.** `docs/README.md` indexes setup guides under `docs/setup/`, image guides under `docs/images/`, and one reference per config file under `docs/config/`. The top-level README keeps the overview, the local and AWS quick starts, and links. Existing topic documents keep their paths unless the review merges them, and `tests/unit/test_docs_links.py` checks every relative link. Governs R24, R25, R26, R27. (session-settled: user-directed, chosen over growing the README, because it is already 166 KB.)
- KTD14. **Release runs push fresh images under release-only tags and sign only what they pushed.** A run that will sign provenance tags every catalog image `release-{version}-{hash}-{arch}`, a form no other pusher uses, and builds each one even when a content tag already exists. `sign-provenance.yml` signs only the digests that run's pushes returned, and the run fails without signing when a release tag exists that the run did not push, because ECR tags are immutable and an earlier push came from another builder. Each release run records the digests it pushed in a workflow artifact keyed by the run ID, and a re-run attempt of that run accepts an existing release tag only when its digest matches that record. Scheduled runs, `workflow_dispatch` runs, and local publish runs keep the `{version}-{hash}-{arch}` form, and reuse matches both forms through the shared suffix. Chosen over signing any digest that carries the release's content tag, because a workstation or a `main` run could push that tag first. Governs R9, R22, R29.

### High-Level Technical Design

These sketches show the shape of the design. They are directional, and the units and KTDs govern the details.

Policy resolution and the enforcement points, per KTD1, KTD3, and KTD7:

```mermaid
flowchart TB
  preset[Preset table in image_policy.py] --> deploy[Deployment policy, preset plus stricter overrides]
  deploy --> tighten{Tenant override stricter or equal on every dimension}
  tighten -- no --> refuse[Refuse bundle naming the dimension]
  tighten -- yes --> effective[Effective tenant policy]
  effective --> activation[Bundle activation checks catalog provenance fields]
  effective --> runstart[Run start resolves tags to digests]
  runstart --> worker[Worker before each pod checks scan and provenance fields]
  worker --> verifypod[Pull pod or sandbox image-verify pod verifies image and statement signatures]
  verifypod --> admission[Admission policy requires a digest]
```

Provenance publish and verification, per KTD5, KTD6, KTD7, KTD9, and KTD14:

```mermaid
sequenceDiagram
  participant PW as publish-images.yml
  participant SP as sign-provenance.yml
  participant STS as AWS STS
  participant ECR as Amazon ECR
  participant SG as AWS Signer
  participant WK as Tenant worker
  participant PP as Pull pod
  PW->>ECR: push fresh images under release tags
  PW->>SP: call on a v tag with the pushed digests
  SP->>SP: refuse unless the v tag ruleset is active
  SP->>STS: OIDC token with customized subject
  STS-->>SP: provenance-signer role
  SP->>ECR: push one statement per pushed digest
  SP->>SG: notation sign each statement digest
  WK->>ECR: list in-toto referrers of the image digest
  WK->>WK: keep candidates whose fields match the expected identity
  WK->>PP: image digest, candidate digests, expected profile
  PP->>SG: revocation checks
  PP->>PP: verify image, then candidates under a provenance-only trust policy
  PP-->>WK: image admitted when one candidate verifies
```

Tag resolution and Redo over a run's life, per KTD3 and KTD4:

```mermaid
stateDiagram-v2
  [*] --> Resolving: run starts
  Resolving --> Running: digests recorded for the pin epoch
  Resolving --> Failed: retries exhausted, image named
  Running --> Parked: gate park
  Parked --> RedoOffered: re-resolved digests differ
  RedoOffered --> Adopting: Redo chosen
  Adopting --> Running: new digests recorded under the new pin epoch
  Adopting --> Parked: resolution fails, reason posted
  RedoOffered --> Running: Approve keeps the recorded digests
```

Low-churn image supply on a workstation, per KTD11:

```mermaid
flowchart TB
  image[Low-churn image] --> client{Client development preset}
  client -- yes --> build[Build the unmatched services]
  client -- no --> hash[Compute content hash or read the mirror pin]
  hash --> lookup{ECR holds a matching tag and is reachable}
  lookup -- yes --> pull[Pull and retag as the compose tag]
  lookup -- no --> note[Print one line naming the reason]
  note --> build
```

### Sequencing

U1 runs first because the stop condition depends on its registry check. U2 and U3 follow in parallel, then U4 and U5, and U7 after both U1 and U5. U6 waits on U5. U8 can run at any point, U9 at any point after U2, and U10 after U2 and U4. U11 runs last because it documents the shipped behavior.

### System-Wide Impact

- **Run manifest and adoption events:** `DeterminismManifest` gains `image_digests`, and `CONFIG_BUNDLE_ADOPTED` carries the digests of a Redo epoch, which the interceptor, Redo, the image watch, and every pod-creating path read through `admit_images`.
- **Bundle files:** `BUNDLE_ONLY_FILES` gains `image_policy_tenant.yaml`, and bundle activation gains a registry call whose faults retry without rejecting the bundle.
- **IAM trust:** the subject template is a repository-wide GitHub setting, so every role trusting the platform repository changes in U3 before the template switches.
- **Pull pods:** each pull pod and the sandbox `image-verify` pod verify one more artifact per image under a second Notation configuration, using the outbound access they already hold.
- **Published tags:** release runs add the `release-` tag form, and reuse, the local publish run, and the report steps read both forms.
- **ECR:** each catalog image carries three attached artifacts, its signature, its provenance statement, and the statement's signature, each counted against the images-per-repository quota.

### Risks

| Risk | Mitigation |
| --- | --- |
| ECR may not serve an attached artifact through the Referrers API as expected. | U1 starts with a registry check against an image already in ECR, and a failure is a stop condition. |
| A workstation or a `main` run pushes a release tag before the release run. | KTD14 signs only digests the release run pushed and fails the run when a release tag exists, so integrity holds and the cost is a failed release that a new tag repeats. |
| The statement's fields are written by the workflow and are trustworthy only as far as the signing role pins that workflow. | KTD6 pins the workflow, the tag, and the runner type in IAM, and KTD9 requires the tag ruleset. |
| Anyone who can create a `v` tag controls the workflow file at that tag, including the ruleset preflight. | Accepted as the release privilege. The ruleset restricts `v` tags to release admins, the preflight catches a fork or mirror that skipped setup, and the local daily publish report runs `inv github-release-guards --check` outside that workflow. |
| Tenant provenance is as strong as the tenant publisher role, which signs and publishes the declaration. | KTD8 documents the guarantee and points tenants to the customized subject pin in U3. |
| Decoy statements attached by a role with push access could crowd out the valid one or consume the ECR quota. | KTD7 tries up to 10 matching candidates and admits when one verifies, and decoys need push access to the catalog repositories. |
| Images from a pull-through cache or a registry mirror run in production without provenance. | Accepted, because cache images keep today's rules, and the risk is recorded in the presets documentation. |
| Switching the subject template before Terraform accepts it locks out every role trusting the platform repository. | U3 makes those roles accept both forms, and the switch runs in the post-hold checklist after the Terraform apply. |
| Production signing from the platform repository cannot run during the hold. | Terraform tests, unit tests, the U1 registry check, and the U4 test repository run cover it until the post-hold checklist. |
| Revocation checks for a profile in another AWS account are unverified. | Catalog provenance is verified in the publisher's account, and cross-account verification is deferred with the hosting work. |
| The 15-minute reload target is unmeasured. | U9 measures a reload with published images and records the result. |
| The README restructure can break links that docs and messages depend on. | Topic documents keep their paths, and the link test fails on any broken relative link. |

### Operational Notes

Post-hold checklist, run in order once pushes to `agentic-development-platform` resume:

1. Apply `infra/terraform/github-image-publisher` so the production profile and role exist and the existing roles accept both subject forms. Done on 2026-12-10 with a targeted apply of the `private-bedrock` root.
2. Run `inv github-release-guards --repo navapbc/agentic-development-platform` to set the subject template and the `v` tag ruleset, then rerun it with `--check`. Done on 2026-12-10, keeping the repository's immutable subject, and `--check` reported no drift.
3. Push the `ADP-160` branch, merge PR 88, and push the `v0.3.0` tag. GitHub runs the daily `publish-images` schedule only from the default branch, so the daily update checks start once the merge puts `publish-images.yml` on `main`, and the first `v` release tag makes the scheduled run publish as well as check. Confirm the first scheduled run with `gh run list -R navapbc/agentic-development-platform --workflow publish-images.yml --event schedule --limit 1`.
4. Confirm `publish-images` and `sign-provenance` succeed, then run `notation verify` on one catalog image's provenance and admit it under a production deployment.
5. Remove the default subject form from the platform repository's roles and apply again.
6. Reinstall the host agent with `inv local-renew-install`, write `config/platform/release-signers` with the release signers' SSH keys, and enable the local publish schedule with `inv local-publish-install`.

---

## Implementation Units

| U-ID | Title | Files touched | Depends on |
| --- | --- | --- | --- |
| U1 | Provenance statement, attachment, and signing | `scripts/provenance.py`, `scripts/publish_platform_images.py` | None |
| U2 | Policy presets and tighten-only validation | `services/integration/image_policy.py`, `services/integration/tenant_config.py`, `config/local/image_policy.yaml.example` | None |
| U3 | Signing identities and subject forms in Terraform | `infra/terraform/github-image-publisher/`, `infra/terraform/rebar-ticket-store/policies.tf`, `infra/terraform/tenant/publisher.tf` | None |
| U4 | Release tags, reusable signing workflow, and release guard task | `.github/workflows/sign-provenance.yml`, `.github/workflows/publish-images.yml`, `scripts/github_release_guards.py`, `scripts/publish_platform_images.py` | U1, U3 |
| U5 | Tag resolution at run start | `services/orchestration/temporal_activities/manifest.py`, `services/coordination/manifest.py`, `services/orchestration/tenant_pinning.py`, `services/integration/image_resolution.py`, the pod-building paths | U2 |
| U6 | Redo on moved image digests | `services/orchestration/release_sweep.py`, `services/orchestration/temporal_activities/redo.py`, `services/orchestration/worker.py` | U5 |
| U7 | Provenance enforcement before dispatch | `services/orchestration/gates/image_admission.py`, `services/orchestration/gates/registry_auth.py`, `services/orchestration/gates/dockerfile_images.py` | U1, U2, U5 |
| U8 | Sandbox contract, preflight, and image push task | `openhands/runtime/sandbox_contract.py`, `scripts/image_preflight.py`, `scripts/config_check.py`, `tasks/__init__.py` | None |
| U9 | Published-image reuse | `tasks/__init__.py`, `scripts/runtime_images.py`, `scripts/publish_platform_images.py` | U2 |
| U10 | Local publish run and schedule | `scripts/local_publish.py`, `scripts/publish_report.py`, `tasks/local_publish.py` | U2, U4 |
| U11 | Documentation restructure and full review | `README.md`, `docs/`, `CHANGELOG.md` | U1 to U10 |

### U1. Provenance statement, attachment, and signing

- **Goal:** Build, attach, sign, and read back a provenance statement for an image in ECR.
- **Requirements:** R9, R32, R33. KTD5.
- **Dependencies:** None.
- **Files:** Create `scripts/provenance.py` and `tests/unit/test_provenance.py`. Modify `scripts/publish_platform_images.py` and `tests/unit/test_publish_platform_images.py`.
- **Approach:** The module builds the statement from decoded OIDC token claims, pushes the empty config blob, the statement blob, and the manifest by digest, and pages through referrers filtered by artifact type. `Signer.sign` accepts an artifact digest reference, and its already-signed check reads which profile signed.
- **Execution note:** Start with a registry check. Push a statement for an image already in the platform ECR, sign it with a temporary test signing profile, list it through the Referrers API, and verify it with `notation verify` from the builder image before building the rest of the unit. Revoke and remove the test profile afterward.
- **Patterns:** `_fill_cache` in `services/orchestration/gates/image_admission.py` for registry API calls with an ECR token, and the `Signer` class for Notation runs.
- **Test scenarios:**
  - The statement's subject digest equals the image's manifest digest, and its fields match the token claims, including both `workflow_ref` and `job_workflow_ref`.
  - A token missing `job_workflow_ref` or `runner_environment` raises an error naming the claim.
  - The manifest carries the image as `subject` and the in-toto artifact type, and is pushed by digest with no tag.
  - Referrer listing follows pagination, returns in-toto artifacts, and ignores Notation signature artifacts.
  - An artifact signed only by the non-production profile is still signed when the production profile signs.
- **Verification:** The unit tests pass, and the registry check output is recorded in the PR notes.

### U2. Policy presets and tighten-only validation

- **Goal:** Load a preset, apply deployment and tenant overrides in the stricter direction only, and expose the expected provenance identity.
- **Requirements:** R1, R2, R3, R4, R5, R11, R28, R31, R37. KTD1, KTD2, KTD8.
- **Dependencies:** None.
- **Files:** Modify `services/integration/image_policy.py`, `services/integration/tenant_config.py`, `config/local/image_policy.yaml.example`, `infra/terraform/examples/private-bedrock/image-governance.tf`, and `infra/terraform/examples/private-bedrock/variables.tf`. Test in `tests/unit/test_image_governance.py` and `tests/unit/test_tenant_config.py`.
- **Approach:** Parse `preset` and the dimension keys into the existing `ImagePolicy`, compute the effective policy, and refuse a looser value with the dimension's name. Bundle validation reads `image_policy_tenant.yaml` from `BUNDLE_ONLY_FILES` and applies the same check.
- **Test scenarios:**
  - Each preset yields the values in the preset table.
  - A stricter deployment override is accepted, and a looser one is refused naming the dimension (AE3).
  - A tenant file loosening the signature requirement under staging is refused naming the signature dimension (AE2).
  - A tenant file setting `preset`, `sources.low_churn`, or `provenance.catalog_publisher` is refused.
  - A tagged image passes bundle validation under platform development and is refused under production.
  - A deployment override of `sources.low_churn` is accepted in either direction.
  - A policy with no preset keeps digest only, the existing signature and scan values, no provenance, and local builds.
  - An unknown preset name is refused.
  - `provenance.catalog_publisher` defaults to the platform's `sign-provenance.yml` on `refs/tags/v*`.
  - A tenant provenance declaration missing its repository is refused.
  - The private-bedrock variable rejects an unknown preset, and a null preset writes no `preset` key.
- **Verification:** `inv ci` and `inv terraform-test` pass.

### U3. Signing identities and subject forms in Terraform

- **Goal:** Create the production signing identity and let every affected role accept the customized OIDC subject.
- **Requirements:** R29, R33, R34. KTD6.
- **Dependencies:** None.
- **Files:** Modify `infra/terraform/github-image-publisher/main.tf`, `variables.tf`, `outputs.tf`, and `tests/github_image_publisher.tftest.hcl`. Modify `infra/terraform/rebar-ticket-store/policies.tf` and `tests/rebar_ticket_store.tftest.hcl`. Modify `infra/terraform/tenant/publisher.tf`, `variables.tf`, and `tests/tenant.tftest.hcl`.
- **Approach:** The production role allows `signer:SignPayload` and `signer:GetSigningProfile` on the production profile and ECR push only on the catalog repositories. The existing roles gain a `StringLike` alternative that matches the customized form of their current subjects, and the tenant claims probe's `StringEquals` subject gains the same optional form.
- **Test scenarios:**
  - AE8, a `refs/heads/main` subject and a `self-hosted` subject do not match the production trust.
  - The production role's trust requires the customized subject naming `sign-provenance.yml` on `refs/tags/v*` and `runner_environment:github-hosted`.
  - Only the production role may sign with the production profile, and the publisher role keeps the non-production profile.
  - The production role's ECR grant names only the catalog repositories.
  - The publisher, image-exception, and rebar writer roles accept the default and the customized subject.
  - A `refs/heads/feature` caller of `sign-provenance.yml` at a `v` tag, and a subject from another repository, do not match the production trust.
  - A GitHub Enterprise Server provider and a declared self-hosted runner render a matching production trust.
  - The immutable owner and repository ID subject form is honored in the customized subject.
  - A tenant with a GitHub Enterprise Server provider ARN and the customized subject input renders matching publisher and claims probe conditions.
- **Verification:** `inv terraform-test` passes.

### U4. Release tags, reusable signing workflow, and release guard task

- **Goal:** Release runs push fresh images under release tags and sign them from a reusable workflow that refuses without the tag ruleset, and operators get a task to apply and check the guards.
- **Requirements:** R29, R32, R34, R35, F5. KTD9, KTD14.
- **Dependencies:** U1, U3.
- **Files:** Create `.github/workflows/sign-provenance.yml`, `scripts/github_release_guards.py`, and `tests/unit/test_github_release_guards.py`. Modify `.github/workflows/publish-images.yml`, `scripts/publish_platform_images.py`, `tasks/__init__.py`, and `tests/unit/test_publish_platform_images.py`.
- **Approach:** A release flag on the publisher selects the `release-` tag form, disables the skip for existing content tags, and records every pushed digest, and `publish-images.yml` passes that list to the reusable workflow. The workflow's preflight runs `scripts/github_release_guards.py --check-ruleset`, so the task and the workflow share one check.
- **Test scenarios:**
  - A release run tags `release-{version}-{hash}-{arch}` and builds an image whose content tag already exists.
  - A release run fails without signing when a release tag exists that it did not push.
  - A re-run attempt after a partial group failure accepts the release tags its own record holds, signs them, and still fails on a release tag it did not push.
  - The signing input holds only the digests the run pushed.
  - An active ruleset restricting creation, update, and deletion of `refs/tags/v*` passes the check.
  - A ruleset missing the deletion rule fails naming that rule.
  - In the task's check mode, a ruleset with an extra bypass actor fails naming the actor.
  - A disabled ruleset counts as missing, and an organization ruleset returned through `includes_parents` counts as present.
  - Apply mode sends the expected subject template and ruleset bodies, and check mode reports drift and writes nothing.
- **Verification:** Unit tests pass, and one run in a test repository with a test role and profile shows the preflight refusing without the ruleset and signing with it.

### U5. Tag resolution at run start

- **Goal:** Resolve every tagged image once per run and make every pod use the recorded digest.
- **Requirements:** R6, R8. KTD3.
- **Dependencies:** U2.
- **Files:** Modify `services/orchestration/temporal_activities/manifest.py`, `services/coordination/manifest.py`, `services/orchestration/tenant_pinning.py`, `services/integration/image_policy.py`, `services/orchestration/temporal_activities/redo.py`, `services/orchestration/worker.py`, `services/orchestration/gates/builtin.py`, `services/orchestration/gates/scanner_pod.py`, `services/orchestration/gates/pod_runner.py`, `services/orchestration/checks/runner.py`, `services/orchestration/gates/image_admission.py`, and `openhands/runtime/runtime.py`. Create `services/integration/image_resolution.py` and `tests/unit/test_image_resolution.py`. Test in `tests/unit/test_coordination_manifest.py`, `tests/unit/test_tenant_pinning.py`, and `tests/unit/test_image_governance.py`.
- **Approach:** The built-in gates, the scanner, checks, the gate engine pod runner, the sandbox `image-verify` path, and the OpenHands runtime each call the lookup before building a pod spec or pull list, since each reads its image from settings today, and `admit_images` keeps requiring a digest on the result.
- **Test scenarios:**
  - A tag on an ECR host and a tag on the local registry each resolve and are recorded in `image_digests`.
  - A digest reference passes through without a registry call.
  - A gate engine pod, a scanner pod, a checks pod, and the sandbox pod each receive the recorded digest.
  - A resolution failure retries and then fails the run naming the image.
  - A run with no `image_digests` uses its bundle's references.
  - After a Redo adoption, pods read the digests carried by `CONFIG_BUNDLE_ADOPTED` for the new pin epoch.
- **Verification:** `inv ci` passes.

### U6. Redo on moved image digests

- **Goal:** Offer Redo when a parked run's tag moves, and move the run onto the newest digest when chosen.
- **Requirements:** R7. KTD4.
- **Dependencies:** U5.
- **Files:** Modify `services/orchestration/release_sweep.py`, `services/orchestration/worker.py`, `services/orchestration/temporal_activities/redo.py`, `services/orchestration/temporal_workflows/draft_pull_request.py`, and `scripts/config.py`. Test in `tests/unit/test_release_sweep.py`, `tests/unit/test_redo.py`, and `tests/unit/test_draft_pull_request_workflow.py`.
- **Approach:** The workflow honors the new refusal field from `adopt_redo` and raises that activity's timeout to cover registry calls, behind a `workflow.patched` constant as `draft_pull_request.py` does for other changes.
- **Patterns:** `refresh_for_bundle` and `_follow_once` in `release_sweep.py` for once-per-change refreshes through the ledger.
- **Test scenarios:**
  - AE1, a rebuilt and repushed tag offers Redo and Redo moves the run onto the new digest.
  - An unchanged digest set offers no Redo.
  - Two watch passes over the same new digest set refresh the park once.
  - A Redo onto moved digests invalidates the stages the release floor names for those images, as a bundle adoption does.
  - A tag that moved twice before adoption lands on its newest digest.
  - A resolution failure at adoption keeps the run parked and posts the reason.
  - Approve keeps the recorded digests.
- **Verification:** `inv ci` passes.

### U7. Provenance enforcement before dispatch

- **Goal:** Refuse any image whose required provenance is missing or names the wrong identity, before a pod pulls it, at bundle activation, and in a Dockerfile `FROM` line.
- **Requirements:** R9, R10, R30, R31, R36, F3. KTD7, KTD8.
- **Dependencies:** U1, U2, U5.
- **Files:** Modify `services/orchestration/gates/image_admission.py`, `services/orchestration/gates/registry_auth.py`, `services/orchestration/gates/pod_runner.py`, `services/orchestration/gates/scanner_pod.py`, `services/orchestration/checks/runner.py`, `services/orchestration/gates/dockerfile_images.py`, `services/integration/image_policy.py`, and `services/integration/tenant_config.py`. Create `tests/unit/test_provenance_admission.py`, and extend `tests/unit/test_image_governance.py` and `tests/unit/test_dockerfile_images.py`.
- **Approach:** `registry_auth.install` writes the second Notation configuration beside the existing `trustpolicy.json`, and the early return in the `image-verify` path checks provenance as well as signatures.
- **Test scenarios:**
  - A catalog image whose statement matches the catalog publisher is admitted, and the pull path receives the candidate digests and the expected profile.
  - A statement signed with the non-production profile is refused while the image signature from that profile passes.
  - A statement naming another repository ID, a `refs/heads/main` ref, or a self-hosted runner is refused naming the field.
  - A statement whose builder ID names `sign-provenance.yml` at a `v` tag but whose caller ref is a branch is refused naming the ref field.
  - A decoy beside a valid statement is admitted, a decoy alone is refused, and two valid statements are admitted.
  - A catalog image with no provenance is refused naming the image and v0.3.0.
  - AE5, a locally published signed image is admitted under staging and refused under production.
  - AE7, a tenant image without a tenant requirement needs only the tenant signature, and a tenant requirement is checked against its declaration for its own images only.
  - A cached field result skips the registry fetch, and the pull path still verifies the signatures.
  - F3, bundle activation refuses a production config naming a catalog image without provenance.
  - An unreachable ECR at activation leaves the bundle unrefused and the previous bundle active.
  - A Dockerfile `FROM` naming a catalog image without provenance is refused under production.
- **Verification:** `inv ci` passes.

### U8. Sandbox contract, preflight, and image push task

- **Goal:** State the sandbox contract once and refuse any config whose sandbox image fails it.
- **Requirements:** R12, R13, R14, R15, R16, F2. KTD10.
- **Dependencies:** None.
- **Files:** Create `openhands/runtime/sandbox_contract.py`, `scripts/image_preflight.py`, and `tests/unit/test_image_preflight.py`. Modify `openhands/runtime/provisioner.py`, `scripts/config_check.py`, `scripts/tenant_config.py`, and `tasks/__init__.py`. Test in `tests/unit/test_tenant_config_publish.py` and `tests/unit/test_tasks.py`.
- **Approach:** `scripts/config_check.py` and the publish path in `scripts/tenant_config.py` run the preflight for every sandbox image a profile names and refuse on exit 1. Exit 2 stops the command with the infrastructure message.
- **Test scenarios:**
  - AE4, an image with `USER root` and no `git` is refused with both listed.
  - An image extending a catalog image without changing its user, entrypoint, or tools passes.
  - A missing Docker daemon exits 2 with an infrastructure message distinct from a contract failure.
  - A failed pull exits 2.
  - An entrypoint that never reports healthy within the timeout is listed as a contract failure.
  - `inv config-check` refuses the config, and `inv tenant-config-publish` refuses before uploading.
  - `provisioner.py` and the preflight read the same contract values.
  - `inv image-push` pushes a passing image to the local registry and refuses a failing one without pushing.
- **Verification:** Unit tests pass, and the preflight runs on Docker Desktop and on Colima against `agent-server-jvm` and a deliberately broken image.

### U9. Published-image reuse

- **Goal:** Pull matching published low-churn images during local reloads and build only what changed.
- **Requirements:** R17, R18, R19, R23, F1. KTD11.
- **Dependencies:** U2.
- **Files:** Modify `tasks/__init__.py`, `scripts/runtime_images.py`, and `scripts/publish_platform_images.py`. Test in `tests/unit/test_tasks.py`, `tests/unit/test_tasks_compose.py`, and `tests/unit/test_publish_platform_images.py`.
- **Patterns:** `published_platform_tag` in `scripts/publish_platform_images.py` for suffix matching.
- **Test scenarios:**
  - A tag ending in the image's `-{hash}-{arch}` is pulled and retagged, under either the release or the non-release form, and the image is not built.
  - A mirrored upstream image is matched by its pin.
  - `_compose_build` receives only the unmatched services.
  - A missing tag builds locally.
  - AE6, a reload with no AWS session builds locally and prints one line naming the reason.
  - An unreachable ECR builds locally and the reload succeeds.
  - Client development never queries ECR.
  - The platform, OPA, and EKS deployer images always build.
  - No reload path pushes to ECR.
- **Verification:** Unit tests pass, and one `inv k8s-reload` with published images is timed and its pod restart counts compared before and after, with both results recorded against the Success Criteria.

### U10. Local publish run and schedule

- **Goal:** Publish and report one chosen local tag from a workstation, on demand or daily.
- **Requirements:** R20, R21, R22, R23, R38, F4. KTD12.
- **Dependencies:** U2, U4.
- **Files:** Create `scripts/local_publish.py`, `scripts/publish_report.py`, `tasks/local_publish.py`, and `tests/unit/test_local_publish.py`. Modify `.github/workflows/publish-images.yml` to call `scripts/publish_report.py`, and `tasks/__init__.py` to register the collection.
- **Patterns:** The launchd install and uninstall in `scripts/local_renew.py`, and `scripts/upstream_releases.py` and `scripts/exception_review.py` as the workflow calls them.
- **Test scenarios:**
  - `v0.10.0` sorts above `v0.9.0`, and a release sorts above its release candidates.
  - A pinned `--ref` publishes that tag only.
  - A branch name is refused.
  - No matching tag publishes nothing and the report says why.
  - The worktree environment reports the selected tag's version.
  - The temporary worktree is removed after a failure.
  - The run never uses the `release-` tag form, signs with the non-production profile, and writes no provenance.
  - The report includes the `inv github-release-guards --check` result.
  - A drifted guard check and a failed run each post to the platform escalation Slack channel, and a clean run posts nothing.
  - The LaunchAgent names the daily schedule, the pattern, and the log path.
- **Verification:** Unit tests pass, and one run publishes a local release candidate tag to ECR and writes its report.

### U11. Documentation restructure and full review

- **Goal:** Turn the README into an entry point and give every setup step, preset, image path, and config file one indexed, reviewed page.
- **Requirements:** R24, R25, R26, R27, R35. KTD13.
- **Dependencies:** U1 to U10.
- **Files:** Modify `README.md`, `docs/image-governance.md`, `docs/runtime-profiles.md`, `docs/tenant-config.md`, and `CHANGELOG.md`. Create `docs/README.md`, the pages under `docs/setup/`, `docs/images/`, and `docs/config/`, and `tests/unit/test_docs_links.py`.
- **Approach:** The custom image page leads with extending a catalog image and uses `inv image-push` for every rebuild. The provenance page covers the catalog publisher, the release tags, tenant declarations and their guarantee, the release guards, and the setup a fork or mirror repeats with `inv github-release-guards`. The presets page records that cache images run without provenance, and the local setup page and the CHANGELOG tell existing workstations to add `preset: platform-development` to their `config/local/image_policy.yaml`. The v0.3.0 CHANGELOG section records each user-visible change.
- **Test scenarios:**
  - Every relative link in `README.md` and `docs/` resolves to an existing file and heading.
  - A broken link fails the test naming the file and the link.
- **Verification:** The link test passes, every documented step is checked against the code, and a clean Colima setup reaches a working Java run from the documentation alone.

---

## Verification Contract

| Command or check | What it proves | When |
| --- | --- | --- |
| `inv ci` | Lint, format, the unit, end-to-end, and integration tests, and the evaluation gate | After each unit and before every commit message |
| `inv terraform-test` | The Terraform module tests, including the signing roles and subject forms | After U2 and U3 and before every commit message |
| `inv go-test` | The Go modules under `docker/` | Before every commit message |
| `inv sast` | SAST, secrets, and dependency scans, with any new finding justified in `security/sast-accepted.yaml` | Before every commit message |
| `gitnexus detect-changes` | Changes touch only the expected symbols and flows | Before every commit message |
| U1 registry check | ECR stores and serves a signed provenance artifact | At the start of U1 |
| U4 test repository run | The ruleset preflight and the customized subject work on github.com | End of U4 |
| U8 preflight runs | The preflight works on Docker Desktop and Colima | End of U8 |
| U9 reload measurement | The reload time and restart counts against the Success Criteria | End of U9 |
| U11 Colima walkthrough | The documentation alone reaches a working Java run | End of U11 |

---

## Definition of Done

- Every requirement from R1 to R38 is covered by a passing test or a recorded check from the Verification Contract.
- `inv ci`, `inv terraform-test`, `inv go-test`, and `inv sast` pass locally on the final tree.
- The CHANGELOG v0.3.0 section records the presets, provenance, release guards, preflight, image reuse, local publish, and documentation changes.
- Code, scratch files, and AWS resources from abandoned approaches and registry checks are removed, including the temporary test signing profile.
- The executor commits and pushes nothing, and hands over each commit message with `ADP-160` on its first line.
- The PR notes carry the post-hold checklist and the recorded check results.

| U-ID | Done when |
| --- | --- |
| U1 | The registry check passed and the provenance module's tests pass |
| U2 | Every preset, override, and upgrade scenario passes in Python and Terraform |
| U3 | The Terraform tests prove the production trust and the dual subject forms |
| U4 | The release tag and guard tests pass and the test repository run signed only with the ruleset present |
| U5 | Every pod-creating path uses recorded digests and runs without a record keep their bundle references |
| U6 | AE1 passes and moved tags refresh each park once |
| U7 | Catalog, tenant, and `FROM` provenance refusals name the image and the failing field |
| U8 | AE4 passes, `inv image-push` refuses a failing image, and the preflight ran on Docker Desktop and Colima |
| U9 | AE6 passes and the reload measurement is recorded |
| U10 | Tag selection tests pass and one local publish run produced its report |
| U11 | The link test passes and the Colima walkthrough succeeded from the docs alone |

