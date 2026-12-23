# Integrating an external gate

The platform drives every external review or scanner tool as a gate through one config-driven mechanism. A tool is never installed into the platform. It is named in the tenant's `gate_engine.yaml`, resolved from a config-selected source, and run as a subprocess or in an ephemeral gate pod, whose output the platform parses onto the shared finding scale. The adapter is tool-agnostic, so a SARIF-emitting scanner such as Semgrep, Snyk, or SonarQube and a model-driven reviewer are added the same way, with no packaging and no code change. [examples/gate-engines](../examples/gate-engines) holds two worked examples, a deterministic security scan that writes SARIF and a test coverage review that asks the model gateway for suggested test cases. This is the only way to add an external gate. There is no plugin or pip-install path.

## Inert by default

The external-gate path is off until a tenant's bundle holds a `gate_engine.yaml` with at least one enabled engine, `config/local/tenants/<tenant>/gate_engine.yaml` locally. With the file absent or every engine disabled, `load_gate_engine_configs` returns no engines and no engine gate registers. The built-in rebar `security-review` gate stays the reviewer. The repository ships only `config/local/gate_engine.yaml.example`.

## The contract a tool satisfies

The adapter invokes an entrypoint and reads a JSON file it writes, so the tool is a subprocess boundary rather than a linked library.

- Invocation. The adapter runs `<entrypoint> --against <ref> --json-out <path>` in the checkout under review, adding `--profile <name>` when a gate `params.profile` is set. It sets `AI_REVIEW_SCM=github` so the entrypoint reads the local diff and carries no source-control token. It also sets `GATE_CHANGES_FILE` to a file outside the checkout that holds the unified diff of the change against the merge base of `<ref>` and `HEAD`, untracked files included as new files, so an engine reads the change without starting git. In a gate pod the file is mounted read-only at `/gate-changes/changes.diff`. The entrypoint returns `0` or `1` and writes its result to the `--json-out` path.
- Output format. The `output_format` field selects how the platform parses that file. `sarif` reads SARIF 2.1.0, the native output of Semgrep, Snyk, CodeQL, Trivy, and most scanners, so a SARIF-emitting tool needs no wrapper beyond a one-line entrypoint that runs it and writes SARIF to the given path. `review-json` reads the AI-review JSON below. Both map onto one `ScanFinding` per result on the shared severity scale, and the gate derives its verdict against the configured threshold.
- Severity. For SARIF the platform reads the numeric `security-severity` property when a tool emits it (the CVSS 0-10 scale: 9.0+ critical, 7.0+ high, 4.0+ medium, above 0 low), and otherwise maps the SARIF `level` (`error` to high, `warning` to medium, `note` to low). For review JSON the `severity` field is `CRITICAL|HIGH|MEDIUM|LOW`.
- Model routing (AI-CLI tools only, `output_format: review-json`). Every model call routes through the platform LiteLLM gateway. The adapter sets `ANTHROPIC_BASE_URL` and `OPENAI_BASE_URL` to the gateway, `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` to the run's LiteLLM virtual key, which the tenant broker issues under the tenant's LiteLLM team with the run budget and an expiry, and never to the master key. A gate pod receives the key as a file of its job, which is deleted with the pod, and its script hands the file to the engine, so the key is in neither the pod's environment nor its script. The adapter sets `AI_REVIEW_PROVIDER=api`, `AI_REVIEW_TOOL`, and `AI_REVIEW_MODEL` to a LiteLLM model-list name. The adapter fails closed when no gateway base URL is configured, so no call reaches a vendor API directly. The gateway serves TLS from the platform CA, so the builder pod mounts the `litellm-ca` ConfigMap of the tenant's sandbox namespace, and the engine runs with `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` naming the builder image's roots plus that CA, and `NODE_EXTRA_CA_CERTS` naming the CA. A `sarif` tool needs no model, so none of these are set and no model configuration is required.
- Review JSON. `{"review_action": "APPROVE|COMMENT|REQUEST_CHANGES", "comments": [{"path": ..., "line": ..., "severity": "CRITICAL|HIGH|MEDIUM|LOW", "title": ..., "detail": ..., "perspective": ...}]}`.
- Classifier JSON. `{"mode": ..., "summary": ..., "classifications": [{"test": ..., "path": ..., "line": ..., "verdict": "APPLICATION_BUG|TEST_BUG|FLAKY_FAILURE|ENVIRONMENT_ISSUE", "in_scope": true, "rationale": ...}]}`. The advisory classifier feeds the CI repair loop, which patches an in-scope application or test bug, re-runs once for a flaky-only failure, and escalates an environment issue.

