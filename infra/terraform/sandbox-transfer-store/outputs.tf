output "bucket_id" {
  description = "Bucket name, set as SANDBOX_TRANSFER_BUCKET. Null when the module is disabled."
  value       = try(aws_s3_bucket.this[0].id, null)
}

output "worker_policy_arn" {
  description = "Policy a tenant worker role holds to sign transfer URLs under its own tenant prefix. Null when the module is disabled."
  value       = try(aws_iam_policy.worker[0].arn, null)
}
