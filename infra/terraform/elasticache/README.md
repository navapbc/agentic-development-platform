# elasticache

Reusable module that provisions the platform cache as ElastiCache for Valkey in the data tier. Langfuse uses it as its BullMQ job queue and its cache, so it runs with `noeviction` and an RBAC user rather than an unauthenticated default user. Nothing is created unless `create_cache = true`.

## What it provisions

- A Valkey 9.1 replication group with `num_cache_clusters` nodes, one by default. Two or more with `automatic_failover_enabled` and `multi_az_enabled` adds a replica in another Availability Zone.
- Encryption at rest with the AWS managed key or `kms_key_arn`, and TLS in transit set to `required`.
- A `valkey9` parameter group with `maxmemory-policy` set to `noeviction`, which Langfuse requires so queued jobs are never evicted.
- An RBAC user group holding one user, `langfuse` by default, with the access string `on ~* +@all` that Langfuse documents. Valkey user groups need no `default` user, so unauthenticated connections are refused.
- A Secrets Manager secret holding the user's credential as `username`, `password`, and `user_arn`, the format the `secret-store` rotation function reads.
- A security group that admits the cache port from `ingress_security_group_ids` and `ingress_cidr_blocks` and has no egress rule.
- Engine log delivery to a CloudWatch log group, and automatic snapshots kept for `snapshot_retention_days`.

## Credential lifecycle

Terraform generates the initial password with the ephemeral `aws_secretsmanager_random_password`, which calls the Secrets Manager `GetRandomPassword` API, and writes it through the write-only `passwords_wo` and `secret_string_wo` arguments, so the password never enters the plan or state. Terraform does not read the password back, so a rotation causes no drift.

The `secret-store` module attaches its rotation function to `user_secret_arn`. The function calls the ElastiCache `ModifyUser` API, so it needs no network path to the cache. A Valkey user holds up to two passwords, so each rotation keeps the current password next to the new one, and consumers that still hold the old password keep connecting until their restart. The following rotation drops the older password.

Incrementing `password_version` has Terraform write a new password and reset the user to that single password. Use it only to recover from a lost or exposed credential, and restart the consumers afterward.

## Langfuse settings

| Variable | Value |
|---|---|
| `REDIS_HOST` | `primary_endpoint_address` |
| `REDIS_PORT` | `port` |
| `REDIS_USERNAME` | `username` |
| `REDIS_AUTH` | The `password` key of `user_secret_arn`, injected as an ECS task secret |
| `REDIS_TLS_ENABLED` | `true` |

Local development runs the same engine and RBAC user over TLS with a certificate of the local CA. See [Langfuse backing services](../../../docs/operations/services.md#langfuse-backing-services).

## Usage

```hcl
module "elasticache" {
  source = "../elasticache"

  create_cache        = true
  name_prefix         = "agentic-platform"
  vpc_id              = aws_vpc.this.id
  subnet_ids          = aws_subnet.data[*].id
  ingress_cidr_blocks = ["10.0.1.0/24"]
  tags                = var.tags
}
```
