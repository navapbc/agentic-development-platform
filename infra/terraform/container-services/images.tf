locals {
  # Each key is the repository suffix inv publish-platform-images pushes to. The EKS pods pull
  # opa through osv-scanner and the gate engines, and the eks-deployer task deploys them.
  images = toset([
    "platform",
    "repo-intelligence",
    "otel-collector",
    "langfuse-web",
    "langfuse-worker",
    "clickhouse",
    "tls-sidecar",
    "opa",
    "litellm",
    "openhands-agent-server",
    "buildah",
    "semgrep",
    "trivy",
    "osv-scanner",
    "eks-deployer",
    "gate-engine-security-policy",
    "gate-engine-test-policy",
    "agent-server-jvm",
    "agent-server-go",
    "checks-python",
    "checks-node",
    "checks-jvm",
    "checks-go",
    "al2023-base",
    "al2023-openscap",
    "go-components",
    "agent-sandbox-controller",
  ])

  # Built from names, not read from module.repository. A create_before_destroy resource that
  # refers to the for_each module as a whole, or through a key that is not a literal, depends on
  # every resource in it. Terraform then replaces a changed lifecycle policy by creating the new
  # policy first, and the delete of the old one removes the repository's only policy.
  repository_arns = { for name in local.images : name => "arn:${local.partition}:ecr:${local.region}:${local.account_id}:repository/${var.name_prefix}/${name}" }
  repository_urls = { for name in local.images : name => "${local.account_id}.dkr.ecr.${local.region}.${data.aws_partition.current.dns_suffix}/${var.name_prefix}/${name}" }
}

module "repository" {
  source   = "../ecr"
  for_each = local.images

  create_repository   = var.create_container_services
  repository_name     = "${var.name_prefix}/${each.key}"
  kms_key_arn         = var.kms_key_arn
  create_kms_key      = var.create_repository_keys
  name_prefix         = var.name_prefix
  push_principal_arns = var.image_push_principal_arns
  tags                = var.tags
}
