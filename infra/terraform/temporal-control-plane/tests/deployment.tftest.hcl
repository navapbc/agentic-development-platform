mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_lb" {
    defaults = {
      arn      = "arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/net/platform/1"
      dns_name = "platform-temporal.elb.us-east-1.amazonaws.com"
    }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/platform/1" }
  }
  mock_resource "aws_lb_listener" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:listener/net/platform/1/1" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:111111111111:key/temporal" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { arn = "arn:aws:ecr:us-east-1:111111111111:repository/agentic-platform/temporal" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/ecs/agentic-platform-temporal/task" }
  }
  mock_resource "aws_ecs_task_definition" {
    defaults = { arn = "arn:aws:ecs:us-east-1:111111111111:task-definition/temporal:1" }
  }
  mock_resource "aws_ecs_service" {
    defaults = { id = "arn:aws:ecs:us-east-1:111111111111:service/agentic-platform-ecs/temporal" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111111111111:agentic-platform-temporal-certificate-expiry" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-east-1:111111111111:rule/agentic-platform-temporal-certificate-expiry" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/temporal" }
  }
}

override_resource {
  target = aws_iam_role.execution["server"]
  values = { arn = "arn:aws:iam::111111111111:role/temporal-server-exec" }
}

override_resource {
  target = aws_iam_role.execution["admin_tools"]
  values = { arn = "arn:aws:iam::111111111111:role/temporal-admin-exec" }
}

override_resource {
  target = aws_iam_role.execution["ui"]
  values = { arn = "arn:aws:iam::111111111111:role/temporal-ui-exec" }
}