## A SARIF scanner, config only

A scanner that emits SARIF is added with a config entry and a one-line wrapper in its own source, no packaging and no model. The wrapper runs the tool and writes SARIF to the `--json-out` path.

```yaml
config_version: 1
engines:
  - name: semgrep-sarif
    enabled: true
    output_format: sarif
    mode: tag
    repo_url: https://github.com/your-org/semgrep-gate.git
    tag: v1.0.0
    cache_root: .agent-context/engine-cache
    review_entrypoint: bin/scan        # runs `semgrep --sarif` and writes it to --json-out
    classifier_entrypoint: ""
```

```yaml
# gates.yaml
gates:
  - name: semgrep-sarif
    enabled: true
    required: true
    params:
      threshold: high
```

A Snyk or SonarQube gate is the same shape, with `review_entrypoint` pointing at a wrapper that runs `snyk test --sarif-file-output` or the SonarQube scanner and writes SARIF.

## Enabling engines

A tenant's `gate_engine.yaml` holds a list of engines. The tenant template ships it as `config/local/tenants/tenant.example/gate_engine.yaml.example`. Each entry backs one gate, named by `name`, so several engines run side by side.

```yaml
config_version: 1
engines:
  - name: custom-scan
    enabled: true
    output_format: sarif
    mode: image
    image: registry.example.gov/gate-engines/custom-scan:1.0.0@sha256:...
    review_entrypoint: bin/scan
  - name: sonarqube-review
    enabled: true
    mode: tag
    repo_url: https://github.com/your-org/sonar-review-engine.git
    tag: v1.0.0
    cache_root: .agent-context/engine-cache
    review_entrypoint: bin/review
    classifier_entrypoint: ""
```

The catalog engines `security-policy` and `test-policy`, defined in [config/platform/gate-engines.yaml](../config/platform/gate-engines.yaml), register beside these wherever `GATE_ENGINE_IMAGES` names their images, and a tenant entry may not reuse their names. Each enabled engine registers a scanner gate under its `name`. Enable it in `gates.yaml` with its own `enabled` and `required` flags. `review_entrypoint` is the harness path relative to the engine root and is required for an enabled engine. The advisory test classifier runs for the first enabled engine that sets a `classifier_entrypoint`, and an engine without one runs no classifier.

## Selecting a source mode

`mode` is a per-engine field. Set it to `image`, `local`, `tag`, or `zip` inside an engine entry, then fill the fields that mode reads. Each records the image reference, commit, or content hash into the determinism manifest, so a run pins the exact engine version.

