# Image reuse and local publishing

A workstation under the `platform-development` preset pulls the images that rarely change from the platform's ECR, and builds only the rest. One designated workstation can publish those images once a day from a local tag, so the published set stays current during periods when the GitHub workflow does not run.

## Reuse on a reload

`inv local-up`, `inv k8s-reload`, and `inv runtime-images` look up each low-churn image before building it. Low-churn images are every image the publish run publishes except the platform image, which changes with every source edit, and the EKS deployer image, which only AWS runs, together with the Temporal server, admin-tools, and UI images that `inv publish-temporal-images` publishes. On a reload that covers the Compose services `clickhouse`, `langfuse-web`, `langfuse-worker`, `otel-collector`, `repo-intelligence`, `repo-index-worker`, `temporal`, `temporal-admin-tools`, and `temporal-ui`, the cluster's OPA and LiteLLM images, and in `inv runtime-images` the catalog sandbox, checks, scanner, and buildah images. The platform image and `tempo`, which no publish run pushes, always build. A Temporal image is matched by the `{temporal version}-{hash}-{arch}` tag the Temporal publisher writes.

[image_reuse.py](../../scripts/image_reuse.py) computes each image's content hash from its local sources and looks in ECR for the exact tags a publish of those sources writes, `{version}-{hash}-{arch}` and `release-{version}-{hash}-{arch}`, with the checkout's version. A tag that only ends in the hash is not matched. An image component's Dockerfile repeats its `<NAME>_IMAGE_MODE` pin and its pinned upstream digest as `ARG` defaults, so a component in either mode is matched by the same tags, and a change of mode or of upstream digest changes the hash. A match is reused only when a Notation signature of the platform's signing profile targets its digest. The reload reads that signature's envelope from the registry and checks its profile and target, without verifying the signature cryptographically, which needs no notation binary on the workstation and no container. A match that passes is pulled and tagged with the local name the build would have produced, and Compose builds only the services that had no match.

The envelope check proves the image was signed only because every principal that may push to the platform repositories may also sign. Set `image_push_admin_arns` in the `private-bedrock` root to the operators who publish, such as the IAM user or SSO role that runs `inv publish-platform-images` and `inv local-publish`. Each platform repository then gets a policy that denies every push to any principal other than those, the GitHub publisher role, and the provenance-signer role. The staging and production pull pods verify each signature cryptographically with `notation verify`, as [Image governance](../image-governance.md) describes.

A missing tag, a missing signature, no AWS session, or an unreachable registry falls back to the local build and prints one line naming the reason. A reload never fails for want of a published image, and it never pushes to ECR. Copying an image into the local registry is not a push.

Reuse runs only when the workstation's `image_policy.yaml` resolves `sources.low_churn` to `published-or-local`, which the `platform-development` preset sets, and names the platform's signing profile in `signatures.platform_profile`, or `IMAGE_SIGNING_PROFILE_ARN` is set. The profile is the root's `image_signing_profile_arn` output. It reads ECR with the `AWS_PROFILE` and `AWS_REGION` of `config/local/platform.env`, the same session `inv local-renew` keeps current.

```yaml
signatures:
  verification: false
  platform_profile: arn:aws:signer:us-east-1:123456789012:/signing-profiles/agentic_platform_platform_abc
```

## The local publish run

`inv local-publish` publishes the platform images for one local tag, never a branch. It takes a pinned tag with `--ref`, or the newest local tag in version order that matches `--ref-pattern`, `v*` by default.

```sh
inv local-publish --ref v0.3.0-rc.1
inv local-publish --ref-pattern 'v0.3.*'
```

The tag must be an annotated tag with an SSH signature from a key that `config/platform/release-signers` allows. That file uses the allowed signers format of `ssh-keygen`, and [release-signers.example](../../config/platform/release-signers.example) shows its form. A lightweight tag, an unsigned or GPG-signed tag, a key the file does not name, or a missing file publishes nothing. The report records the refusal under the `Tag signature` step, and the run posts the reason to the platform escalation Slack channel. Sign a release tag with the key that file names.

```sh
git -c gpg.format=ssh -c user.signingkey="$HOME/.ssh/release.pub" tag -s -m v0.3.0-rc.1 v0.3.0-rc.1
```

Anyone who can create a local tag on the workstation can otherwise choose what the workstation publishes, and the signature limits that to the holders of the allowed keys. The allowed signers file is read from the checkout, never from the tag, so a tag cannot add its own signer.

