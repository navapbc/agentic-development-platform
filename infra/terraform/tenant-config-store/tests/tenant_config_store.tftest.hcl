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
  target          = aws_s3_bucket.this
  override_during = plan
  values = {
    id  = "agentic-platform-tenant-config-abc"
    arn = "arn:aws:s3:::agentic-platform-tenant-config-abc"
  }
}

override_resource {
  target          = aws_kms_key.this
  override_during = plan
  values          = { arn = "arn:aws:kms:us-east-1:111111111111:key/config" }
}

override_resource {
  target          = aws_sqs_queue.uploads
  override_during = plan
  values = {
    arn = "arn:aws:sqs:us-east-1:111111111111:agentic-platform-tenant-uploads"
    url = "https://sqs.us-east-1.amazonaws.com/111111111111/agentic-platform-tenant-uploads"
  }
}

variables {
  name_prefix       = "agentic-platform"
  access_log_bucket = "agentic-platform-access-logs-111111111111"
  admin_principals  = ["arn:aws:iam::111111111111:user/platform-admin"]
  shared_readers = [
    "arn:aws:iam::111111111111:role/agentic-platform-repo-intelligence-task",
    "arn:aws:iam::111111111111:role/agentic-platform-eks-inbound-webhook",
  ]
}

run "disabled_module_creates_nothing" {
  command = plan

  variables {
    create_tenant_config_store = false
  }

  assert {
    condition     = length(aws_s3_bucket.this) == 0 && length(aws_kms_key.this) == 0
    error_message = "The disabled module planned resources."
  }
}

run "the_bucket_is_versioned_encrypted_private_and_logged" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      aws_s3_bucket_versioning.this[0].versioning_configuration[0].status == "Enabled" &&
      one(aws_s3_bucket_server_side_encryption_configuration.this[0].rule).apply_server_side_encryption_by_default[0].sse_algorithm == "aws:kms" &&
      aws_s3_bucket_public_access_block.this[0].restrict_public_buckets &&
      aws_s3_bucket_logging.this[0].target_bucket == "agentic-platform-access-logs-111111111111" &&
      aws_kms_key.this[0].enable_key_rotation
    )
    error_message = "The bucket is not versioned, KMS-encrypted, private, and logged."
  }
}

