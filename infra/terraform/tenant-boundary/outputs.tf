output "boundary_policy_arn" {
  description = "Permissions boundary every tenant role carries. Null when the module is disabled."
  value       = try(aws_iam_policy.boundary[0].arn, null)
}

output "abac_policy_arn" {
  description = "Shared policy that admits a tenant worker or review worker to the secrets and keys tagged with its own tenant. Null when the module is disabled."
  value       = try(aws_iam_policy.abac[0].arn, null)
}

output "database_connect_policy_arn" {
  description = "Policy that lets a tenant role of the worker, review, or gateway class connect to the platform database through IAM only as tenant_<its tenant tag>. Null when the module is disabled."
  value       = try(aws_iam_policy.database_connect[0].arn, null)
}

output "tag_keys" {
  description = "Role tag keys. tenant carries the tenant name and role carries the role class."
  value       = local.tag_keys
}

output "role_classes" {
  description = "Values of the tenant-role tag, one per kind of tenant role."
  value       = local.role_classes
}
