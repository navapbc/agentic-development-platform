mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }
}

override_resource {
  target          = aws_s3_bucket.evidence
  override_during = plan
  values          = { id = "agentic-platform-evidence-abc", arn = "arn:aws:s3:::agentic-platform-evidence-abc" }
}

variables {
  create_evidence_store = true
  name_prefix           = "agentic-platform"
  retention_days        = 2555
  kms_key_arn           = "arn:aws:kms:us-east-1:111111111111:key/evidence"
  access_log_bucket     = "agentic-platform-access-logs"
  writer_principal_list = [
    "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-adp",
    "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-adp-review",
  ]
}

run "the_bucket_locks_every_object_in_compliance_mode" {
  command = plan

  assert {
    condition = (
      aws_s3_bucket.evidence[0].object_lock_enabled &&
      aws_s3_bucket_versioning.evidence[0].versioning_configuration[0].status == "Enabled" &&
      aws_s3_bucket_object_lock_configuration.evidence[0].rule[0].default_retention[0].mode == "COMPLIANCE" &&
      aws_s3_bucket_object_lock_configuration.evidence[0].rule[0].default_retention[0].days == 2555
    )
    error_message = "The evidence bucket does not lock every object in compliance mode for the retention days."
  }

  assert {
    condition = (
      one(one(aws_s3_bucket_server_side_encryption_configuration.evidence[0].rule).apply_server_side_encryption_by_default).sse_algorithm == "aws:kms" &&
      one(one(aws_s3_bucket_server_side_encryption_configuration.evidence[0].rule).apply_server_side_encryption_by_default).kms_master_key_id == var.kms_key_arn &&
      aws_s3_bucket_public_access_block.evidence[0].restrict_public_buckets &&
      aws_s3_bucket_logging.evidence[0].target_bucket == "agentic-platform-access-logs"
    )
    error_message = "The evidence bucket is not encrypted with the key, private, and logged."
  }
}

run "only_the_listed_writers_and_the_account_root_may_write" {
  command = plan

  assert {
    condition = (
      one([for s in data.aws_iam_policy_document.evidence[0].statement : s if s.sid == "RestrictWritesToAllowlist"]).effect == "Deny" &&
      one([for s in data.aws_iam_policy_document.evidence[0].statement : s if s.sid == "RestrictWritesToAllowlist"]).actions == toset(["s3:PutObject"]) &&
      toset(one(one([for s in data.aws_iam_policy_document.evidence[0].statement : s if s.sid == "RestrictWritesToAllowlist"]).condition).values) == toset(concat(
        ["arn:aws:iam::111111111111:root"],
        var.writer_principal_list,
      )) &&
      one(one([for s in data.aws_iam_policy_document.evidence[0].statement : s if s.sid == "RestrictWritesToAllowlist"]).condition).test == "ArnNotLike"
    )
    error_message = "The bucket policy lets a principal outside the writers and the account root write."
  }
}

run "a_disabled_store_creates_nothing" {
  command = plan

  variables {
    create_evidence_store = false
  }

  assert {
    condition     = length(aws_s3_bucket.evidence) == 0 && output.bucket_arn == null
    error_message = "A disabled evidence store creates a bucket."
  }
}
