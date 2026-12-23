output "bucket" {
  description = "Bucket name. Null when the module is disabled."
  value       = try(aws_s3_bucket.this[0].id, null)
}

output "bucket_arn" {
  description = "Bucket ARN. Null when the module is disabled."
  value       = try(aws_s3_bucket.this[0].arn, null)
}

output "kms_key_arn" {
  description = "KMS key that encrypts the bucket. Null when the module is disabled."
  value       = try(aws_kms_key.this[0].arn, null)
}

output "tenant_principal_tag_keys" {
  description = "Principal tag keys whose value, a tenant name, admits the principal to that tenant's prefix. A principal tagged with the reader key reads tenants/<tenant>/, except its uploads. Grant iam:TagRole on these keys to administrators only, and let no caller pass them as session tags to a role that reads the bucket."
  value       = local.tenant_tag_keys
}

output "platform_exceptions_key" {
  description = "Key of the platform image exceptions file."
  value       = local.platform_exceptions_key
}

output "platform_policy_key" {
  description = "Key of the image policy the exception writers check scope against."
  value       = local.platform_policy_key
}

output "claims_protocol_key" {
  description = "Key of the object whose presence lets the readers of shared Slack app settings serve a tenant on the shared app."
  value       = local.claims_protocol_key
}

output "platform_exceptions_read_policy_arn" {
  description = "IAM policy that reads the platform image exceptions file, for the tenant broker. Attach it to no tenant role. Null when the module is disabled."
  value       = try(aws_iam_policy.platform_exceptions_read[0].arn, null)
}

output "tenant_bundle_decrypt_policy_arn" {
  description = "IAM policy that decrypts each tenant's bundle with the tenant's own key through S3, for each platform service that reads every tenant's bundle. Attach it to no tenant role. Null when the module is disabled."
  value       = try(aws_iam_policy.tenant_bundle_decrypt[0].arn, null)
}

output "registry_prefix" {
  description = "Key prefix of the tenant registry records, each platform/tenants/<tenant>.json."
  value       = local.registry_prefix
}

output "registry_read_policy_arn" {
  description = "IAM policy that lists and reads the tenant registry records and decrypts them through S3, for each platform service that reads the registry at runtime. Null when the module is disabled."
  value       = try(aws_iam_policy.registry_read[0].arn, null)
}

output "upload_queue_url" {
  description = "URL of the queue that receives each tenant upload's Object Created event, which the management plane reads as TENANT_UPLOAD_QUEUE_URL. Null when the module is disabled."
  value       = try(aws_sqs_queue.uploads[0].url, null)
}

output "upload_queue_arn" {
  description = "ARN of the tenant uploads queue. Null when the module is disabled."
  value       = try(aws_sqs_queue.uploads[0].arn, null)
}

output "upload_processing_policy_arn" {
  description = "IAM policy that receives the tenant uploads, reads and deletes them, and writes each tenant's active bundle and claims, for the management plane. Null when the module is disabled."
  value       = try(aws_iam_policy.upload_processing[0].arn, null)
}

output "upload_principal_patterns" {
  description = "ARN patterns of the tenant upload roles, which alone write under tenants/<tenant>/uploads/."
  value       = local.upload_principal_patterns
}
