# Custom sandbox images

A runtime profile's `sandbox_image` names the image the agent runs in. The catalog images cover Python and Node, the JVM, and Go, as [Runtime profiles](../runtime-profiles.md#sandbox-images) lists. When a repository needs a tool none of them carries, extend a catalog image. An image that does not start from a catalog image is the last option.

## Extending a catalog image

An image built `FROM` a catalog image by digest keeps the agent server, its user, and its entrypoint, so it meets the sandbox contract without further work. Switch to `root` only to install packages, and switch back to `openhands`.

```dockerfile
FROM <registry>/<name_prefix>/agent-server-jvm@sha256:<digest>
USER root
RUN dnf -y install jq && dnf clean all
USER openhands
```

The catalog images are built on Amazon Linux 2023, so packages install with `dnf`. The hardened base writes the Amazon Linux release the platform pins to `/etc/dnf/vars/releasever`, so `dnf` installs the packages of that release.

Install every tool when the image is built. The sandbox pod runs with a read-only root filesystem, so nothing installs at run time.

## The sandbox contract

The sandbox pod runs the image under the limits below, which [sandbox_contract.py](../../openhands/runtime/sandbox_contract.py) defines and the pod spec applies.

- The image's own entrypoint starts the agent server and accepts `--host 127.0.0.1 --port 8000`, which the pod passes so the server listens on loopback port 8000 and answers `GET /health`. The pod's TLS sidecar is the only listener other pods reach.
- The container runs as user and group 10001 with a read-only root filesystem and every capability dropped.
- Only `HOME`, which is `/home/sandbox`, `/home/sandbox/.tmp`, and the workspace at `/workspace` are writable, and the agent server runs from `/workspace`. The pod sets `TMPDIR` and `TMUX_TMPDIR` to `/home/sandbox/.tmp`, and `JAVA_TOOL_OPTIONS` to `-Djava.io.tmpdir=/home/sandbox/.tmp`, so a tool that writes temporary files under a fixed `/tmp` fails on the read-only root filesystem.
- `sh`, `tar`, `git`, `curl`, and `mktemp` are on the `PATH`, because the platform runs them in the pod to copy the checkout in, extract the agent's patch, and probe readiness.

## The preflight

`scripts/image_preflight.py` checks an image against the contract through the Docker Engine API of the current context, so it runs on Docker Desktop and Colima alike. It reads the image's entrypoint and user, runs the image read-only as user 10001 from `/workspace`, with only `HOME`, `/home/sandbox/.tmp`, and `/workspace` writable and the same temporary directory variables, checks each required tool with `command -v`, and starts the entrypoint to probe the health endpoint for up to 60 seconds.

```sh
uv run python -m scripts.image_preflight <image>
```

It exits 0 when the image meets the contract, 1 with every unmet requirement listed, and 2 when the check cannot run, such as with no Docker daemon or an image that cannot be pulled.

`inv config-check`, `inv k8s-reload`, `inv tenant-config-validate`, and `inv tenant-config-publish` run the preflight on every profile sandbox image that is not a catalog image, and refuse the bundle when the image fails or the preflight cannot run. A worker does not run it, because the worker has no Docker daemon. Catalog images are not preflighted, because each one meets the contract by construction.

## Pushing to the local registry

`inv image-push` runs the preflight and pushes the image to the local registry only when the preflight passes.

```sh
inv image-push --image my-sandbox:dev --target tenants/acme/my-sandbox:dev
```

It prints the reference the cluster pulls, `host.docker.internal:5001/<target>`, to name as the profile's `sandbox_image`. Use `inv image-push` for every rebuild. An image pushed to the same tag by another command is not preflighted until the next `inv config-check` or `inv k8s-reload`.

In AWS, the tenant's project repository CI pushes the image under `<name_prefix>/tenants/<tenant>/` in ECR through the tenant's CI role, signs it with the tenant's own Signer profile, and the tenant names it in `sandbox_image`. [Publishing from a project repository](#publishing-from-a-project-repository) sets this up.

