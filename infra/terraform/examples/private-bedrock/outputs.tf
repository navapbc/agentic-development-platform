output "vpc_id" {
  description = "VPC the resources run in, created or supplied."
  value       = local.vpc_id
}

output "subnet_ids" {
  description = "Private subnets the resources run in, created or supplied."
  value       = local.subnet_ids
}

output "jumphost_ecr_repository_url" {
  description = "Repository to push the jumphost image to before connecting."
  value       = module.jumphost_ecr.repository_url
}

output "jumphost_cluster_name" {
  description = "ECS cluster the connect script runs a task on."
  value       = module.bedrock_jumphost.cluster_name
}

output "jumphost_ssm_param_prefix" {
  description = "SSM parameter prefix the connect script resolves."
  value       = module.bedrock_jumphost.ssm_param_prefix
}

output "bedrock_invoke_policy_arn" {
  description = "Attach this to the workload role that signs Bedrock inference."
  value       = module.bedrock_iam.invoke_policy_arn
}

output "vpc_endpoints_security_group_id" {
  description = "Shared endpoint security group id."
  value       = module.vpc_endpoints.security_group_id
}

output "management_subnet_ids" {
  description = "Management tier subnets, where the jumphost and administrative tasks run."
  value       = local.management_subnet_ids
}

output "data_subnet_ids" {
  description = "Data tier subnets. They have no default route and a network ACL that admits only the application and management tiers."
  value       = local.data_subnet_ids
}

output "egress_mode" {
  description = "Outbound internet path in effect."
  value       = module.egress.egress_mode
}

output "egress_public_ip" {
  description = "Address outbound traffic appears from, for destinations that filter by source address."
  value       = module.egress.public_ip
}

output "dns_firewall_allowed_domains" {
  description = "Domains the VPC may resolve when the DNS Firewall is enabled."
  value       = concat(module.dns_firewall.allowed_domains, module.dns_firewall.redirect_trusted_domains)
}

output "aurora_endpoint" {
  description = "Aurora writer endpoint, or null when create_aurora is false."
  value       = module.aurora_postgresql.endpoint
}

output "aurora_master_user_secret_arn" {
  description = "RDS-managed master user secret. Reserve it for administration and role bootstrap."
  value       = module.aurora_postgresql.master_user_secret_arn
}

output "cache_endpoint" {
  description = "Valkey primary endpoint, or null when create_cache is false."
  value       = module.elasticache.primary_endpoint_address
}

output "cache_user_secret_arn" {
  description = "Secret holding the Valkey RBAC user credential for Langfuse."
  value       = module.elasticache.user_secret_arn
}

output "clickhouse_file_system_id" {
  description = "EFS file system backing the ClickHouse task, or null when create_clickhouse_storage is false."
  value       = module.clickhouse_storage.file_system_id
}

output "clickhouse_access_point_id" {
  description = "EFS access point the ClickHouse task mounts."
  value       = module.clickhouse_storage.access_point_id
}

output "langfuse_bucket" {
  description = "Langfuse event and media bucket, or null when create_langfuse_bucket is false."
  value       = module.langfuse_blob_store.bucket_id
}

output "secret_arns" {
  description = "Platform secret ARNs keyed by secret key, empty when create_secret_store is false."
  value       = module.secret_store.secret_arns
}

output "database_secret_arns" {
  description = "Per-service database credential secret ARNs keyed by role."
  value       = module.secret_store.database_secret_arns
}

output "role_bootstrap_function_name" {
  description = "Function that inv db-bootstrap-roles invokes to create the per-service database roles and databases."
  value       = module.secret_store.role_bootstrap_function_name
}

output "ecs_cluster_arn" {
  description = "Platform ECS cluster ARN. Empty when create_ecs_cluster is false."
  value       = module.ecs_cluster.cluster_arn
}

output "ecs_cluster_name" {
  description = "Platform ECS cluster name."
  value       = module.ecs_cluster.cluster_name
}

output "ecs_deployer_policy_arn" {
  description = "Policy a team attaches to its deploy role to deploy services into the platform ECS cluster."
  value       = module.ecs_cluster.deployer_policy_arn
}

output "ecs_exec_task_policy_arn" {
  description = "Policy a task role attaches to accept ECS Exec sessions in the platform ECS cluster."
  value       = module.ecs_cluster.exec_task_policy_arn
}

output "container_repository_urls" {
  description = "ECR repository of each platform container image, keyed by the name inv publish-platform-images uses."
  value       = module.container_services.repository_urls
}

output "container_deploy" {
  description = "What inv platform-deploy runs."
  value       = module.container_services.deploy
}

output "container_workspace" {
  description = "Workspace file system and its checkouts and index access points."
  value       = module.container_services.workspace
}

