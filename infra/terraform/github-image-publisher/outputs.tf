output "role_arn" {
  description = "The role the publish-images workflow assumes. Set it as the AWS_PUBLISH_ROLE_ARN repository variable. Null when disabled."
  value       = local.enabled ? aws_iam_role.publisher[0].arn : null
}

output "oidc_provider_arn" {
  description = "The GitHub OIDC provider the role trusts. Null when disabled."
  value       = local.enabled ? local.provider_arn : null
}

output "exception_role_arn" {
  description = "The role the image-exception workflow assumes. Set it as the AWS_IMAGE_EXCEPTION_ROLE_ARN repository variable. Null without config_store."
  value       = local.exceptions_enabled ? aws_iam_role.exception[0].arn : null
}

output "exception_environment" {
  description = "The repository and GitHub environment whose jobs the image-exception role trusts, which must require a reviewer. Null without config_store."
  value = local.exceptions_enabled ? {
    repository  = var.github_repository
    environment = var.exception_environment
  } : null
}

output "provenance_role_arn" {
  description = "The role the sign-provenance workflow assumes on a v tag to sign catalog image provenance. Null when disabled."
  value       = local.enabled ? aws_iam_role.provenance_signer[0].arn : null
}

output "provenance_signing_profile_arn" {
  description = "The production AWS Signer profile that signs catalog image provenance, which the image policy trusts for catalog provenance. Null when disabled."
  value       = local.enabled ? aws_signer_signing_profile.production[0].arn : null
}

output "push_role_names" {
  description = "Names of the roles that push to and sign the platform images, the publisher and the provenance signer. They depend on no repository, so a repository policy may name them. Empty when disabled."
  value       = local.enabled ? [local.publisher_name, local.signer_name] : []
}
