# Alert email in AWS publishes to SNS topics, and SNS emails each confirmed subscriber from
# no-reply@sns.amazonaws.com, so no mail domain or relay is needed. The administrator topic is
# subscribed to administrators.email of platform-escalation.yaml in container_config_dir. The
# management plane creates each tenant's topic and subscribes the tenant's ALERT_EMAIL_TO.
locals {
  alert_email_enabled   = local.tenants_enabled
  admin_alert_emails    = toset(try(yamldecode(file("${var.container_config_dir}/platform-escalation.yaml")).administrators.email, []))
  admin_alert_publisher = ["tenant-admin", "workflow-worker", "schedule-bootstrap"]
  alert_email_settings = local.alert_email_enabled ? {
    ALERT_EMAIL_TRANSPORT = "sns"
    ADMIN_ALERT_TOPIC_ARN = aws_sns_topic.admin_alerts[0].arn
  } : {}
}

resource "aws_sns_topic" "admin_alerts" {
  count = local.alert_email_enabled ? 1 : 0

  name              = "${var.name_prefix}-admin-alerts"
  kms_master_key_id = "alias/aws/sns"
  tags              = var.tags
}

resource "aws_sns_topic_subscription" "admin_alerts" {
  for_each = local.alert_email_enabled ? local.admin_alert_emails : toset([])

  topic_arn = aws_sns_topic.admin_alerts[0].arn
  protocol  = "email"
  endpoint  = each.value
}

resource "aws_iam_policy" "admin_alert_publish" {
  count = local.alert_email_enabled ? 1 : 0

  name_prefix = "${var.name_prefix}-admin-alert-publish-"
  description = "Publishes administrator alerts to the administrator alert topic and reads its subscriptions."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "PublishAdministratorAlerts"
      Effect   = "Allow"
      Action   = ["sns:Publish", "sns:ListSubscriptionsByTopic"]
      Resource = aws_sns_topic.admin_alerts[0].arn
    }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "admin_alert_publish" {
  for_each = local.alert_email_enabled ? merge(
    { for name in local.admin_alert_publisher : name => module.container_services.task_role_arns[name] if contains(keys(module.container_services.task_role_arns), name) },
    local.eks_enabled ? { deployment_validate = module.eks_cluster.pod_identity_role_arns["deployment_validate"] } : {},
  ) : {}

  role       = element(split("/", each.value), length(split("/", each.value)) - 1)
  policy_arn = aws_iam_policy.admin_alert_publish[0].arn
}
