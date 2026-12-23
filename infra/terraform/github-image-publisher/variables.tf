variable "create_github_image_publisher" {
  description = "Create the role GitHub Actions assumes to push the platform images."
  type        = bool
  default     = false
}

variable "name_prefix" {
  description = "Prefix for resource names."
  type        = string
  default     = "agentic-platform"
}

variable "oidc_provider_arn" {
  description = "ARN of the account's GitHub OIDC provider for token.actions.githubusercontent.com. Empty creates one. An account holds one provider per URL, so pass the ARN when another stack already created it."
  type        = string
  default     = ""
}

variable "github_repository" {
  description = "The owner/name of the only repository whose workflows may assume the role."
  type        = string
  default     = "navapbc/agentic-development-platform"

  validation {
    condition     = can(regex("^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$", var.github_repository))
    error_message = "github_repository must be owner/name."
  }
}

variable "github_repository_ids" {
  description = "The numeric owner and repository IDs, for a repository whose OIDC tokens carry GitHub's immutable subject, repo:<owner>@<owner_id>/<name>@<repository_id>:ref:<ref>. Null matches the name form, repo:<owner>/<name>:ref:<ref>. Read the form a repository uses with gh api repos/<owner>/<name>/actions/oidc/customization/sub."
  type = object({
    owner_id      = number
    repository_id = number
  })
  default = null
}

variable "allowed_refs" {
  description = "The git refs whose workflow runs may assume the role, as full ref names. A trailing * matches a prefix, so refs/tags/v* admits every v tag."
  type        = list(string)
  default     = ["refs/heads/main", "refs/tags/v*"]

  validation {
    condition     = length(var.allowed_refs) > 0 && alltrue([for ref in var.allowed_refs : startswith(ref, "refs/heads/") || startswith(ref, "refs/tags/")])
    error_message = "allowed_refs must name at least one ref, each under refs/heads/ or refs/tags/."
  }
}

variable "provenance_oidc_provider_arn" {
  description = "ARN of the IAM OIDC provider of the GitHub host that runs the sign-provenance workflow, such as a GitHub Enterprise Server or GHE.com provider. The provenance-signer trust policy's condition keys follow the issuer host it names. Empty uses the provider of oidc_provider_arn."
  type        = string
  default     = ""

  validation {
    condition     = var.provenance_oidc_provider_arn == "" || can(regex("^arn:[^:]+:iam::[0-9]{12}:oidc-provider/.+$", var.provenance_oidc_provider_arn))
    error_message = "provenance_oidc_provider_arn must be empty or an IAM OIDC provider ARN such as arn:aws:iam::<account>:oidc-provider/token.actions.githubusercontent.com."
  }
}

variable "provenance_runner_environment" {
  description = "The runner type the sign-provenance workflow runs on, matched against the runner_environment claim of the customized OIDC subject. Set self-hosted only for a publisher whose release workflow runs on self-hosted runners."
  type        = string
  default     = "github-hosted"

  validation {
    condition     = contains(["github-hosted", "self-hosted"], var.provenance_runner_environment)
    error_message = "provenance_runner_environment must be github-hosted or self-hosted."
  }
}

variable "provenance_environment" {
  description = "GitHub environment the sign-provenance job runs in, whose protection rules, such as required reviewers and a v* tag policy, approve each release before the job starts. The provenance-signer trust then requires that environment in place of the refs/tags/v* ref, and the PROVENANCE_ENVIRONMENT repository variable must name it. Empty signs without an environment."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[A-Za-z0-9._-]*$", var.provenance_environment))
    error_message = "provenance_environment must be empty or a GitHub environment name of letters, digits, dots, hyphens, and underscores."
  }
}

variable "repository_arns" {
  description = "ARNs of the ECR repositories the role may push to, the platform image repositories."
  type        = list(string)
  default     = []
}

variable "signing_profile_arn" {
  description = "ARN of the AWS Signer profile the role signs the platform images with. Empty grants no signing."
  type        = string
  default     = ""
}

variable "config_store" {
  description = "The tenant config bucket and its KMS key. The publish role then prunes platform/image_exceptions.yaml and reads every tenant's image_exceptions.yaml for the daily review, and the image-exception role is created to write platform/image_exceptions.yaml. Null grants neither."
  type = object({
    bucket_arn  = string
    kms_key_arn = string
  })
  default = null
}

variable "exception_environment" {
  description = "The GitHub environment the image-exception workflow runs in. The image-exception role trusts only jobs of this environment, whose required reviewers approve each exception."
  type        = string
  default     = "image-exception"

  validation {
    condition     = !strcontains(var.exception_environment, "*") && !strcontains(var.exception_environment, "?")
    error_message = "exception_environment must not hold * or ?, because the customized subject is matched with StringLike, which would expand them to other environments."
  }
}

variable "exception_ref" {
  description = "The full git ref whose image-exception runs may assume the image-exception role, matched against the ref claim of the job's OIDC token. A job in an environment carries the environment in its sub claim and the branch it runs on only in its ref claim."
  type        = string
  default     = "refs/heads/main"

  validation {
    condition     = (startswith(var.exception_ref, "refs/heads/") || startswith(var.exception_ref, "refs/tags/")) && !strcontains(var.exception_ref, "*")
    error_message = "exception_ref must name one ref under refs/heads/ or refs/tags/, without a wildcard, because the trust policy compares it with StringEquals."
  }
}

variable "pull_repository_arns" {
  description = "ECR repository ARNs the image-exception role may pull from to scan an image, besides repository_arns, such as the pull-through cache repositories."
  type        = list(string)
  default     = []
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
