# tenant-config-store

Reusable module that provisions the bucket that holds each tenant's config bundle, the repositories, runtime profiles, checks, gates, and gate engines of the tenant. Each tenant owns the prefix `tenants/<tenant>/`. A tenant's people upload a bundle and a secrets file to `tenants/<tenant>/uploads/`, and the management plane validates the bundle before it writes it under `tenants/<tenant>/` as the active bundle. Nothing is created unless `create_tenant_config_store = true`.

## What it provisions

- A bucket named `<name_prefix>-tenant-config-<suffix>` with bucket-owner-enforced ownership, a public-access block, versioning, and server access logging to `access_log_bucket`.
- SSE-KMS under a dedicated customer managed key with yearly automatic rotation and an S3 Bucket Key, for the platform objects, the claims, and the upload events. The key policy names the account and EventBridge, for the upload events of the upload rule alone. No tenant role uses this key. Each tenant object, an upload or an active bundle file, is encrypted with the tenant's own key, which only that tenant's roles and the platform services that read every bundle decrypt.
- The platform finding exceptions file `platform/image_exceptions.yaml`, created once as `config_version: 1` with `exceptions: []`. The object ignores later changes to its content, so an apply never overwrites the entries the `image-exception` workflow and the daily review write with conditional puts.
- When `publish_image_policy` is true, `platform/image_policy.yaml` with the content of `image_policy`, which the exception writers outside the cluster read to check the scope of each entry.
- When `claims_backfilled` is true, `platform/claims-protocol.json`, output as `claims_protocol_key`. The inbound webhook, the Slack posting service, and a bundle publish serve or publish a tenant on the shared Slack app only while it exists. Validation refuses `claims_backfilled` without `enforce_claims_protocol`.
- An IAM policy, output as `platform_exceptions_read_policy_arn`, that reads `platform/image_exceptions.yaml` for the tenant broker, which leaves the findings the file accepts out of each image scan it answers. No tenant role reads the file.
- An IAM policy, output as `tenant_bundle_decrypt_policy_arn`, that decrypts any KMS key carrying the `tenant` tag, through S3 and only with an encryption context of this bucket or an object under `tenants/`, for each platform service that reads every tenant's bundle. An S3 Bucket Key sets the context to the bucket ARN, so the context admits it beside the object ARNs.
- An IAM policy, output as `registry_read_policy_arn`, that lists and reads the tenant registry records under `platform/tenants/`, output as `registry_prefix`, and decrypts them through S3, for each platform service that reads the registry at runtime.
- A lifecycle rule that keeps replaced versions for `noncurrent_version_retention_days`, 365 by default, which is how far back a tenant's config history reaches in the bucket, and expires abandoned multipart uploads after 7 days.
- A lifecycle rule that expires every object tagged `tenant-upload=1`, which every upload carries, and its noncurrent versions after 1 day, so an upload the management plane never processed does not outlive a day.
- EventBridge notifications on the bucket, and the rule `<name_prefix>-tenant-uploads`, which sends each Object Created event under `tenants/*/uploads/` to the SQS queue `<name_prefix>-tenant-uploads`, encrypted with the bucket key, whose URL the `upload_queue_url` output names for the management plane's `TENANT_UPLOAD_QUEUE_URL`.
- An IAM policy, output as `upload_processing_policy_arn`, for the management plane, which receives the upload events, reads and deletes each upload by version, lists and writes the active bundles under `tenants/` and the claims, uses the bucket key through S3 and SQS, and uses each tenant key, a key carrying the `tenant` tag, through S3 for the objects under `tenants/`.
- A bucket policy that denies the following.
  - Any request without TLS, and any request below TLS 1.2.
  - Any object written outside `tenants/`, the claim keys, the tenant registry, and the four platform keys, which are `platform/image_exceptions.yaml`, `platform/image_policy.yaml`, `platform/claims-protocol.json`, and the administrator registry `platform/administrators.json`. A claim key is the marker `claims/<kind>/<digest>/<tenant>`, where the kind is `slack-channel`, `slack-own-channel`, `slack-app`, `jira-project`, `registry-username`, or `github-repository`, or the tenant's claim index `claims/_owners/<tenant>.json`. A key under `claims/` with more than four segments or an unknown kind is denied.
  - A write or delete outside `tenants/<tenant>/uploads/` and `platform/` by a principal other than `admin_principals`, so only the administrators, the management plane among them, write a tenant's active bundle and claims.
  - A read under `tenants/<tenant>/` by a principal other than `shared_readers`, `exception_reviewers`, `admin_principals`, and those tagged `tenant-config-reader = <tenant>`, so one tenant's worker cannot read another tenant's bundle even with a broader IAM policy.
  - A read under `tenants/<tenant>/uploads/` by a principal other than `admin_principals`, so no tenant role, shared reader, or upload role reads an upload.
  - An upload under `tenants/<tenant>/uploads/` by a principal other than the tenant upload roles `<tenant_role_name_prefix>-tenant-<tenant>-upload`, output as `upload_principal_patterns`. Each role's own policy admits only its tenant's uploads with its tenant's key.
  - An upload without the object tag `tenant-upload=1`.
  - A write under `tenants/`, an upload or an active bundle file, that names no KMS key or a key of another account, or that names the bucket key, so the management plane writes each active bundle with the tenant key the tenant registry records.
  - A claim marker written without `If-None-Match`, so a marker is only ever created and never overwritten. The claim index is exempt.
  - A `ListBucket` or `ListBucketVersions` request by a principal other than `admin_principals` whose prefix is absent or falls outside `tenants/`, `platform/`, and the prefixes that name exactly one claim digest and end in `/`, such as `claims/slack-channel/<digest>/`. A caller therefore learns who claims a value only when it already knows the value, and an admin can list every claim.
  - When `enforce_claims_protocol` is true, a bundle write under `tenants/` without the object tag `claims-protocol=1`, which a publish that runs the claim protocol sets on every bundle file. The tenant upload roles are exempt. Turn it on after the claims backfill.
  - A read by an `exception_reviewers` principal of any object other than `tenants/<tenant>/image_exceptions.yaml` and the `platform/` keys.
  - Any write that names an encryption other than SSE-KMS, or, outside `tenants/`, a KMS key other than the bucket key.
  - A write under the tenant registry, the records `platform/tenants/<tenant>.json` and the uniqueness markers under `platform/tenant-claims/`, by a principal other than `admin_principals`, the platform administrators who run the tenant lifecycle commands.
  - A `DeleteObject` or `DeleteObjectVersion` of a registry record or marker by any principal, the administrators included, so a removed tenant's record stays as its tombstone and its markers keep its unique values reserved. Bucket versioning keeps each record's history.
  - A read of a registry record or marker by a principal tagged `tenant`, which every tenant role carries.
  - A write or delete of the administrator registry `platform/administrators.json` by a principal other than `administrator_registry_writers`, so the management plane, which reads the registry to learn who its administrators are, cannot change it. With no writer listed, no principal writes it.

