data "aws_availability_zones" "available" {
  count = var.create_network ? 1 : 0
  state = "available"
}

data "aws_subnet" "data" {
  for_each = var.create_network ? toset([]) : toset(var.data_subnet_ids)

  id = each.value
}

locals {
  azs = length(var.availability_zones) > 0 ? var.availability_zones : (
    var.create_network ? slice(data.aws_availability_zones.available[0].names, 0, length(var.new_subnet_cidrs)) : []
  )

  vpc_id     = var.create_network ? aws_vpc.this[0].id : var.vpc_id
  subnet_ids = var.create_network ? aws_subnet.private[*].id : var.subnet_ids

  endpoint_allowed_cidrs = distinct(concat(local.app_cidrs, local.management_cidrs))
  route_table_ids        = var.create_network ? [aws_route_table.private[0].id, aws_route_table.management[0].id] : var.route_table_ids

  jumphost_image_uri = "${local.ecr_repository_url}:${var.jumphost_image_tag}"

  ecr_repository_url          = var.create_ecr_repository ? module.jumphost_ecr.repository_url : var.existing_ecr_repository_url
  ecr_repository_arn          = var.create_ecr_repository ? module.jumphost_ecr.repository_arn : var.existing_ecr_repository_arn
  endpoints_security_group_id = var.create_endpoints ? module.vpc_endpoints.security_group_id : var.existing_endpoints_security_group_id
  attach_endpoints_egress     = var.create_endpoints || var.existing_endpoints_security_group_id != ""

  outbound_identity_issuer      = aws_iam_outbound_web_identity_federation.this.issuer_identifier
  outbound_identity_issuer_host = trimsuffix(trimprefix(local.outbound_identity_issuer, "https://"), "/")

  # The GitHub OIDC provider the tenant CI roles trust, "none" when the deployment has none.
  github_oidc_provider_arn = coalesce(var.github_oidc_provider_arn, module.github_image_publisher.oidc_provider_arn, "none")
}

# ECS tasks and Lambda functions of the platform present tokens from sts:GetWebIdentityToken to
# platform services, which verify them against this issuer's published keys.
resource "aws_iam_outbound_web_identity_federation" "this" {}

resource "terraform_data" "inputs_guard" {
  lifecycle {
    precondition {
      condition     = var.create_network || (var.vpc_id != "" && length(var.subnet_ids) > 0 && length(var.endpoint_allowed_cidrs) > 0)
      error_message = "When create_network is false, set vpc_id, subnet_ids, and endpoint_allowed_cidrs."
    }
    precondition {
      condition     = var.create_network || local.egress_mode == "none"
      error_message = "When create_network is false, egress_mode must be none. An existing network supplies its own egress path."
    }
    precondition {
      condition     = !var.create_network || length(var.data_subnet_cidrs) >= 2
      error_message = "data_subnet_cidrs needs at least two CIDRs, because Aurora requires subnets in two Availability Zones."
    }
    precondition {
      condition     = !local.create_public_tier || length(var.public_subnet_cidrs) > 0
      error_message = "An egress path needs at least one public_subnet_cidrs entry."
    }
    precondition {
      condition     = !var.create_eks || !local.create_public_tier || length(var.public_subnet_cidrs) >= 2
      error_message = "create_eks needs two public_subnet_cidrs entries, because an internet-facing load balancer spans two Availability Zones."
    }
  }
}

resource "aws_vpc" "this" {
  count = var.create_network ? 1 : 0

  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = merge(var.tags, { Name = "${var.name_prefix}-vpc" })
}

resource "aws_subnet" "private" {
  count = var.create_network ? length(var.new_subnet_cidrs) : 0

  vpc_id                  = aws_vpc.this[0].id
  cidr_block              = var.new_subnet_cidrs[count.index]
  availability_zone       = local.azs[count.index]
  map_public_ip_on_launch = false

  tags = merge(var.tags, { Name = "${var.name_prefix}-private-${count.index}" }, var.create_eks ? { "kubernetes.io/role/internal-elb" = "1" } : {})
}