run "each_tenant_prefix_admits_only_principals_tagged_with_the_tenant" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantWritesOutsideTheUploads"]).NotResource == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*/uploads/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/*",
      ] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantWritesOutsideTheUploads"]).Condition.ArnNotLike["aws:PrincipalArn"] == ["arn:aws:iam::111111111111:user/platform-admin"] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantWritesOutsideTheUploads"]).Action == ["s3:PutObject*", "s3:DeleteObject*", "s3:RestoreObject", "s3:AbortMultipartUpload"]
    )
    error_message = "A principal other than the admins may write a tenant's active bundle or claims."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantReadsOutsideThePrincipalTenant"]).NotResource == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/$${aws:PrincipalTag/tenant-config-reader}/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/*",
      ] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantReadsOutsideThePrincipalTenant"]).Condition.ArnNotLike["aws:PrincipalArn"] == [
        "arn:aws:iam::111111111111:role/agentic-platform-repo-intelligence-task",
        "arn:aws:iam::111111111111:role/agentic-platform-eks-inbound-webhook",
        "arn:aws:iam::111111111111:user/platform-admin",
      ]
    )
    error_message = "A tenant prefix admits a reader other than a principal tagged with the tenant, the shared readers, and the admins."
  }

  assert {
    condition     = output.tenant_principal_tag_keys == { reader = "tenant-config-reader" }
    error_message = "The module does not report the principal tag keys its bucket policy matches."
  }

  assert {
    condition = one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyObjectsOutsideTheTenantClaimAndPlatformKeys"]).NotResource == [
      "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/slack-channel/*/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/slack-own-channel/*/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/slack-app/*/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/jira-project/*/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/registry-username/*/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/github-repository/*/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenants/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenant-claims/*",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/_owners/*.json",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/image_exceptions.yaml",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/image_policy.yaml",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/claims-protocol.json",
      "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/administrators.json",
    ]
    error_message = "The bucket admits an object outside tenants/, the claim keys of each kind, the claim indexes, and the four platform keys."
  }
}

run "without_admins_or_shared_readers_the_tenant_denies_carry_no_empty_condition" {
  command = plan

  variables {
    create_tenant_config_store = true
    admin_principals           = []
    shared_readers             = []
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : !contains(keys(s), "Condition") if contains(["DenyTenantWritesOutsideTheUploads", "DenyTenantReadsOutsideThePrincipalTenant", "DenyRegistryWritesOutsideThePlatformAdministrator", "DenyUploadReadsOutsideThePlatformAdministrator"], s.Sid)
    ])
    error_message = "A tenant deny carries a condition with no principal, which IAM refuses."
  }

  assert {
    condition     = keys(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimListsBeyondOneDigest"]).Condition) == ["StringNotLike"]
    error_message = "The claim list deny carries a principal condition with no admin, which IAM refuses."
  }
}

run "the_key_names_no_tenant_principal" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      [for s in jsondecode(aws_kms_key.this[0].policy).Statement : s.Principal] == [
        { AWS = "arn:aws:iam::111111111111:root" },
        { Service = "events.amazonaws.com" },
      ] &&
      one([for s in jsondecode(aws_kms_key.this[0].policy).Statement : s if s.Sid == "EncryptUploadEventsForTheUploadsQueue"]).Condition == {
        ArnEquals = { "aws:SourceArn" = "arn:aws:events:us-east-1:111111111111:rule/agentic-platform-tenant-uploads" }
      }
    )
    error_message = "The key policy names a principal beyond the account and the upload rule."
  }
}

run "the_platform_exceptions_file_starts_empty_and_only_its_key_is_readable" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      aws_s3_object.platform_exceptions[0].key == "platform/image_exceptions.yaml" &&
      aws_s3_object.platform_exceptions[0].content == "config_version: 1\nexceptions: []\n" &&
      aws_s3_object.platform_exceptions[0].kms_key_id == "arn:aws:kms:us-east-1:111111111111:key/config"
    )
    error_message = "The platform exceptions file does not start as an empty, KMS-encrypted list."
  }

  assert {
    condition     = length(aws_s3_object.platform_image_policy) == 0
    error_message = "The image policy object exists without publish_image_policy."
  }

  assert {
    condition = (
      jsondecode(aws_iam_policy.platform_exceptions_read[0].policy).Statement[0].Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/image_exceptions.yaml" &&
      jsondecode(aws_iam_policy.platform_exceptions_read[0].policy).Statement[0].Action == ["s3:GetObject", "s3:GetObjectVersion"] &&
      jsondecode(aws_iam_policy.platform_exceptions_read[0].policy).Statement[1].Condition.StringEquals["kms:ViaService"] == "s3.us-east-1.amazonaws.com"
    )
    error_message = "The broker read policy reaches beyond the platform exceptions file."
  }

  assert {
    condition     = length([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyExceptionReviewersOtherObjects"]) == 0
    error_message = "The bucket policy names exception reviewers when none is configured."
  }
}

run "an_exception_reviewer_reads_only_the_exceptions_files_and_the_platform_keys" {
  command = plan

  variables {
    create_tenant_config_store = true
    exception_reviewers        = ["arn:aws:iam::111111111111:role/agentic-platform-github-image-publisher"]
    publish_image_policy       = true
    image_policy               = "config_version: 1\n"
  }

  assert {
    condition = (
      contains(
        one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantReadsOutsideThePrincipalTenant"]).Condition.ArnNotLike["aws:PrincipalArn"],
        "arn:aws:iam::111111111111:role/agentic-platform-github-image-publisher",
      ) &&
      !contains(
        one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantWritesOutsideTheUploads"]).Condition.ArnNotLike["aws:PrincipalArn"],
        "arn:aws:iam::111111111111:role/agentic-platform-github-image-publisher",
      )
    )
    error_message = "The exception reviewer cannot read the tenant prefixes, or may write them."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyExceptionReviewersOtherObjects"]).NotResource == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*/image_exceptions.yaml",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/*",
      ] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyExceptionReviewersOtherObjects"]).Condition.ArnLike["aws:PrincipalArn"] == ["arn:aws:iam::111111111111:role/agentic-platform-github-image-publisher"]
    )
    error_message = "The exception reviewer may read a tenant object other than its exceptions file."
  }

  assert {
    condition     = aws_s3_object.platform_image_policy[0].key == "platform/image_policy.yaml" && aws_s3_object.platform_image_policy[0].content == "config_version: 1\n"
    error_message = "The image policy object does not hold image_policy."
  }
}