## Publishing from a project repository

A tenant's project repository publishes the tenant's images from its own GitHub Actions workflow, with no second repository. The workflow assumes the tenant's CI role through GitHub OIDC, and the role's trust names each repository the tenant's bundle opts in.

### Opting a repository in

The `image_publishing` section of the bundle's `github.yaml` names the repositories and the refs whose workflow runs publish.

```yaml
image_publishing:
  refs:
    - refs/heads/main
    - refs/tags/v*
  repositories:
    - agentic-demo-service
```

Each entry under `repositories` is a `repositories.yaml` repository with backend `github` on `https://api.github.com`, whose `token_ref` is `GITHUB_TOKEN`. AWS reads the `repository_id` and `job_workflow_ref` claims only from tokens of `token.actions.githubusercontent.com`, so a GitHub Enterprise Server repository is refused, and the bundle with it. Each entry under `refs` is `refs/heads/<branch>` or `refs/tags/<tag>`, and `*` matches any characters.

When the bundle activates, the management plane does the following for each repository:

- resolves the repository to its numeric ID with the tenant's `GITHUB_TOKEN`
- confirms the token may push to it
- claims the ID for the tenant, so no other tenant's CI role trusts it
- adds the ID to the trust of the tenant's CI role

A repository the token cannot read or push to, or that another tenant already claims, is refused, and the result posted to the tenant's channel names it and the reason. The rest of the bundle activates. Every activation checks each repository again, and a repository the bundle no longer names, or that fails a check, leaves the trust and its claim is released.

The first 50 repositories bind to `<cluster>-tenant-<tenant>-ci` without approval. Each later one waits for a platform administrator, whom the management plane alerts in the administrator channel, and an approved repository binds to an overflow role, `<cluster>-tenant-<tenant>-ci-<n>`, which holds up to 50. The activation result names the role each repository publishes through, the image prefix, and the tenant's Signer profile.

### The workflow

The CI role's trust admits a run only when all of these hold:

- the run's `repository_id` claim is a bound repository
- its `sub` claim names a repository of a bound repository's owner
- its `job_workflow_ref` is `.github/workflows/agentic-image-publish.yml` of a repository of that owner at an allowed ref
- its audience is `sts.amazonaws.com`

Name the workflow file `agentic-image-publish.yml`, grant it `id-token: write`, and publish through the `tenant-image-publish` action of the platform repository, pinned to a commit.

```yaml
name: agentic-image-publish
on:
  push:
    branches: [main]
permissions:
  contents: read
  id-token: write
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@<sha>
      - uses: navapbc/agentic-development-platform/.github/actions/tenant-image-publish@<sha>
        with:
          role-arn: arn:aws:iam::<account>:role/<cluster>-tenant-<tenant>-ci
          region: <region>
          repository: <name_prefix>/tenants/<tenant>/my-sandbox
          tag: ${{ github.sha }}
          signing-profile-arn: <the tenant's Signer profile>
```

The action builds the image from `context` and `dockerfile`, runs the preflight against it, assumes the CI role, pushes the image, and signs the pushed digest with notation and the AWS Signer plugin. Its `image` output is the pushed reference with its digest, which the tenant names in `sandbox_image`. The repository's tags are immutable, so each run pushes a new tag. The CI role pushes only under the tenant's image prefix and signs only with the tenant's own Signer profile, and the image passes the same scan, digest, and signature checks at pull time as any other tenant image. The action runs on an x86_64 runner with Docker.

Removing the tenant deletes its CI roles and releases its repository claims.

## When an image not based on the catalog is justified

Build an image that does not start from a catalog image only when the repository needs a base operating system or C library the catalog cannot provide, such as a toolchain that ships only for another distribution. Such an image must install the agent server at the version the catalog pins, keep the contract above, and pass the preflight. It takes on every update the catalog image would have received, including the base image and agent server releases the platform's daily publish applies.
