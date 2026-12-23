locals {
  eks_enabled               = var.create_eks
  eks_gate_pod_repositories = local.image_catalog_repositories

  # Secret store keys each EKS workload reads through the Secrets Store CSI driver. The database
  # keys exist only with Aurora, and the secret store rejects a reader key that names no secret.
  eks_workloads = merge({
    litellm = {
      service_account = "litellm"
      policy_arns     = [module.bedrock_iam.invoke_policy_arn]
      secrets         = ["database_litellm", "litellm_master_key", "langfuse_public_key", "langfuse_secret_key", "litellm_tls"]
    }
    inbound_webhook = {
      service_account = "inbound-webhook"
      policy_arns     = aws_iam_policy.eks_temporal_ca[*].arn
      secrets         = ["database_platform_app", "slack_shared_signing_secret", "slack_shared_app_token", "slack_platform_action_key"]
    }
    deployment_validate = {
      service_account = "deployment-validate"
      policy_arns     = aws_iam_policy.eks_temporal_ca[*].arn
      secrets         = ["database_platform_app", "litellm_master_key"]
    }
    sandbox_template_writer = {
      service_account = "sandbox-template-writer"
      policy_arns     = aws_iam_policy.eks_template_writer[*].arn
      secrets         = []
    }
    # Every role named <cluster>-tenant-* belongs to a tenant, so the broker's role takes another name.
    # The broker alone reads the platform image exceptions, which it applies to each scan it
    # answers, so no tenant role reads them.
    broker = {
      service_account = "tenant-broker"
      policy_arns = concat(
        aws_iam_policy.eks_tenant_broker[*].arn,
        aws_iam_policy.image_scan_read[*].arn,
        aws_iam_policy.eks_registry_cache_fill[*].arn,
        local.tenants_enabled ? [module.tenant_config_store.platform_exceptions_read_policy_arn] : [],
      )
      secrets = ["database_platform_app", "litellm_master_key", "model_key_derivation_secret", "registry_token", "tenant_broker_tls"]
    }
    coordination = {
      service_account = "coordination"
      policy_arns     = aws_iam_policy.eks_temporal_ca[*].arn
      secrets         = ["database_platform_app", "coordination_tls"]
    }
  }, local.slack_poster_workload)

  eks_secret_keys = distinct(flatten([
    for workload in values(local.eks_workloads) : [
      for key in workload.secrets : key if !startswith(key, "database_") || local.secret_store_database
    ]
  ]))
  eks_secret_readers = local.eks_enabled && var.create_secret_store ? {
    for key in local.eks_secret_keys : key => [
      for name, workload in local.eks_workloads : module.eks_cluster.pod_identity_role_arns[name] if contains(workload.secrets, key)
    ]
  } : {}

  # The Pod Identity agent on each node reaches eks-auth under this name through the egress path.
  eks_domains = local.eks_enabled ? concat(
    ["eks-auth.${var.region}.api.aws"],
    # The telemetry collector fetches the service account issuer's discovery document and keys here.
    ["oidc.eks.${var.region}.amazonaws.com"],
    # The AWS Signer plugin checks revocation at this public name, which no interface endpoint serves.
    var.image_signature_verification ? ["verification.signer.${var.region}.amazonaws.com"] : [],
    # DNS Firewall already resolves *.internal.
    local.eks_mcp_gateway_exposed && var.eks_mcp_gateway_domain != "" && !endswith(var.eks_mcp_gateway_domain, ".internal") ? ["*.${var.eks_mcp_gateway_domain}"] : [],
  ) : []

  # The inbound webhook, the deployment validation, and the coordination service connect to
  # Temporal. The tenant workers read the Temporal CA through the tenant role pattern.
  eks_temporal_client_role_arns = local.eks_enabled ? [for name in ["inbound_webhook", "deployment_validate", "coordination"] : module.eks_cluster.pod_identity_role_arns[name]] : []
  eks_workspace                 = local.eks_enabled && module.container_services.workspace != null
  eks_deployer_enabled          = local.eks_enabled && var.create_ecs_cluster && var.create_container_services

  # AWS publishes the Load Balancer Controller image in the EKS registry of each region, which
  # DNS Firewall resolves. Most commercial regions use the 602401143452 account.
  eks_image_accounts = {
    "us-gov-west-1"  = "013241004608"
    "us-gov-east-1"  = "151742754352"
    "af-south-1"     = "877085696533"
    "ap-east-1"      = "800184023465"
    "ap-southeast-3" = "296578399912"
    "eu-south-1"     = "590381155156"
    "me-south-1"     = "558608220178"
  }
  eks_controller_repository = coalesce(
    var.eks_load_balancer_controller_image_repository,
    "${lookup(local.eks_image_accounts, var.region, "602401143452")}.dkr.ecr.${var.region}.${data.aws_partition.current.dns_suffix}/amazon/aws-load-balancer-controller",
  )

  # The images the activity worker runs and the tenant bundles it loads name, which the management
  # plane also resolves when it validates an uploaded bundle.
  eks_image_settings = {
    OPENHANDS_AGENT_SERVER_IMAGE = var.eks_agent_server_image
    SANDBOX_TLS_SIDECAR_IMAGE    = var.container_tls_sidecar_image
    GATE_ENGINE_BUILDER_IMAGE    = var.eks_buildah_image
    SEMGREP_IMAGE                = var.eks_semgrep_image
    TRIVY_IMAGE                  = var.eks_trivy_image
    OSV_SCANNER_IMAGE            = var.eks_osv_scanner_image
    GATE_ENGINE_IMAGES           = jsonencode(var.eks_gate_engine_images)
    RUNTIME_IMAGES               = jsonencode(var.eks_runtime_images)
  }

  eks_deploy_inputs = local.eks_deployer_enabled ? {
    cluster = {
      name                  = module.eks_cluster.cluster_name
      endpoint              = module.eks_cluster.cluster_endpoint
      certificate_authority = module.eks_cluster.cluster_certificate_authority_data
      region                = var.region
      vpc_id                = module.eks_cluster.vpc_id
    }
    images = {
      platform = var.container_platform_image
      opa      = var.eks_opa_image
      litellm  = var.eks_litellm_image
    }
    image_settings = local.eks_image_settings
    settings = {
      SANDBOX_TRANSFER_BUCKET = coalesce(module.sandbox_transfer_store.bucket_id, "")
      SANDBOX_TRANSFER_REGION = var.region
      LANGFUSE_HOST           = "https://langfuse.${var.container_internal_domain}"
      LITELLM_DATABASE_HOST   = coalesce(module.aurora_postgresql.endpoint, "")
      LITELLM_DATABASE_PORT   = tostring(module.aurora_postgresql.port)
      # The tenant broker admits the web identity tokens of the management plane and the workflow
      # worker from this issuer for these roles.
      WEB_IDENTITY_ISSUER       = local.outbound_identity_issuer
      TENANT_ADMIN_ROLE_ARNS    = coalesce(module.container_services.tenant_admin_role_arn, "")
      WORKFLOW_WORKER_ROLE_ARNS = lookup(module.container_services.task_role_arns, "workflow-worker", "")
    }
    platform_environment = merge(
      coalesce(module.container_services.platform_environment, {}),
      local.tenants_enabled ? { TENANT_CONFIG_BUCKET = coalesce(module.tenant_config_store.bucket, "") } : {},
    )
    environment_config                = local.platform_environment_config
    tenant_broker_target_group_arn    = coalesce(module.container_services.tenant_broker_target_group_arn, "")
    tenant_broker_load_balancer_cidrs = local.application_subnet_cidrs
    slack_poster_target_group_arn     = coalesce(module.container_services.slack_poster_target_group_arn, "")
    slack_poster_load_balancer_cidrs  = local.application_subnet_cidrs
    security_groups = {
      cluster         = module.eks_cluster.cluster_security_group_id
      temporal_client = coalesce(module.temporal_control_plane.client_security_group_id, "")
      internal_client = try(module.container_services.internal_endpoints.client_security_group_id, "")
    }
    tenant_config_bucket = coalesce(module.tenant_config_store.bucket, "")
    image_prefixes       = local.image_platform_prefixes
    model_limits         = var.model_limits
    sandbox_quota        = var.sandbox_quota
    secrets              = merge(module.secret_store.secret_arns, { temporal_ca = coalesce(module.temporal_control_plane.client_ca_secret_arn, "") })
    vpc_cidr             = data.aws_vpc.eks[0].cidr_block
    service_cidr         = module.eks_cluster.service_cidr
    gate_egress_cidrs = concat(
      local.app_cidrs,
      [for entry in data.aws_ec2_managed_prefix_list.s3_eks[0].entries : entry.cidr],
      var.registry_mode == "external" ? var.registry_external_cidrs : [],
    )
    gate_egress_internet = var.registry_mode == "aws" || var.image_signature_verification
    ingress = {
      webhook_certificate_arn     = var.eks_webhook_certificate_arn
      mcp_gateway_certificate_arn = var.eks_mcp_gateway_certificate_arn
      mcp_gateway_client_cidrs    = var.eks_mcp_gateway_client_cidrs
    }
    node_pool_label = module.eks_cluster.node_pool_label
    load_balancer_controller = merge(module.eks_cluster.load_balancer_controller, {
      image_repository = local.eks_controller_repository
    })
    agent_sandbox = {
      image = var.eks_agent_sandbox_controller_image
    }
  } : null
}

