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
  mock_data "aws_elb_service_account" {
    defaults = { arn = "arn:aws:iam::127311923021:root" }
  }
  mock_data "aws_ec2_managed_prefix_list" {
    defaults = { id = "pl-63a5400a" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/app/agentic-platform-internal/1" }
  }
  mock_resource "aws_lb_listener" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:listener/app/agentic-platform-internal/1/2" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/agentic-platform/3" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/agentic-platform-role" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:111111111111:key/services" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/ecs/agentic-platform-platform/x" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { arn = "arn:aws:ecr:us-east-1:111111111111:repository/agentic-platform/platform" }
  }
  mock_resource "aws_efs_file_system" {
    defaults = { arn = "arn:aws:elasticfilesystem:us-east-1:111111111111:file-system/fs-1", id = "fs-1" }
  }
  mock_resource "aws_efs_access_point" {
    defaults = { arn = "arn:aws:elasticfilesystem:us-east-1:111111111111:access-point/fsap-1", id = "fsap-1" }
  }
  mock_resource "aws_ecs_task_definition" {
    defaults = { arn = "arn:aws:ecs:us-east-1:111111111111:task-definition/agentic-platform-x:1" }
  }
}

override_resource {
  target = aws_security_group.internal_client
  values = { id = "sg-0internalclient" }
}

variables {
  name_prefix                  = "agentic-platform"
  create_container_services    = true
  vpc_id                       = "vpc-1"
  application_subnet_ids       = ["subnet-app-a", "subnet-app-b"]
  management_subnet_ids        = ["subnet-mgmt-a"]
  data_subnet_ids              = ["subnet-data-a", "subnet-data-b"]
  endpoints_security_group_id  = "sg-0endpoints"
  access_log_bucket            = "agentic-platform-access-logs-111111111111"
  internal_acm_certificate_arn = "arn:aws:acm:us-east-1:111111111111:certificate/11111111-2222-3333-4444-555555555555"
  cluster_arn                  = "arn:aws:ecs:us-east-1:111111111111:cluster/agentic-platform-ecs"
  platform_image               = "111111111111.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/platform:0.3.0.1-abc-arm64@sha256:1"
  repo_intelligence_image      = "111111111111.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/repo-intelligence:0.3.0-def-arm64@sha256:2"
  database_host                = "agentic-platform.cluster-abc.us-east-1.rds.amazonaws.com"
  database_cidr_blocks         = ["10.0.11.0/24", "10.0.12.0/24"]
  database_app_secret_arn      = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/database/platform_app-a"
  database_migrator_secret_arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/database/platform_migrator-b"
  secret_kms_key_arn           = "arn:aws:kms:us-east-1:111111111111:key/secrets"
  secret_arns = {
    litellm_master_key        = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/generated/litellm-master-key-d"
    slack_platform_action_key = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/generated/slack-platform-action-key-g"
  }
  temporal = {
    endpoint                 = "agentic-platform-temporal-1.elb.us-east-1.amazonaws.com:7233"
    server_name              = "frontend.temporal.internal"
    ca_secret_arn            = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/temporal/tls-ca-f"
    ca_kms_key_arn           = "arn:aws:kms:us-east-1:111111111111:key/temporal"
    client_security_group_id = "sg-0temporalclient"
  }
  environment_config = { "tickets.yaml" = "backend: rebar\n" }
  platform_ca_pem    = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
}

run "no_images_create_no_service" {
  command = plan

  variables {
    platform_image = ""
  }

  assert {
    condition     = length(aws_ecs_service.platform) == 0 && length(aws_ecs_task_definition.workload) == 0 && output.deploy == null
    error_message = "A service was planned without its image."
  }
}

run "every_task_injects_secrets_by_arn_and_holds_none" {
  command = apply

  assert {
    condition = alltrue([
      for name, definition in aws_ecs_task_definition.workload : alltrue([
        for container in jsondecode(definition.container_definitions) :
        container.readonlyRootFilesystem && alltrue([
          for variable in try(container.environment, []) :
          !can(regex("(?i)password|secret_key|private key|signing_key", variable.name)) && !can(regex("PRIVATE KEY", variable.value))
        ])
      ])
    ])
    error_message = "A task definition holds a secret value or a writable root filesystem."
  }

  assert {
    condition = alltrue([
      for name in ["workflow-worker", "db-migrate", "schedule-bootstrap"] :
      contains([for variable in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].environment : "${variable.name}=${variable.value}"], "PGSSLMODE=verify-full") &&
      !strcontains(one([for variable in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].environment : variable.value if variable.name == "DATABASE_URL"]), "@")
    ])
    error_message = "A database client does not verify the server certificate, or carries credentials in DATABASE_URL."
  }

  assert {
    condition = (
      [for secret in jsondecode(aws_ecs_task_definition.workload["db-migrate"].container_definitions)[1].secrets : secret.valueFrom if secret.name == "PGPASSWORD"] ==
      ["${var.database_migrator_secret_arn}:password::"] &&
      [for secret in jsondecode(aws_ecs_task_definition.workload["workflow-worker"].container_definitions)[1].secrets : secret.valueFrom if secret.name == "PGPASSWORD"] ==
      ["${var.database_app_secret_arn}:password::"]
    )
    error_message = "db-migrate does not run as the migrator role, or a service runs as it."
  }
}

