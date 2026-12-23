mock_provider "aws" {
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::111111111111:oidc-provider/token.actions.githubusercontent.com" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/agentic-platform-github-image-publisher" }
  }
  mock_resource "aws_signer_signing_profile" {
    defaults = { arn = "arn:aws:signer:us-east-1:111111111111:/signing-profiles/agentic_platform_production_abc" }
  }
}

variables {
  create_github_image_publisher = true
  oidc_provider_arn             = "arn:aws:iam::111111111111:oidc-provider/token.actions.githubusercontent.com"
  repository_arns = [
    "arn:aws:ecr:us-east-1:111111111111:repository/agentic-platform/platform",
    "arn:aws:ecr:us-east-1:111111111111:repository/agentic-platform/repo-intelligence",
  ]
}

run "disabled_creates_nothing" {
  command = plan

  variables {
    create_github_image_publisher = false
    repository_arns               = []
  }

  assert {
    condition     = length(aws_iam_role.publisher) == 0 && length(aws_iam_openid_connect_provider.github) == 0 && output.role_arn == null
    error_message = "A disabled publisher created a resource."
  }

  assert {
    condition     = length(aws_iam_role.exception) == 0 && output.exception_role_arn == null
    error_message = "A disabled publisher created the image-exception role."
  }

  assert {
    condition = (
      length(aws_iam_role.provenance_signer) == 0 && length(aws_signer_signing_profile.production) == 0 &&
      output.provenance_role_arn == null && output.provenance_signing_profile_arn == null
    )
    error_message = "A disabled publisher created the provenance signer or the production profile."
  }
}

run "without_a_config_store_neither_role_reaches_the_exceptions" {
  command = apply

  assert {
    condition = (
      length(aws_iam_role.exception) == 0 &&
      length([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement if startswith(statement.Sid, "PruneThe")]) == 0
    )
    error_message = "The module granted exception access without a config store."
  }
}

run "the_publish_role_prunes_the_platform_exceptions_and_reads_the_tenant_ones" {
  command = apply

  variables {
    config_store = {
      bucket_arn  = "arn:aws:s3:::agentic-platform-tenant-config-abc"
      kms_key_arn = "arn:aws:kms:us-east-1:111111111111:key/config"
    }
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement.Resource if statement.Sid == "PruneThePlatformExceptions"]) == "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/image_exceptions.yaml" &&
      one([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement.Action if statement.Sid == "PruneThePlatformExceptions"]) == ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"] &&
      one([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement.Resource if statement.Sid == "ReadTheImagePolicyAndTheTenantExceptions"]) == [
        "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/image_policy.yaml",
        "arn:aws:s3:::agentic-platform-tenant-config-abc/tenants/*/image_exceptions.yaml",
      ] &&
      one([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement.Condition.StringEquals["kms:ViaService"] if statement.Sid == "UseTheConfigKeyThroughS3"]) == "s3.us-east-1.amazonaws.com"
    )
    error_message = "The publish role cannot prune the platform exceptions, or reaches beyond the exceptions files."
  }

  assert {
    condition = (
      length([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement if contains(flatten([statement.Resource]), "*")]) == 0 &&
      jsonencode([for statement in jsondecode(aws_iam_role_policy.push_account_actions[0].policy).Statement : statement.Action if jsonencode(statement.Resource) == jsonencode("*") && statement.Effect == "Allow"]) == jsonencode(["ecr:GetAuthorizationToken", "inspector-scan:ScanSbom", "inspector2:ListFindings"]) &&
      length(jsondecode(aws_iam_role_policy.push_account_actions[0].policy).Statement) == 4
    )
    error_message = "The publish role holds a * statement beside the config objects, or a wildcard beyond the ECR token, the SBOM scan, and the findings read."
  }

  assert {
    condition = (
      jsonencode(one([for s in jsondecode(aws_iam_role_policy.push_account_actions[0].policy).Statement : s if s.Sid == "OnlyInTheDeploymentRegion"])) ==
      jsonencode({ Sid = "OnlyInTheDeploymentRegion", Effect = "Deny", Action = ["ecr:GetAuthorizationToken", "inspector-scan:ScanSbom", "inspector2:ListFindings"], Resource = "*", Condition = { StringNotEquals = { "aws:RequestedRegion" = "us-east-1" } } }) &&
      jsonencode(one([for s in jsondecode(aws_iam_role_policy.exception_account_actions[0].policy).Statement : s if s.Sid == "OnlyInTheDeploymentRegion"])) ==
      jsonencode({ Sid = "OnlyInTheDeploymentRegion", Effect = "Deny", Action = ["ecr:GetAuthorizationToken", "inspector-scan:ScanSbom"], Resource = "*", Condition = { StringNotEquals = { "aws:RequestedRegion" = "us-east-1" } } }) &&
      jsonencode(one([for s in jsondecode(aws_iam_role_policy.provenance_signer_account_actions[0].policy).Statement : s if s.Sid == "OnlyInTheDeploymentRegion"])) ==
      jsonencode({ Sid = "OnlyInTheDeploymentRegion", Effect = "Deny", Action = "ecr:GetAuthorizationToken", Resource = "*", Condition = { StringNotEquals = { "aws:RequestedRegion" = "us-east-1" } } })
    )
    error_message = "A publisher role can request an ECR token or scan outside the deployment region."
  }
}

