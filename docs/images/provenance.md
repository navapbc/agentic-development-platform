# Build provenance

Under a preset that requires provenance, a catalog image runs only when its registry holds a provenance statement that the deployment's catalog publisher signed. The statement records which repository, workflow, ref, commit, and runner type built the image, so a production deployment can refuse an image a workstation or an unreviewed branch pushed. Provenance works on github.com, GitHub Enterprise Cloud, GHE.com, and GitHub Enterprise Server, for public and private repositories, because it depends on AWS Signer and the GitHub OIDC token and on no GitHub attestation service.

## The statement

Each statement is an in-toto SLSA v1 statement whose subject is the single-architecture image digest a pod pulls. Its fields come from the OIDC token the signing role was assumed with, so the statement names what IAM checked.

- The builder ID is the `job_workflow_ref` of the signing job, the reusable `sign-provenance.yml` at its ref.
- The caller is the `workflow_ref` of the workflow that called it.
- The repository, the repository ID, the ref, the commit, and `runner_environment`.

[provenance.py](../../scripts/provenance.py) pushes the statement as an OCI 1.1 artifact of type `application/vnd.in-toto+json` with the image as its subject, and Notation signs the artifact with the publisher's Signer profile. The ECR repositories are immutable, so Notation adds the signature with `--force-referrers-tag=false`.

## Catalog provenance

### The catalog publisher

`provenance.catalog_publisher` in `image_policy.yaml` names the release workflow a deployment trusts. Only the deployment's policy sets it, and its defaults name the platform repository.

| Key | Default | Checked against |
| --- | --- | --- |
| `repository` | `navapbc/agentic-development-platform` | The statement's repository |
| `repository_id` | The platform repository's ID, and empty for any other repository unless set | The statement's repository ID |
| `workflow` | `.github/workflows/sign-provenance.yml` | The builder ID's workflow |
| `ref` | `refs/tags/v*` | The builder ID's ref, the source ref, and the caller's ref |
| `runner` | `github-hosted` | The statement's `runner_environment`, `github-hosted` or `self-hosted` |
| `profile_arn` | None, and required when provenance is required | The Signer profile whose signature on the statement is accepted |

In AWS the `private-bedrock` root writes `repository` from `github_repository`, `repository_id` from `github_repository_ids`, and `profile_arn` from the production signing profile the `github-image-publisher` module creates.

### Release runs

A push of a `v` tag runs `publish-images` in release mode. It tags every image it builds `release-{version}-{hash}-{arch}`, the platform image as `release-{build_id}-{hash}-{arch}` without reusing a published platform image, a form no other run uses, and builds each one even when a content tag already exists. The run fails without signing when a release tag it did not push already exists, because an earlier push came from another builder. A re-run attempt of the same run accepts an existing release tag only when its digest matches the record the first attempt saved as a workflow artifact.

The `provenance` job then calls `sign-provenance.yml` with the digests that run pushed. Scheduled runs, `workflow_dispatch` runs, and the local publish run keep the `{version}-{hash}-{arch}` form and sign no provenance.

The workflow reads two repository variables besides the publish ones.

| Variable | Value |
| --- | --- |
| `AWS_PROVENANCE_ROLE_ARN` | The `github_provenance_role_arn` output of the `private-bedrock` root |
| `AWS_PROVENANCE_SIGNING_PROFILE_ARN` | The `provenance_signing_profile_arn` output |

### What a worker checks

For each catalog image under a policy that requires provenance, the worker reads every in-toto referrer of the image and checks that the statement's bytes match their digest, that its subject digest and fields name the catalog publisher, and that a Notation signature refers to it. More than 10 statements that pass those checks refuse the image as a possible flood of the repository, since a release attaches one. The pull pods of the gates, the checks, the scanners, and the sandbox `image-verify` step then run `notation verify` on the matching statements under a second trust policy that names only the publisher's profile, and admit the image when one verifies. The revocation check runs in those pods on every pull. Bundle activation runs the field check too, refusing a bundle whose catalog image fails it and retrying on a registry fault.

The worker allows each registry request 10 seconds and each image's lookup 60 seconds, and a lookup that runs out of time is a registry fault, which the run retries. A verify step that refuses an image exits 124 after an `image-verify-refused:` line. A verify step that could not reach the registry or the Signer revocation service exits 125 after an `image-verify-unavailable:` line, which the run treats as a registry fault and retries, in place of refusing the image.

Provenance requirements start with the `v0.3.0` release. Images published before it carry no provenance, and a production deployment cannot run them.

## Release guards

The signing role must accept only the release workflow on a protected tag, run on the declared runner type. Two GitHub settings and one IAM trust enforce that.

- **Customized OIDC subject.** The repository's subject template includes `repo`, `context`, `job_workflow_ref`, and `runner_environment`. AWS STS evaluates GitHub claim keys only for the github.com issuer and never evaluates `runner_environment`, so the `provenance-signer` role's trust matches the whole pin through the `sub` claim, which works on any GitHub host.
- **Tag ruleset.** An active ruleset, named `release-tags` when the task creates it, targets `refs/tags/v*` and restricts creating, updating, and deleting those tags to the release administrator role. `sign-provenance.yml` checks the rulesets that apply to the repository, including organization rulesets, and refuses to sign without one.
- **IAM trust.** The `provenance-signer` role of `infra/terraform/github-image-publisher` accepts only the customized subject naming the publisher repository, a `ref:refs/tags/v*` context, `sign-provenance.yml` on `refs/tags/v*`, and the runner type. Its ECR grant covers only the catalog repositories.