run "every_task_reads_the_repository_list_at_the_checkouts_path" {
  command = apply

  assert {
    condition = alltrue([
      for name, definition in aws_ecs_task_definition.workload : alltrue([
        contains([for variable in jsondecode(definition.container_definitions)[1].environment : "${variable.name}=${variable.value}"], "REPOSITORY_ROOT=/repositories"),
        contains([for variable in jsondecode(definition.container_definitions)[1].environment : variable.name], "PLATFORM_ENV_CONFIG"),
        !contains([for variable in jsondecode(definition.container_definitions)[1].environment : variable.name], "ENVIRONMENT"),
      ])
    ])
    error_message = "A task does not find the repositories at the checkouts path, does not receive the platform config, or receives the ENVIRONMENT setting every process refuses."
  }
}

run "each_execution_role_reads_only_its_secrets" {
  command = apply

  assert {
    condition = (
      toset(one([for statement in jsondecode(aws_iam_role_policy.workload_execution["workflow-worker"].policy).Statement : statement.Resource if statement.Sid == "ReadTheInjectedSecrets"])) ==
      toset([var.database_app_secret_arn, var.temporal.ca_secret_arn]) &&
      toset(one([for statement in jsondecode(aws_iam_role_policy.workload_execution["db-migrate"].policy).Statement : statement.Resource if statement.Sid == "ReadTheInjectedSecrets"])) ==
      toset([var.database_migrator_secret_arn])
    )
    error_message = "An execution role reads a secret its task does not inject."
  }

  assert {
    condition     = alltrue([for statement in jsondecode(aws_iam_role_policy.workload_execution["repo-intelligence"].policy).Statement : statement.Sid != "ReadTheInjectedSecrets"])
    error_message = "repo-intelligence reads a secret."
  }
}

run "no_review_worker_runs_on_ecs_and_only_the_index_writers_write_the_index" {
  command = apply

  assert {
    condition = (
      !contains(keys(aws_ecs_task_definition.workload), "review-worker") &&
      length([for name in keys(aws_ecs_service.platform) : name if startswith(name, "review-worker")]) == 0 &&
      !contains(keys(aws_iam_role.workload_task), "review-worker") &&
      !contains(keys(aws_iam_role.workload_execution), "review-worker") &&
      !contains(keys(output.deploy.versioned_services), "review-worker") &&
      !contains(keys(output.secret_readers), "review_signing_key") &&
      !contains(keys(output.secret_readers), "review_attestation_secret")
    )
    error_message = "The module plans a review worker, its roles, or its secret readers, and each tenant's review worker runs on EKS."
  }

  assert {
    condition     = toset(keys(aws_iam_role_policy.workload_task)) == toset(["workflow-worker", "schedule-bootstrap", "repo-intelligence", "repo-index-worker"])
    error_message = "A task role grants AWS actions to a task that calls none."
  }

  assert {
    condition     = one([for statement in jsondecode(aws_iam_role_policy.workload_task["repo-index-worker"].policy).Statement : statement.Action if statement.Sid == "MountIndex"]) == ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
    error_message = "The index worker cannot write the index."
  }
}

run "each_service_joins_only_the_groups_it_needs" {
  command = apply

  assert {
    condition = (
      contains(aws_ecs_service.platform["workflow-worker-blue"].network_configuration[0].security_groups, "sg-0temporalclient") &&
      !contains(aws_ecs_service.platform["workflow-worker-blue"].network_configuration[0].security_groups, "sg-0internalclient") &&
      !contains(aws_ecs_service.platform["repo-intelligence"].network_configuration[0].security_groups, "sg-0temporalclient")
    )
    error_message = "A service joins a group it does not call through, or misses one it does."
  }

  assert {
    condition     = length([for key, rule in aws_vpc_security_group_egress_rule.workload_to_database : key if startswith(key, "repo-")]) == 0
    error_message = "A repository-intelligence task can reach the database."
  }

  assert {
    condition = (
      !contains(keys(aws_ecs_task_definition.workload), "coordination") &&
      !contains(keys(aws_lb_target_group.internal), "coordination") &&
      !contains(keys(aws_iam_role.workload_task), "coordination")
    )
    error_message = "The module plans an ECS coordination service, and the coordination service runs on EKS."
  }
}

run "the_temporal_clients_present_web_identity_tokens_for_the_temporal_audience" {
  command = apply

  assert {
    condition = alltrue([
      for name in ["workflow-worker", "schedule-bootstrap"] :
      contains([for variable in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].environment : "${variable.name}=${variable.value}"], "TEMPORAL_WEB_IDENTITY_AUDIENCE=temporal") &&
      [for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement.Condition["ForAllValues:StringEquals"]["sts:IdentityTokenAudience"] if statement.Action == "sts:GetWebIdentityToken"] == [["temporal"]]
    ])
    error_message = "A Temporal client requests no web identity token for the Temporal audience, or one for another audience."
  }

  assert {
    condition     = toset(output.temporal_platform_role_arns) == toset([for name in ["workflow-worker", "schedule-bootstrap"] : aws_iam_role.workload_task[name].arn])
    error_message = "The roles Temporal admits as platform identities are not the task roles of the Temporal clients."
  }
}