The tenant read deny is a fixed statement that resolves the tenant from the caller's principal tag, `${aws:PrincipalTag/tenant-config-reader}` in its `NotResource`, and the claim and upload statements are fixed, so the policy names no tenant and stays far below the 20 KB limit of a bucket policy. A principal without the tag matches no entry and is denied every tenant prefix. The `tenant_principal_tag_keys` output names the key. A tenant's worker role carries the reader tag with the tenant name as its value, and a principal that reads every tenant, such as repository intelligence or the inbound webhook, is listed in `shared_readers` instead. The denies also cover keys outside `tenants/`, `claims/`, and `platform/`, where the bucket admits no object.

The tag decides which tenant a principal reaches, so grant `iam:TagRole` and `iam:UntagRole` on the key to administrators only, and let no role that reads the bucket accept it as a session tag. EKS Pod Identity sets only its own `kubernetes-*` and `eks-*` session tags.

The shared readers, reviewers, admins, and upload roles appear only in policy conditions, so the bucket can be created before the roles. The management plane creates each tenant's upload role at onboarding, trusting the principals onboarding names, and `inv tenant-config-upload` assumes it to upload.

## FIPS 140 and FedRAMP

S3 encrypts with AWS-LC, and the data keys are protected by the AWS KMS HSM, as the [rebar-ticket-store](../rebar-ticket-store/README.md#fips-140-and-fedramp) README describes. The module supports CM-3 and CM-5, because every change to a bundle is a new object version the management plane writes after it validates the tenant's upload, and AU-2 and AU-12 when the bucket is passed to the `cloudtrail` module's `data_event_bucket_arns`. It also supports SC-28, SC-8, and AC-3 through the tenant prefix denies.

## Tests

`tests/tenant_config_store.tftest.hcl` plans the module against a mocked provider and asserts on the bucket settings, the tag-based tenant denies, the claim statements, the claims protocol tag and object, the registry write, delete, and read denies, the upload writer, reader, tag, and key denies, the upload lifecycle rule, the upload events and queue, and the upload processing policy. Run it with `inv terraform-test`.

## Teardown

The bucket is versioned and cannot be deleted while it holds any object version. A principal in `admin_principals` empties it, every version and delete marker included, before `terraform destroy`. The bucket policy denies every delete under `platform/tenants/` and `platform/tenant-claims/`, so the administrator deletes the bucket policy with `aws s3api delete-bucket-policy` before emptying a bucket that holds registry records.

## Usage

```hcl
module "tenant_config_store" {
  source = "../tenant-config-store"

  create_tenant_config_store     = true
  name_prefix                    = "agentic-platform"
  access_log_bucket              = "agentic-platform-access-logs-111111111111"
  admin_principals               = ["arn:aws:iam::111111111111:role/platform-admin"]
  administrator_registry_writers = ["arn:aws:iam::111111111111:role/platform-admin"]
  shared_readers                 = ["arn:aws:iam::111111111111:role/agentic-platform-repo-intelligence-task"]
}
```
