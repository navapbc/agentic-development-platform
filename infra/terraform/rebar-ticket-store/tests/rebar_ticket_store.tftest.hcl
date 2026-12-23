mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
}

override_resource {
  target          = aws_kms_key.this
  override_during = plan
  values          = { arn = "arn:aws:kms:us-east-1:111111111111:key/tickets" }
}

variables {
  name_prefix             = "agentic-platform"
  tenant_role_name_prefix = "agentic-platform-eks"
  access_log_bucket       = "agentic-platform-access-logs-111111111111"
}

run "disabled_module_creates_nothing" {
  command = plan

  assert {
    condition     = length(aws_s3_bucket.this) == 0 && length(aws_kms_key.this) == 0 && length(aws_s3_bucket_policy.this) == 0
    error_message = "The disabled module planned resources."
  }
}

run "the_bucket_encrypts_each_object_under_its_own_context_with_the_ticket_key" {
  command = plan

  variables {
    create_rebar_ticket_store = true
  }

  assert {
    condition     = aws_s3_bucket.this[0].bucket == "agentic-platform-tickets-111111111111"
    error_message = "The default bucket name is not <name_prefix>-tickets-<account ID>."
  }

  assert {
    condition = (
      one(aws_s3_bucket_server_side_encryption_configuration.this[0].rule).bucket_key_enabled == false &&
      one(one(aws_s3_bucket_server_side_encryption_configuration.this[0].rule).apply_server_side_encryption_by_default).sse_algorithm == "aws:kms" &&
      one(one(aws_s3_bucket_server_side_encryption_configuration.this[0].rule).apply_server_side_encryption_by_default).kms_master_key_id == "arn:aws:kms:us-east-1:111111111111:key/tickets"
    )
    error_message = "The bucket does not encrypt with the ticket key with Bucket Keys off, which the key policy's per-object encryption context needs."
  }

  assert {
    condition     = output.tenant_prefix == "tenants/"
    error_message = "Tenant folders do not lie under tenants/."
  }
}

run "only_a_tenant_ticket_role_uses_the_key_and_only_for_its_own_folder" {
  command = plan

  variables {
    create_rebar_ticket_store = true
  }

  assert {
    condition = alltrue([
      for s in jsondecode(local.key_policy).Statement :
      length(setintersection(toset(flatten([s.Action])), toset(["kms:*", "kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:GenerateDataKey*", "kms:ReEncrypt*", "kms:CreateGrant"]))) == 0
      if s.Sid == "AdministerTheKey"
    ])
    error_message = "The key administrators may encrypt, decrypt, or grant use of the key."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(local.key_policy).Statement : (
        s.Condition.StringEquals["kms:ViaService"] == "s3.us-east-1.amazonaws.com" &&
        s.Condition.StringEquals["kms:CallerAccount"] == "111111111111" &&
        s.Condition.StringEquals["aws:PrincipalTag/tenant-role"] == "ticket-store" &&
        s.Condition.StringLike["kms:EncryptionContext:aws:s3:arn"] == "arn:aws:s3:::agentic-platform-tickets-111111111111/tenants/$${aws:PrincipalTag/tenant}/*"
      ) if s.Sid != "AdministerTheKey"
    ])
    error_message = "A key use is not limited to S3, to the tenant ticket roles, and to objects under the caller's own tenant folder."
  }

  assert {
    condition = (
      one([for s in jsondecode(local.key_policy).Statement : s.Action if s.Sid == "DecryptTheOwnTenantFolder"]) == "kms:Decrypt" &&
      one([for s in jsondecode(local.key_policy).Statement : s.Condition.ArnLike["aws:PrincipalArn"] if s.Sid == "DecryptTheOwnTenantFolder"]) == [
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-tickets-reader",
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-tickets-writer",
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-ci-tickets",
      ] &&
      one([for s in jsondecode(local.key_policy).Statement : s.Action if s.Sid == "EncryptTheOwnTenantFolder"]) == "kms:GenerateDataKey" &&
      one([for s in jsondecode(local.key_policy).Statement : s.Condition.ArnLike["aws:PrincipalArn"] if s.Sid == "EncryptTheOwnTenantFolder"]) == [
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-tickets-writer",
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-ci-tickets",
      ]
    )
    error_message = "A role other than a tenant's ticket readers decrypts, or other than its writers encrypts."
  }

  assert {
    condition     = aws_kms_key.this[0].policy == local.key_policy
    error_message = "The key does not carry the rendered key policy."
  }
}