run "each_temporal_worker_has_a_blue_and_a_green_slot" {
  command = apply

  assert {
    condition = toset(keys(aws_ecs_service.platform)) == toset([
      "workflow-worker-blue", "workflow-worker-green",
      "repo-intelligence", "repo-index-worker",
    ])
    error_message = "A Temporal worker lacks a slot, or another service has slots."
  }

  assert {
    condition = (
      output.deploy.versioned_services["workflow-worker"].slots == { blue = "agentic-platform-workflow-worker-blue", green = "agentic-platform-workflow-worker-green" } &&
      aws_ecs_service.platform["workflow-worker-green"].desired_count == 0
    )
    error_message = "The deploy output does not name both slots, or a slot starts before inv platform-deploy."
  }
}

run "the_workspace_admits_tls_and_access_points_only" {
  command = apply

  assert {
    condition = (
      jsondecode(aws_efs_file_system_policy.workspace[0].policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false" &&
      jsondecode(aws_efs_file_system_policy.workspace[0].policy).Statement[1].Effect == "Deny" &&
      aws_efs_file_system.workspace[0].encrypted
    )
    error_message = "The workspace file system admits clients without TLS or outside its access points, or is unencrypted."
  }

  assert {
    condition = (
      jsondecode(aws_efs_file_system_policy.workspace[0].policy).Statement[1].Condition == { Null = { "elasticfilesystem:AccessPointArn" = "true" } } &&
      contains(jsondecode(aws_efs_file_system_policy.workspace[0].policy).Statement[1].Action, "elasticfilesystem:ClientMount") &&
      contains(jsondecode(aws_efs_file_system_policy.workspace[0].policy).Statement[1].Action, "elasticfilesystem:ClientRootAccess")
    )
    error_message = "The workspace file system admits a mount without an access point or root access, or names the access points it admits, which refuses an access point created outside Terraform."
  }
}

run "the_workspace_admits_listed_client_groups_on_nfs" {
  command = plan

  variables {
    workspace_client_security_group_ids = ["sg-eks-cluster"]
  }

  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.workspace_from_clients[0].referenced_security_group_id == "sg-eks-cluster" &&
      aws_vpc_security_group_ingress_rule.workspace_from_clients[0].from_port == 2049 &&
      aws_vpc_security_group_ingress_rule.workspace_from_clients[0].to_port == 2049
    )
    error_message = "A listed client group is not admitted to the workspace mount targets on NFS only."
  }
}

run "a_service_without_its_inputs_is_refused" {
  command = plan

  variables {
    database_app_secret_arn = ""
  }

  expect_failures = [terraform_data.services_guard]
}

run "the_tenants_access_point_roots_every_tenant_workspace" {
  command = apply

  assert {
    condition     = aws_efs_access_point.workspace["tenants"].root_directory[0].path == "/tenants"
    error_message = "The tenants access point is not rooted at the path the tenant workers write."
  }

  assert {
    condition     = !contains(keys(output.platform_environment), "TENANTS")
    error_message = "The platform environment lists tenants, which only the tenant registry names."
  }
}

run "platform_settings_reach_the_platform_environment" {
  command = plan

  variables {
    platform_settings = { TICKET_BACKEND = "rebar", MAX_CONCURRENT_RUNS = "4" }
  }

  assert {
    condition     = output.platform_environment.TICKET_BACKEND == "rebar" && output.platform_environment.MAX_CONCURRENT_RUNS == "4"
    error_message = "The platform settings do not reach the platform environment."
  }
}

run "the_evidence_store_turns_on_the_object_store_with_the_pod_role" {
  command = plan

  variables {
    evidence_store = { bucket = "agentic-platform-evidence-abc", retention_days = 2555 }
  }

  assert {
    condition = (
      output.platform_environment.EVIDENCE_OBJECT_STORE_ENABLED == "true" &&
      output.platform_environment.EVIDENCE_OBJECT_STORE_BUCKET == "agentic-platform-evidence-abc" &&
      output.platform_environment.EVIDENCE_OBJECT_STORE_REGION == "us-east-1" &&
      output.platform_environment.EVIDENCE_OBJECT_LOCK_MODE == "COMPLIANCE" &&
      output.platform_environment.EVIDENCE_RETENTION_DAYS == "2555" &&
      length([for key in keys(output.platform_environment) : key if startswith(key, "EVIDENCE_OBJECT_STORE_ACCESS") || startswith(key, "EVIDENCE_OBJECT_STORE_SECRET")]) == 0
    )
    error_message = "The evidence store does not turn on the object store, or it sets access keys in place of the pod role."
  }
}

run "a_platform_setting_may_not_name_a_secret" {
  command = plan

  variables {
    platform_settings = { GITHUB_TOKEN = "x" }
  }

  expect_failures = [var.platform_settings]
}

run "a_platform_setting_may_not_override_the_module" {
  command = plan

  variables {
    platform_settings = { DATABASE_URL = "postgresql://elsewhere" }
  }

  expect_failures = [terraform_data.platform_settings_guard]
}

