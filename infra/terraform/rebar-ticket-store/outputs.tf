output "bucket" {
  description = "Bucket name, which the management plane records as store.bucket of each tenant's tickets.yaml. Null when the module is disabled."
  value       = try(aws_s3_bucket.this[0].bucket, null)
}

output "bucket_arn" {
  description = "Bucket ARN. Null when the module is disabled."
  value       = try(aws_s3_bucket.this[0].arn, null)
}

output "kms_key_arn" {
  description = "KMS key of the bucket's default encryption. Null when the module is disabled."
  value       = try(aws_kms_key.this[0].arn, null)
}

output "tenant_prefix" {
  description = "Key prefix under which each tenant's folder, tenants/<tenant>/, lies."
  value       = local.tenant_prefix
}

output "ticket_role_arn_patterns" {
  description = "ARN patterns of the tenant roles the bucket and key admit, by access."
  value       = local.enabled ? { readers = local.ticket_readers, writers = local.ticket_writers } : null
}
