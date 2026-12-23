# sandbox-transfer-store

Reusable module that provisions the S3 bucket sandbox jobs move through. A tenant worker uploads each gate, checks, scanner, and image verification job to `tenants/<tenant>/<namespace>/<pod>/job.tar`, claims a builder pod with presigned URLs for that archive and for `result.tar`, and deletes both objects when the job ends. The pod holds no AWS identity, so it reaches only the two objects its URLs name. MinIO's `sandbox-transfer` bucket plays this role locally. Nothing is created unless `create_bucket = true`.

## What it provisions

- An S3 bucket without versioning and with a lifecycle rule that expires every object, and aborts incomplete multipart uploads, after one day. A job archive holds the run's checkout and registry credentials, so no copy outlives the job by more than a day even when a worker stops before it deletes one.
- Default server-side encryption, SSE-S3 AES256 or SSE-KMS when `kms_key_arn` is set, with a bucket key to reduce KMS cost, for an object whose writer names no key. A tenant worker writes each job object with its own tenant's key and signs each result URL with that key's encryption headers, which the pod's upload sends, so no tenant uses `kms_key_arn`.
- Bucket-owner-enforced object ownership and a public access block that denies all public access.
- A bucket policy that denies non-TLS access.
- S3 server access logging to the required `access_log_bucket`.
- `worker_policy_arn`, a policy for the tenant worker roles. It allows object reads, writes, and deletes only under `tenants/<value>/`, where the value is the role's `tenant_tag_key` principal tag, and KMS use only of a key whose `tenant_key_tag_key` tag equals that value, only through S3, and only with an encryption context of the bucket or an object under `tenants/<value>/`. An S3 Bucket Key sets the context to the bucket ARN, so the context admits it beside the object ARNs. A presigned URL acts with its signer's permissions, so the policy bounds what each tenant's pods can read and write.

## Worker settings

Set `SANDBOX_TRANSFER_BUCKET` to `bucket_id` and `SANDBOX_TRANSFER_REGION` to the region, and leave the endpoint and access keys unset so the worker signs with its Pod Identity role. `TENANT_KMS_KEY_ARN` names the tenant's own key, which the worker encrypts its objects with and passes to the pod as `RESULT_KMS_KEY_ID`.

## Usage

```hcl
module "sandbox_transfer_store" {
  source = "../sandbox-transfer-store"

  create_bucket     = true
  name_prefix       = "agentic-platform"
  kms_key_arn       = var.kms_key_arn
  tenant_tag_key    = module.tenant_config_store.tenant_principal_tag_keys.reader
  access_log_bucket = var.access_log_bucket
  tags              = var.tags
}
```