run "repository_intelligence_reads_each_tenant_checkouts_and_bundle" {
  command = apply

  variables {
    tenant_config_bucket_arn  = "arn:aws:s3:::agentic-platform-tenant-config-abc"
    tenant_config_kms_key_arn = "arn:aws:kms:us-east-1:111111111111:key/config"
  }

  assert {
    condition = alltrue([
      for name in ["repo-intelligence", "repo-index-worker"] :
      toset([for mount in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].mountPoints : "${mount.sourceVolume}:${mount.containerPath}:${try(mount.readOnly, false)}"]) ==
      toset(["tmp:/tmp:false", "tenants:/tenants:true", "index:/app/repository_indexes:false"])
    ])
    error_message = "Repository intelligence or the index worker does not mount the tenants root read-only in place of the checkouts."
  }

  assert {
    condition = alltrue([
      for name in ["repo-intelligence", "repo-index-worker"] : alltrue([
        for setting in ["TENANT_CONFIG_BUCKET=agentic-platform-tenant-config-abc", "PLATFORM_NAME_PREFIX=agentic-platform", "AWS_REGION=us-east-1", "AWS_USE_FIPS_ENDPOINT=true"] :
        contains([for variable in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].environment : "${variable.name}=${variable.value}"], setting)
      ])
    ])
    error_message = "Repository intelligence or the index worker does not receive the config bucket, the name prefix of the tenant token secrets, and the region."
  }

  assert {
    condition = (
      alltrue([
        for name in ["workflow-worker", "schedule-bootstrap"] :
        contains([for variable in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].environment : "${variable.name}=${variable.value}"], "TENANT_CONFIG_BUCKET=agentic-platform-tenant-config-abc")
      ]) &&
      !contains(keys(output.platform_environment), "TENANT_CONFIG_BUCKET")
    )
    error_message = "The workflow worker or the schedule-bootstrap task, whose pinned execution check reads the tenant namespaces, does not receive the config bucket that holds the tenant registry, or every platform task receives it."
  }

  assert {
    condition = (
      alltrue([for variable in jsondecode(aws_ecs_task_definition.workload["repo-intelligence"].container_definitions)[1].environment : !startswith(variable.name, "REPO_INTELLIGENCE_TOKEN")]) &&
      length(try(jsondecode(aws_ecs_task_definition.workload["repo-intelligence"].container_definitions)[1].secrets, [])) == 0 &&
      alltrue([for variable in jsondecode(aws_ecs_task_definition.workload["repo-index-worker"].container_definitions)[1].environment : !startswith(variable.name, "REPO_INTELLIGENCE_TOKEN")]) &&
      length(try(jsondecode(aws_ecs_task_definition.workload["repo-index-worker"].container_definitions)[1].secrets, [])) == 0
    )
    error_message = "Repository intelligence or the index worker receives a token, or a token secret ARN, in place of reading each tenant's token by name."
  }

  assert {
    condition = alltrue([
      for name in ["repo-intelligence", "repo-index-worker"] : alltrue([
        for statement in jsondecode(aws_iam_role_policy.workload_execution[name].policy).Statement :
        statement.Sid != "ReadTheInjectedSecrets" || alltrue([for resource in flatten([statement.Resource]) : !strcontains(resource, "repo-intelligence-token")])
      ])
    ])
    error_message = "An execution role still injects a tenant token."
  }

  assert {
    condition = alltrue([
      for name in ["repo-intelligence", "repo-index-worker"] : (
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement.Action if statement.Sid == "MountTenants"]) == ["elasticfilesystem:ClientMount"] &&
        length([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "MountCheckouts"]) == 0 &&
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "ListTheTenantBundles"]).Resource == var.tenant_config_bucket_arn &&
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "ListTheTenantBundles"]).Action == ["s3:ListBucket", "s3:ListBucketVersions"] &&
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "ListTheTenantBundles"]).Condition.StringLike["s3:prefix"] == ["tenants/*"] &&
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "ReadTheTenantBundles"]).Resource == "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*" &&
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "ReadTheTenantBundles"]).Action == ["s3:GetObject", "s3:GetObjectVersion"] &&
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "DecryptTheTenantBundles"]).Resource == "arn:aws:kms:us-east-1:111111111111:key/*" &&
        one([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if statement.Sid == "DecryptTheTenantBundles"]).Condition == {
          Null         = { "aws:ResourceTag/tenant" = "false" }
          StringEquals = { "kms:ViaService" = "s3.us-east-1.amazonaws.com" }
          StringLike = { "kms:EncryptionContext:aws:s3:arn" = [
            "arn:aws:s3:::agentic-platform-tenant-config-abc",
            "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*",
          ] }
        }
      )
    ])
    error_message = "Repository intelligence or the index worker does not mount the tenants root read-only, or reads the config bucket beyond tenants/, or decrypts a bundle with a key other than a tenant key through this bucket."
  }

  assert {
    condition     = contains(keys(aws_vpc_security_group_ingress_rule.workspace_from_workloads), "repo-intelligence") && contains(keys(aws_vpc_security_group_ingress_rule.workspace_from_workloads), "repo-index-worker")
    error_message = "The workspace mount targets do not admit NFS from repository intelligence and the index worker."
  }

  assert {
    condition     = length([for key in keys(output.secret_readers) : key if startswith(key, "repo_intelligence_token")]) == 0 && length([for key in keys(output.secret_restart_services) : key if startswith(key, "repo_intelligence_token")]) == 0
    error_message = "A tenant token reached the secret store's readers or restart services."
  }

  assert {
    condition     = output.repository_intelligence_roles.execution_role_arn != "" && output.repository_intelligence_roles.token_reader_role_arn == aws_iam_role.workload_task["repo-intelligence"].arn && length(output.repository_intelligence_roles.task_role_arns) == 2
    error_message = "The output does not name the repository intelligence execution role, its token reader task role, and the two bundle reader task roles."
  }
}