run "claim_markers_need_if_none_match_and_four_segments" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimMarkerCreatesWithoutIfNoneMatch"]).Action == "s3:PutObject" &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimMarkerCreatesWithoutIfNoneMatch"]).Resource == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/slack-channel/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/slack-own-channel/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/slack-app/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/jira-project/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/registry-username/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/github-repository/*",
      ] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimMarkerCreatesWithoutIfNoneMatch"]).Condition == { Null = { "s3:if-none-match" = "true" } }
    )
    error_message = "A claim marker may be written without If-None-Match, or the claim index requires it."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimKeysWithExtraSegments"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/*/*/*/*" &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimKeysWithExtraSegments"]).Action == ["s3:PutObject*"] &&
      !contains(keys(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimKeysWithExtraSegments"])), "Condition")
    )
    error_message = "The bucket admits a claim key with five or more segments."
  }
}

run "a_claim_list_names_one_digest_unless_an_admin_lists" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimListsBeyondOneDigest"]).Action == ["s3:ListBucket", "s3:ListBucketVersions"] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimListsBeyondOneDigest"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc" &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimListsBeyondOneDigest"]).Condition.StringNotLike["s3:prefix"] == [
        "claims/slack-channel/*/",
        "claims/slack-own-channel/*/",
        "claims/slack-app/*/",
        "claims/jira-project/*/",
        "claims/registry-username/*/",
        "claims/github-repository/*/",
        "tenants/*",
        "platform/*",
      ]
    )
    error_message = "A list without a prefix, or with a claims prefix that does not name one digest and end in a slash, is admitted."
  }

  assert {
    condition     = one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyClaimListsBeyondOneDigest"]).Condition.ArnNotLike["aws:PrincipalArn"] == ["arn:aws:iam::111111111111:user/platform-admin"]
    error_message = "An admin cannot list every key under claims/."
  }
}

run "without_the_claims_protocol_a_bundle_upload_needs_no_tag" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition     = length([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyBundleUploadsWithoutTheClaimsProtocolTag"]) == 0
    error_message = "The bucket policy requires the claims protocol tag while enforce_claims_protocol is off."
  }
}

run "the_claims_protocol_denies_an_untagged_bundle_upload" {
  command = plan

  variables {
    create_tenant_config_store = true
    enforce_claims_protocol    = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyBundleUploadsWithoutTheClaimsProtocolTag"]).Action == "s3:PutObject" &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyBundleUploadsWithoutTheClaimsProtocolTag"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*" &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyBundleUploadsWithoutTheClaimsProtocolTag"]).Condition == {
        StringNotEquals = { "s3:RequestObjectTag/claims-protocol" = "1" }
        ArnNotLike      = { "aws:PrincipalArn" = ["arn:aws:iam::111111111111:role/agentic-platform-tenant-*-upload"] }
      }
    )
    error_message = "A bundle upload without the tag claims-protocol=1 is admitted while enforce_claims_protocol is on."
  }
}

run "the_claims_backfilled_object_requires_the_claims_protocol" {
  command = plan

  variables {
    create_tenant_config_store = true
    claims_backfilled          = true
  }

  expect_failures = [var.claims_backfilled]
}

