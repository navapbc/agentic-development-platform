mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws", dns_suffix = "amazonaws.com" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
}

override_resource {
  target          = aws_s3_bucket.this
  override_during = plan
  values = {
    id  = "agentic-platform-sandbox-transfer-abc"
    arn = "arn:aws:s3:::agentic-platform-sandbox-transfer-abc"
  }
}

variables {
  create_bucket     = true
  name_prefix       = "agentic-platform"
  kms_key_arn       = "arn:aws:kms:us-east-1:111111111111:key/platform"
  tenant_tag_key    = "agentic-platform/tenant"
  access_log_bucket = "agentic-platform-access-logs"
}

run "a_worker_signs_only_under_its_own_tenant_prefix" {
  command = plan

  assert {
    condition     = data.aws_iam_policy_document.worker[0].statement[0].resources == toset(["arn:aws:s3:::agentic-platform-sandbox-transfer-abc/tenants/$${aws:PrincipalTag/agentic-platform/tenant}/*"])
    error_message = "The worker policy must confine each tenant to tenants/<its tag>/."
  }

}

# A worker encrypts each job object with its own tenant's key, a key whose tenant tag equals the
# worker's tenant tag, and never with the bucket's default key. An S3 Bucket Key sets the
# encryption context to the bucket ARN, so the context admits it beside the tenant's object ARNs.
run "a_worker_encrypts_only_with_its_own_tenant_key" {
  command = plan

  assert {
    condition = (
      data.aws_iam_policy_document.worker[0].statement[1].sid == "EncryptWithTheOwnTenantKey" &&
      data.aws_iam_policy_document.worker[0].statement[1].resources == toset(["arn:aws:kms:us-east-1:111111111111:key/*"]) &&
      !contains(data.aws_iam_policy_document.worker[0].statement[1].resources, "arn:aws:kms:us-east-1:111111111111:key/platform")
    )
    error_message = "The worker may use a key other than a tenant key."
  }

  assert {
    condition = (
      length(data.aws_iam_policy_document.worker[0].statement[1].condition) == 3 &&
      one([for c in data.aws_iam_policy_document.worker[0].statement[1].condition : c if c.variable == "aws:ResourceTag/tenant" && c.test == "StringEquals"]).values == tolist(["$${aws:PrincipalTag/agentic-platform/tenant}"]) &&
      one([for c in data.aws_iam_policy_document.worker[0].statement[1].condition : c if c.variable == "kms:ViaService" && c.test == "StringEquals"]).values == tolist(["s3.us-east-1.amazonaws.com"]) &&
      one([for c in data.aws_iam_policy_document.worker[0].statement[1].condition : c if c.variable == "kms:EncryptionContext:aws:s3:arn" && c.test == "StringLike"]).values == tolist([
        "arn:aws:s3:::agentic-platform-sandbox-transfer-abc",
        "arn:aws:s3:::agentic-platform-sandbox-transfer-abc/tenants/$${aws:PrincipalTag/agentic-platform/tenant}/*",
      ])
    )
    error_message = "The worker may use a key of another tenant, outside S3, or through another bucket or tenant prefix."
  }
}

run "job_objects_expire_the_next_day" {
  command = plan

  assert {
    condition     = aws_s3_bucket_lifecycle_configuration.this[0].rule[0].expiration[0].days == 1
    error_message = "A job object a stopped worker left must expire within a day."
  }

  assert {
    condition     = contains(one(data.aws_iam_policy_document.bucket[0].statement[0].condition).values, "false")
    error_message = "The bucket must refuse every request without TLS."
  }
}

run "a_disabled_store_creates_nothing" {
  command = plan

  variables {
    create_bucket = false
  }

  assert {
    condition     = length(aws_s3_bucket.this) == 0 && length(aws_iam_policy.worker) == 0
    error_message = "A disabled store must create no bucket and no policy."
  }
}
