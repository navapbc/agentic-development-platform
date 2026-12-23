locals {
  eks_mcp_gateway_exposed = local.eks_enabled && var.eks_mcp_gateway_certificate_arn != ""
}

resource "aws_route53_zone" "mcp_gateway" {
  count = local.eks_mcp_gateway_exposed ? 1 : 0

  name    = var.eks_mcp_gateway_domain
  comment = "Host names of each tenant's MCP gateway load balancer."
  # inv eks-deploy writes the records, which Terraform does not track, so a destroy deletes them
  # with the zone.
  force_destroy = true

  vpc {
    vpc_id = local.vpc_id
  }

  tags = var.tags

  lifecycle {
    precondition {
      condition     = var.eks_mcp_gateway_domain != ""
      error_message = "eks_mcp_gateway_certificate_arn needs eks_mcp_gateway_domain, the domain each tenant's MCP gateway is named under."
    }
    precondition {
      condition     = var.eks_mcp_gateway_certificate_arn != var.eks_webhook_certificate_arn
      error_message = "eks_mcp_gateway_certificate_arn must cover *.<eks_mcp_gateway_domain>, which the inbound webhook certificate does not. Issue and import one with inv mcp-gateway-certs."
    }
  }
}
