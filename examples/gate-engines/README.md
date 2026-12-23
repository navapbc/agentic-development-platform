# Example gate engines

Two engines that show how an organization plugs its own security and testing processes into the platform as gates. Each one is a directory with a Dockerfile, an entrypoint, and a rules file, and the platform runs it through the same contract as any external tool. See [docs/gate-engine.md](../../docs/gate-engine.md) for the contract and the source modes.

| Engine | Decides findings with | Output | Model call |
|---|---|---|---|
| [security-policy](security-policy) | Regular expressions from `rules.toml`, matched against the lines the change adds | SARIF 2.1.0 | None |
| [test-policy](test-policy) | Path mappings from `rules.toml` that pair each changed source file with the test files that cover it | review-json | Optional, for suggested test cases only |

## The contract

The platform runs the entrypoint in the checkout under review.

```bash
bash /engine/bin/scan --against <base ref> --json-out <file>
```

- The engine compares the checkout with the merge base of `--against` and `HEAD`, uncommitted and untracked files included, and writes its result to the `--json-out` file. The platform computes that change once and names a file holding its unified diff in `GATE_CHANGES_FILE`, with each untracked file as a new file, so an engine reads the change without running git. The file sits outside the checkout. Both example engines read it and exit 2 when it is missing.
- Exit status 0 means the engine ran, with or without findings, and 2 means it could not load its rules. The platform accepts 0 and 1 and treats any other status as an engine failure.
- In a gate pod the engine runs as a non-root user with the checkout at `/workspace`, `git` ownership checks disabled, and no AWS identity or source-control token.
- A `review-json` engine also receives the model gateway in `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, and `AI_REVIEW_MODEL`, and the Langfuse headers of the run and the `x-litellm-tags` header that names its tenant in `ANTHROPIC_CUSTOM_HEADERS`, one `name: value` header per line.

## security-policy

Each `[[rule]]` names an `id`, a `description`, a `severity` of `critical`, `high`, `medium`, or `low`, a `pattern`, and optional `paths` and `exclude` fnmatch patterns. A finding names the rule and the file and line, never the matched text, so a committed credential is not copied into the gate evidence. The severity becomes the SARIF `security-severity` the platform reads. The shipped rules cover AWS access keys, private keys, `shell=True` subprocess calls, disabled TLS verification in Python and Node.js, and plaintext HTTP endpoints. Add a rule to `rules.toml` and publish the image again to enforce a new organization policy.

## test-policy

Each `[[mapping]]` names `sources` and `exclude` patterns that select source files, and `tests` patterns in which `{stem}` is the source file name without its extension. A changed source file that no changed file matches through those patterns becomes one finding at the mapping's `severity`. The shipped mappings cover Python, TypeScript and JavaScript, Go, and Java.

When there are findings, the engine calls the gateway's Anthropic Messages endpoint with the diff of each uncovered file and asks for suggested test cases. It requests temperature 0 and repeats the call once without it for a model that refuses the parameter, such as Claude Opus 5.5 on Bedrock. The suggestions are appended to each finding's `detail`. The findings, their severity, and the gate verdict come from the rules alone. A gateway error or a timeout after 60 seconds leaves a fixed detail. The call passes through the platform's guardrails and appears in Langfuse under the run, so it is the pattern to copy for an engine of your own that calls a model.

## Running them

Both engines are catalog engines, defined in [config/platform/gate-engines.yaml](../../config/platform/gate-engines.yaml). They run in image mode, where the gate pod pulls the published image and runs the harness inside it, and they register wherever `GATE_ENGINE_IMAGES` names their images. A tenant enables them by name in `gates.yaml`, or through a runtime profile, and its `gate_engine.yaml` may not reuse their names. Every catalog runtime profile enables both, as [docs/runtime-profiles.md](../../docs/runtime-profiles.md) lists.

```yaml
# config/local/gates.yaml, or the tenant's own gates.yaml that replaces it
gates:
  - name: security-policy
    enabled: true
    required: true
    params:
      threshold: high
  - name: test-policy
    enabled: true
    required: false
```

- On a workstation, start the local registry with `docker compose --profile registry up -d registry`, run `inv gate-engine-images`, set the `GATE_REGISTRY_TLS_VERIFY` and `GATE_ENGINE_IMAGES` lines it prints in `config/local/platform.env`, and run `inv k8s-reload`.
- In AWS, `inv publish-platform-images` and the `publish-images` workflow push both images to the `gate-engine-security-policy` and `gate-engine-test-policy` ECR repositories and write them to `eks_gate_engine_images` in `images.auto.tfvars.json`, and `inv eks-deploy` sets `GATE_ENGINE_IMAGES` on the activity worker.

## Writing your own

Copy a directory, keep the entrypoint arguments and the exit status, and write SARIF or review-json to the `--json-out` file. The example Dockerfiles declare `AL2023_IMAGE` with no default, start `FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}`, and run `cis-harden`, so a copy builds only when `--build-arg AL2023_IMAGE` names the hardened base, as the platform publish passes it, and a build without it fails at its first FROM with the argument's name. Install the tools the engine needs in its Dockerfile, because a gate pod in AWS cannot install packages at run time. Name the engine in `gate_engine.yaml` with `mode: image` and its published `image`, or add it to `GATE_ENGINES` in `scripts/publish_platform_images.py`, to `config/platform/gate-engines.yaml`, and to the ECR repositories of `container-services` to make it a catalog engine the platform publishes.
