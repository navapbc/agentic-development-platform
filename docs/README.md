# Documentation

The guides below take a deployment from a fresh clone to a running platform, locally or in AWS. The references describe each part of the platform and every config file.

## Setup

| Guide | What it covers |
| --- | --- |
| [Local setup](setup/local.md) | The host tools, the first-time setup on Docker Desktop or Colima, and verifying the stack |
| [AWS setup](setup/aws.md) | Deploying the infrastructure, publishing the images, verifying the tenant boundary, and tearing it down |
| [Bedrock connectivity](setup/bedrock.md) | Reaching Amazon Bedrock from a workstation and from the cluster |
| [Local to AWS mapping](local-to-aws-mapping.md) | Where each local setting and credential lives in AWS |
| [Release verification](release-verification.md) | The release upgrade and verification runbook |

## Images

| Guide | What it covers |
| --- | --- |
| [Image presets](images/presets.md) | The four presets, the image dimensions each one sets, and how a deployment and a tenant tighten them |
| [Custom sandbox images](images/custom-images.md) | Extending a catalog image, the sandbox contract, the preflight, and `inv image-push` |
| [Build provenance](images/provenance.md) | Catalog and tenant provenance, release tags, the release guards, and forks |
| [Image reuse and local publishing](images/reuse-and-publishing.md) | Pulling published images on a reload, and the local daily publish run |
| [Image governance](image-governance.md) | The image policy, the scan gate, signatures, and the finding exceptions |
| [Runtime profiles](runtime-profiles.md) | The catalog profiles, tenant profiles, and the images each one runs |

## Configuration

| Reference | What it covers |
| --- | --- |
| [Config files](config/README.md) | Every config file, who owns it, and where it is documented |
| [Platform and integration configuration](config/configuration.md) | The platform settings, integration credentials, and the ticket and source-control backends |
| [Tenants](config/tenants.md) | Tenants, their config bundles, and their limits |
| [Tenant config bundles](tenant-config.md) | Publishing, validating, and pinning a tenant's bundle |
| [Configurable gates](config/gates.md) | The gates a run evaluates |
| [Gate engine](gate-engine.md) | Gate engine images and their policies |

## Operations

| Guide | What it covers |
| --- | --- |
| [Operating the platform](operations/everyday.md) | Everyday commands, security scanning, recovering a stuck intake, and troubleshooting |
| [Services and ports](operations/services.md) | The services the stack runs, their ports, and the cluster workloads |
| [Worker builds and releases](operations/builds-and-releases.md) | Build versioning, and parked runs following a release |
| [Inbound webhooks and CI](operations/webhooks.md) | How GitHub and Jira deliveries reach the platform |
| [Slack escalation](slack-escalation.md) | Alerts, gate decisions, and Redo in Slack |
| [Operator remedies](operator-remedies.md) | The remedies an operator applies to a parked or failed run |
| [Demos](operations/demos.md) | The demo tasks |

## Architecture and security

| Reference | What it covers |
| --- | --- |
| [Architecture](architecture.md) | The local and AWS deployments and their connections |
| [Change publication](change-publication.md) | How a run's change reaches its repository |
| [Review verdict signing](review-verdict-signing.md) | Signing and verifying review verdicts |
| [Authored identity signing](authored-identity-signing.md) | Signing the commits a run authors |
| [Authored identity coupling evaluation](authored-identity-coupling-evaluation.md) | The evaluation behind the authored identity design |
| [FedRAMP control inheritance](fedramp-control-inheritance.md) | The controls the platform inherits and provides |
| [FedRAMP Moderate hardening design](fedramp-medium-hardening-design.md) | The hardening design behind those controls |

## Ticket stores

| Reference | What it covers |
| --- | --- |
| [Rebar S3 ticket store](rebar-s3-ticket-store.md) | The rebar ticket store in S3 |
| [Rebar ticket API](rebar-ticket-api.md) | The ticket API the store serves |
| [Ticket store credentials](tickets-store-credentials.md) | The credentials the store uses |
| [Jira sync setup](jira-sync-setup.md) | Syncing a Jira project with the store |