override_resource {
  target = aws_secretsmanager_secret.tls["ca"]
  values = { arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/temporal/tls-ca" }
}

override_resource {
  target = aws_secretsmanager_secret.tls["internode"]
  values = { arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/temporal/tls-internode" }
}

override_resource {
  target = aws_secretsmanager_secret.tls["frontend"]
  values = { arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/temporal/tls-frontend" }
}

override_resource {
  target = aws_secretsmanager_secret.tls["ui"]
  values = { arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/temporal/tls-ui" }
}

variables {
  name_prefix                   = "agentic-platform"
  create_temporal_control_plane = true
  cluster_arn                   = "arn:aws:ecs:us-east-1:111111111111:cluster/agentic-platform-ecs"
  vpc_id                        = "vpc-1"
  application_subnet_ids        = ["subnet-app-a"]
  management_subnet_ids         = ["subnet-mgmt-a", "subnet-mgmt-b"]
  endpoints_security_group_id   = "sg-endpoints"
  database_host                 = "platform.cluster-abc.us-east-1.rds.amazonaws.com"
  database_cidr_blocks          = ["10.0.11.0/24", "10.0.12.0/24"]
  database_secret_arn           = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/database/temporal-x"
  database_secret_kms_key_arn   = "arn:aws:kms:us-east-1:111111111111:key/secrets"
  server_image                  = "111111111111.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/temporal-server:1.32.1-a-arm64@sha256:1"
  admin_tools_image             = "111111111111.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/temporal-admin-tools:1.32.1-b-arm64@sha256:2"
  ui_image                      = "111111111111.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/temporal-ui:2.58.0-c-arm64@sha256:3"
  ui_allowed_cidr_blocks        = ["10.0.21.0/24", "10.0.22.0/24"]
  access_log_bucket             = "agentic-platform-access-logs-111111111111"
}

run "no_images_deploy_nothing" {
  command = plan

  variables {
    server_image      = ""
    admin_tools_image = ""
  }

  assert {
    condition     = length(aws_ecs_service.server) == 0 && length(aws_lb.frontend) == 0 && length(aws_iam_role.execution) == 0
    error_message = "The module deployed a server without images."
  }
}

run "admin_tools_of_another_release_are_refused" {
  command = plan

  variables {
    admin_tools_image = "111111111111.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/temporal-admin-tools:1.33.0-b-arm64@sha256:2"
  }

  expect_failures = [var.admin_tools_image]
}

run "tasks_carry_no_secret_values_and_a_read_only_root" {
  command = apply

  assert {
    condition = alltrue(flatten([
      for definition in [aws_ecs_task_definition.server[0], aws_ecs_task_definition.admin_tools[0], aws_ecs_task_definition.ui[0]] : [
        for container in jsondecode(definition.container_definitions) : [
          container.readonlyRootFilesystem,
          alltrue([for variable in try(container.environment, []) : !can(regex("(?i)(PWD|PASSWORD|KEY_PEM|CERT_PEM|CA_PEM|PRIVATE KEY)", "${variable.name}=${variable.value}"))]),
        ]
      ]
    ]))
    error_message = "A container carries a secret value in its environment or a writable root filesystem."
  }

  assert {
    condition = toset([for secret in jsondecode(aws_ecs_task_definition.server[0].container_definitions)[1].secrets : secret.name]) == toset([
      "POSTGRES_USER", "POSTGRES_PWD", "TEMPORAL_TLS_CA_PEM", "TEMPORAL_TLS_INTERNODE_CERT_PEM",
      "TEMPORAL_TLS_INTERNODE_KEY_PEM", "TEMPORAL_TLS_FRONTEND_CERT_PEM", "TEMPORAL_TLS_FRONTEND_KEY_PEM",
    ])
    error_message = "The server does not inject exactly the database credentials and the TLS material."
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.server[0].container_definitions)[1].entryPoint == ["/etc/temporal/platform-start.sh"]
    error_message = "The server does not start through the platform start script."
  }

  assert {
    condition     = aws_ecs_service.server[0].desired_count == 0
    error_message = "The server starts before inv temporal-deploy applies the schema."
  }
}

run "only_the_server_the_admin_tools_and_the_ui_read_the_keys" {
  command = apply

  assert {
    condition = toset(jsondecode(local.secret_policies["internode"]).Statement[0].Principal.AWS) == toset([
      aws_iam_role.execution["server"].arn, aws_iam_role.execution["admin_tools"].arn, aws_iam_role.execution["ui"].arn,
    ])
    error_message = "A role other than the server, admin-tools, and UI execution roles may read the internode key."
  }

  assert {
    condition     = jsondecode(local.secret_policies["frontend"]).Statement[0].Principal.AWS == [aws_iam_role.execution["server"].arn]
    error_message = "A role other than the server execution role may read the frontend key."
  }

  assert {
    condition = toset(jsondecode(local.secret_policies["ca"]).Statement[0].Principal.AWS) == toset([
      aws_iam_role.execution["server"].arn, aws_iam_role.execution["admin_tools"].arn, aws_iam_role.execution["ui"].arn,
    ])
    error_message = "The CA secret is not readable by every task."
  }

  assert {
    condition = (
      !contains(local.roles["admin_tools"].secrets, aws_secretsmanager_secret.tls["frontend"].arn) &&
      !contains(local.roles["ui"].secrets, aws_secretsmanager_secret.tls["frontend"].arn) &&
      !contains(local.roles["ui"].secrets, var.database_secret_arn)
    )
    error_message = "The admin-tools or UI execution role may read a secret it does not inject."
  }

  assert {
    condition = (
      jsondecode(local.secret_policies["ui"]).Statement[0].Principal.AWS == [aws_iam_role.execution["ui"].arn] &&
      jsondecode(local.secret_policies["ui"]).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"] == [aws_iam_role.execution["ui"].arn] &&
      contains(local.roles["ui"].secrets, aws_secretsmanager_secret.tls["ui"].arn) &&
      !contains(local.roles["server"].secrets, aws_secretsmanager_secret.tls["ui"].arn) &&
      !contains(local.roles["admin_tools"].secrets, aws_secretsmanager_secret.tls["ui"].arn)
    )
    error_message = "A role other than the UI execution role may read the UI key."
  }

  assert {
    condition     = aws_secretsmanager_secret.tls["ui"].name == "agentic-platform/temporal/tls-ui" && aws_secretsmanager_secret.tls["ui"].kms_key_id == aws_kms_key.temporal[0].arn
    error_message = "The UI secret is not <name_prefix>/temporal/tls-ui under the Temporal key."
  }
}

run "the_ui_runs_on_demand_without_a_load_balancer" {
  command = apply

  assert {
    condition     = aws_ecs_service.ui[0].desired_count == 0 && length(aws_ecs_service.ui[0].load_balancer) == 0
    error_message = "The UI service runs a task before inv temporal-ui starts one, or sits behind a load balancer."
  }

  assert {
    condition = output.ui == {
      cluster     = "arn:aws:ecs:us-east-1:111111111111:cluster/agentic-platform-ecs"
      service     = "agentic-platform-temporal-ui"
      port        = 8080
      server_name = "temporal-ui.temporal.internal"
    }
    error_message = "inv temporal-ui does not receive the UI service, its port, and its certificate name."
  }

  assert {
    condition = { for secret in jsondecode(aws_ecs_task_definition.ui[0].container_definitions)[1].secrets : secret.name => secret.valueFrom if startswith(secret.name, "TEMPORAL_UI_TLS_") } == {
      TEMPORAL_UI_TLS_CERT_PEM = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/temporal/tls-ui:certificate::"
      TEMPORAL_UI_TLS_KEY_PEM  = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/temporal/tls-ui:private_key::"
    }
    error_message = "The UI does not receive its certificate and key from the UI secret by ARN."
  }
}

run "without_the_ui_image_there_is_no_ui_and_no_ui_secret" {
  command = plan

  variables {
    ui_image = ""
  }

  assert {
    condition     = length(aws_ecs_service.ui) == 0 && !contains(keys(aws_secretsmanager_secret.tls), "ui") && output.ui == null
    error_message = "The module creates the UI or its secret without the UI image."
  }
}

run "the_frontend_admits_the_client_group_only" {
  command = apply

  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.nlb_from_clients[0].referenced_security_group_id == aws_security_group.client[0].id &&
      aws_vpc_security_group_ingress_rule.nlb_from_clients[0].from_port == 7233 &&
      aws_vpc_security_group_ingress_rule.server_from_nlb[0].referenced_security_group_id == aws_security_group.nlb[0].id
    )
    error_message = "The NLB or the server admits a source other than the client group and the NLB."
  }

  assert {
    condition = alltrue([
      for rule in aws_vpc_security_group_ingress_rule.server_internode : rule.referenced_security_group_id == aws_security_group.server[0].id
    ])
    error_message = "The internode ports admit a source other than the server tasks."
  }

  assert {
    condition     = aws_lb.frontend[0].internal && aws_lb_listener.frontend[0].protocol == "TCP" && endswith(aws_lb_target_group.frontend[0].name, "-temporal-tcp")
    error_message = "The frontend NLB is public, or it terminates TLS without an ACM certificate."
  }
}

run "the_frontend_load_balancer_logs_to_the_tls_only_bucket" {
  command = apply

  assert {
    condition     = aws_lb.frontend[0].access_logs[0].enabled && aws_lb.frontend[0].access_logs[0].prefix == "frontend"
    error_message = "The frontend load balancer does not write access logs."
  }

  assert {
    condition     = alltrue([for statement in jsondecode(local.lb_log_policy).Statement : statement.Effect == "Deny" || try(statement.Principal.Service, "") == "delivery.logs.amazonaws.com"])
    error_message = "The log bucket admits a writer other than the NLB log delivery service."
  }

  assert {
    condition     = jsondecode(local.lb_log_policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false" && jsondecode(local.lb_log_policy).Statement[0].Effect == "Deny"
    error_message = "The log bucket admits requests without TLS."
  }
}

run "an_operator_group_reaches_the_ui_on_its_port_only" {
  command = apply

  variables {
    ui_allowed_cidr_blocks         = []
    ui_operator_security_group_ids = ["sg-0jumphost"]
  }

  assert {
    condition = (
      length(aws_vpc_security_group_ingress_rule.ui_from_operator_networks) == 0 &&
      length(aws_vpc_security_group_ingress_rule.ui_from_operator_groups) == 1 &&
      aws_vpc_security_group_ingress_rule.ui_from_operator_groups[0].security_group_id == aws_security_group.ui[0].id &&
      aws_vpc_security_group_ingress_rule.ui_from_operator_groups[0].referenced_security_group_id == "sg-0jumphost" &&
      aws_vpc_security_group_ingress_rule.ui_from_operator_groups[0].from_port == 8080 &&
      aws_vpc_security_group_ingress_rule.ui_from_operator_groups[0].to_port == 8080
    )
    error_message = "The UI tasks admit a source other than the operator group, or a port other than 8080."
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.operator_groups_to_ui[0].security_group_id == "sg-0jumphost" &&
      aws_vpc_security_group_egress_rule.operator_groups_to_ui[0].referenced_security_group_id == aws_security_group.ui[0].id &&
      aws_vpc_security_group_egress_rule.operator_groups_to_ui[0].from_port == 8080 &&
      aws_vpc_security_group_egress_rule.operator_groups_to_ui[0].to_port == 8080
    )
    error_message = "The operator group cannot send HTTPS to the UI tasks, or it can send to another destination."
  }
}

run "an_operator_network_reaches_the_ui_on_its_port_only" {
  command = apply

  assert {
    condition = alltrue([
      for cidr, rule in aws_vpc_security_group_ingress_rule.ui_from_operator_networks :
      rule.security_group_id == aws_security_group.ui[0].id && rule.cidr_ipv4 == cidr && rule.from_port == 8080 && rule.to_port == 8080
    ]) && toset(keys(aws_vpc_security_group_ingress_rule.ui_from_operator_networks)) == toset(["10.0.21.0/24", "10.0.22.0/24"])
    error_message = "The UI tasks admit a network other than the allowed operator networks, or a port other than 8080."
  }
}

run "an_acm_frontend_terminates_tls_at_the_nlb" {
  command = apply

  variables {
    frontend_acm_certificate_arn = "arn:aws:acm:us-east-1:111111111111:certificate/11111111-2222-3333-4444-555555555555"
    frontend_server_name         = "temporal.example.com"
  }

  assert {
    condition = (
      aws_lb_listener.frontend[0].protocol == "TLS" && aws_lb_listener.frontend[0].alpn_policy == "HTTP2Only" &&
      aws_lb_listener.frontend[0].ssl_policy == "ELBSecurityPolicy-TLS13-1-2-Res-FIPS-2023-04" &&
      aws_lb_target_group.frontend[0].protocol == "TLS"
    )
    error_message = "The ACM frontend is not terminated under the FIPS policy with HTTP/2 and re-encrypted."
  }

  assert {
    condition     = endswith(aws_lb_target_group.frontend[0].name, "-temporal-tls")
    error_message = "The TLS target group shares its name with the TCP one, so a mode switch cannot create it before the other is deleted."
  }

  assert {
    condition = one([
      for variable in jsondecode(aws_ecs_task_definition.server[0].container_definitions)[1].environment :
      variable.value if variable.name == "TEMPORAL_TLS_FRONTEND_SERVER_NAME"
    ]) == "internode.temporal.internal"
    error_message = "Behind an ACM frontend the server does not verify its own frontend as the internode name."
  }
}

run "the_ui_runs_in_a_single_management_subnet" {
  command = plan

  variables {
    management_subnet_ids = ["subnet-mgmt-a"]
  }

  assert {
    condition     = length(aws_ecs_service.ui) == 1
    error_message = "The UI refuses a single management subnet."
  }
}

run "fips_mode_is_off_unless_requested" {
  command = apply

  assert {
    condition = alltrue([
      for definition in [aws_ecs_task_definition.server[0], aws_ecs_task_definition.admin_tools[0], aws_ecs_task_definition.ui[0]] :
      alltrue([for container in jsondecode(definition.container_definitions) : !contains([for variable in try(container.environment, []) : variable.name], "GODEBUG")])
    ])
    error_message = "A Temporal container sets GODEBUG without fips_140_mode."
  }
}

run "fips_mode_reaches_every_temporal_process" {
  command = apply

  variables {
    fips_140_mode = true
  }

  assert {
    condition = alltrue([
      for definition in [aws_ecs_task_definition.server[0], aws_ecs_task_definition.admin_tools[0], aws_ecs_task_definition.ui[0]] :
      alltrue([
        for container in jsondecode(definition.container_definitions) :
        contains([for variable in try(container.environment, []) : "${variable.name}=${variable.value}"], "GODEBUG=fips140=on")
        if container.name != "volume-permissions"
      ])
    ])
    error_message = "The server, admin-tools, or UI process does not run in FIPS 140-3 mode."
  }
}

run "worker_versioning_v1_keys_are_refused" {
  command = plan

  variables {
    dynamic_config = { "frontend.workerVersioningDataAPIs" = [{ value = true }] }
  }

  expect_failures = [var.dynamic_config]
}

run "a_publicly_trusted_acm_frontend_still_renders_an_appliable_ui_policy" {
  command = plan

  variables {
    frontend_acm_certificate_arn          = "arn:aws:acm:us-east-1:111111111111:certificate/11111111-2222-3333-4444-555555555555"
    frontend_certificate_publicly_trusted = true
  }

  assert {
    condition = alltrue(flatten([
      for policy in values(local.execution_policies) : [
        for statement in jsondecode(policy).Statement : length(statement.Resource) > 0
      ]
    ]))
    error_message = "An execution policy statement renders an empty Resource, which IAM refuses with MalformedPolicyDocument."
  }
}

run "the_server_verifies_pod_tokens_through_eks_and_platform_tokens_through_their_roles" {
  command = apply

  variables {
    token_review = {
      cluster_name               = "agentic-platform-eks"
      endpoint                   = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority_data = base64encode("CA bundle")
    }
    web_identity_issuer = "https://0123.tokens.sts.global.api.aws"
    platform_role_arns = [
      "arn:aws:iam::111111111111:role/agentic-platform-workflow-worker",
      "arn:aws:iam::111111111111:role/agentic-platform-tenant-admin",
    ]
  }

  assert {
    condition = { for variable in jsondecode(aws_ecs_task_definition.server[0].container_definitions)[1].environment : variable.name => variable.value if startswith(variable.name, "AGENTIC_AUTH_") } == {
      AGENTIC_AUTH_EKS_CLUSTER         = "agentic-platform-eks"
      AGENTIC_AUTH_EKS_ENDPOINT        = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      AGENTIC_AUTH_EKS_CA_DATA         = base64encode("CA bundle")
      AGENTIC_AUTH_WEB_IDENTITY_ISSUER = "https://0123.tokens.sts.global.api.aws"
      AGENTIC_AUTH_PLATFORM_ROLE_ARNS  = "arn:aws:iam::111111111111:role/agentic-platform-workflow-worker,arn:aws:iam::111111111111:role/agentic-platform-tenant-admin"
    }
    error_message = "The server does not verify tokens through the EKS TokenReview API and the platform roles."
  }

  assert {
    condition     = keys(aws_iam_role.task) == ["server"] && output.server_task_role_arn == aws_iam_role.task["server"].arn
    error_message = "The server has no task role of its own to sign its EKS token with, or another task has one without ECS Exec."
  }

  assert {
    condition     = endswith(jsondecode(aws_ecs_task_definition.server[0].container_definitions)[1].healthCheck.command[2], "/api/v1/system-info")
    error_message = "The server health check calls an API the authorizer refuses a caller without a token."
  }
}

run "the_admin_tools_register_the_platform_namespace_through_the_internal_frontend" {
  command = apply

  assert {
    condition = { for variable in jsondecode(aws_ecs_task_definition.admin_tools[0].container_definitions)[1].environment : variable.name => variable.value if contains(["TEMPORAL_ADDRESS", "TEMPORAL_TLS_SERVER_NAME", "PLATFORM_NAMESPACE"], variable.name) } == {
      TEMPORAL_ADDRESS         = "platform-temporal.elb.us-east-1.amazonaws.com:7236"
      TEMPORAL_TLS_SERVER_NAME = "internode.temporal.internal"
      PLATFORM_NAMESPACE       = "platform"
    }
    error_message = "The admin-tools task does not register the platform namespace through the internal frontend."
  }

  assert {
    condition = toset([for secret in jsondecode(aws_ecs_task_definition.admin_tools[0].container_definitions)[1].secrets : secret.name]) == toset([
      "SQL_USER", "SQL_PASSWORD", "TEMPORAL_TLS_CA_PEM", "TEMPORAL_TLS_CLIENT_CERT_PEM", "TEMPORAL_TLS_CLIENT_KEY_PEM",
    ])
    error_message = "The admin-tools task does not present the internode certificate to the internal frontend."
  }

  assert {
    condition = (
      aws_lb_listener.internal_frontend[0].port == 7236 && aws_lb_listener.internal_frontend[0].protocol == "TCP" &&
      aws_vpc_security_group_ingress_rule.nlb_from_admin_tools[0].referenced_security_group_id == aws_security_group.admin_tools[0].id &&
      aws_vpc_security_group_ingress_rule.nlb_from_admin_tools[0].from_port == 7236 &&
      aws_vpc_security_group_ingress_rule.server_internal_frontend_from_nlb[0].referenced_security_group_id == aws_security_group.nlb[0].id &&
      length(aws_ecs_service.server[0].load_balancer) == 2
    )
    error_message = "The internal frontend is not reachable through the NLB from the admin-tools task alone."
  }

  assert {
    condition     = toset([for balancer in output.deploy.server_load_balancers : balancer.container_port]) == toset([7233, 7236])
    error_message = "inv temporal-deploy does not receive both server load balancers to set with the task definition."
  }

  assert {
    condition     = alltrue([for rule in [aws_vpc_security_group_ingress_rule.nlb_from_clients[0]] : rule.from_port == 7233 && rule.to_port == 7233])
    error_message = "The client group reaches the internal frontend port."
  }
}

run "the_ui_reaches_the_internal_frontend_with_the_internode_certificate" {
  command = apply

  variables {
    frontend_acm_certificate_arn          = "arn:aws:acm:us-east-1:111111111111:certificate/11111111-2222-3333-4444-555555555555"
    frontend_certificate_publicly_trusted = true
    ui_allowed_cidr_blocks                = []
    ui_operator_security_group_ids        = ["sg-0jumphost"]
  }

  assert {
    condition = { for variable in jsondecode(aws_ecs_task_definition.ui[0].container_definitions)[1].environment : variable.name => variable.value if contains(["TEMPORAL_ADDRESS", "TEMPORAL_TLS_SERVER_NAME"], variable.name) } == {
      TEMPORAL_ADDRESS         = "platform-temporal.elb.us-east-1.amazonaws.com:7236"
      TEMPORAL_TLS_SERVER_NAME = "internode.temporal.internal"
    }
    error_message = "The UI does not call the internal frontend under the internode name."
  }

  assert {
    condition = toset([for secret in jsondecode(aws_ecs_task_definition.ui[0].container_definitions)[1].secrets : secret.name]) == toset([
      "TEMPORAL_TLS_CA_PEM", "TEMPORAL_TLS_CLIENT_CERT_PEM", "TEMPORAL_TLS_CLIENT_KEY_PEM",
      "TEMPORAL_UI_TLS_CERT_PEM", "TEMPORAL_UI_TLS_KEY_PEM",
    ])
    error_message = "The UI does not present the internode certificate, does not trust the CA that issued the internal frontend's, or does not serve its own certificate behind a publicly trusted frontend."
  }

  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.nlb_from_ui[0].referenced_security_group_id == aws_security_group.ui[0].id &&
      aws_vpc_security_group_ingress_rule.nlb_from_ui[0].from_port == 7236 && aws_vpc_security_group_ingress_rule.nlb_from_ui[0].to_port == 7236 &&
      aws_vpc_security_group_egress_rule.ui_to_internal_frontend[0].security_group_id == aws_security_group.ui[0].id &&
      aws_vpc_security_group_egress_rule.ui_to_internal_frontend[0].referenced_security_group_id == aws_security_group.nlb[0].id &&
      aws_vpc_security_group_egress_rule.ui_to_internal_frontend[0].from_port == 7236
    )
    error_message = "The UI tasks cannot reach the internal frontend through the NLB, or reach another port."
  }

  assert {
    condition     = aws_ecs_service.ui[0].network_configuration[0].security_groups == toset([aws_security_group.ui[0].id])
    error_message = "The UI tasks join the client group, which reaches the public frontend they no longer call."
  }

  assert {
    condition = (
      length(aws_vpc_security_group_ingress_rule.ui_from_operator_networks) == 0 &&
      aws_vpc_security_group_ingress_rule.ui_from_operator_groups[0].referenced_security_group_id == "sg-0jumphost" &&
      !coalesce(aws_ecs_service.ui[0].network_configuration[0].assign_public_ip, false)
    )
    error_message = "The UI tasks admit a source other than the operator group, or they carry a public address."
  }
}

run "the_server_reaches_the_web_identity_issuer_through_the_egress_path" {
  command = apply

  variables {
    web_identity_issuer = "https://0123.tokens.sts.global.api.aws"
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.server_to_web_identity_issuer[0].security_group_id == aws_security_group.server[0].id &&
      aws_vpc_security_group_egress_rule.server_to_web_identity_issuer[0].cidr_ipv4 == "0.0.0.0/0" &&
      aws_vpc_security_group_egress_rule.server_to_web_identity_issuer[0].from_port == 443 &&
      aws_vpc_security_group_egress_rule.server_to_web_identity_issuer[0].to_port == 443
    )
    error_message = "The server cannot fetch the web identity issuer's keys over HTTPS through the VPC's egress path."
  }
}