run "the_exception_role_trusts_only_the_image_exception_environment_on_main" {
  command = apply

  variables {
    config_store = {
      bucket_arn  = "arn:aws:s3:::agentic-platform-tenant-config-abc"
      kms_key_arn = "arn:aws:kms:us-east-1:111111111111:key/config"
    }
    pull_repository_arns = ["arn:aws:ecr:us-east-1:111111111111:repository/agentic-platform-ecr-public/*"]
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == "repo:navapbc/agentic-development-platform:environment:image-exception" &&
      jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com" &&
      length(keys(jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[0].Condition)) == 1
    )
    error_message = "The image-exception role trusts a subject other than the image-exception environment."
  }

  assert {
    condition     = jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:ref"] == "refs/heads/main"
    error_message = "The image-exception role trusts a job of the image-exception environment on a branch other than main."
  }

  assert {
    condition = (
      length(jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement) == 2 &&
      jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[1].Principal.Federated == var.oidc_provider_arn &&
      jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[1].Condition == {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:ref" = "refs/heads/main"
        }
        StringLike = {
          "token.actions.githubusercontent.com:sub" = "repo:navapbc/agentic-development-platform:environment:image-exception:job_workflow_ref:*:runner_environment:*"
        }
      }
    )
    error_message = "The image-exception role does not accept the customized subject of the image-exception environment on main."
  }

  assert {
    condition = (
      can(regex("^${replace(replace(jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[1].Condition.StringLike["token.actions.githubusercontent.com:sub"], ".", "\\."), "*", ".*")}$", "repo:navapbc/agentic-development-platform:environment:image-exception:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/image-exception.yml@refs/heads/main:runner_environment:github-hosted")) &&
      !can(regex("^${replace(replace(jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[1].Condition.StringLike["token.actions.githubusercontent.com:sub"], ".", "\\."), "*", ".*")}$", "repo:navapbc/agentic-development-platform:ref:refs/heads/main:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/image-exception.yml@refs/heads/main:runner_environment:github-hosted"))
    )
    error_message = "The customized image-exception subject does not match the environment job, or matches a job outside the environment."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.exception[0].policy).Statement : statement.Resource if statement.Sid == "WriteThePlatformExceptions"]) == "arn:aws:s3:::agentic-platform-tenant-config-abc/platform/image_exceptions.yaml" &&
      jsonencode(one([for statement in jsondecode(aws_iam_role_policy.exception[0].policy).Statement : statement.Resource if statement.Sid == "PullThePlatformImages"])) == jsonencode(concat(var.repository_arns, var.pull_repository_arns)) &&
      length([for statement in jsondecode(aws_iam_role_policy.exception[0].policy).Statement : statement if jsonencode(statement.Resource) == jsonencode("*")]) == 0 &&
      jsonencode([for statement in jsondecode(aws_iam_role_policy.exception_account_actions[0].policy).Statement : statement.Action if jsonencode(statement.Resource) == jsonencode("*") && statement.Effect == "Allow"]) == jsonencode(["ecr:GetAuthorizationToken", "inspector-scan:ScanSbom"]) &&
      length(jsondecode(aws_iam_role_policy.exception_account_actions[0].policy).Statement) == 3
    )
    error_message = "The image-exception role writes beyond the platform exceptions file, pulls beyond the given repositories, or holds a * statement beside the config objects."
  }
}