run "without_claims_backfilled_no_claims_protocol_object_is_written" {
  command = plan

  variables {
    create_tenant_config_store = true
    enforce_claims_protocol    = true
  }

  assert {
    condition     = length(aws_s3_object.claims_protocol) == 0
    error_message = "The claims-protocol object is written before claims_backfilled is set."
  }
}

run "claims_backfilled_writes_the_claims_protocol_object_under_an_allowed_key" {
  command = plan

  variables {
    create_tenant_config_store = true
    enforce_claims_protocol    = true
    claims_backfilled          = true
  }

  assert {
    condition = (
      aws_s3_object.claims_protocol[0].key == "platform/claims-protocol.json" &&
      aws_s3_object.claims_protocol[0].server_side_encryption == "aws:kms" &&
      aws_s3_object.claims_protocol[0].kms_key_id == "arn:aws:kms:us-east-1:111111111111:key/config" &&
      output.claims_protocol_key == "platform/claims-protocol.json"
    )
    error_message = "The claims-protocol object is not written, encrypted with the bucket key, at platform/claims-protocol.json."
  }

  assert {
    condition = contains(
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyObjectsOutsideTheTenantClaimAndPlatformKeys"]).NotResource,
      "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/claims-protocol.json",
    )
    error_message = "The bucket policy denies the claims-protocol object's key."
  }
}

