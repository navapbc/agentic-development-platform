variable "create_rebar_ticket_store" {
  description = "Create the platform ticket bucket and its KMS key."
  type        = bool
  default     = false
}

variable "name_prefix" {
  description = "Prefix for the bucket name and the key alias."
  type        = string
}

variable "bucket_name" {
  description = "Name of the bucket. Empty uses <name_prefix>-tickets-<account ID>."
  type        = string
  default     = ""

  validation {
    condition     = var.bucket_name == "" || can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.bucket_name))
    error_message = "bucket_name must be a valid S3 bucket name of 3 to 63 lowercase letters, digits, dots, and hyphens."
  }
}

variable "tenant_role_name_prefix" {
  description = "Prefix of the tenant roles the management plane creates, its cluster name. A tenant's ticket store roles are <prefix>-tenant-<tenant>-tickets-reader and -tickets-writer, and its ticket sync CI role is <prefix>-tenant-<tenant>-ci-tickets."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9+=,.@_-]+$", var.tenant_role_name_prefix))
    error_message = "tenant_role_name_prefix must be an IAM role name prefix without wildcards."
  }
}

variable "noncurrent_version_retention_days" {
  description = "Days a replaced bundle version stays restorable. Every push replaces the previous bundle, so this bounds how far back a bad push can be undone."
  type        = number
  default     = 90

  validation {
    condition     = var.noncurrent_version_retention_days >= 1
    error_message = "noncurrent_version_retention_days must be at least 1."
  }
}

variable "access_log_bucket" {
  description = "Target bucket for S3 server access logs, such as the bucket the access-logs module creates."
  type        = string

  validation {
    condition     = length(trim(var.access_log_bucket, " ")) > 0
    error_message = "access_log_bucket must name the bucket that receives S3 server access logs."
  }
}

variable "tags" {
  description = "Tags applied to the created resources."
  type        = map(string)
  default     = {}
}