run "the_role_trusts_only_this_repository_on_main_and_release_tags" {
  command = apply

  assert {
    condition = (
      jsondecode(aws_iam_role.publisher[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] ==
      [
        "repo:navapbc/agentic-development-platform:ref:refs/heads/main",
        "repo:navapbc/agentic-development-platform:ref:refs/tags/v*",
        "repo:navapbc/agentic-development-platform:ref:refs/heads/main:job_workflow_ref:*:runner_environment:*",
        "repo:navapbc/agentic-development-platform:ref:refs/tags/v*:job_workflow_ref:*:runner_environment:*",
      ]
    )
    error_message = "The trust policy admits a repository or ref outside main and the v tags, or does not accept both the default and the customized subject."
  }

  assert {
    condition = (
      anytrue([for pattern in jsondecode(aws_iam_role.publisher[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] : can(regex("^${replace(replace(pattern, ".", "\\."), "*", ".*")}$", "repo:navapbc/agentic-development-platform:ref:refs/heads/main:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/publish-images.yml@refs/heads/main:runner_environment:github-hosted"))]) &&
      !anytrue([for pattern in jsondecode(aws_iam_role.publisher[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] : can(regex("^${replace(replace(pattern, ".", "\\."), "*", ".*")}$", "repo:navapbc/agentic-development-platform:ref:refs/heads/feature:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/publish-images.yml@refs/heads/feature:runner_environment:github-hosted"))])
    )
    error_message = "The publisher trust does not match the customized subject on main, or matches it on another branch."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.publisher[0].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com" &&
      jsondecode(aws_iam_role.publisher[0].assume_role_policy).Statement[0].Principal.Federated == var.oidc_provider_arn
    )
    error_message = "The trust policy does not pin the STS audience or the account's GitHub provider."
  }

  assert {
    condition     = length(aws_iam_openid_connect_provider.github) == 0
    error_message = "The module created a second GitHub provider beside the one it was given."
  }
}

run "immutable_ids_trust_the_immutable_subject_only" {
  command = apply

  variables {
    github_repository_ids = { owner_id = 11320847, repository_id = 1339837798 }
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.publisher[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] ==
      [
        "repo:navapbc@11320847/agentic-development-platform@1339837798:ref:refs/heads/main",
        "repo:navapbc@11320847/agentic-development-platform@1339837798:ref:refs/tags/v*",
        "repo:navapbc@11320847/agentic-development-platform@1339837798:ref:refs/heads/main:job_workflow_ref:*:runner_environment:*",
        "repo:navapbc@11320847/agentic-development-platform@1339837798:ref:refs/tags/v*:job_workflow_ref:*:runner_environment:*",
      ]
    )
    error_message = "The trust policy does not match the immutable subject of the repository."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] ==
      ["repo:navapbc@11320847/agentic-development-platform@1339837798:ref:refs/tags/v*:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v*:runner_environment:github-hosted"]
    )
    error_message = "The provenance signer does not trust the immutable form of the customized subject."
  }
}