`image` runs a published image whose harness sits at `/engine`, so the gate pod pulls the image and runs the entrypoint inside it with no build. It is the mode for AWS, where a gate pod cannot install the packages an engine Dockerfile needs. An entry with `image` set runs that reference. An entry without one runs the image that `GATE_ENGINE_IMAGES`, a JSON map of engine name to image reference, names for it, so `gate_engine.yaml` carries no account-specific registry. A deployment that publishes the example engines sets `GATE_ENGINE_IMAGES` through `inv eks-deploy` in AWS or `inv gate-engine-images` locally, as the [examples README](../examples/gate-engines/README.md#running-them) describes. Loading the config fails when an enabled image-mode engine has neither.

```yaml
engines:
  - name: custom-scan
    enabled: true
    output_format: sarif
    mode: image
    image: registry.example.gov/gate-engines/custom-scan:1.0.0@sha256:...
    review_entrypoint: bin/scan
```

The `local`, `tag`, and `zip` modes copy the engine source into the gate pod and build its Dockerfile there. Every image the Dockerfile pulls needs an `@sha256:` digest and passes the image policy and the scan gate before the pod starts, as [image governance](image-governance.md) describes. Setting `image` on one of them pulls that image instead of building, with the source still mounted at `/engine`.

`local` points at a checkout already on disk. Use it while the engine has no release yet.

```yaml
engines:
  - name: ai-security-review
    enabled: true
    mode: local
    local_path: /path/to/engine-checkout
```

`tag` clones a tag once into `cache_root`, and before a run's gates start it compares the cached commit against the remote tag through a `git ls-remote` and pulls only when the tag moved. A clone or fetch failure, a missing tag, or an unreachable remote fails the run before any engine work begins.

```yaml
engines:
  - name: ai-security-review
    enabled: true
    mode: tag
    repo_url: https://github.com/your-org/your-engine.git
    tag: v1.4.0
    cache_root: .agent-context/engine-cache
```

`zip` consumes an uploaded snapshot pinned by content hash and descends into a single wrapper directory, so a GitHub archive resolves to the same layout as a checkout. Produce the archive from a ref and set `zip_path` at it.

```bash
gh api repos/your-org/your-engine/zipball/v1.4.0 > /path/to/engine.zip
```

```yaml
engines:
  - name: ai-security-review
    enabled: true
    mode: zip
    zip_path: /path/to/engine.zip
    cache_root: .agent-context/engine-cache
```

Add each engine's gate to the effective `gates.yaml`, the platform's `config/local/gates.yaml` or the tenant's own copy that replaces it, by its `name`, with its own `enabled` and `required` flags, the same as any other gate, so a deployment runs it advisory or blocking, beside or in place of the built-in reviewer.

```yaml
gates:
  - name: ai-security-review
    enabled: true
    required: true
    params:
      profile: cms-ars
```

## How the pods start

The worker never creates, deletes, or execs into a pod. Every gate, checks, scanner, and image verification pod is a builder pod claimed from a warm pool of zero replicas through a `SandboxClaim`, and the agent-sandbox controller starts it from the pool's `SandboxTemplate`. The template writer, a platform Deployment, is the only identity that writes templates, and it writes them only into the tenants' sandbox namespaces. A template is named by a hash of its pod spec, which the worker computes from the pod it needs and the writer from the same settings and the tenant's latest bundle, so a claim reaches exactly that pod. A claim for a pod no template describes waits up to three minutes for the writer and then fails, naming `kubectl logs -n agentic-dev-platform deployment/sandbox-template-writer`.

The worker packs the directories a job needs, its script, and the list of files to bring back into one archive under `tenants/<tenant>/` in the transfer store, MinIO's `sandbox-transfer` bucket locally and the bucket the [sandbox-transfer-store](../infra/terraform/sandbox-transfer-store) module creates in AWS. The claim passes the pod a presigned URL for the archive and one for its result, both valid for the claim's lifetime. The pod's `sandbox-job` entrypoint unpacks the archive, runs the script, and uploads its exit code, output, and the declared files. The worker reads the result, extracts the files with the `data` filter, and deletes the claim and both objects. The pod holds no AWS identity, and a worker role may sign only under its own tenant's prefix.

Each agent sandbox is claimed the same way from the template of its image. The claim carries the run's session key, model endpoint, and execution label, and its `shutdownTime` bounds the pod's life as `activeDeadlineSeconds` did. The worker copies the checkout in and reads the patch out over the agent server's file and command API with the session key.

## Pod privilege

Every pod path, the external gates, the project checks, and the built-in scanners below, unpacks an image with buildah inside the pod. The pod sets `hostUsers: false`, so the kernel gives it its own user namespace and maps its UID 0 to an unprivileged host UID range. The builder container runs as UID 0 inside that namespace with `allowPrivilegeEscalation: false`, the `RuntimeDefault` seccomp profile, and the runtime's default capabilities plus `SYS_ADMIN`. buildah needs `SYS_ADMIN` to create the nested user and mount namespaces of its chroot containers, which `RuntimeDefault` permits only with that capability. The capability applies to the namespaces the pod owns and grants nothing on the host.

The cluster must support user namespaces, which needs Kubernetes 1.33 or later, containerd 2.0 or later, and a Linux 6.3 or later node kernel whose file systems support ID-mapped mounts. The Amazon Linux 2023 nodes of the EKS sandbox node group and the Docker Desktop cluster meet these requirements. The pods never run privileged.

## Registries

The gate, checks, and scanner pods pull their images with buildah, and a project's checks command installs its own dependencies. On a workstation they reach the public registries. In AWS, DNS Firewall resolves none of them, so the platform's `registries.yaml` names the mirrors the pods use instead, and the activity worker copies a buildah `registries.conf` drop-in into each pod that sends every listed upstream prefix to its mirror. A Dockerfile `FROM python:3.14-slim@sha256:...` or a checks image named `node:22@sha256:...` is therefore pulled from the mirror with no change to the repository.

- `mode: aws`, which the `private-bedrock` composition generates when `registry_mode = "aws"`, mirrors each upstream through an ECR pull-through cache. The activity worker hands the pod an ECR token, and the pod installs packages from the public PyPI, npm, and Go module indexes, which DNS Firewall resolves by name. An upstream that `registry_upstream_credentials` names reads its username and token from the `ecr-pullthroughcache/<name_prefix>-<upstream>` secret, which uses the AWS managed `aws/secretsmanager` key. ECR rejects a pull-through credential encrypted with a customer managed key, as [Storing your upstream repository credentials](https://docs.aws.amazon.com/AmazonECR/latest/userguide/pull-through-cache-creating-secret.html) states, so [security/sast-accepted.yaml](../security/sast-accepted.yaml) records the Semgrep `aws-secretsmanager-secret-unencrypted` finding on the secret as an exception. The token is a read-only upstream registry token, and only ECR and the operators who fill the secret read it.
- `mode: external` mirrors images and packages through an Artifactory or compatible service. The pod receives `PIP_INDEX_URL`, `NPM_CONFIG_REGISTRY`, and `GOPROXY` for the package indexes, and an auth file, a netrc, and an npmrc holding the token. The token is a short-lived token of the registry's read-only bot user, which the platform file names in `credential.username`. The tenant broker mints it for the run's execution through the Artifactory access token API, from `REGISTRY_BOT_TOKEN`, which only the broker holds, and it expires after `REGISTRY_ACCESS_TTL_SECONDS`, 900 seconds by default. A tenant file that sets `credential` is refused. [registries.yaml.example](../config/local/registries.yaml.example) shows the platform file, and the tenant template [registries.yaml.example](../config/local/tenants/tenant.example/registries.yaml.example) shows the tenant's.

Credentials reach the pod as files in its job archive and are removed before project or engine code runs. Composer and other package managers are not configured, and OS package sources that use plain HTTP, such as the Debian mirrors an `apt-get` in a Dockerfile reads, are not reachable in either mode. A gate engine whose Dockerfile installs OS packages therefore runs in AWS in image mode, from an image published with them, not from a build in the pod.

## Running the built-in scanners from their own images

The `semgrep`, `trivy`, and `osv-scanner` gates are built in, so they carry no engine config. They read `SCANNER_EXECUTION` instead, which follows the same subprocess-or-pod split the external gates use.

`subprocess`, the default, invokes the scanner binary on the worker. When the binary is absent the gate reports a `ScannerError` naming the binary and pointing at pod mode, rather than surfacing a bare `FileNotFoundError`. The activity worker manifest sets `SCANNER_EXECUTION=pod`, because the worker image carries no scanner binary, so `subprocess` applies only to a worker started on the host.

`pod` runs the scanner from the image its maintainers publish, in an ephemeral pod, so the worker image carries no scanner binary and the platform's release stays decoupled from theirs. The checkout is copied into the pod at `/workspace`, and the location fields in the tool's findings are rewritten back to the worker's checkout path so results match a subprocess run.

```bash
SCANNER_EXECUTION=pod
SEMGREP_IMAGE=docker.io/semgrep/semgrep:1.177.0@sha256:acaac22ffc7b7cc5926de0751b223bce0b2491c33d18422fa72f632c78d81198
TRIVY_IMAGE=docker.io/aquasec/trivy:0.74.0@sha256:62b1e65e8869bc4b4c6aa4fa2b21595256c7c2f6018a9d9ad61caf87187c1969
OSV_SCANNER_IMAGE=<the platform-built osv-scanner image>
```

OSV-Scanner runs only from the image the platform builds from [osv-scanner.Dockerfile](../docker/osv-scanner.Dockerfile), which puts `osv-scanner` on the path and carries the npm, PyPI, Go, and Maven databases under `/opt/osv-scanner/db`. Each scan downloads the current databases first and scans with the carried ones when the download fails, as it does in the `external` registry mode. The carried databases date from the image build, and the image is rebuilt only when its Dockerfile changes, so a deployment without egress to `osv-vulnerabilities.storage.googleapis.com` misses advisories published after that build. The upstream image keeps the binary outside the path and carries no databases, so a scan with it fails closed.

Trivy downloads its vulnerability database from `mirror.gcr.io` or `ghcr.io` at the start of each scan, which a scanner pod without egress cannot reach. Aqua also publishes the database to `public.ecr.aws/aquasecurity/trivy-db`. When the environment's `registries.yaml` mirrors `public.ecr.aws`, as the `aws` registry mode does through its ECR Public pull-through cache, which needs no upstream credential, the activity worker pulls `aquasecurity/trivy-db:2` through that mirror with its own ECR token instead. It keeps the compressed layer under `<EXECUTION_WORKSPACE_ROOT>/.trivy-db` by digest, verifies the layer against its digest, and resolves the tag again at most every 6 hours. Each scan copies the layer into the pod at `/trivy-cache`, the pod unpacks it before it pulls the Trivy image, and Trivy runs with `--skip-db-update`, `--skip-java-db-update`, and `--offline-scan`, so the scan makes no network request and no registry credential is present while it runs. When the tag cannot be resolved or the layer cannot be downloaded, the scan uses the layer kept last while it is less than 24 hours old and logs the failure. Scans in the next 15 minutes use that layer without trying the mirror again, so an outage does not hold each scan for the download timeout. A database that cannot be resolved with no layer that recent, or that cannot be unpacked, is infrastructure failure, retried as below. Without an ECR Public mirror, Trivy downloads its own database.

Both image settings must be fully qualified, because the builder resolves short names only for official Docker Hub images, so an unqualified `semgrep/semgrep` fails the pull. The defaults above carry a digest as well as a tag, because a tag is mutable and its maintainer can repush it, and the digest is what makes a scan reproducible. Keep the digest when you move a version, and resolve the new one from the registry rather than dropping to a bare tag. Nothing verifies image provenance beyond the reference you supply.

### Infrastructure failure is retried, not recorded as a finding

A scan that cannot run is not a clean scan. The mediator re-raises `ScannerUnavailableError` so the activity retries, and turns every other exception into a finding, which fails the gate closed. Pod mode therefore classifies both of its infrastructure failures as unavailability.

Losing the pod itself raises `PodEngineError` from the transport. Losing the scanner image does not, because the pull runs inside the pod and returns an exit code like any other command. The in-pod script reserves exit code 121 for that case, which neither scanner can produce, and the runner maps it to the same unavailability. Both log a warning naming the scanner and the reason, because a retried scan leaves no gate result to read.

### Only the change can fail the gate

The scanners read the whole checkout, so on an established repository the pre-existing findings would set every scanner verdict to `block` and no pull request would ever be promoted. `scan_scope` decides which of those findings may fail the gate.

```bash
SCAN_SCOPE=changed
```

`changed`, the default, lets a finding set a scanner verdict only when it sits in a file the change touched. The changed set is `git diff --name-only -z <base_ref>...<ref>` in the checkout, so the comparison is against the merge base and a file that moved on the base branch after the change branched off is not counted as this change's work. `repository` restores the earlier behaviour, where any finding anywhere fails the gate, which is what you want for a scheduled audit rather than a pull request.

Scoping applies to the verdict and to `blocking_count`, which is the count of findings that could fail the gate and so agrees with the verdicts. Every finding the tools report is still written to the evidence record, and `severity_counts` still covers all of them, so the pre-existing backlog stays auditable rather than being discarded.

Attribution is fail-safe, and each fallback logs a warning naming its cause, because silently reverting to repository scope would restore the blocking this setting removes with no signal that attribution had broken. A finding keeps its power to block when `base_ref` or `ref` is empty, when the `git` call fails or cannot start, when the diff reports no paths at all, when the finding carries no location, and when its location names something that is not a file in the checkout. The empty diff is included because a genuine no-op change and a mis-scoped range look identical from here, and only one of them is safe to let through. The last case covers trivy, which targets an ecosystem rather than a file for some findings, and which would otherwise be excluded for matching no changed path.

The default changes existing behaviour. Before this setting, `scan_change` let any finding anywhere fail the gate, and that is now what `repository` means rather than what you get by default. The only caller is the draft pull request workflow, which is the case the narrower default is for. Set `SCAN_SCOPE=repository` on any deployment that calls `scan_change` for a repository-wide audit rather than for a single change, because such a caller will otherwise see verdicts turn to `pass` once its backlog stops being attributable.

## Integrating a different engine

Because the boundary is the invocation and JSON contract, another review or classifier workflow integrates by configuration alone. Set `mode` and its source fields at the other engine, and set `review_entrypoint` and `classifier_entrypoint` to its harness paths. The engine reads the `--against` ref and the gateway env, and writes the review or classifier JSON. No adapter change is needed. The [example engines](../examples/gate-engines) are a starting point to copy.

## Adding more engines and tools

`gate_engine.yaml` takes a list, so add an entry per external tool you want to pin and run from config, for example the example security and test engines beside a Semgrep, Snyk, or SonarQube SARIF gate. Each entry backs its own named gate, enabled in `gates.yaml`, with no limit on how many run and no package to install.

## Tenants and runtime profiles

`gate_engine.yaml` belongs to the tenant an activity worker serves, and only the tenant's bundle holds it. `gates.yaml` is a platform file that a copy in the tenant's bundle replaces. The worker validates the bundle, including every engine image, before it activates it, as [tenant config](tenant-config.md) describes. The engine entries of one tenant never reach another tenant's worker, and a tenant entry may not reuse the name of a catalog engine.

A repository's runtime profile may carry gate overrides in the `gates.yaml` entry format. The worker applies them after the tenant's `gates.yaml`, so a profile entry wins for that profile's repositories, as [runtime profiles](runtime-profiles.md#resolution) describes. A profile that enables an engine gate that does not register, such as a catalog engine whose image `GATE_ENGINE_IMAGES` does not name, is refused with its bundle.

The gate, checks, and scanner pods run in the tenant's sandbox namespace, `tenant-<tenant>-sandbox`, whose RoleBinding grants pod creation to the tenant's own worker and to no other worker. They count against the namespace's ResourceQuota when the tenant sets one, and the namespace's admission policy refuses a pod whose image lacks a digest or comes from a repository the image policy does not admit. A tenant's own engine image goes under the tenant's image prefix, as [image governance](image-governance.md) describes.

## Runtime provisioning and AWS

Config selects and runs a gate, but the tool's own executable must exist in the worker that runs it, because the gate runs as a subprocess inside the activity worker. This is the one operational step config cannot cover.

- Source, not runtime. The `local`, `tag`, and `zip` modes fetch the tool's entrypoint and wrapper into the worker, and they pin the exact version. They do not install the tool the wrapper calls. A wrapper that runs `semgrep` or an AI CLI needs that binary on the worker's `PATH`.
- Base image. The base worker image ships `git` and `bash` but not scanner binaries or AI CLIs. In subprocess execution mode the external-gate path is inert until both the config and the runtime are present. In pod execution mode the gate builds the tool image in an isolated build-and-run pod, or pulls it in image mode, so no tool binary is needed in the worker.
- Providing the binary. Build a derived worker image from the base that installs the tools a deployment enables, for example `FROM <platform-worker>` then `RUN pip install semgrep` or a `COPY` of a vendored CLI, and deploy that image. On EKS this is the worker image the deployment runs. There is no in-pod install step, because the container is immutable, so the binary is baked into the image the same way in local Docker and on AWS.
- Model-only gates need no binary. An `output_format: review-json` AI-CLI gate still needs its CLI (`AI_REVIEW_TOOL`) in the image. A gate whose wrapper calls only tools already present needs no image change.

The rule of thumb: adding or swapping a gate is config alone, but introducing a new tool binary is a one-time worker-image change, identical in local Docker and on AWS.