run "without_a_config_bucket_repository_intelligence_keeps_the_tenants_root" {
  command = apply

  assert {
    condition = (
      aws_efs_access_point.workspace["tenants"].root_directory[0].path == "/tenants" &&
      alltrue([
        for name in ["repo-intelligence", "repo-index-worker"] : (
          toset([for mount in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].mountPoints : "${mount.sourceVolume}:${mount.containerPath}:${try(mount.readOnly, false)}"]) ==
          toset(["tmp:/tmp:false", "tenants:/tenants:true", "index:/app/repository_indexes:false"]) &&
          !contains([for variable in jsondecode(aws_ecs_task_definition.workload[name].container_definitions)[1].environment : variable.name], "TENANT_CONFIG_BUCKET") &&
          length([for statement in jsondecode(aws_iam_role_policy.workload_task[name].policy).Statement : statement if can(regex("TenantBundles$", statement.Sid))]) == 0
        )
      ])
    )
    error_message = "Without a config bucket, the tenants access point or the repository intelligence tenants mount is gone, or a bundle read is granted, so an onboarded tenant is not indexed."
  }

  assert {
    condition = (
      !contains([for variable in jsondecode(aws_ecs_task_definition.workload["repo-intelligence"].container_definitions)[1].environment : variable.name], "REPO_INTELLIGENCE_TOKEN_SECRET_ARNS") &&
      length([for statement in jsondecode(aws_iam_role_policy.workload_task["repo-intelligence"].policy).Statement : statement if can(regex("TenantTokens$", statement.Sid))]) == 0
    )
    error_message = "Repository intelligence receives a token secret map or reads a token by ARN."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["repo-intelligence"].policy).Statement : statement.Resource if statement.Sid == "ReadTheTenantTokensByName"]) ==
      "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/tenants/*/repo-intelligence-token-??????" &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["repo-intelligence"].policy).Statement : statement if statement.Sid == "DecryptTheTenantTokensByAlias"]).Condition["ForAnyValue:StringLike"]["kms:ResourceAliases"] == "alias/agentic-platform-tenant-*" &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["repo-intelligence"].policy).Statement : statement if statement.Sid == "DecryptTheTenantTokensByAlias"]).Condition.StringLike["kms:EncryptionContext:SecretARN"] ==
      "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/tenants/*/repo-intelligence-token-??????" &&
      alltrue([for statement in jsondecode(aws_iam_role_policy.workload_task["repo-index-worker"].policy).Statement : !can(regex("TenantTokens", statement.Sid))])
    )
    error_message = "Repository intelligence does not read every tenant's repository intelligence token by its name and key alias, or the index worker reads one."
  }
}

run "no_task_holds_the_litellm_master_key" {
  command = apply

  variables {
    tenant_admin = {
      boundary_policy_arn  = "arn:aws:iam::111111111111:policy/agentic-platform-tenant-boundary"
      cluster_name         = "agentic-platform-eks"
      cluster_arn          = "arn:aws:eks:us-east-1:111111111111:cluster/agentic-platform-eks"
      database_resource_id = "cluster-ABC"
      deployer = {
        cluster            = "arn:aws:ecs:us-east-1:111111111111:cluster/agentic-platform-ecs"
        family             = "agentic-platform-eks-deployer"
        container          = "eks-deployer"
        security_groups    = ["sg-0deployer"]
        task_subnets       = ["subnet-mgmt-a"]
        log_group          = "/aws/ecs/agentic-platform-eks-deployer"
        execution_role_arn = "arn:aws:iam::111111111111:role/agentic-platform-eks-deployer-exec"
        task_role_arn      = "arn:aws:iam::111111111111:role/agentic-platform-eks-deployer-task"
      }
      broker_target_security_group_ids = ["sg-0eksnodes"]
    }
  }

  assert {
    condition = alltrue([
      for name, definition in aws_ecs_task_definition.workload : alltrue([
        for container in jsondecode(definition.container_definitions) :
        !contains([for secret in try(container.secrets, []) : secret.name], "LITELLM_MASTER_KEY")
      ])
    ]) && !contains(keys(output.secret_readers), "litellm_master_key")
    error_message = "An ECS task holds the LiteLLM master key, which only the tenant broker holds."
  }
}

