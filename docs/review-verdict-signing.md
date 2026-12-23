# Signed review verdicts

The review gate signs every review verdict with an asymmetric SSHSIG signature carried in a DSSE envelope, and verifies each signature against a public trust root before it accepts the verdict. A verifier holds only public keys, so it cannot forge a verdict. Each tenant signs with its own key, and a verdict verifies only under an active key of the run's tenant, so a verdict signed with another tenant's key does not verify. Every verdict is signed, and no symmetric attestor exists. The platform verifies each verdict again before the run acts on it, as [Platform verification](#platform-verification) describes.

## Selecting the signed path

Three settings control the signed path. `REVIEW_SIGNING_ENABLED` has no effect on it, because every verdict is signed.

- `REVIEW_SIGNING_KEY_PATH` is the filesystem path to the OpenSSH private key that signs verdicts.
- `REVIEW_SIGNING_KEY` holds the private key itself. When it is set it takes precedence over the path, and the worker writes it once to a private file that only the worker user can read. A deployed environment injects it from the secret store.
- `REVIEW_TRUST_ROOT_PATH` is the filesystem path to the trust-root bundle described below.

Every review stage signs. Plan review, code review, security review, and acceptance verification each carry an SSHSIG-over-DSSE signature.

A stage fails closed when neither `REVIEW_SIGNING_KEY` nor `REVIEW_SIGNING_KEY_PATH` is set, when `REVIEW_TRUST_ROOT_PATH` is unset, or when the run has no tenant. Selection raises `ReviewSigningNotConfigured`, so provision both the signing key and the trust root before running reviews.

The review runtime needs OpenSSH `ssh-keygen` version 8.9 or newer, which the container image installs. The attestor raises a clear error at construction when `ssh-keygen` is missing.

## Provisioning

The review worker runs a signing preflight at startup. The worker refuses to start unless the signing key path and the trust-root path are set, the key file exists, the trust-root bundle loads, `ssh-keygen` is available, `TENANT` is set, and the public half of the signing key is an active key of that tenant in the trust root. A review worker without `TENANT`, or one that holds another tenant's key, therefore refuses to start. A misconfiguration surfaces at startup rather than on the first review.

### Local setup

Signing is on by default, so each local tenant needs a signing key of its own and the trust root needs that key before the tenant's review worker starts. Run these once from the repository root for each tenant, `adp` in this example.

1. Generate an Ed25519 signing key for the tenant. `ssh-keygen -t ed25519 -f /tmp/adp-review-key -N "" -C "review-signer@adp" -q`
2. Copy the example bundle once. `cp config/local/review-trust-root.yaml.example config/local/review-trust-root.yaml`
3. Put the generated public key into the bundle. Read `/tmp/adp-review-key.pub`, set the `public_key` of a key entry to that line, set its `tenant` to `adp`, and set a validity window that includes the current date or omit `not_before` and `not_after`. Each tenant has an entry of its own.
4. Set `REVIEW_SIGNING_KEY="<the contents of /tmp/adp-review-key>"` in the tenant's settings file, `config/local/tenants/adp.env`, and delete `/tmp/adp-review-key` and `/tmp/adp-review-key.pub`. Keep `REVIEW_TRUST_ROOT_PATH=config/local/review-trust-root.yaml` in `config/local/platform.env`.

`inv k8s-reload` gives the key only to the tenant's review worker in `tenant-adp-review`, which runs with `TENANT=adp`. It refuses a tenant without a key while signing is enabled, two tenants that share one key, and a platform `config/local/review-signing-key` file. `config/local/review-trust-root.yaml` and the tenant settings files are gitignored.

### Deployed environments

In AWS each tenant's review worker runs on EKS in the `tenant-<tenant>-review` namespace with `TENANT=<tenant>`, under the tenant's own review worker role. The tenant-admin management plane generates the tenant's Ed25519 signing key at onboarding and writes it to `<name_prefix>/tenants/<tenant>/review-signing-key`, encrypted with the tenant's key, whose resource policy denies every other tenant's roles. The EKS deploy mounts it into the tenant's review worker alone as `REVIEW_SIGNING_KEY`. The platform secret store holds no review signing key. Trust each tenant's key once, `adp` in this example.

1. Read the key's public half from the tenant's registry record, where onboarding records it as `review_public_key`. The secret's resource policy denies the private key to every administrator. `aws s3 cp s3://<tenant config bucket>/platform/tenants/adp.json - | jq -r .resources.secrets.review_public_key > ./adp-review-key.pub`
2. Add the public key from `adp-review-key.pub` to `review-trust-root.yaml` in the platform config directory, `container_config_dir` of the `private-bedrock` root, as a key entry with `tenant: adp`, and apply the root so the deployment carries the bundle at `REVIEW_TRUST_ROOT_PATH`.
3. Delete `adp-review-key.pub`, and run `inv eks-deploy`, or `inv eks-deploy --command "restart tenant-review-workers"` after a later key change.
4. Run `inv tenant-verify-aws --only review`, which reports each tenant's review worker readiness and fails a review worker whose key is not an active key of its tenant in the trust root. It names the key by its SHA-256 fingerprint and its trust root key ID, never the key.

`inv eks-deploy` names each tenant whose review signing key has no value, because that tenant's review worker refuses to start without it. The trust-root bundle holds only public keys, so it ships as a non-secret configuration artifact, with one or more keys for each tenant. Rebuild or repull the platform image so it carries `openssh-client`.

The review worker records a trust-root change for its tenant at startup when the loaded bundle differs from the last one its tenant recorded. The audit event names the actor, the change summary, and the affected key identifiers, and its id is unique to the record, so no tenant can claim another tenant's record id first.

## Platform verification

A run acts on a verdict only after the platform verifies it. For each review verdict the run's workflow, which the shared workflow worker runs as a platform process, starts `ReviewVerificationWorkflow` in the `platform` namespace with a one-time token, and keeps only the token's SHA-256 digest in its own history. Only the workflow worker's `platform` namespace worker registers that workflow. It reads the verdict's evidence record, verifies the envelope against the active keys of the run's tenant in the trust root at `REVIEW_TRUST_ROOT_PATH`, and delivers the result to the run through the `apply_review_verification` update. The Temporal authorizer admits that update only from a platform identity, and the run refuses a result whose token does not match a digest it waits on, so a tenant cannot send the run a result.

A verified verdict lets the run advance. A verdict the platform cannot verify, because no signed evidence is recorded, the signer is not an active key of the tenant, or the trust root does not load, parks the run with the reason `review_signature_invalid` and an audit event `REVIEW_SIGNATURE_INVALID`. A result that does not arrive within an hour parks the run the same way. Resuming the park with `human_approval` reviews the change again, and the new verdict is verified again. The workflow worker therefore needs `REVIEW_TRUST_ROOT_PATH` and the trust-root bundle, as the review workers do.

## Trust-root bundle

The trust root is a versioned YAML bundle of public signer keys. Copy `config/local/review-trust-root.yaml.example` to `config/local/review-trust-root.yaml` and set the keys. Only public keys belong in the bundle.

Fields:

- `version` is an integer bundle version.
- `keys` is a non-empty list. Each entry carries an `id` (a stable key identifier), a `tenant` (the tenant whose review worker signs with the key), a `public_key` (an OpenSSH public key line), an optional `not_before` and `not_after` (ISO-8601 timestamps that bound when the key is trusted), and an optional `revoked` flag.

The loader refuses a key without `tenant` and names the key ID in the error. The SSHSIG principal of a tenant's keys is `review-signer@<tenant>`. A review worker signs a run's verdict under the principal of the run's tenant, and verification renders only the active keys of that tenant into the `allowed_signers` trust root, so a key of one tenant never verifies a verdict for another tenant's run. The run's tenant is the tenant the execution record of the run names, which the review worker binds to each review activity.

A key is active when it is not revoked and the current time falls within its validity window. Both bounds are optional, so a key with neither is always active until revoked.

## Rotation and revocation

Rotation uses overlapping validity windows within one tenant. Give the new key the same `tenant` and a `not_before` that precedes the old key's `not_after`, so both keys verify during the overlap and the rollout does not require a flag day. After the old key's `not_after` passes, only the new key verifies.

Revocation sets `revoked: true` on the compromised key. A revoked key is never rendered into the trust root, so its signatures stop verifying immediately regardless of its validity window.

## Audit

Every trust-root change writes an audit record naming the actor, the change, the affected key identifiers, and the tenants the bundle holds keys for, through the platform audit path. The change summary reports how many keys were added, removed, or revoked.

## Fail-closed behavior

The gate fails closed and blocks the verdict when a signature is absent, when the envelope is malformed, when the payload does not match the signed bytes, when the signer key is outside the trust root or belongs to a tenant other than the run's tenant, or when the signer key is revoked or out of its validity window. Selection also fails closed before a review runs when the signing key or trust root is unconfigured.