resource "aws_route_table" "private" {
  count = var.create_network ? 1 : 0

  vpc_id = aws_vpc.this[0].id
  tags   = merge(var.tags, { Name = "${var.name_prefix}-private" })
}

resource "aws_route_table_association" "private" {
  count = var.create_network ? length(var.new_subnet_cidrs) : 0

  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private[0].id
}

module "cloudtrail" {
  source = "../../cloudtrail"

  create_cloudtrail = var.create_cloudtrail
  trail_name        = var.cloudtrail_name
  region            = var.region
  access_log_bucket = var.access_log_bucket
  data_event_bucket_arns = concat(
    local.tenants_enabled ? [module.tenant_config_store.bucket_arn] : [],
    compact([module.evidence_store.bucket_arn, module.ticket_store.bucket_arn]),
  )
  data_event_function_arns = module.off_hours.function_arn == null ? [] : [module.off_hours.function_arn]
  name_prefix              = var.name_prefix
  tags                     = var.tags
}

module "vpc_endpoints" {
  source = "../../vpc-endpoints"

  create_endpoints    = var.create_endpoints
  region              = var.region
  vpc_id              = local.vpc_id
  subnet_ids          = local.subnet_ids
  allowed_cidr_blocks = local.endpoint_allowed_cidrs
  route_table_ids     = local.route_table_ids

  interface_services = concat(
    [
      "bedrock-runtime",
      "ssmmessages",
      "ecr.api",
      "ecr.dkr",
      "logs",
    ],
    var.create_secret_store ? ["secretsmanager"] : [],
    local.secret_store_database ? ["rds-data"] : [],
    local.secret_store_cache ? ["elasticache"] : [],
    var.create_container_services && var.container_use_fips_endpoints ? ["bedrock-runtime-fips"] : [],
    var.create_secret_store && var.create_container_services && var.container_use_fips_endpoints ? ["secretsmanager-fips"] : [],
    # The platform tasks and functions authenticate to platform services with tokens from
    # sts:GetWebIdentityToken, and the DNS firewall admits no STS host. With FIPS endpoints every
    # task calls sts-fips, and EKS itself sends the presigned sts calls of its tokens.
    var.create_container_services ? [var.container_use_fips_endpoints ? "sts-fips" : "sts"] : [],
    local.alert_email_enabled ? [var.container_use_fips_endpoints ? "sns-fips" : "sns"] : [],
    module.managed_grafana.interface_services,
  )

  name_prefix = var.name_prefix
  tags        = var.tags
}

module "bedrock_iam" {
  source = "../../bedrock-iam"

  create_invoke_policy = true
  name_prefix          = var.name_prefix
  tags                 = var.tags
}

module "jumphost_ecr" {
  source = "../../ecr"

  create_repository = var.create_ecr_repository
  repository_name   = var.jumphost_repository_name
  kms_key_arn       = try(aws_kms_key.platform_images[0].arn, "")
  create_kms_key    = !local.platform_image_key
  name_prefix       = var.name_prefix
  tags              = var.tags
}

module "bedrock_jumphost" {
  source = "../../bedrock-jumphost-fargate"

  create_jumphost             = true
  region                      = var.region
  vpc_id                      = local.vpc_id
  subnet_ids                  = local.management_subnet_ids
  endpoints_security_group_id = local.endpoints_security_group_id
  attach_endpoints_egress     = local.attach_endpoints_egress
  image_uri                   = local.jumphost_image_uri
  ecr_repository_arn          = local.ecr_repository_arn
  jumphost_name               = var.jumphost_name
  duration_in_secs            = var.jumphost_session_duration_seconds
  container_insights          = var.ecs_container_insights
  access_log_bucket           = var.access_log_bucket
  name_prefix                 = var.name_prefix
  tags                        = var.tags
}