run "the_role_pushes_only_to_the_platform_repositories" {
  command = apply

  assert {
    condition = (
      jsonencode([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement.Resource if statement.Sid == "PushThePlatformImages"]) == jsonencode([var.repository_arns]) &&
      jsonencode([for statement in jsondecode(aws_iam_role_policy.push_account_actions[0].policy).Statement : statement.Action if jsonencode(statement.Resource) == jsonencode("*") && statement.Effect == "Allow"]) == jsonencode(["ecr:GetAuthorizationToken", "inspector-scan:ScanSbom", "inspector2:ListFindings"]) &&
      length([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement if statement.Sid == "SignThePlatformImages"]) == 0
    )
    error_message = "The role can push outside the platform repositories, holds a wildcard beyond the ECR token, the SBOM scan, and the findings read, or signs without a profile."
  }
}

run "an_empty_provider_arn_creates_the_provider" {
  command = apply

  variables {
    oidc_provider_arn = ""
  }

  assert {
    condition = (
      length(aws_iam_openid_connect_provider.github) == 1 &&
      aws_iam_openid_connect_provider.github[0].url == "https://token.actions.githubusercontent.com" &&
      aws_iam_openid_connect_provider.github[0].client_id_list == toset(["sts.amazonaws.com"])
    )
    error_message = "The module did not create the GitHub provider for the STS audience."
  }
}

run "the_role_needs_repositories_to_push_to" {
  command = plan

  variables {
    repository_arns = []
  }

  expect_failures = [aws_iam_role.publisher]
}

run "a_ref_outside_heads_and_tags_is_refused" {
  command = plan

  variables {
    allowed_refs = ["refs/pull/1/merge"]
  }

  expect_failures = [var.allowed_refs]
}

run "a_signing_profile_lets_the_role_sign_with_it_only" {
  command = apply

  variables {
    signing_profile_arn = "arn:aws:signer:us-east-1:111111111111:/signing-profiles/platform"
  }

  assert {
    condition     = one([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement.Resource if statement.Sid == "SignThePlatformImages"]) == var.signing_profile_arn
    error_message = "The role signs with another profile than the platform's."
  }
}

run "the_exception_ref_is_configurable" {
  command = apply

  variables {
    config_store = {
      bucket_arn  = "arn:aws:s3:::agentic-platform-tenant-config-abc"
      kms_key_arn = "arn:aws:kms:us-east-1:111111111111:key/config"
    }
    exception_ref = "refs/heads/release"
  }

  assert {
    condition     = jsondecode(aws_iam_role.exception[0].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:ref"] == "refs/heads/release"
    error_message = "The image-exception role ignores exception_ref."
  }
}

run "an_exception_ref_with_a_wildcard_is_refused" {
  command = plan

  variables {
    exception_ref = "refs/heads/*"
  }

  expect_failures = [var.exception_ref]
}

run "an_exception_ref_outside_heads_and_tags_is_refused" {
  command = plan

  variables {
    exception_ref = "refs/pull/1/merge"
  }

  expect_failures = [var.exception_ref]
}

run "the_provenance_signer_trusts_only_the_tagged_release_workflow_on_a_github_hosted_runner" {
  command = apply

  assert {
    condition = (
      aws_iam_role.provenance_signer[0].name == "agentic-platform-provenance-signer" &&
      length(jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement) == 1 &&
      jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Action == "sts:AssumeRoleWithWebIdentity" &&
      jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Principal.Federated == var.oidc_provider_arn &&
      jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition == {
        StringEquals = { "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com" }
        StringLike = {
          "token.actions.githubusercontent.com:sub" = ["repo:navapbc/agentic-development-platform:ref:refs/tags/v*:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v*:runner_environment:github-hosted"]
        }
      }
    )
    error_message = "The provenance signer does not require the customized subject naming sign-provenance.yml on a v tag and a github-hosted runner."
  }

  assert {
    condition = anytrue([for pattern in jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] :
    can(regex("^${replace(replace(pattern, ".", "\\."), "*", ".*")}$", "repo:navapbc/agentic-development-platform:ref:refs/tags/v0.3.0:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0:runner_environment:github-hosted"))])
    error_message = "The provenance signer refuses the release workflow on a v tag and a github-hosted runner."
  }

  assert {
    condition = !anytrue(flatten([for pattern in jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] : [
      for subject in [
        "repo:navapbc/agentic-development-platform:ref:refs/heads/main:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/heads/main:runner_environment:github-hosted",
        "repo:navapbc/agentic-development-platform:ref:refs/tags/v0.3.0:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0:runner_environment:self-hosted",
        "repo:navapbc/agentic-development-platform:ref:refs/heads/feature:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0:runner_environment:github-hosted",
        "repo:navapbc/agentic-development-platform:ref:refs/tags/v0.3.0:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/publish-images.yml@refs/tags/v0.3.0:runner_environment:github-hosted",
        "repo:navapbc/agentic-development-platform-fork:ref:refs/tags/v0.3.0:job_workflow_ref:navapbc/agentic-development-platform-fork/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0:runner_environment:github-hosted",
        "repo:other-org/other-repo:ref:refs/tags/v0.3.0:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0:runner_environment:github-hosted",
        "repo:navapbc/agentic-development-platform:ref:refs/tags/v0.3.0",
      ] : can(regex("^${replace(replace(pattern, ".", "\\."), "*", ".*")}$", subject))
    ]]))
    error_message = "The provenance signer trusts a subject on main, on a self-hosted runner, from a branch caller, from another workflow or repository, or in the default form."
  }
}

