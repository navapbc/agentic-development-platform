# Each tenant's activity worker writes its runs' audit events and evidence, its review worker
# writes the review evidence, and the tenant-admin management plane writes the audit event of each
# tenant lifecycle operation, so those roles are the bucket's only writers. The bucket policy
# matches the writers with ArnNotLike, so the tenant role pattern admits every onboarded tenant.
locals {
  evidence_store_enabled = local.tenants_enabled && var.create_evidence_store
  evidence_writer_arns = local.evidence_store_enabled ? concat(
    [local.tenant_role_arn_pattern],
    compact([module.container_services.tenant_admin_role_arn]),
  ) : []
}

module "evidence_store" {
  source = "../../evidence-store"

  create_evidence_store = local.evidence_store_enabled
  name_prefix           = var.name_prefix
  object_lock_mode      = "COMPLIANCE"
  retention_days        = var.evidence_retention_days
  kms_key_arn           = var.kms_key_arn
  access_log_bucket     = var.access_log_bucket
  writer_principal_list = local.evidence_writer_arns
  tags                  = var.tags
}

# The management plane attaches this policy to each tenant's worker and review roles, so each
# writes evidence keyed on its role's tenant tag with its own tenant-tagged key.
resource "aws_iam_policy" "tenant_evidence_write" {
  count       = local.evidence_store_enabled ? 1 : 0
  name        = "${var.name_prefix}-tenant-evidence-write"
  description = "Lets a tenant's worker and review roles write evidence and audit objects under their own tenant prefix with their own tenant key."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "CheckTheEvidenceBucket"
        Effect   = "Allow"
        Action   = ["s3:GetBucketObjectLockConfiguration"]
        Resource = module.evidence_store.bucket_arn
      },
      {
        Sid    = "WriteTheEvidence"
        Effect = "Allow"
        Action = ["s3:PutObject", "s3:PutObjectRetention", "s3:GetObject", "s3:GetObjectRetention"]
        Resource = [
          "${module.evidence_store.bucket_arn}/tenants/$${aws:PrincipalTag/tenant}/evidence/*",
          "${module.evidence_store.bucket_arn}/tenants/$${aws:PrincipalTag/tenant}/audit/*",
        ]
      },
      {
        Sid      = "EncryptTheEvidence"
        Effect   = "Allow"
        Action   = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource = "arn:${data.aws_partition.current.partition}:kms:${var.region}:${data.aws_caller_identity.current.account_id}:key/*"
        Condition = {
          StringEquals = {
            "kms:ViaService"         = "s3.${var.region}.amazonaws.com"
            "aws:ResourceTag/tenant" = "$${aws:PrincipalTag/tenant}"
          }
          StringLike = { "kms:EncryptionContext:aws:s3:arn" = [
            module.evidence_store.bucket_arn,
            "${module.evidence_store.bucket_arn}/tenants/$${aws:PrincipalTag/tenant}/*",
          ] }
        }
      },
    ]
  })
  tags = var.tags
}