run "the_bucket_policy_keeps_objects_to_the_ticket_roles" {
  command = plan

  variables {
    create_rebar_ticket_store = true
  }

  assert {
    condition     = alltrue([for s in jsondecode(local.bucket_policy).Statement : s.Effect == "Deny"])
    error_message = "The bucket policy grants access instead of only denying it."
  }

  assert {
    condition = (
      one([for s in jsondecode(local.bucket_policy).Statement : s.Condition.ArnNotLike["aws:PrincipalArn"] if s.Sid == "DenyObjectReadsOutsideTheTicketRoles"]) == [
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-tickets-reader",
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-tickets-writer",
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-ci-tickets",
      ] &&
      contains(one([for s in jsondecode(local.bucket_policy).Statement : s.Action if s.Sid == "DenyObjectReadsOutsideTheTicketRoles"]), "s3:GetObject*") &&
      one([for s in jsondecode(local.bucket_policy).Statement : s.Condition.ArnNotLike["aws:PrincipalArn"] if s.Sid == "DenyObjectWritesOutsideTheTicketWriters"]) == [
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-tickets-writer",
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-ci-tickets",
      ] &&
      one([for s in jsondecode(local.bucket_policy).Statement : s.Condition.ArnLike["aws:PrincipalArn"] if s.Sid == "DenyDeletesByTheReaders"]) == "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-tickets-reader"
    )
    error_message = "A principal other than the ticket roles reads an object, other than the writers writes one, or a reader deletes one."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(local.bucket_policy).Statement :
      !contains(flatten([s.Action]), "s3:DeleteObject*") || s.Sid == "DenyDeletesByTheReaders" || s.Sid == "DenyNonTls" || s.Sid == "DenyTlsBelow12"
    ])
    error_message = "The bucket policy denies deletes to a principal other than the readers, so administrators and the management plane cannot delete a tenant folder."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(local.bucket_policy).Statement :
      s.Condition.ArnLike["aws:PrincipalArn"] == "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*" &&
      s.Condition.StringNotLike["s3:prefix"] == "tenants/$${aws:PrincipalTag/tenant}/*"
      if contains(flatten([s.Action]), "s3:ListBucket") && s.Sid != "DenyNonTls" && s.Sid != "DenyTlsBelow12"
    ])
    error_message = "A listing deny reaches a principal other than the tenant roles, which makes the provider drop the bucket from state, or does not keep a tenant role's listing to its own folder."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(local.bucket_policy).Statement :
      try(s.Condition.Null, null) != null
      if can(s.Condition.StringNotEquals)
    ])
    error_message = "An encryption deny lacks its Null check, so it denies uploads without an encryption header."
  }

  assert {
    condition     = one([for s in jsondecode(local.bucket_policy).Statement : s.Condition.StringNotEquals["s3:x-amz-server-side-encryption-aws-kms-key-id"] if s.Sid == "DenyAnotherKmsKey"]) == "arn:aws:kms:us-east-1:111111111111:key/tickets"
    error_message = "An upload may name a key other than the ticket key."
  }

  assert {
    condition     = aws_s3_bucket_policy.this[0].policy == local.bucket_policy
    error_message = "The bucket policy resource does not carry the rendered policy."
  }
}

run "a_named_bucket_keeps_its_name" {
  command = plan

  variables {
    create_rebar_ticket_store = true
    bucket_name               = "agentic-platform-tickets-kept"
  }

  assert {
    condition     = aws_s3_bucket.this[0].bucket == "agentic-platform-tickets-kept"
    error_message = "bucket_name does not name the bucket."
  }
}