run "a_provenance_environment_replaces_the_tag_ref_in_the_signer_trust" {
  command = apply

  variables {
    provenance_environment = "release-signing"
  }

  assert {
    condition = jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition.StringLike["token.actions.githubusercontent.com:sub"] == [
      "repo:navapbc/agentic-development-platform:environment:release-signing:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v*:runner_environment:github-hosted",
    ]
    error_message = "The provenance signer does not require the release-signing environment and the tagged release workflow."
  }
}

run "a_provenance_environment_name_outside_the_github_characters_is_refused" {
  command = plan

  variables {
    provenance_environment = "release signing"
  }

  expect_failures = [var.provenance_environment]
}

run "only_the_provenance_signer_signs_with_the_production_profile" {
  command = apply

  variables {
    signing_profile_arn = "arn:aws:signer:us-east-1:111111111111:/signing-profiles/platform"
  }

  assert {
    condition = (
      aws_signer_signing_profile.production[0].platform_id == "Notation-OCI-SHA384-ECDSA" &&
      aws_signer_signing_profile.production[0].name_prefix == "agentic_platform_production_" &&
      output.provenance_signing_profile_arn == "arn:aws:signer:us-east-1:111111111111:/signing-profiles/agentic_platform_production_abc" &&
      output.provenance_role_arn == aws_iam_role.provenance_signer[0].arn
    )
    error_message = "The production profile is not a Notation profile, or the module does not output it and the provenance signer."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.provenance_signer[0].policy).Statement : statement.Resource if statement.Sid == "SignWithTheProductionProfile"]) == "arn:aws:signer:us-east-1:111111111111:/signing-profiles/agentic_platform_production_abc" &&
      one([for statement in jsondecode(aws_iam_role_policy.provenance_signer[0].policy).Statement : statement.Action if statement.Sid == "SignWithTheProductionProfile"]) == ["signer:SignPayload", "signer:GetSigningProfile"] &&
      length([for statement in jsondecode(aws_iam_role_policy.provenance_signer[0].policy).Statement : statement if contains(flatten([statement.Resource]), var.signing_profile_arn)]) == 0
    )
    error_message = "The provenance signer signs with a profile other than the production profile."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.push[0].policy).Statement : statement.Resource if statement.Sid == "SignThePlatformImages"]) == var.signing_profile_arn &&
      !strcontains(aws_iam_role_policy.push[0].policy, "agentic_platform_production_abc") &&
      !strcontains(aws_iam_role_policy.push_account_actions[0].policy, "signer:")
    )
    error_message = "The publisher role signs with the production profile or loses the non-production profile."
  }
}