run "the_management_plane_runs_as_a_service_of_the_platform_namespace" {
  command = apply

  variables {
    evidence_store            = { bucket = "agentic-platform-evidence-abc", retention_days = 2555, kms_key_arn = "arn:aws:kms:us-east-1:111111111111:key/evidence" }
    tenant_config_bucket_arn  = "arn:aws:s3:::agentic-platform-tenant-config"
    tenant_config_kms_key_arn = "arn:aws:kms:us-east-1:111111111111:key/config"
    tenant_admin = {
      boundary_policy_arn  = "arn:aws:iam::111111111111:policy/agentic-platform-tenant-boundary"
      role_policy_arns     = { worker = ["arn:aws:iam::111111111111:policy/agentic-platform-tenant-abac"] }
      ticket_bucket_arn    = "arn:aws:s3:::agentic-platform-tickets-111111111111"
      ticket_kms_key_arn   = "arn:aws:kms:us-east-1:111111111111:key/tickets"
      cluster_name         = "agentic-platform-eks"
      cluster_arn          = "arn:aws:eks:us-east-1:111111111111:cluster/agentic-platform-eks"
      database_resource_id = "cluster-ABC"
      deployer = {
        cluster            = "arn:aws:ecs:us-east-1:111111111111:cluster/agentic-platform-ecs"
        family             = "agentic-platform-eks-deployer"
        container          = "eks-deployer"
        security_groups    = ["sg-0deployer"]
        task_subnets       = ["subnet-mgmt-a"]
        log_group          = "/aws/ecs/agentic-platform-eks-deployer"
        execution_role_arn = "arn:aws:iam::111111111111:role/agentic-platform-eks-deployer-exec"
        task_role_arn      = "arn:aws:iam::111111111111:role/agentic-platform-eks-deployer-task"
      }
      broker_target_security_group_ids = ["sg-0eksnodes"]
    }
  }

  assert {
    condition = (
      jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].command == ["python", "-m", "services.tenant_admin.worker"] &&
      contains(keys(aws_ecs_service.platform), "tenant-admin") &&
      aws_ecs_service.platform["tenant-admin"].desired_count == 0 &&
      contains(aws_ecs_service.platform["tenant-admin"].network_configuration[0].security_groups, "sg-0temporalclient") &&
      length([for key, rule in aws_vpc_security_group_egress_rule.workload_to_database : key if startswith(key, "tenant-admin-")]) == 2 &&
      toset([for mount in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].mountPoints : "${mount.sourceVolume}:${mount.containerPath}:${try(mount.readOnly, false)}"]) ==
      toset(["tmp:/tmp:false", "tenants:/tenants:false", "index:/app/repository_indexes:false"])
    )
    error_message = "The management plane is not a service of the platform image that reaches Temporal, the database, and the tenant workspaces."
  }

  assert {
    condition = (
      length([for secret in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].secrets : secret.name if contains(["PGUSER", "PGPASSWORD"], secret.name)]) == 0 &&
      toset([
        for variable in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].environment :
        "${variable.name}=${variable.value}" if contains(["PGUSER", "DATABASE_IAM_AUTH", "TEMPORAL_WEB_IDENTITY_AUDIENCE", "TENANT_BROKER_URL"], variable.name)
      ]) == toset(["PGUSER=tenant_admin", "DATABASE_IAM_AUTH=true", "TEMPORAL_WEB_IDENTITY_AUDIENCE=temporal", "TENANT_BROKER_URL=https://tenant-broker.platform.internal:8170"]) &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Resource if statement.Sid == "ConnectAsPlatformAdmin"]) == "arn:aws:rds-db:us-east-1:111111111111:dbuser:cluster-ABC/tenant_admin" &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Condition["ForAllValues:StringEquals"]["sts:IdentityTokenAudience"] if statement.Sid == "RequestWebIdentityTokens"]) == ["temporal", "tenant-broker", "slack-posting-service"]
    )
    error_message = "The management plane receives the platform_app credentials, or does not connect as tenant_admin through IAM and present web identity tokens to Temporal and the broker."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Condition.StringEquals["iam:PermissionsBoundary"] if statement.Sid == "CreateTenantRolesUnderTheBoundary"]) == var.tenant_admin.boundary_policy_arn &&
      contains(one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Action if statement.Sid == "CreateTenantRolesUnderTheBoundary"]), "iam:CreateRole") &&
      alltrue([
        for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement :
        statement.Effect == "Deny" || !contains(flatten([statement.Action]), "iam:CreateRole") || statement.Sid == "CreateTenantRolesUnderTheBoundary"
      ]) &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Condition.ArnEquals["iam:PolicyARN"] if statement.Sid == "AttachOnlyTheSharedTenantPolicies"]) == ["arn:aws:iam::111111111111:policy/agentic-platform-tenant-abac"] &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Effect if statement.Sid == "KeepTheBoundaryOnEveryRole"]) == "Deny" &&
      alltrue([
        for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement :
        !contains(flatten([statement.Action]), "secretsmanager:GetSecretValue") || (
          statement.Sid == "ReadTenantGitHubTokensToVerifyCiRepositories" &&
          statement.Resource == "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/tenants/*/github-token-??????"
        )
      ])
    )
    error_message = "The management plane may create a role without the tenant permissions boundary, attach a policy outside the shared tenant policies, remove a boundary, or read a tenant secret other than its GitHub token."
  }

  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement :
      !contains(flatten([statement.Action]), "iam:UpdateAssumeRolePolicy") || (
        statement.Sid == "RewriteTheTrustOfTenantCiRoles" &&
        statement.Resource == "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-*-ci*" &&
        try(statement.Condition.StringEquals["aws:ResourceTag/tenant-role"], []) == ["ci", "ticket-store"]
      )
    ])
    error_message = "The management plane may rewrite the trust of a role other than a tenant's CI roles."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Condition.StringLike["s3:prefix"] if statement.Sid == "ListTenantTicketFolders"]) == ["tenants/*"] &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Resource if statement.Sid == "DeleteTenantTicketFolders"]) == "arn:aws:s3:::agentic-platform-tickets-111111111111/tenants/*" &&
      jsondecode(one([for variable in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].environment : variable.value if variable.name == "TENANT_ADMIN_AWS"])).ticket_bucket_arn == var.tenant_admin.ticket_bucket_arn &&
      alltrue([
        for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement :
        !anytrue([for resource in flatten([statement.Resource]) : startswith(resource, var.tenant_admin.ticket_bucket_arn)]) ||
        length(setintersection(toset(flatten([statement.Action])), toset(["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]))) == 0
      ]) &&
      alltrue([
        for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement :
        !contains(flatten([statement.Resource]), var.tenant_admin.ticket_kms_key_arn)
      ])
    )
    error_message = "The management plane does not list and delete the tenant folders of the platform ticket bucket, or reads or writes a ticket object or uses the ticket key."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Resource if statement.Sid == "WriteTheEvidence"]) == "arn:aws:s3:::agentic-platform-evidence-abc/*" &&
      toset(one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Resource if statement.Sid == "WriteTheTenantRegistry"])) ==
      toset(["arn:aws:s3:::agentic-platform-tenant-config/platform/tenants/*", "arn:aws:s3:::agentic-platform-tenant-config/platform/tenant-claims/*"]) &&
      one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Resource if statement.Sid == "RunTheEksDeployer"]) == "arn:aws:ecs:us-east-1:111111111111:task-definition/agentic-platform-eks-deployer:*" &&
      output.tenant_admin_role_arn == aws_iam_role.workload_task["tenant-admin"].arn
    )
    error_message = "The management plane does not write the evidence store and the tenant registry, or cannot run the eks-deployer."
  }

  assert {
    condition = (
      jsondecode(one([for variable in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].environment : variable.value if variable.name == "TENANT_ADMIN_AWS"])).deployer.tasks["eks-deployer"].task_definition == var.tenant_admin.deployer.family &&
      jsondecode(one([for variable in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].environment : variable.value if variable.name == "TENANT_ADMIN_AWS"])).boundary_policy_arn == var.tenant_admin.boundary_policy_arn
    )
    error_message = "TENANT_ADMIN_AWS does not name the eks-deployer task and the tenant permissions boundary."
  }

  assert {
    condition = jsondecode(one([for variable in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].environment : variable.value if variable.name == "TENANT_ADMIN_AWS"])).secret_readers.github_token == [aws_iam_role.workload_task["tenant-admin"].arn]
    error_message = "TENANT_ADMIN_AWS does not name the management plane as the only platform reader of the tenant GitHub tokens."
  }

  assert {
    condition = (
      toset(one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Resource if statement.Sid == "ManageTenantAlertTopics"])) == toset([
        "arn:aws:sns:us-east-1:111111111111:agentic-platform-tenant-*-alerts",
        "arn:aws:sns:us-east-1:111111111111:agentic-platform-tenant-*-alerts:*",
      ]) &&
      !contains(one([for statement in jsondecode(aws_iam_role_policy.workload_task["tenant-admin"].policy).Statement : statement.Action if statement.Sid == "ManageTenantAlertTopics"]), "sns:Publish")
    )
    error_message = "The management plane manages an SNS topic other than the tenant alert topics, or publishes to them."
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.tenant_admin_to_aws_apis[0].security_group_id == aws_security_group.workload["tenant-admin"].id &&
      aws_vpc_security_group_egress_rule.tenant_admin_to_aws_apis[0].cidr_ipv4 == "0.0.0.0/0" &&
      aws_vpc_security_group_egress_rule.tenant_admin_to_aws_apis[0].from_port == 443 &&
      aws_vpc_security_group_egress_rule.tenant_admin_to_aws_apis[0].to_port == 443
    )
    error_message = "The management plane cannot reach IAM, which has no VPC endpoint, through the VPC egress path on 443."
  }
}

