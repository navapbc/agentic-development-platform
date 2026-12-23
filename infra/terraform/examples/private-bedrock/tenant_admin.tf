# The tenant-admin management plane creates each tenant's roles under the tenant permissions
# boundary and attaches to them only these shared policies, by tenant-role class.
locals {
  tenant_admin_enabled = local.tenants_enabled && local.eks_deployer_enabled && local.secret_store_database && local.temporal_deployed && var.eks_deployer_image != ""
  tenant_admin_shared_policies = compact([
    module.tenant_boundary.abac_policy_arn,
    module.tenant_boundary.database_connect_policy_arn,
  ])
  tenant_admin = local.tenant_admin_enabled ? {
    boundary_policy_arn = module.tenant_boundary.boundary_policy_arn
    role_policy_arns = {
      worker   = concat(local.tenant_admin_shared_policies, values(local.tenant_worker_policy_arns))
      review   = concat(local.tenant_admin_shared_policies, values(local.tenant_review_policy_arns))
      gateway  = local.tenant_admin_shared_policies
      verifier = aws_iam_policy.image_verifier[*].arn
    }
    cluster_name         = module.eks_cluster.cluster_name
    cluster_arn          = module.eks_cluster.cluster_arn
    database_resource_id = module.aurora_postgresql.cluster_resource_id
    deployer = {
      cluster            = module.ecs_cluster.cluster_arn
      family             = module.eks_deployer.family
      container          = module.eks_deployer.container
      security_groups    = [module.eks_deployer.security_group_id]
      task_subnets       = local.management_subnet_ids
      log_group          = module.eks_deployer.log_group_name
      execution_role_arn = module.eks_deployer.execution_role_arn
      task_role_arn      = module.eks_deployer.task_role_arn
    }
    broker_target_security_group_ids = [module.eks_cluster.cluster_security_group_id]
    mcp_gateway_domain               = var.eks_mcp_gateway_domain
    github_oidc_provider_arn         = local.github_oidc_provider_arn == "none" ? "" : local.github_oidc_provider_arn
    ticket_bucket_arn                = module.ticket_store.bucket_arn
    ticket_kms_key_arn               = module.ticket_store.kms_key_arn
    secret_readers = merge(
      { for key in local.tenant_webhook_secret_keys : key => [module.eks_cluster.pod_identity_role_arns["inbound_webhook"]] },
      local.slack_shared_app_enabled ? { escalation_action_key_sha256 = [module.eks_cluster.pod_identity_role_arns["slack_poster"]] } : {},
      { repo_intelligence_token = compact([module.secret_store.token_rotation_role_arn]) },
    )
  } : null
}
