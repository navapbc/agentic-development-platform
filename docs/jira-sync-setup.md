# Jira sync setup

The `Reconcile Bridge` workflow (`.github/workflows/reconcile-bridge.yml`) synchronizes rebar tickets with Jira. This page lists the repository variables and secrets it reads, and the order to configure them in.

## Dormancy on a non-default branch

The workflow runs only on manual dispatch, and a workflow must exist on the default branch before it can be dispatched, so it cannot run while it lives on `v0.3.0` and `main` is the default. Run `rebar bridge run` locally until the default branch changes. It carries no `schedule` trigger, so the switch does not start it on its own. Every pass writes rebar-side state back into Jira, so add a `schedule` trigger only once the bridge's role for project ADP is settled.

## Repository variables

Set these under Settings, then Secrets and variables, then Actions, on the Variables tab. Create them with `gh variable set <NAME>`.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `JIRA_URL` | yes | none | Jira site base URL, for example `https://example.atlassian.net`. The preflight step fails when it is unset |
| `JIRA_USER` | yes | none | Account email used for acli authentication. The preflight step fails when it is unset |
| `JIRA_PROJECT` | yes | none | Jira project key the bridge reconciles against |
| `ACLI_VERSION` | yes | none | Pinned acli release, for example `1.3.39-stable`. The step fails when it is unset or set to `latest` |
| `ACLI_SHA256` | yes | none | sha256 of `acli_<version>_linux_amd64.tar.gz`. The step fails when it is unset |
| `TICKETS_S3_URL` | yes | none | The adp ticket store remote, `s3://<platform ticket bucket>/tenants/adp/tickets`. The preflight rejects a URL that is not `s3://<bucket>/tenants/<tenant>/tickets` |
| `AWS_BRIDGE_ROLE_ARN` | yes | none | The adp tenant's ticket sync CI role, `arn:aws:iam::<account>:role/<cluster>-tenant-adp-ci-tickets`, which the runner assumes through OIDC. The preflight rejects a role whose name does not end in `-tenant-adp-ci-tickets` for the tenant `TICKETS_S3_URL` names |
| `AWS_BRIDGE_REGION` | yes | none | Region holding the bucket and its key |
| `BRIDGE_BOT_NAME` | no | `rebar-bridge[bot]` | Git author name for commits the reconciler writes |
| `BRIDGE_BOT_EMAIL` | no | `rebar-bridge@users.noreply.github.com` | Git author email. The git-email fallback maps inline-signed events to a configured identity |
| `REBAR_ENV_ID` | no | `reconciler` | Environment identifier recorded on reconciler writes |
| `RECONCILE_CONTINUOUS` | no | `false` | Set to `true` to chain paced `workflow_dispatch` runs. Enabling it also requires restoring `actions: write` at both the workflow and job level, because this repository grants only `contents: write` |

## Repository secrets

| Secret | Required | Purpose |
|---|---|---|
| `JIRA_API_TOKEN` | yes | Jira API token for `JIRA_USER`. The preflight step fails when it is unset |
| `REBAR_BOT_SIGNING_KEY` | no | Event-signing key. Without it the reconciler still runs and its writes are unsigned, which identity verification treats as advisory |
| `GITHUB_TOKEN` | automatic | Supplied by Actions. The job grants it `contents: read` for the checkout only. Reconciler events go to the S3 store, so nothing is pushed back to GitHub |

## Ticket store access

The reconciler writes to the adp tenant's folder of the platform ticket bucket rather than to a branch in this repository, so the job needs `id-token: write` to mint an OIDC token and assume `AWS_BRIDGE_ROLE_ARN`. No long-lived AWS key is stored as a secret.

The role is a CI binding of the adp tenant, which the management plane creates from the adp bundle. List this repository in the adp bundle's `repositories.yaml` as a `ci_only` entry with the owner `navapbc`, because the default owner in the adp `github.yaml` is another account, and opt it in under `ticket_sync` in the adp bundle's `github.yaml` with the branches the workflow runs on. A `ci_only` entry carries only the CI binding, so adp's runs never target, clone, index, or push to this repository.

```yaml
# repositories.yaml
repositories:
  agentic-development-platform:
    ci_only: true
    owner: navapbc
```

```yaml
# github.yaml
ticket_sync:
  refs: [refs/heads/main, refs/heads/v0.3.0]
  repositories: [agentic-development-platform]
```

When the bundle activates, the management plane resolves the repository to its numeric ID with a read of `GET /repos/navapbc/agentic-development-platform` through the GitHub API under the adp `GITHUB_TOKEN`, so that token needs read access to the repository and no push access, claims the ID for adp, and creates the role `<cluster>-tenant-adp-ci-tickets` under the tenant permissions boundary with the `tenant=adp` and `tenant-role=ticket-store` tags. The upload result in the adp channel names the role ARN. Its trust admits only a token of the account's `token.actions.githubusercontent.com` provider whose `repository_id` is this repository's and whose `job_workflow_ref` is `reconcile-bridge.yml` at a ref `refs` lists, so no other workflow and no other branch assumes it. Its policy and the bucket's key admit reads and writes only under `tenants/adp/`, and S3 encrypts each object with the bucket's key, so the workflow names no key. Dropping the repository from `ticket_sync` deletes the role, and a ref change takes a bundle upload with the new `refs`.

Set the variables from the deployment's Terraform outputs and the role the upload result names.

```sh
gh variable set TICKETS_S3_URL --body "s3://$(terraform -chdir=infra/terraform/examples/private-bedrock output -json ticket_store | jq -r .bucket)/tenants/adp/tickets"
gh variable set AWS_BRIDGE_ROLE_ARN --body "arn:aws:iam::<account>:role/<cluster>-tenant-adp-ci-tickets"
```

## Empty store guard

A pass reads a ticket absent from the store as deleted and closes its Jira issue, so a pass against an emptied or replaced store would close every issue. After it mounts the store, the workflow counts the tickets with `rebar list --include-archived` and fails the job before the reconciler runs when the count is zero.

## Pinning acli

`ACLI_SHA256` is mandatory and the archive is verified on every pass, including cache hits. The digest also forms part of the cache key, so repinning the version misses the old entry rather than reusing it. Compute the digest for the version you intend to pin.

```sh
curl -sSL "https://acli.atlassian.com/linux/1.3.39-stable/acli_1.3.39-stable_linux_amd64.tar.gz" -o acli.tar.gz && shasum -a 256 acli.tar.gz
```

Set both variables together.

```sh
gh variable set ACLI_VERSION --body "1.3.39-stable"
gh variable set ACLI_SHA256 --body "<digest from above>"
```

## Reconciler dependency

The workflow installs rebar from `.github/reconcile-bridge-requirements.txt`, a hash-pinned file compiled from `.github/reconcile-bridge-requirements.in`, and installs it with `pip install --require-hashes`. Bumping the pinned release means editing the `.in` file and recompiling.

```sh
uv pip compile --generate-hashes --python-version 3.14 .github/reconcile-bridge-requirements.in -o .github/reconcile-bridge-requirements.txt
```

`--require-hashes` rejects any dependency that is not pinned with a hash, so the compiled file has to cover the full transitive closure. The reconciler does not need the `[agents]` extra.

## Verifying the configuration

Run the workflow manually once the default branch carries it, choosing the `dry-run` mode, which computes mutations and applies none. Locally, `rebar bridge preview` does the same against the configured project.
