variable "create_tenant_boundary" {
  description = "Create the tenant permissions boundary and the shared tenant ABAC policy."
  type        = bool
  default     = false
}

variable "name_prefix" {
  description = "Prefix of the policy names and of the tenant secret names, which take the form <name_prefix>/tenants/<tenant>/<secret>."
  type        = string
}

variable "database_resource_id" {
  description = "Resource id of the Aurora cluster a tenant role connects to through IAM database authentication, or * for any cluster of the account and region."
  type        = string
  default     = "*"
}

variable "tags" {
  description = "Tags applied to the policies."
  type        = map(string)
  default     = {}
}
