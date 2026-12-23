variable "create_bucket" {
  description = "Master toggle. When false the module provisions nothing."
  type        = bool
  default     = false
}

variable "name_prefix" {
  description = "Prefix for the bucket and policy names."
  type        = string
}

variable "kms_key_arn" {
  description = "KMS key ARN of the bucket's default encryption, for an object whose writer names no key. A tenant worker names its own tenant's key and never uses this one. Empty uses SSE-S3 AES256."
  type        = string
  default     = ""
}

variable "tenant_key_tag_key" {
  description = "Tag whose value names the tenant a KMS key belongs to. A worker uses only a key whose tag equals its own tenant_tag_key principal tag."
  type        = string
  default     = "tenant"
}

variable "tenant_tag_key" {
  description = "Principal tag whose value names the tenant a worker role serves. A role may read and write only under tenants/<value>/."
  type        = string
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