# The EKS deployments that hold a database connection restart after its credential rotates, and
# the deployments of a tenant restart after one of its secrets under <name_prefix>/tenants/ changes,
# such as its repository intelligence token or its review signing key. The deployer maps the secret
# to the tenant's deployments.
locals {
  # The platform deployments that hold an Aurora connection, by the credential they log in with.
  eks_database_deployments = {
    database_platform_app = ["inbound-webhook", "tenant-broker", "coordination"]
    database_litellm      = ["litellm"]
  }

  eks_restart = local.eks_deployer_enabled && var.eks_deployer_image != "" && (local.secret_store_database || local.tenants_enabled) ? {
    cluster_arn        = module.ecs_cluster.cluster_arn
    task_family        = module.eks_deployer.family
    container          = module.eks_deployer.container
    subnet_ids         = local.management_subnet_ids
    security_group_ids = [module.eks_deployer.security_group_id]
    pass_role_arns     = [module.eks_deployer.execution_role_arn, module.eks_deployer.task_role_arn]
    deployments = merge({
      for key, deployments in local.eks_database_deployments : key => deployments if local.secret_store_database
      }, {
      litellm_tls               = ["litellm"]
      tenant_broker_tls         = ["tenant-broker"]
      registry_token            = ["tenant-broker"]
      coordination_tls          = ["coordination"]
      slack_platform_action_key = ["inbound-webhook"]
      }, local.slack_shared_app_enabled ? {
      slack_shared_bot_token      = ["slack-poster"]
      slack_shared_signing_secret = ["inbound-webhook"]
      slack_shared_app_token      = ["inbound-webhook"]
      slack_poster_tls            = ["slack-poster"]
    } : {})
    tenant_secrets = local.tenants_enabled
  } : null
}