`inv github-release-guards` applies the subject template and the ruleset through `gh api`, with administrator credentials on the repository.

```sh
inv github-release-guards --repo navapbc/agentic-development-platform
inv github-release-guards --repo navapbc/agentic-development-platform --check
```

`--check` reports drift without writing, including the ruleset's bypass actors, which GitHub returns only to callers with write access to the ruleset and which the workflow therefore cannot check. `--release-admin-role` names the repository role that may push `v` tags, 5, the admin role, by default. The local daily publish report includes the `--check` result, and drift posts to the platform escalation channel.

### What the ruleset does and does not protect

The ruleset is the control that keeps signed provenance limited to releases. Anyone who can create a `v` tag can produce a signed image, because the tag decides which commit's `sign-provenance.yml` runs and the IAM trust accepts any `v` tag. Without an active ruleset, or with a broad bypass list, that is anyone with write access to the repository. The ruleset check inside `sign-provenance.yml` runs from the tagged commit, so a person who can create the tag can also remove the check from that commit. It catches a missing or misconfigured ruleset, and it does not stop a person who can already create tags. `--check` reports a drifted ruleset or bypass list, and the daily local publish run alerts on it.

### Approving each release

A deployment that wants a second person to approve every signing job adds a GitHub environment with required reviewers. GitHub enforces the environment's reviewers and its `v*` tag policy on its servers, so the tagged commit cannot skip them, and the signing role trusts the environment in place of the tag ref, so a workflow that drops the environment cannot sign. A project run by one developer leaves it off.

```sh
inv github-release-guards --repo <owner>/<name> --environment release-signing --reviewer <login> --reviewer <org>/<team>
```

The task creates the environment with the reviewers, prevents the person who pushed the tag from approving its own job unless `--allow-self-review` is passed, limits its deployments to `v*` tags, and names it in the `PROVENANCE_ENVIRONMENT` repository variable that `publish-images.yml` passes to `sign-provenance.yml`. Set the same name in the `github_provenance_environment` variable of the `private-bedrock` root, or `provenance_environment` of `github-image-publisher`, and apply, so the `provenance-signer` trust requires it. `--check` checks the environment whenever the variable names one. A tenant whose signing job runs in an environment lists it in `environments` of its `config_repository`.

### Forks and mirrors

A fork, a mirror, or a GitHub Enterprise copy that publishes its own catalog repeats the setup for its repository.

1. Run `inv github-release-guards --repo <owner>/<name>` against the copy. A setting in the platform repository does not carry over to a fork.
2. Apply `github-image-publisher` with `provenance_oidc_provider_arn` naming the host's IAM OIDC provider, and with `provenance_runner_environment` set to `self-hosted` when the release workflow runs on self-hosted runners.
3. Set `provenance.catalog_publisher` in the deployment's `image_policy.yaml` to the copy's repository, its repository ID, its runner type, and its signing profile.
4. Set the two repository variables on the copy.

A GitHub Enterprise Server copy keeps its own `sign-provenance.yml`, because a workflow on one host cannot call a reusable workflow on another.

## Tenant provenance

A tenant's images require the tenant's Signer signature under staging and production. Provenance on the tenant's own images is the tenant's choice, made in the `provenance.tenant_images` block of `image_policy_tenant.yaml`, and the platform keeps no list of tenant publishers. It is independent of `provenance.required`, which governs the catalog images the tenant's runs use.

| Key | Meaning | Default |
| --- | --- | --- |
| `provenance.tenant_images.required` | Require provenance on the tenant's own images | `false` |
| `provenance.tenant_images.repository` | The repository the statement must name, as `owner/name` | Required when `required` is true |
| `provenance.tenant_images.workflow` | The caller workflow path the statement must name | Any |
| `provenance.tenant_images.ref` | The ref pattern the source ref and the caller's ref must match | Any |
| `provenance.tenant_images.reusable_workflow` | The builder workflow the statement must name | `navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml` |
| `provenance.tenant_images.reusable_ref` | The ref pattern the builder ref must match | `refs/tags/v*` |

A file that declares a publisher without `provenance.tenant_images.required: true` is refused, because the declaration would check nothing. The declaration applies only to images under the tenant's ECR prefix, which are verified with the tenant's existing Signer profile. A tenant statement must name a `github-hosted` runner. The tenant's publish workflow calls `sign-provenance.yml` with its own role and profile, and a tenant on GitHub Enterprise Server copies the workflow and names the copy in `reusable_workflow`. The signing job checks out the repository and commit that its own `job_workflow_ref` claim names, so the statement is built by the reusable workflow's code and never by the caller's tree.

Tenant provenance is as strong as the trust of the roles that sign the tenant's images, which are its upload role and its CI roles, and of the management plane's validation of the bundle that holds the declaration. A CI role trusts only a run of `.github/workflows/agentic-image-publish.yml` at an allowed ref in a repository bound to the tenant by its `repository_id`, as [publishing from a project repository](custom-images.md#publishing-from-a-project-repository) describes. The upload role trusts only the IAM principals and source identities named at onboarding.