run "the_provenance_signer_pushes_only_to_the_catalog_repositories" {
  command = apply

  assert {
    condition = (
      jsonencode([for statement in jsondecode(aws_iam_role_policy.provenance_signer[0].policy).Statement : statement.Resource if strcontains(jsonencode(statement.Action), "ecr:")]) == jsonencode([var.repository_arns]) &&
      contains(one([for statement in jsondecode(aws_iam_role_policy.provenance_signer[0].policy).Statement : statement.Action if statement.Sid == "PushTheCatalogImages"]), "ecr:PutImage") &&
      length([for statement in jsondecode(aws_iam_role_policy.provenance_signer[0].policy).Statement : statement if contains(flatten([statement.Resource]), "*")]) == 0 &&
      jsonencode([for statement in jsondecode(aws_iam_role_policy.provenance_signer_account_actions[0].policy).Statement : statement if statement.Effect == "Allow"]) == jsonencode([{ Sid = "EcrAuthorization", Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" }])
    )
    error_message = "The provenance signer pushes outside the catalog repositories, or holds a wildcard beyond the ECR token."
  }
}

run "a_github_enterprise_server_provider_and_a_self_hosted_runner_render_a_matching_trust" {
  command = apply

  variables {
    provenance_oidc_provider_arn  = "arn:aws:iam::111111111111:oidc-provider/ghes.example.com/_services/token"
    provenance_runner_environment = "self-hosted"
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Principal.Federated == "arn:aws:iam::111111111111:oidc-provider/ghes.example.com/_services/token" &&
      jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition == {
        StringEquals = { "ghes.example.com/_services/token:aud" = "sts.amazonaws.com" }
        StringLike = {
          "ghes.example.com/_services/token:sub" = ["repo:navapbc/agentic-development-platform:ref:refs/tags/v*:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v*:runner_environment:self-hosted"]
        }
      }
    )
    error_message = "The provenance signer does not follow the GitHub Enterprise Server issuer or the declared self-hosted runner."
  }

  assert {
    condition = (
      anytrue([for pattern in jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition.StringLike["ghes.example.com/_services/token:sub"] :
      can(regex("^${replace(replace(pattern, ".", "\\."), "*", ".*")}$", "repo:navapbc/agentic-development-platform:ref:refs/tags/v0.3.0:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0:runner_environment:self-hosted"))]) &&
      !anytrue([for pattern in jsondecode(aws_iam_role.provenance_signer[0].assume_role_policy).Statement[0].Condition.StringLike["ghes.example.com/_services/token:sub"] :
      can(regex("^${replace(replace(pattern, ".", "\\."), "*", ".*")}$", "repo:navapbc/agentic-development-platform:ref:refs/tags/v0.3.0:job_workflow_ref:navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0:runner_environment:github-hosted"))])
    )
    error_message = "The declared self-hosted runner does not match, or a github-hosted runner still matches."
  }

  assert {
    condition     = jsondecode(aws_iam_role.publisher[0].assume_role_policy).Statement[0].Principal.Federated == var.oidc_provider_arn
    error_message = "The provenance provider replaced the publisher role's GitHub provider."
  }
}

run "a_runner_environment_outside_the_github_runner_types_is_refused" {
  command = plan

  variables {
    provenance_runner_environment = "any"
  }

  expect_failures = [var.provenance_runner_environment]
}

run "a_provenance_provider_that_is_not_an_oidc_provider_is_refused" {
  command = plan

  variables {
    provenance_oidc_provider_arn = "arn:aws:iam::111111111111:role/github"
  }

  expect_failures = [var.provenance_oidc_provider_arn]
}

run "an_exception_environment_holding_a_wildcard_is_refused" {
  command = plan

  variables {
    exception_environment = "image-*"
  }

  expect_failures = [var.exception_environment]
}

run "the_push_role_names_are_the_publisher_and_provenance_signer_roles" {
  command = plan

  assert {
    condition     = jsonencode(output.push_role_names) == jsonencode([aws_iam_role.publisher[0].name, aws_iam_role.provenance_signer[0].name])
    error_message = "push_role_names does not name the publisher and provenance-signer roles."
  }
}