data "aws_partition" "current" {}

# The tenant broker's internal load balancer sits in the application subnets, and the broker admits
# their CIDRs.
data "aws_subnet" "application" {
  for_each = local.eks_deployer_enabled && !var.create_network ? toset(local.subnet_ids) : toset([])

  id = each.value
}

locals {
  application_subnet_cidrs = var.create_network ? aws_subnet.private[*].cidr_block : [for subnet in values(data.aws_subnet.application) : subnet.cidr_block]
}

data "aws_vpc" "eks" {
  count = local.eks_deployer_enabled ? 1 : 0

  id = local.vpc_id
}

data "aws_ec2_managed_prefix_list" "s3_eks" {
  count = local.eks_deployer_enabled ? 1 : 0

  name = "com.amazonaws.${var.region}.s3"
}

module "eks_deployer" {
  source = "../../eks-deployer"

  create_eks_deployer         = local.eks_deployer_enabled
  name_prefix                 = var.name_prefix
  image                       = var.eks_deployer_image
  repository_arn              = lookup(module.container_services.repository_arns, "eks-deployer", "")
  cluster_arn                 = module.ecs_cluster.cluster_arn
  vpc_id                      = local.vpc_id
  subnet_ids                  = local.management_subnet_ids
  endpoints_security_group_id = local.endpoints_security_group_id
  deploy_inputs               = local.eks_deploy_inputs == null ? "{}" : jsonencode(local.eks_deploy_inputs)

  tags = var.tags
}