run "only_the_management_plane_and_the_workflow_worker_reach_the_tenant_broker_load_balancer" {
  command = apply

  variables {
    tenant_admin = {
      boundary_policy_arn  = "arn:aws:iam::111111111111:policy/agentic-platform-tenant-boundary"
      cluster_name         = "agentic-platform-eks"
      cluster_arn          = "arn:aws:eks:us-east-1:111111111111:cluster/agentic-platform-eks"
      database_resource_id = "cluster-ABC"
      deployer = {
        cluster            = "arn:aws:ecs:us-east-1:111111111111:cluster/agentic-platform-ecs"
        family             = "agentic-platform-eks-deployer"
        container          = "eks-deployer"
        security_groups    = ["sg-0deployer"]
        task_subnets       = ["subnet-mgmt-a"]
        log_group          = "/aws/ecs/agentic-platform-eks-deployer"
        execution_role_arn = "arn:aws:iam::111111111111:role/agentic-platform-eks-deployer-exec"
        task_role_arn      = "arn:aws:iam::111111111111:role/agentic-platform-eks-deployer-task"
      }
      broker_target_security_group_ids = ["sg-0eksnodes"]
    }
  }

  assert {
    condition = (
      aws_lb.tenant_broker[0].internal && aws_lb.tenant_broker[0].load_balancer_type == "network" &&
      aws_lb_listener.tenant_broker[0].protocol == "TCP" && aws_lb_listener.tenant_broker[0].port == 8170 &&
      aws_lb_target_group.tenant_broker[0].target_type == "ip" && aws_lb_target_group.tenant_broker[0].port == 8170 &&
      aws_route53_record.tenant_broker[0].name == "tenant-broker.platform.internal" &&
      output.tenant_broker_url == "https://tenant-broker.platform.internal:8170" &&
      output.tenant_broker_target_group_arn == aws_lb_target_group.tenant_broker[0].arn
    )
    error_message = "The tenant broker's load balancer is not an internal TCP pass-through to the broker pods under its internal name."
  }

  assert {
    condition = (
      aws_lb.tenant_broker[0].security_groups == toset([aws_security_group.tenant_broker_lb[0].id]) &&
      toset([for rule in aws_vpc_security_group_ingress_rule.tenant_broker_lb_from_clients : rule.referenced_security_group_id]) ==
      toset([aws_security_group.workload["tenant-admin"].id, aws_security_group.workload["workflow-worker"].id]) &&
      aws_vpc_security_group_egress_rule.clients_to_tenant_broker_lb["workflow-worker"].security_group_id == aws_security_group.workload["workflow-worker"].id &&
      aws_vpc_security_group_egress_rule.clients_to_tenant_broker_lb["workflow-worker"].from_port == 8170 &&
      aws_vpc_security_group_ingress_rule.tenant_broker_pods_from_lb["sg-0eksnodes"].referenced_security_group_id == aws_security_group.tenant_broker_lb[0].id &&
      aws_vpc_security_group_ingress_rule.tenant_broker_pods_from_lb["sg-0eksnodes"].from_port == 8170
    )
    error_message = "The tenant broker's load balancer admits a group other than the management plane and the workflow worker, or the broker pods do not admit it on the broker port."
  }

  assert {
    condition = (
      aws_lb.slack_poster[0].internal && aws_lb_listener.slack_poster[0].port == 8161 &&
      aws_lb_target_group.slack_poster[0].port == 8161 &&
      aws_route53_record.slack_poster[0].name == "slack-poster.platform.internal" &&
      aws_vpc_security_group_ingress_rule.slack_poster_lb_from_tenant_admin[0].referenced_security_group_id == aws_security_group.workload["tenant-admin"].id &&
      length(aws_vpc_security_group_ingress_rule.slack_poster_lb_from_tenant_admin) == 1 &&
      aws_vpc_security_group_ingress_rule.slack_poster_pods_from_lb["sg-0eksnodes"].from_port == 8161 &&
      output.slack_poster_target_group_arn == aws_lb_target_group.slack_poster[0].arn &&
      contains([for variable in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].environment : "${variable.name}=${variable.value}"], "SLACK_POSTING_URL=https://slack-poster.platform.internal:8161") &&
      contains([for secret in jsondecode(aws_ecs_task_definition.workload["tenant-admin"].container_definitions)[1].secrets : "${secret.name}=${secret.valueFrom}"], "SLACK_PLATFORM_ACTION_KEY=${var.secret_arns.slack_platform_action_key}")
    )
    error_message = "The Slack posting service's management listener is not reached by the tenant-admin tasks alone through its internal load balancer."
  }

  assert {
    condition = (
      aws_lb.tenant_broker[0].access_logs[0].enabled && aws_lb.tenant_broker[0].access_logs[0].prefix == "tenant-broker" &&
      aws_lb.slack_poster[0].access_logs[0].enabled && aws_lb.slack_poster[0].access_logs[0].prefix == "slack-poster" &&
      [for statement in jsondecode(local.lb_log_policy).Statement : statement.Resource if statement.Sid == "AllowNlbLogDelivery"] == [[
        "${local.lb_log_arn}/tenant-broker/AWSLogs/${local.account_id}/*",
        "${local.lb_log_arn}/slack-poster/AWSLogs/${local.account_id}/*",
      ]]
    )
    error_message = "The tenant broker and Slack posting load balancers do not deliver access logs to their prefixes of the load balancer log bucket."
  }

  assert {
    condition = (
      jsondecode(aws_ecs_task_definition.tenant_admin_operator[0].container_definitions)[0].entryPoint == ["python", "-m", "services.tenant_admin.operator"] &&
      aws_ecs_task_definition.tenant_admin_operator[0].task_role_arn == aws_iam_role.workload_task["tenant-admin"].arn &&
      output.tenant_admin_operator.task_definition == aws_ecs_task_definition.tenant_admin_operator[0].family
    )
    error_message = "The operator one-shot does not fix its entry point to the operator command under the management plane's role."
  }

  assert {
    condition = (
      contains([for variable in jsondecode(aws_ecs_task_definition.workload["workflow-worker"].container_definitions)[1].environment : "${variable.name}=${variable.value}"], "TENANT_BROKER_URL=https://tenant-broker.platform.internal:8170") &&
      [for statement in jsondecode(aws_iam_role_policy.workload_task["workflow-worker"].policy).Statement : {
        action    = statement.Action
        audiences = statement.Condition["ForAllValues:StringEquals"]["sts:IdentityTokenAudience"]
      } if statement.Sid == "RequestTenantBrokerTokens"] == [{ action = "sts:GetWebIdentityToken", audiences = ["tenant-broker"] }] &&
      toset([for statement in jsondecode(aws_iam_role_policy.workload_task["workflow-worker"].policy).Statement : statement.Condition["ForAllValues:StringEquals"]["sts:IdentityTokenAudience"] if statement.Action == "sts:GetWebIdentityToken"]) ==
      toset([["tenant-broker"], ["temporal"]])
    )
    error_message = "The workflow worker does not reach the broker at its internal name, or may request a web identity token for an audience other than the broker's and Temporal's."
  }
}