output "container_clickhouse" {
  description = "The ClickHouse TLS secret inv clickhouse-certs put writes, and the name its certificate must carry."
  value       = module.container_services.clickhouse
}

output "container_telemetry" {
  description = "The Prometheus workspace the collector writes to, the X-Ray encryption key the module set, and the collector URL."
  value       = module.container_services.telemetry
}

output "managed_grafana" {
  description = "The Grafana workspace URL, the Prometheus query role when grafana_query_principal_arns is set, and the settings a Grafana Admin enters for the Prometheus and X-Ray data sources. Null without create_managed_grafana."
  value = var.create_managed_grafana ? {
    workspace_id       = module.managed_grafana.workspace_id
    workspace_url      = module.managed_grafana.workspace_url
    workspace_role_arn = module.managed_grafana.workspace_role_arn
    query_role_arn     = module.managed_grafana.query_role_arn
    data_sources       = module.managed_grafana.data_sources
  } : null
}

output "container_langfuse" {
  description = "The internal Langfuse URL the platform services export to, and the URL inv langfuse-ui forwards."
  value       = module.container_services.langfuse
}

output "container_internal_endpoints" {
  description = "The internal load balancer's client security group, each service's target security group and target group, and each service's HTTPS URL."
  value       = module.container_services.internal_endpoints
}

output "temporal_server_repository_url" {
  description = "ECR repository that inv publish-temporal-images pushes the Temporal server image to."
  value       = module.temporal_control_plane.server_repository_url
}

output "temporal_admin_tools_repository_url" {
  description = "ECR repository that inv publish-temporal-images pushes the Temporal admin-tools image to."
  value       = module.temporal_control_plane.admin_tools_repository_url
}

output "temporal_tls" {
  description = "Temporal TLS secrets and certificate sources that inv temporal-certs put reads."
  value = {
    frontend_certificate_source   = module.temporal_control_plane.frontend_certificate_source
    ca_secret_arn                 = module.temporal_control_plane.tls_ca_secret_arn
    internode_secret_arn          = module.temporal_control_plane.tls_internode_secret_arn
    frontend_secret_arn           = module.temporal_control_plane.tls_frontend_secret_arn
    ui_secret_arn                 = module.temporal_control_plane.tls_ui_secret_arn
    frontend_acm_certificate_arn  = module.temporal_control_plane.frontend_acm_certificate_arn
    internode_acm_certificate_arn = module.temporal_control_plane.internode_acm_certificate_arn
    certificate_expiry_topic_arn  = module.temporal_control_plane.certificate_expiry_topic_arn
    frontend_server_name          = module.temporal_control_plane.frontend_server_name
    internode_server_name         = module.temporal_control_plane.internode_server_name
    ui_server_name                = try(module.temporal_control_plane.ui.server_name, null)
  }
}

output "temporal_ui_repository_url" {
  description = "ECR repository that inv publish-temporal-images pushes the Temporal UI image to."
  value       = module.temporal_control_plane.ui_repository_url
}

output "temporal_client" {
  description = "Settings a Temporal client uses: TEMPORAL_HOST, TEMPORAL_TLS_SERVER_NAME, the secret to inject as TEMPORAL_TLS_CA, and the security group to attach."
  value = {
    endpoint          = module.temporal_control_plane.endpoint
    server_name       = module.temporal_control_plane.frontend_server_name
    ca_secret_arn     = module.temporal_control_plane.client_ca_secret_arn
    security_group_id = module.temporal_control_plane.client_security_group_id
  }
}

output "temporal_ui" {
  description = "What inv temporal-ui starts and forwards to: the cluster, the UI service, the UI port, and the name on the UI certificate. Null without the UI."
  value       = module.temporal_control_plane.ui
}

output "temporal_deploy" {
  description = "What inv temporal-deploy runs."
  value       = module.temporal_control_plane.deploy
}

output "off_hours" {
  description = "The function that runs the sleep and wake steps, the dead-letter queue of the schedule deliveries it did not receive, the parameter holding the counts the wake restores, the alert topic, the metric namespace, and the sleep schedule."
  value = {
    function_name         = module.off_hours.function_name
    function_arn          = module.off_hours.function_arn
    dead_letter_queue_url = module.off_hours.dead_letter_queue_url
    wake_counts_parameter = module.off_hours.wake_counts_parameter
    alert_topic_arn       = module.off_hours.alert_topic_arn
    metric_namespace      = module.off_hours.metric_namespace
    sleep_schedule_name   = module.off_hours.sleep_schedule_name
  }
}

output "github_image_publisher_role_arn" {
  description = "The role the publish-images workflow assumes. Set it as the AWS_PUBLISH_ROLE_ARN repository variable. Null when disabled."
  value       = module.github_image_publisher.role_arn
}