# The gate, checks, scanner, and image verification pods carry no AWS identity, so the tenant's
# activity worker requests the ECR token their in-pod pulls use, and its role bounds what that
# token can pull. The worker also resolves a run's image tags to digests with DescribeImages.
resource "aws_iam_policy" "eks_sandbox_image_pull" {
  count = local.eks_enabled && var.create_container_services ? 1 : 0

  name_prefix = "${var.name_prefix}-eks-sandbox-image-pull-"
  description = "Lets a tenant's activity worker issue the ECR token the gate, checks, and scanner pods pull their images with."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "IssueRegistryTokens"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid       = "OnlyInTheDeploymentRegion"
        Effect    = "Deny"
        Action    = "ecr:GetAuthorizationToken"
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Sid    = "PullTheSandboxImages"
        Effect = "Allow"
        Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability", "ecr:DescribeImages"]
        Resource = concat(
          [for name in local.eks_gate_pod_repositories : module.container_services.repository_arns[name]],
          var.eks_gate_image_repository_arns,
          local.registry_cache_repository_arns,
        )
      },
    ]
  })

  tags = var.tags
}

# The template writer pins each sandbox image tag to its digest, as a run does at its start.
resource "aws_iam_policy" "eks_template_writer" {
  count = local.eks_enabled && var.create_container_services ? 1 : 0

  name_prefix = "${var.name_prefix}-eks-template-writer-"
  description = "Lets the sandbox template writer read each tenant's bundle and resolve the tags of the images tenant pods run."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Sid    = "ResolveSandboxImageTags"
        Effect = "Allow"
        Action = "ecr:DescribeImages"
        Resource = concat(
          [for name in local.eks_gate_pod_repositories : module.container_services.repository_arns[name]],
          var.eks_gate_image_repository_arns,
          local.registry_cache_repository_arns,
        )
      }],
      # The bundle statements differ in shape, so slice keeps one tuple type with or without tenants.
      slice([
        {
          Sid       = "ListTheTenantBundles"
          Effect    = "Allow"
          Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
          Resource  = module.tenant_config_store.bucket_arn
          Condition = { StringLike = { "s3:prefix" = ["tenants/*/*"] } }
        },
        {
          Sid      = "ReadTheTenantBundles"
          Effect   = "Allow"
          Action   = ["s3:GetObject", "s3:GetObjectVersion"]
          Resource = "${module.tenant_config_store.bucket_arn}/tenants/*"
        },
      ], 0, local.tenants_enabled ? 2 : 0),
    )
  })

  tags = var.tags
}

# The tenant broker reads the ECR manifest of an image a tenant pod pulls before it reads the
# image's Inspector scan, and requests the ECR token it fills a pull-through cache with.
resource "aws_iam_policy" "eks_tenant_broker" {
  count = local.eks_enabled && var.create_container_services ? 1 : 0

  name_prefix = "${var.name_prefix}-eks-tenant-broker-"
  description = "Lets the tenant broker read the manifests of the catalog, cache, and tenant images and issue its own ECR token."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "IssueRegistryTokens"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid       = "OnlyInTheDeploymentRegion"
        Effect    = "Deny"
        Action    = "ecr:GetAuthorizationToken"
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Sid    = "ReadTheImageManifests"
        Effect = "Allow"
        Action = "ecr:BatchGetImage"
        Resource = concat(
          [for name in local.eks_gate_pod_repositories : module.container_services.repository_arns[name]],
          var.eks_gate_image_repository_arns,
          local.registry_cache_repository_arns,
          ["arn:${data.aws_partition.current.partition}:ecr:${var.region}:${data.aws_caller_identity.current.account_id}:repository/${var.name_prefix}/tenants/*"],
        )
      },
    ]
  })

  tags = var.tags
}

# The tenant broker reads the tenant registry, so a tenant onboarded or disabled since its start
# is admitted or refused without a deploy.
resource "aws_iam_role_policy_attachment" "tenant_broker_registry_read" {
  count = local.eks_enabled && local.tenants_enabled ? 1 : 0

  role       = element(split("/", module.eks_cluster.pod_identity_role_arns["broker"]), 1)
  policy_arn = module.tenant_config_store.registry_read_policy_arn

  depends_on = [module.eks_cluster]
}

# The platform services on EKS that read every tenant's bundle decrypt it with the tenant's own key,
# which the management plane writes it with.
resource "aws_iam_role_policy_attachment" "tenant_bundle_decrypt" {
  for_each = local.eks_enabled && local.tenants_enabled ? toset(concat(["inbound_webhook", "sandbox_template_writer"], local.slack_shared_app_enabled ? ["slack_poster"] : [])) : toset([])

  role       = element(split("/", module.eks_cluster.pod_identity_role_arns[each.key]), 1)
  policy_arn = module.tenant_config_store.tenant_bundle_decrypt_policy_arn

  depends_on = [module.eks_cluster]
}

