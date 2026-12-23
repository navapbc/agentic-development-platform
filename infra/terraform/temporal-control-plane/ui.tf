resource "aws_security_group" "ui" {
  count = local.ui ? 1 : 0

  name_prefix = "${var.name_prefix}-temporal-ui-"
  description = "Temporal UI tasks. Admits the UI port from the allowed operator networks and security groups only."
  vpc_id      = var.vpc_id

  tags = merge(var.tags, { Name = "${var.name_prefix}-temporal-ui" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_ingress_rule" "ui_from_operator_networks" {
  for_each = local.ui ? toset(var.ui_allowed_cidr_blocks) : toset([])

  security_group_id = aws_security_group.ui[0].id
  description       = "HTTPS to the UI from an allowed operator network"
  from_port         = local.ui_port
  to_port           = local.ui_port
  ip_protocol       = "tcp"
  cidr_ipv4         = each.value
}

resource "aws_vpc_security_group_ingress_rule" "ui_from_operator_groups" {
  count = local.ui ? length(var.ui_operator_security_group_ids) : 0

  security_group_id            = aws_security_group.ui[0].id
  description                  = "HTTPS to the UI from an operator security group"
  from_port                    = local.ui_port
  to_port                      = local.ui_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = var.ui_operator_security_group_ids[count.index]
}

resource "aws_vpc_security_group_egress_rule" "operator_groups_to_ui" {
  count = local.ui ? length(var.ui_operator_security_group_ids) : 0

  security_group_id            = var.ui_operator_security_group_ids[count.index]
  description                  = "HTTPS to the Temporal UI tasks"
  from_port                    = local.ui_port
  to_port                      = local.ui_port
  ip_protocol                  = "tcp"
  referenced_security_group_id = aws_security_group.ui[0].id
}

resource "aws_ecs_task_definition" "ui" {
  count = local.ui ? 1 : 0

  # The service keeps running the revision it was last deployed to until inv temporal-deploy
  # moves it, so a superseded revision stays active.
  skip_destroy = true

  family                   = "${var.name_prefix}-temporal-ui"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution["ui"].arn
  task_role_arn            = try(aws_iam_role.task["ui"].arn, null)

  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }

  volume {
    name = local.runtime_volume
  }

  container_definitions = jsonencode([
    merge(local.volume_permissions["ui"], { logConfiguration = local.log_settings["ui"] }),
    {
      name                   = "ui"
      dependsOn              = local.after_volume_permissions
      image                  = var.ui_image
      essential              = true
      readonlyRootFilesystem = true
      portMappings           = [{ containerPort = local.ui_port, protocol = "tcp" }]
      environment            = local.ui_environment
      secrets                = local.ui_secrets
      mountPoints            = [{ sourceVolume = local.runtime_volume, containerPath = "/tmp" }]
      logConfiguration       = local.log_settings["ui"]
    },
  ])

  tags = var.tags
}

resource "aws_ecs_service" "ui" {
  count = local.ui ? 1 : 0

  name                   = "${var.name_prefix}-temporal-ui"
  cluster                = var.cluster_arn
  task_definition        = aws_ecs_task_definition.ui[0].arn
  desired_count          = 0
  enable_execute_command = var.enable_execute_command
  propagate_tags         = "SERVICE"

  capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }

  network_configuration {
    subnets         = var.management_subnet_ids
    security_groups = [aws_security_group.ui[0].id]
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  tags = var.tags

  # inv temporal-ui runs one task while an operator holds the forward open and scales the
  # service back to zero, and the off-hours wake restores the count its sleep recorded.
  lifecycle {
    ignore_changes = [desired_count]
  }
}