output "github_image_exception_role_arn" {
  description = "The role the image-exception workflow assumes. Set it as the AWS_IMAGE_EXCEPTION_ROLE_ARN repository variable. Null without the image publisher and tenants."
  value       = module.github_image_publisher.exception_role_arn
}

output "github_image_exception_environment" {
  description = "The repository and GitHub environment the image-exception role trusts. inv tenant-verify-aws --only github checks that the environment requires a reviewer and refuses self-review. Null without the image publisher and tenants."
  value       = module.github_image_publisher.exception_environment
}

output "github_provenance_role_arn" {
  description = "The role the sign-provenance workflow assumes on a v tag to sign catalog image provenance. Null when disabled."
  value       = module.github_image_publisher.provenance_role_arn
}

output "provenance_signing_profile_arn" {
  description = "The production AWS Signer profile that signs catalog image provenance. Null when the image publisher is disabled."
  value       = module.github_image_publisher.provenance_signing_profile_arn
}

output "config_bucket" {
  description = "The tenant config bucket, which holds platform/image_exceptions.yaml. Set it as the AWS_CONFIG_BUCKET repository variable. Null without tenants."
  value       = module.tenant_config_store.bucket
}

output "eks" {
  description = "Cluster name, private endpoint, Pod Identity roles, security groups, workspace file system, node scheduling, Load Balancer Controller settings, the MCP gateway zone and domain, and the tenant registry bucket that the EKS deploy reads. The tenants and their gateway host names come from the tenant registry. Null without create_eks."
  value = local.eks_enabled ? {
    cluster_name              = module.eks_cluster.cluster_name
    region                    = var.region
    endpoint                  = module.eks_cluster.cluster_endpoint
    vpc_id                    = module.eks_cluster.vpc_id
    pod_identity_role_arns    = module.eks_cluster.pod_identity_role_arns
    cluster_security_group_id = module.eks_cluster.cluster_security_group_id
    temporal_client_group_id  = module.temporal_control_plane.client_security_group_id
    internal_client_group_id  = try(module.container_services.internal_endpoints.client_security_group_id, null)
    workspace_file_system_id  = try(module.container_services.workspace.file_system_id, null)
    node_pool_label           = module.eks_cluster.node_pool_label
    sandbox_taint             = module.eks_cluster.sandbox_taint
    load_balancer_controller  = module.eks_cluster.load_balancer_controller
    log_group_name            = module.eks_cluster.log_group_name
    images = {
      platform = var.container_platform_image
      opa      = var.eks_opa_image
      litellm  = var.eks_litellm_image
    }
    platform_environment        = module.container_services.platform_environment
    environment_config          = local.platform_environment_config
    webhook_certificate_arn     = var.eks_webhook_certificate_arn
    mcp_gateway_certificate_arn = var.eks_mcp_gateway_certificate_arn
    mcp_gateway_client_cidrs    = var.eks_mcp_gateway_client_cidrs
    mcp_gateway_zone_id         = try(aws_route53_zone.mcp_gateway[0].zone_id, null)
    mcp_gateway_domain          = var.eks_mcp_gateway_domain
    tenant_config_bucket        = module.tenant_config_store.bucket
    temporal_ca_secret_arn      = module.temporal_control_plane.client_ca_secret_arn
    deployer                    = module.eks_deployer.deploy
    secret_arns                 = try(local.eks_deploy_inputs.secrets, {})
    image_settings              = local.eks_image_settings
  } : null
}

output "evidence_store" {
  description = "The Object Lock bucket of audit events and evidence and the roles that may write it, which tickets_isolation.yaml names as evidence_bucket and audit_bucket. Null without tenants."
  value = module.evidence_store.bucket_id == null ? null : {
    bucket           = module.evidence_store.bucket_id
    bucket_arn       = module.evidence_store.bucket_arn
    retention_days   = var.evidence_retention_days
    writer_role_arns = local.evidence_writer_arns
  }
}

output "ticket_store" {
  description = "The platform ticket bucket, which holds each tenant's rebar ticket store at tenants/<tenant>/tickets, and its key. Null without tenants."
  value = module.ticket_store.bucket == null ? null : {
    bucket        = module.ticket_store.bucket
    bucket_arn    = module.ticket_store.bucket_arn
    kms_key_arn   = module.ticket_store.kms_key_arn
    tenant_prefix = module.ticket_store.tenant_prefix
  }
}

output "image_signing_profile_arn" {
  description = "The AWS Signer profile inv publish-platform-images signs the catalog images with. Null without the EKS cluster and the container services."
  value       = try(aws_signer_signing_profile.platform[0].arn, null)
}

output "tenant_admin_operator" {
  description = "The tenant-admin-operator one-shot task that inv tenant-* and inv limit-grant --approve or --deny run with the operator's presigned AWS identity. Null without the management plane."
  value       = module.container_services.tenant_admin_operator
}