# The coordination service reads the tenant registry, so a tenant onboarded or disabled since its
# start is admitted or refused without a deploy.
resource "aws_iam_role_policy_attachment" "coordination_registry_read" {
  count = local.eks_enabled && local.tenants_enabled ? 1 : 0

  role       = element(split("/", module.eks_cluster.pod_identity_role_arns["coordination"]), 1)
  policy_arn = module.tenant_config_store.registry_read_policy_arn

  depends_on = [module.eks_cluster]
}

# The first pull of an image through a pull-through cache creates its repository and imports the
# image with the puller's identity. The tenant broker makes that pull before a tenant pod pulls
# the image, so no tenant role creates a repository the caches share.
resource "aws_iam_policy" "eks_registry_cache_fill" {
  count = local.eks_enabled && local.registry_aws ? 1 : 0

  name_prefix = "${var.name_prefix}-eks-registry-cache-fill-"
  description = "Lets the tenant broker fill the ECR pull-through caches before a tenant pod pulls from them."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "FillThePullThroughCache"
      Effect   = "Allow"
      Action   = ["ecr:BatchImportUpstreamImage", "ecr:CreateRepository"]
      Resource = local.registry_cache_repository_arns
    }]
  })

  tags = var.tags
}

# The Temporal key admits its readers through IAM, so each EKS Temporal client decrypts the CA
# secret through an identity policy, as the ECS execution roles do. The same key protects the
# server's private key secrets, so the decrypt is limited to the CA secret by its encryption context.
resource "aws_iam_policy" "eks_temporal_ca" {
  count = local.eks_enabled && local.temporal_deployed ? 1 : 0

  name_prefix = "${var.name_prefix}-eks-temporal-ca-"
  description = "Lets the EKS Temporal clients decrypt the Temporal CA secret, and no other secret of its key, through Secrets Manager."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "DecryptTheTemporalCa"
      Effect   = "Allow"
      Action   = "kms:Decrypt"
      Resource = module.temporal_control_plane.tls_kms_key_arn
      Condition = {
        StringEquals = { "kms:ViaService" = "secretsmanager.${var.region}.amazonaws.com" }
        ArnEquals    = { "kms:EncryptionContext:SecretARN" = module.temporal_control_plane.client_ca_secret_arn }
      }
    }]
  })

  tags = var.tags
}

resource "aws_iam_policy" "eks_workspace_mount" {
  count = local.eks_workspace ? 1 : 0

  name_prefix = "${var.name_prefix}-eks-workspace-mount-"
  description = "Lets the EFS CSI node driver mount each tenant's workspace access point read-write for the tenant's activity worker."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "MountTheTenantAccessPoints"
      Effect   = "Allow"
      Action   = ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
      Resource = module.container_services.workspace.file_system_arn
      Condition = {
        Null = { "elasticfilesystem:AccessPointArn" = "false" }
      }
    }]
  })

  tags = var.tags
}

module "eks_cluster" {
  source = "../../eks-cluster"

  create_eks_cluster            = local.eks_enabled
  name_prefix                   = var.name_prefix
  kubernetes_version            = var.eks_kubernetes_version
  subnet_ids                    = local.subnet_ids
  api_access_security_group_ids = concat([module.bedrock_jumphost.task_security_group_id], local.eks_deployer_enabled ? [module.eks_deployer.security_group_id] : [])
  admin_principal_arns          = merge(var.eks_admin_principal_arns, local.eks_deployer_enabled ? { eks_deployer = module.eks_deployer.task_role_arn } : {})
  platform_node_group           = var.eks_platform_node_group
  sandbox_node_group            = var.eks_sandbox_node_group
  network_policy_enforcing_mode = var.eks_network_policy_enforcing_mode
  use_fips_endpoints            = var.container_use_fips_endpoints
  addon_versions                = var.eks_addon_versions

  workloads                = { for name, workload in local.eks_workloads : name => { service_account = workload.service_account, policy_arns = workload.policy_arns } }
  efs_csi_node_policy_arns = aws_iam_policy.eks_workspace_mount[*].arn

  # The Temporal server reviews the pods' service account tokens. The server task role and security
  # group do not depend on the cluster, and the server reads only the cluster's name, endpoint, and
  # CA, so the two modules reference each other without a cycle.
  token_reviewers = local.eks_enabled && local.temporal_deployed ? {
    temporal = {
      principal_arn     = module.temporal_control_plane.server_task_role_arn
      security_group_id = module.temporal_control_plane.server_security_group_id
    }
  } : {}

  tags = var.tags
}
