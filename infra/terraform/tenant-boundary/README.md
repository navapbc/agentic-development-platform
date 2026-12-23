# tenant-boundary

Reusable module that creates the permissions boundary every tenant role carries and the shared ABAC policy that admits a tenant principal to its own tenant's secrets. Nothing is created unless `create_tenant_boundary = true`.

## What it provisions

- `<name_prefix>-tenant-boundary`, output as `boundary_policy_arn`. It allows what the role's identity policies grant and denies every `iam:` action, and `iam:TagRole`, `iam:UntagRole`, and `sts:TagSession` on the keys `tenant`, `tenant-role`, and `tenant-config-reader`. A session tag overrides the role tag of the same key, so the `sts:TagSession` deny keeps a tenant principal from passing another tenant's name when it assumes a role.
- `<name_prefix>-tenant-abac`, output as `abac_policy_arn`. It lets a principal tagged `tenant-role` `worker` or `review` read the secrets under `<name_prefix>/tenants/` and decrypt through Secrets Manager with the keys whose `tenant` tag equals the principal's own `tenant` tag.
- `<name_prefix>-tenant-database-connect`, output as `database_connect_policy_arn`. It lets a principal tagged `tenant-role` `worker`, `review`, or `gateway` call `rds-db:connect` only as the database user `tenant_<tenant>` of its own `tenant` tag, on the Aurora cluster `database_resource_id` names. That user is the tenant's login role in the platform database, a member of `tenant_runtime` whose row-level security policies admit only the tenant's rows.

## Tags

Every tenant role carries `tenant=<tenant>` and `tenant-role=<class>`, and every class except `upload` carries `tenant-config-reader=<tenant>`. The classes, output as `role_classes`, are `worker`, `review`, `gateway`, `verifier`, `upload`, `image-creation`, and `ticket-store`. Only the provisioner sets these tags, and the boundary keeps a tenant role from changing them. The tenant-admin management plane creates the `upload` role at onboarding, and the tenant's people assume it to upload the tenant's configuration and secrets, which it writes and never reads. The platform secret policies of the `secret-store` module match `tenant-role` together with the role name pattern `<cluster>-tenant-*`.

## Tests

`tests/tenant_boundary.tftest.hcl` plans the module against a mocked provider and asserts that the boundary denies IAM actions and changes to the tenant tags, that the ABAC policy compares the resource tenant with the principal tenant for the worker and review classes only, and that the database policy admits only the principal tenant's own database user. Run it with `inv terraform-test`.
