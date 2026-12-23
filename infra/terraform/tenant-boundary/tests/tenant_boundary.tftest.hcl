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
}

variables {
  name_prefix = "agentic-platform"
}

run "disabled_module_creates_nothing" {
  command = plan

  assert {
    condition     = length(aws_iam_policy.boundary) == 0 && length(aws_iam_policy.abac) == 0 && length(aws_iam_policy.database_connect) == 0
    error_message = "The disabled module planned policies."
  }
}

run "the_boundary_denies_iam_and_changes_to_the_tenant_tags" {
  command = plan

  variables {
    create_tenant_boundary = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.boundary[0].policy).Statement : s if s.Sid == "DenyIam"]).Effect == "Deny" &&
      one([for s in jsondecode(aws_iam_policy.boundary[0].policy).Statement : s if s.Sid == "DenyIam"]).Action == "iam:*"
    )
    error_message = "The boundary does not deny every IAM action."
  }

  assert {
    condition = (
      contains(one([for s in jsondecode(aws_iam_policy.boundary[0].policy).Statement : s if s.Sid == "DenyTenantTagChanges"]).Action, "iam:TagRole") &&
      contains(one([for s in jsondecode(aws_iam_policy.boundary[0].policy).Statement : s if s.Sid == "DenyTenantTagChanges"]).Action, "sts:TagSession") &&
      length(setsubtract(
        ["tenant", "tenant-role"],
        one([for s in jsondecode(aws_iam_policy.boundary[0].policy).Statement : s if s.Sid == "DenyTenantTagChanges"]).Condition["ForAnyValue:StringEquals"]["aws:TagKeys"],
      )) == 0
    )
    error_message = "The boundary does not deny TagRole and TagSession on the tenant and tenant-role keys."
  }

  assert {
    condition     = aws_iam_policy.boundary[0].name == "agentic-platform-tenant-boundary"
    error_message = "The boundary name is not the one the provisioner attaches by name."
  }
}

run "the_abac_policy_matches_the_principal_tenant_to_the_resource_tenant" {
  command = plan

  variables {
    create_tenant_boundary = true
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "ReadTheOwnTenantSecrets"]).Resource == "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/tenants/*" &&
      one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "ReadTheOwnTenantSecrets"]).Condition.StringEquals["aws:ResourceTag/tenant"] == "$${aws:PrincipalTag/tenant}"
    )
    error_message = "The ABAC policy does not limit tenant secrets to the principal's own tenant."
  }

  assert {
    condition = (
      toset(one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "ReadTheOwnTenantSecrets"]).Condition.StringEquals["aws:PrincipalTag/tenant-role"]) == toset(["worker", "review"]) &&
      one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "ReadTheGatewaySecretsOfTheOwnTenant"]).Condition.StringEquals["aws:PrincipalTag/tenant-role"] == "gateway" &&
      toset(one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "ReadTheGatewaySecretsOfTheOwnTenant"]).Resource) == toset([
        for name in ["mcp-gateway-token", "github-token", "jira-api-token", "jira-pat", "repo-intelligence-token"] :
        "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/tenants/*/${name}-??????"
      ])
    )
    error_message = "The ABAC policy reads every own-tenant secret for a role class other than worker and review, or the MCP gateway reads a secret it does not mount."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "PublishToTheOwnTenantAlertTopic"]).Resource == "arn:aws:sns:us-east-1:111111111111:agentic-platform-tenant-*-alerts" &&
      one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "PublishToTheOwnTenantAlertTopic"]).Condition.StringEquals["aws:ResourceTag/tenant"] == "$${aws:PrincipalTag/tenant}" &&
      one([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if s.Sid == "PublishToTheOwnTenantAlertTopic"]).Condition.StringEquals["aws:PrincipalTag/tenant-role"] == "worker" &&
      length([for s in jsondecode(aws_iam_policy.abac[0].policy).Statement : s if contains(flatten([s.Action]), "sns:Publish")]) == 1
    )
    error_message = "A tenant worker may publish to an alert topic other than its own tenant's."
  }
}

run "a_tenant_role_connects_to_the_database_only_as_its_own_tenant_user" {
  command = plan

  variables {
    create_tenant_boundary = true
    database_resource_id   = "cluster-ABC"
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.database_connect[0].policy).Statement : s if s.Sid == "ConnectAsTheOwnTenantDatabaseUser"]).Action == "rds-db:connect" &&
      one([for s in jsondecode(aws_iam_policy.database_connect[0].policy).Statement : s if s.Sid == "ConnectAsTheOwnTenantDatabaseUser"]).Resource == "arn:aws:rds-db:us-east-1:111111111111:dbuser:cluster-ABC/tenant_$${aws:PrincipalTag/tenant}"
    )
    error_message = "The database policy admits a database user other than the principal tenant's own login role."
  }

  assert {
    condition = (
      length(jsondecode(aws_iam_policy.database_connect[0].policy).Statement) == 1 &&
      toset(one(jsondecode(aws_iam_policy.database_connect[0].policy).Statement).Condition.StringEquals["aws:PrincipalTag/tenant-role"]) == toset(["worker", "review", "gateway"])
    )
    error_message = "The database policy admits a role class other than the worker, review worker, and MCP gateway."
  }
}