run "only_the_platform_administrator_writes_the_tenant_registry" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      length(setsubtract(
        ["arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenants/*", "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenant-claims/*"],
        one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyObjectsOutsideTheTenantClaimAndPlatformKeys"]).NotResource,
      )) == 0
    )
    error_message = "The bucket policy denies every write of a registry record or marker, the administrator's included."
  }

  assert {
    condition = (
      contains(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryWritesOutsideThePlatformAdministrator"]).Action, "s3:PutObject*") &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryWritesOutsideThePlatformAdministrator"]).Resource == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenants/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenant-claims/*",
      ] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryWritesOutsideThePlatformAdministrator"]).Condition == {
        ArnNotLike = { "aws:PrincipalArn" = ["arn:aws:iam::111111111111:user/platform-admin"] }
      }
    )
    error_message = "A principal other than the platform administrator, such as a tenant reader role, may write platform/tenants/x.json."
  }
}

run "only_the_registry_writers_write_the_administrator_registry" {
  command = plan

  variables {
    create_tenant_config_store     = true
    administrator_registry_writers = ["arn:aws:iam::111111111111:user/platform-admin"]
  }

  assert {
    condition = (
      contains(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyObjectsOutsideTheTenantClaimAndPlatformKeys"]).NotResource, "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/administrators.json") &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyAdministratorRegistryWritesOutsideItsWriters"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/administrators.json" &&
      contains(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyAdministratorRegistryWritesOutsideItsWriters"]).Action, "s3:DeleteObject") &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyAdministratorRegistryWritesOutsideItsWriters"]).Condition == {
        ArnNotLike = { "aws:PrincipalArn" = ["arn:aws:iam::111111111111:user/platform-admin"] }
      }
    )
    error_message = "The administrator registry cannot be written, or a principal outside administrator_registry_writers, such as the management plane, may write it."
  }
}

run "without_registry_writers_no_principal_writes_the_administrator_registry" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition     = !contains(keys(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyAdministratorRegistryWritesOutsideItsWriters"])), "Condition")
    error_message = "Without administrator_registry_writers, a principal may write the administrator registry."
  }
}

run "no_principal_deletes_a_registry_record_or_marker" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryDeletes"]).Principal == "*" &&
      toset(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryDeletes"]).Action) == toset(["s3:DeleteObject", "s3:DeleteObjectVersion"]) &&
      !contains(keys(one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryDeletes"])), "Condition")
    )
    error_message = "A principal, the administrator included, may delete a registry record or marker."
  }
}

run "a_tenant_principal_reads_no_registry_record" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryReadsByTenantPrincipals"]).Resource == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenants/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenant-claims/*",
      ] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyRegistryReadsByTenantPrincipals"]).Condition == {
        Null = { "aws:PrincipalTag/tenant" = "false" }
      }
    )
    error_message = "A principal tagged with a tenant may read the tenant registry."
  }
}

run "the_registry_read_policy_reads_only_the_records" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.registry_read[0].policy).Statement : s if s.Sid == "ReadTheTenantRecords"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/tenants/*" &&
      one([for s in jsondecode(aws_iam_policy.registry_read[0].policy).Statement : s if s.Sid == "ListTheTenantRecords"]).Condition.StringLike["s3:prefix"] == "platform/tenants/*" &&
      one([for s in jsondecode(aws_iam_policy.registry_read[0].policy).Statement : s if s.Sid == "DecryptThroughS3"]).Resource == "arn:aws:kms:us-east-1:111111111111:key/config"
    )
    error_message = "The registry read policy does not read, list, and decrypt the records under platform/tenants/."
  }
}

# Each tenant object, an upload or an active bundle file the management plane writes, is encrypted
# with the tenant's own key, so a tenant object that names no key, a key of another account, or
# the config key is refused, and only the platform keys stay on the config key.
run "a_tenant_object_encrypted_with_another_key_is_refused" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantObjectsWithoutAKeyOfTheAccount"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*" &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantObjectsWithoutAKeyOfTheAccount"]).Condition == {
        StringNotLike = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = "arn:aws:kms:us-east-1:111111111111:key/*" }
      } &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantObjectsWithTheConfigKey"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*" &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyTenantObjectsWithTheConfigKey"]).Condition == {
        StringEquals = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = "arn:aws:kms:us-east-1:111111111111:key/config" }
      }
    )
    error_message = "A tenant object that names no key, a key of another account, or the config key is admitted."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyAnotherKmsKey"]).NotResource == ["arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*"] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyEncryptionOtherThanKms"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/*"
    )
    error_message = "Every object outside tenants/ is not held to the config key, or a tenant object may skip KMS."
  }
}

# The platform services that read every tenant's bundle decrypt a key only when it carries the
# tenant tag, through S3, for this bucket's tenant objects. An S3 Bucket Key sets the encryption
# context to the bucket ARN, so the context admits it beside the object ARNs.
run "the_tenant_bundle_decrypt_policy_reaches_only_tenant_keys_through_this_bucket" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one(jsondecode(aws_iam_policy.tenant_bundle_decrypt[0].policy).Statement).Action == "kms:Decrypt" &&
      one(jsondecode(aws_iam_policy.tenant_bundle_decrypt[0].policy).Statement).Resource == "arn:aws:kms:us-east-1:111111111111:key/*" &&
      one(jsondecode(aws_iam_policy.tenant_bundle_decrypt[0].policy).Statement).Condition == {
        Null         = { "aws:ResourceTag/tenant" = "false" }
        StringEquals = { "kms:ViaService" = "s3.us-east-1.amazonaws.com" }
        StringLike = { "kms:EncryptionContext:aws:s3:arn" = [
          "arn:aws:s3:::agentic-platform-tenant-config-abc",
          "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*",
        ] }
      }
    )
    error_message = "The tenant bundle decrypt policy reaches a key without the tenant tag, another service, or another bucket."
  }
}

run "only_the_tenant_upload_roles_write_uploads_and_only_the_admins_read_them" {
  command = plan

  variables {
    create_tenant_config_store = true
    tenant_role_name_prefix    = "agentic-platform-eks"
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyUploadsByPrincipalsOtherThanTheTenantUploadRoles"]).Condition.ArnNotLike["aws:PrincipalArn"] == [
        "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-upload",
      ] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyUploadsByPrincipalsOtherThanTheTenantUploadRoles"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*/uploads/*" &&
      output.upload_principal_patterns == one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyUploadsByPrincipalsOtherThanTheTenantUploadRoles"]).Condition.ArnNotLike["aws:PrincipalArn"]
    )
    error_message = "A principal other than a tenant upload role may upload."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyUploadReadsOutsideThePlatformAdministrator"]).Action == ["s3:GetObject*", "s3:ListMultipartUploadParts"] &&
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyUploadReadsOutsideThePlatformAdministrator"]).Condition.ArnNotLike["aws:PrincipalArn"] == ["arn:aws:iam::111111111111:user/platform-admin"]
    )
    error_message = "A shared reader, a tenant reader, or an upload role may read an upload."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.this[0].policy).Statement : s if s.Sid == "DenyUploadsWithoutTheUploadTag"]).Condition == {
        StringNotEquals = { "s3:RequestObjectTag/tenant-upload" = "1" }
      }
    )
    error_message = "An upload without the tag the lifecycle rule expires is admitted."
  }
}

run "uploads_expire_after_a_day_and_reach_the_management_plane_queue" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for r in aws_s3_bucket_lifecycle_configuration.this[0].rule : r if r.id == "expire-tenant-uploads"]).filter[0].tag[0] == { key = "tenant-upload", value = "1" } &&
      one([for r in aws_s3_bucket_lifecycle_configuration.this[0].rule : r if r.id == "expire-tenant-uploads"]).expiration[0].days == 1 &&
      one([for r in aws_s3_bucket_lifecycle_configuration.this[0].rule : r if r.id == "expire-tenant-uploads"]).noncurrent_version_expiration[0].noncurrent_days == 1
    )
    error_message = "An unprocessed upload or one of its noncurrent versions outlives a day."
  }

  assert {
    condition = (
      aws_s3_bucket_notification.this[0].eventbridge &&
      jsondecode(aws_cloudwatch_event_rule.uploads[0].event_pattern).detail.object.key == [{ wildcard = "tenants/*/uploads/*" }] &&
      jsondecode(aws_cloudwatch_event_rule.uploads[0].event_pattern)["detail-type"] == ["Object Created"] &&
      aws_cloudwatch_event_rule.uploads[0].name == "agentic-platform-tenant-uploads" &&
      aws_sqs_queue.uploads[0].kms_master_key_id == "arn:aws:kms:us-east-1:111111111111:key/config" &&
      aws_sqs_queue.uploads[0].message_retention_seconds == 86400
    )
    error_message = "The upload events do not reach an encrypted queue that keeps them for the upload's lifetime."
  }
}

run "the_upload_processing_policy_reaches_only_the_uploads_bundles_and_claims" {
  command = plan

  variables {
    create_tenant_config_store = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "ReadAndDeleteTheUploads"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*/uploads/*" &&
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "ReadAndDeleteTheUploads"]).Action == ["s3:GetObject", "s3:GetObjectVersion", "s3:DeleteObjectVersion"] &&
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "WriteTheActiveBundlesAndClaims"]).Resource == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/claims/*",
      ] &&
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "ReceiveTheUploadEvents"]).Resource == "arn:aws:sqs:us-east-1:111111111111:agentic-platform-tenant-uploads" &&
      length([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Resource == "*"]) == 0
    )
    error_message = "The upload processing policy reaches beyond the uploads, the bundles, and the claims."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "UseTheTenantKeysThroughS3"]).Action == ["kms:Decrypt", "kms:GenerateDataKey"] &&
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "UseTheTenantKeysThroughS3"]).Resource == "arn:aws:kms:us-east-1:111111111111:key/*" &&
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "UseTheTenantKeysThroughS3"]).Condition.Null == { "aws:ResourceTag/tenant" = "false" } &&
      one([for s in jsondecode(aws_iam_policy.upload_processing[0].policy).Statement : s if s.Sid == "UseTheTenantKeysThroughS3"]).Condition.StringLike["kms:EncryptionContext:aws:s3:arn"] == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*",
      ]
    )
    error_message = "The management plane cannot read the uploads and write the active bundles with the tenant keys, or reaches a key without the tenant tag."
  }
}
