data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

locals {
  account_id  = data.aws_caller_identity.current.account_id
  partition   = data.aws_partition.current.partition
  internal_lb = var.create_container_services && var.internal_acm_certificate_arn != ""

  # The load balancer re-encrypts to each task, which serves TLS on `port` with a certificate
  # the task issues itself. The collector speaks OTLP over gRPC, whose health check reports
  # UNIMPLEMENTED (12) from a live server. Each service keeps its listener rule `priority` when
  # another service is added or removed, because a rule cannot move to a priority another rule
  # still holds.
  internal_services = {
    repo-intelligence = {
      priority         = 40
      short            = "repo-intel"
      port             = 8120
      protocol_version = "HTTP1"
      health_path      = "/health"
      matcher          = "200"
    }
    otel-collector = {
      priority         = 20
      short            = "otel"
      port             = 4317
      protocol_version = "GRPC"
      health_path      = "/AWS.ALB/healthcheck"
      matcher          = "12"
    }
    langfuse = {
      priority         = 10
      short            = "langfuse"
      port             = 3443
      protocol_version = "HTTP1"
      health_path      = "/api/public/health"
      matcher          = "200"
    }
  }
  internal_lb_services = local.internal_lb ? local.internal_services : {}
}
