# rebar-ticket-store

Reusable module that provisions the platform ticket bucket, the one bucket every tenant's rebar ticket store syncs to. rebar keeps its tickets in a git repository and pushes it through the awslabs `git-remote-s3` helper, which stores each ref as git bundles under a key prefix. Each tenant's store lives in its own folder, `tenants/<tenant>/`, at the prefix `tenants/<tenant>/tickets`. The module defines no tenant. The tenant-admin management plane creates each tenant's reader and writer roles at onboarding, and the bucket and key admit them by the role name pattern and the tags the management plane sets. Nothing is created unless `create_rebar_ticket_store = true`.

## What it provisions

- A bucket named `bucket_name`, or `<name_prefix>-tickets-<account ID>` when `bucket_name` is empty. The bucket has bucket-owner-enforced ownership, a public-access block, versioning, server access logging to `access_log_bucket`, and `prevent_destroy`, so a plan that would destroy or replace it fails.
- A customer managed key, `alias/<name_prefix>-tickets`, with yearly automatic rotation, which is the bucket's default SSE-KMS key. S3 Bucket Keys stay off, because the isolation depends on S3 passing each object's ARN as the encryption context.
- A lifecycle rule that expires replaced bundle versions after `noncurrent_version_retention_days`, 90 by default, and abandoned multipart uploads after 7 days.

## Who reaches a tenant's folder

A tenant's ticket store roles are the roles the management plane creates for it, `<tenant_role_name_prefix>-tenant-<tenant>-tickets-reader` and `-tickets-writer`, which only the tenant's worker role assumes, and its ticket sync CI role `<tenant_role_name_prefix>-tenant-<tenant>-ci-tickets`, which a CI binding of the tenant's bundle creates. Each carries the tenant permissions boundary, the `tenant` tag naming its tenant, and the `tenant-role` tag `ticket-store`. The boundary denies a tenant role any change to those tags.

The key policy grants the key administrators every administrative action and no `kms:Decrypt`, `kms:GenerateDataKey`, or `kms:CreateGrant`. It grants `kms:Decrypt` to the ticket store roles and `kms:GenerateDataKey` to the writer and the ticket sync CI role, each only in this account, only through S3 with `kms:ViaService`, only to a role whose `tenant-role` tag is `ticket-store`, and only for an object whose encryption context `kms:EncryptionContext:aws:s3:arn` lies under `tenants/${aws:PrincipalTag/tenant}/`. A tenant role therefore decrypts and writes only objects in its own folder, even where S3 would allow the request. The roles' identity policies, which the management plane renders from `services/tenant_admin/policies/identity/ticket-store-*.json`, limit their S3 actions and listings to the same folder.

The bucket policy denies the following.

- Any request without TLS, and any request below TLS 1.2.
- Any object read or restore by a principal other than the ticket store roles and ticket sync CI roles, so administrators and the management plane read no object.
- Any object write by a principal other than the writer roles and ticket sync CI roles.
- Any delete by a reader role.
- Any listing by a tenant role outside `tenants/${aws:PrincipalTag/tenant}/`, HeadBucket among them. Listings by other principals stay with IAM, because HeadBucket is authorized as `s3:ListBucket` and the AWS provider treats a denied HeadBucket as a deleted bucket and plans a new one.
- Any upload that names an encryption other than SSE-KMS, or a KMS key other than the ticket key. The helper sends no encryption header, so the bucket default applies.

Administrators and the management plane list the bucket and delete a tenant's folder with their own IAM permissions. A purge of a tenant deletes every object version under its folder.

## Remote URLs

`git-remote-s3` takes the AWS profile from the remote URL, `s3://<profile>@<bucket>/<prefix>`. A tenant's store fetches with the reader profile and pushes with the writer profile.

```
git -C <store> remote add origin s3://rebar-tickets-reader@<bucket>/tenants/<tenant>/tickets
git -C <store> remote set-url --push origin s3://rebar-tickets-writer@<bucket>/tenants/<tenant>/tickets
```

The management plane writes the bucket, the prefix, the profile names, and the role ARNs into the tenant's `tickets.yaml` when its bundle activates. `inv rebar-store-remote` sets both URLs from that file, and the activity worker refuses to start when the remote does not match it. The deploy renders the profiles in the tenant's `rebar-store-aws-config` with `credential_source = EcsContainer` and the role ARNs from the tenant's registry record.

When a push finds two bundles for one ref, rebar merges them and replaces the bundles ([navapbc/rebar#145](https://github.com/navapbc/rebar/issues/145)). That repair resolves the remote through its fetch URL, so it runs as the reader, the bucket denies it, and the push stays pending. The helper's per-ref lock prevents the condition, so it follows only an interrupted push. To repair it, set the fetch URL to the writer URL with `git -C <store> remote set-url origin s3://rebar-tickets-writer@<bucket>/tenants/<tenant>/tickets`, push once, and restore the reader URL with `inv rebar-store-remote`.

## FIPS 140 and FedRAMP

S3 encrypts with AWS-LC, which AWS lists among its FIPS-validated modules for every server-side encryption mode, and the data keys are protected by the AWS KMS HSM, which holds a FIPS 140-3 validation. The bucket policy enforces TLS 1.2 or later. FIPS-validated TLS needs the client to use the `s3-fips` endpoint, which botocore and the helper select when `AWS_USE_FIPS_ENDPOINT=true`. No bucket policy condition can require the FIPS endpoint, so a deployment sets the variable on every task that syncs a store.

The module supports SC-13, SC-28, SC-8, SC-7, AC-6, and CP-9 through versioning. For AU-2 and AU-12, pass `bucket_arn` to the `cloudtrail` module's `data_event_bucket_arns`, which records every object read and write on the bucket, denied requests included, as a CloudTrail data event within minutes. The server access logs are best-effort and can arrive hours later, so they are not the audit record. The `private-bedrock` root wires both.

## Tests

`tests/rebar_ticket_store.tftest.hcl` plans the module against a mocked provider and asserts on the rendered bucket encryption, key policy, and bucket policy, including the grants the key administrators must not hold. `terraform test` cannot assert `prevent_destroy`, because a plan that destroys the bucket fails with an error that `expect_failures` does not match, and the test teardown would fail as well. Check the guard against a deployment with `terraform plan -destroy`, which reports `Instance cannot be destroyed` for the bucket. Run the tests with `inv terraform-test`, which CI also runs.

## Recovery and backup

Versioning keeps every replaced or deleted bundle for `noncurrent_version_retention_days`, so a bad push or a deleted ref is restorable within that window. A tenant's purge deletes every version under its folder. Versioning does not survive the deletion of the bucket. `prevent_destroy` keeps the bucket from being deleted through Terraform, so the module creates no second copy through replication or AWS Backup.

## Teardown

`prevent_destroy` refuses any plan that destroys the bucket, including `terraform destroy` of the module or a change that replaces it. `inv aws-destroy` keeps the store whole with its bucket and key unless `--delete-stores` is given. `inv aws-destroy --delete-stores` destroys the rest of the store first, then empties and deletes the bucket and removes it from state. Its principal therefore needs IAM permission for `s3:ListBucketVersions`, `s3:DeleteObjectVersion`, and `s3:DeleteBucket` on the bucket. A bucket it cannot delete stays in state, and a rerun with the same flags finishes it.

## Usage

```hcl
module "ticket_store" {
  source = "../rebar-ticket-store"

  create_rebar_ticket_store = true
  name_prefix               = "agentic-platform"
  tenant_role_name_prefix   = "agentic-platform-eks"
  access_log_bucket         = "agentic-platform-access-logs-123456789012"
  tags                      = var.tags
}
```
