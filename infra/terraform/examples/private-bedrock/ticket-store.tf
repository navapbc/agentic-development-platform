# The platform ticket bucket holds each tenant's rebar ticket store under tenants/<tenant>/. The
# management plane creates each tenant's ticket store roles at onboarding, and the bucket and key
# admit them by name pattern and tag. The role name prefix is the cluster name the EKS module
# derives, written out so the kept store depends on no cluster resource at teardown.
module "ticket_store" {
  source = "../../rebar-ticket-store"

  create_rebar_ticket_store = local.tenants_enabled
  name_prefix               = var.name_prefix
  tenant_role_name_prefix   = local.tenant_role_name_prefix
  access_log_bucket         = var.access_log_bucket
  tags                      = var.tags
}