The run then checks the tag out in a temporary worktree with its own Python environment, so the images carry that tag's version, then mirrors the publish workflow.

1. Publish every image and sign it with the platform's non-production Signer profile, with `{version}-{hash}-{arch}` tags.
2. Check the upstream releases, scan the upstream releases and the excepted images, and review the finding exceptions.
3. Review the active critical and high Amazon Inspector findings of the newest published image of every platform repository, with `scripts/published_findings.py`, as [Image governance](../image-governance.md#daily-publish) describes. A tag that predates the review skips this step.
4. Check the release guards of the platform repository with `inv github-release-guards --check`.
5. Write the report under `~/.adp/publish-reports/`. When the upstream check finds a newer release, the report lists the steps that apply and smoke test the update.

A workstation never writes build provenance, so a production deployment never admits a locally published image, and a staging deployment does. With no local tag matching the pattern, the run publishes nothing, runs no update check, reports why, and exits 1. A refused tag, a failed run, an open finding, a drifted release guard, or a run with no matching tag posts to the platform escalation Slack channel, `platform-escalation.yaml`'s channel, through the shared Slack app with `SLACK_SHARED_BOT_TOKEN`. A run of a tag already published pushes nothing new and repeats the checks, so the daily schedule checks for updates every day.

## Temporal image signatures

`inv publish-temporal-images` signs each image it pushes, including when it refuses another image in the same run. A tag the repository already holds without a signature, such as one an interrupted run pushed, is pulled by its digest and scanned again with the Inspector scan and the CIS benchmark scan, and it is signed only when both pass. A tag that fails is left unsigned and the run exits 1.

## Build capacity

`inv publish-platform-images` builds several images at once, up to `PUBLISH_BUILD_JOBS`, which is a number or `auto`. `auto`, the default, allows half the Docker host's CPUs. `--jobs 1` builds one image at a time in the listed order. The Docker host is the Docker Desktop VM on a workstation and the runner on CI, so the limits follow the memory and disk that Docker Desktop's resource settings give the VM.

The publish reads the host's `/proc/meminfo`, `/proc/pressure/memory`, and the free space of its image store every 5 seconds through one probe container. The publish touches a heartbeat file in the container every 30 seconds, and the container exits and is removed once the heartbeat is 120 seconds old, so a publish that is killed leaves no probe container running. `inv publish-platform-images` and `inv publish-temporal-images` prune the BuildKit cache least recently used first down to 20 GB before they build, as `inv local-up` does after its builds, so repeated publishes do not fill the Docker disk. A build starts beside the running builds only when all of the following hold.

- Fewer builds run than the limit.
- Tasks stalled on memory for less than 10 percent of the last 10 seconds.
- The free memory, less the memory each running build is expected to use and has not yet used, leaves 10 percent of the host's memory after the new build's expected use.
- The free disk leaves 10 percent of the image store after the same accounting.

A build's expected use is the highest peak it has reached with its current Dockerfile, which `~/.adp/build-profile.json` records with the digest of that Dockerfile, or a quarter of the host's memory for a build never measured with it. A build that the cache or an existing tag satisfies never lowers its recorded peak, the first build of an edited Dockerfile replaces the peak recorded with the earlier one, and an image already pushed never enters the gate. The pressure figure replaces free swap as the stall signal, because the Docker Desktop VM keeps its swap nearly full of idle pages while memory is free.

In `release` mode the Langfuse images copy upstream's application onto the base, and each build's own memory peaks near 1 GiB. In `build` mode the `langfuse-web` build reaches about 12 GiB. Turbopack's native memory takes about 7 GiB of it, which neither the Turbopack thread count, a Node heap cap, nor the Turbopack build cache setting reduces, and the TypeScript 7 type check that follows takes up to 8 GiB and starts before Turbopack has released its memory. The web build therefore keeps the upstream build settings. The `langfuse-worker` build runs cargo with `CARGO_BUILD_JOBS=4` and peaks at about 4.7 GiB. With cargo's default of one job per CPU, the jobs beside the shared package's TypeScript build exceed 5.5 GiB. The gate runs a Langfuse build alone until it has been measured with its current Dockerfile. `inv local-up` builds the Langfuse services one at a time after the other Compose services.

`BUILD_MODE_MEMORY_MIB` in [build_capacity.py](../../scripts/build_capacity.py) declares the memory an image component needs in `build` mode. `langfuse-web` declares 13,312 MiB, the limit under which a capped build passed, at a peak of 11,929 MiB, after a 7,680 MiB limit killed it. A build needs the larger of that declaration, which applies only while the component's `<NAME>_IMAGE_MODE` pin in `docker/al2023/versions.env` is `build`, and the peak recorded with its Dockerfile. A build that needs more than the Docker host's free memory is refused before it starts, whether `inv publish-platform-images` builds one image at a time or several at once, and whether `inv k8s-reload`, `inv runtime-images`, or `inv local-up` builds it. The gate of a parallel publish refuses a build that needs more than the host's total memory at once, and one that needs more than the free memory once it would run alone. `inv k8s-reload` and `inv local-up` check every image they have to build before the first build starts, and `inv local-up` never checks a service it pulled or reused from a local build. A component in `release` mode has no declared requirement, so only a peak recorded with its Dockerfile can refuse it.

The refusal prints a block framed by lines of `=` under the header `BUILD REFUSED`. The block names the component and its image mode, the memory the build needs in MiB and GiB with its source, the declared measurement or the recorded peak, and the Docker host's total and free memory. When the host's total memory is below the requirement, the block states that the host can never provide it, so stopping the local stack does not help. When only the free memory is short, the block states that stopping the local stack with `inv local-down` frees memory. Numbered options follow. For a component in `build` mode they include setting `<NAME>_IMAGE_MODE=release` in `docker/al2023/versions.env` and running `uv run python -m scripts.base_versions --update`, and every refusal offers building on a host with at least that much Docker memory and publishing the image with `inv publish-platform-images`, so this host pulls it.

For a component in `build` mode that declares a requirement, the block ends with the findings of the pinned release that the build would fix, which [build_mode_findings.py](../../scripts/build_mode_findings.py) compares after a progress line, since the comparison takes a few minutes. It exports the artifacts the Dockerfile's `<name>-release` stage copies from the pinned upstream image, and builds the Dockerfile's `<name>-build-inputs` stage on the hardened base and exports it. That stage holds the binaries the build compiles and the pruned lockfile and package manifests of the application, and it never runs the application's compile. For `langfuse-web` it holds `migrate`, the Prisma CLI, and the `turbo prune web --docker` output, and it builds under a 5.5 GiB limit at a peak of about 2.9 GiB. The Amazon Inspector SBOM generator inventories both directories, reading the npm packages of `pnpm-lock.yaml`, and the Inspector Scan API evaluates them. A release finding whose ID the build inputs do not carry is one the build fixes, and the block lists each with its severity and the files it affects, highest severity first, with informational findings left out. The block counts the findings both carry, and when the build fixes none it states that the release carries no finding the build removes. The lockfile also lists development packages, so the list of fixed findings is a lower bound. Without AWS credentials, or when an export, a build, or a scan fails, the block states that the findings are unknown, the reason, and the command that runs the comparison on demand, `inv image-mode-findings --component <name> --arch <arch>`, which prints the same section. `inv publish-platform-images` refuses a component that declares a requirement while its Dockerfile has no `<name>-build-inputs` stage.

A Docker host with 8 GiB of memory leaves about 5.5 GiB for a build after the local Kubernetes control plane. In `build` mode such a host compiles `langfuse-worker` and refuses `langfuse-web`, so it runs the published `langfuse-web` image, which `inv local-up` pulls under `platform-development` when a tag for its sources exists. Publish `langfuse-web` in `build` mode from a Docker host with at least 13,312 MiB free.

## Scheduling the run

`inv local-publish-install` writes a macOS launchd agent that runs `inv local-publish` once a day, at 06:00 by default, with the AWS session the host agent renews.

```sh
inv local-publish-install --ref-pattern 'v*' --hour 6
inv local-publish-uninstall
```

The agent logs to `~/Library/Logs/agentic-dev-platform-local-publish.log`. Install it on one designated workstation. The schedule runs on macOS only.

`inv local-publish-status` prints whether the schedule is installed and how old the newest report is, and `--max-age-hours 26` exits 1 when that report is older. A workstation that is often off can leave the alert off. Set `LOCAL_PUBLISH_MAX_AGE_HOURS`, 0 by default, to have the host agent post once to the platform escalation channel when the newest report is older than that many hours while the schedule is installed. The GitHub schedule has its own check.

```sh
inv local-publish-status --max-age-hours 26
gh run list -R navapbc/agentic-development-platform --workflow publish-images.yml --event schedule --limit 1
```
