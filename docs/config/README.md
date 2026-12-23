# Config files

Each config file below has one owner and one reference that describes its keys. Platform files sit in `config/local/` on a workstation and in the directory `PLATFORM_ENV_CONFIG_DIR` names in AWS. Tenant files sit in the tenant's bundle, `config/local/tenants/<tenant>/` on a workstation and the tenant config bucket in AWS. [Platform and tenant files](../tenant-config.md#platform-and-tenant-files) describes which process reads each class.

## Platform settings

| File | Owner | Reference |
| --- | --- | --- |
| `config/local/platform.env` | Platform | [Configuration](configuration.md#configuration) |
| `config/local/tenants/<tenant>.env` | Tenant | [Local tenants](tenants.md#local-tenants) |

## Platform files

| File | Owner | Reference |
| --- | --- | --- |
| `image_policy.yaml` | Platform only | [Image presets](../images/presets.md), [The image policy](../image-governance.md#the-image-policy), and [Build provenance](../images/provenance.md#the-catalog-publisher) |
| `image_exceptions.yaml`, platform level | Platform only | [Finding exceptions](../image-governance.md#finding-exceptions) |
| `review-trust-root.yaml` | Platform only | [Trust-root bundle](../review-verdict-signing.md#trust-root-bundle) |
| `slack-shared-app.yaml` | Platform only | [The shared app](../slack-escalation.md#the-shared-app) |
| `tickets_isolation.yaml` | Platform only | [Rebar ticket backend](configuration.md#rebar-ticket-backend) |
| `rebar-store-aws-config` | Platform only | [Rebar ticket backend](configuration.md#rebar-ticket-backend) |
| `platform-escalation.yaml` | Platform only | [Platform administrators](configuration.md#platform-administrators) and [Platform administrators in Slack](../slack-escalation.md#platform-administrators) |
| `gates.yaml` | Platform, replaceable by the tenant | [Configurable gates](gates.md) and [gates.yaml defaults](../tenant-config.md#gatesyaml) |
| `integrations.yaml` | Platform, replaceable by the tenant | [Integration delivery modes](configuration.md#integration-delivery-modes) |
| `registries.yaml` | Platform, extended by the tenant | [Registries](../tenant-config.md#registries) and [Gate engine registries](../gate-engine.md#registries) |

## Tracked platform files

The files under `config/platform/` ship with the release and are not edited per deployment, as [Configuration](configuration.md#configuration) describes.

| File | Reference |
| --- | --- |
| `litellm-config.yaml` | [Configuration](configuration.md#configuration) |
| `rebar-review.toml` | [Rebar review gate models](configuration.md#rebar-review-gate-models) |
| `runtime-profiles.yaml` | [Runtime profiles](../runtime-profiles.md#the-catalog) |
| `gate-engines.yaml` | [Gate engine](../gate-engine.md#enabling-engines) |
| `release-floor.yaml` | [Worker builds and releases](../operations/builds-and-releases.md) |
| `temporal-dynamicconfig.yaml` | [Temporal server](../operations/services.md#temporal-server) |
| `slack-app-manifest.yaml.example`, `slack-shared-app-manifest.yaml.example` | [Creating the app](../slack-escalation.md#creating-the-app) and [Creating the shared app](../slack-escalation.md#creating-the-shared-app) |
| `config/policies/promotion.rego` | [Configurable gates](gates.md), which describes the promotion policy's inputs |

## Tenant files

| File | Reference |
| --- | --- |
| `repositories.yaml` | [Source-control repositories](configuration.md#source-control-repositories) and [repositories.yaml defaults](../tenant-config.md#repositoriesyaml) |
| `checks.yaml` | [checks.yaml defaults](../tenant-config.md#checksyaml) |
| `gate_engine.yaml` | [Gate engine](../gate-engine.md) |
| `github.yaml` | [GitHub source configuration](configuration.md#github-source-configuration) |
| `jira.yaml` | [Jira source configuration](configuration.md#jira-source-configuration) |
| `tickets.yaml` | [Rebar ticket backend](configuration.md#rebar-ticket-backend) and [Ticket store credentials](../tickets-store-credentials.md) |
| `escalation.yaml` | [escalation.yaml](../slack-escalation.md#escalationyaml) |
| `profiles.yaml` | [Tenant profiles](../runtime-profiles.md#tenant-profiles) |
| `image_exceptions.yaml`, tenant level | [Finding exceptions](../image-governance.md#finding-exceptions) |
| `image_policy_tenant.yaml` | [Tightening for a tenant](../images/presets.md#tightening-for-a-tenant) and [Tenant provenance](../images/provenance.md#tenant-provenance) |
