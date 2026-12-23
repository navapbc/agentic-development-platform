# Image presets

A deployment's image policy, `image_policy.yaml`, names one preset. The preset sets every image dimension at once, and the deployment and each tenant may tighten a trust dimension but never loosen it. The preset table lives in [image_policy.py](../../services/integration/image_policy.py), and [Image governance](../image-governance.md) describes the rest of the policy, the admitted repositories, the scan gate, the signatures, and the finding exceptions.

## The presets

| Preset | Reference form | Signature required | Provenance required | Scan gate | Low-churn source |
| --- | --- | --- | --- | --- | --- |
| `platform-development` | tag | no | no | `off` | `published-or-local` |
| `client-development` | tag | no | no | `off` | `local` |
| `staging` | tag | yes | no | `inspector` | `published` |
| `production` | digest | yes | yes | `inspector` | `published` |

- `platform-development` is for a platform engineer's workstation. It admits tags and pulls each low-churn image from the platform's ECR when one matching the local sources is published, as [Image reuse and local publishing](reuse-and-publishing.md) describes.
- `client-development` is for a workstation without access to the platform's ECR. It admits tags and builds every image locally.
- `staging` admits tags and requires the AWS Signer signature of the image's owner, the platform's profile for a catalog image and the tenant's profile for a tenant image. Images the local publish run pushes carry the platform's non-production signature, so staging admits them.
- `production` requires a digest, a signature, and build provenance on every catalog image, as [Build provenance](provenance.md) describes. No workstation produces provenance, so production admits only catalog images a release run built.

## The dimensions

| Dimension | Key in `image_policy.yaml` | Values, loosest first |
| --- | --- | --- |
| Reference form | `references` | `tag`, `digest` |
| Signature requirement | `signatures.verification` | `false`, `true` |
| Provenance requirement | `provenance.required` | `false`, `true` |
| Scan gate | `scan.gate` | `off`, `inspector` |
| Low-churn source | `sources.low_churn` | `published-or-local`, `local`, `published`, in no order |

A key the policy writes beside the preset applies when it is at least as strict as the preset's value, and a looser value refuses the policy with the dimension named. The low-churn source sits outside the strictness order, because it governs how a workstation obtains images and not which images are trusted, so a deployment may set it to any value.

- `published-or-local` pulls each low-churn image from ECR when a published tag carries the content hash of the local sources, and builds it locally otherwise.
- `local` builds every image locally.
- `published` names a deployment that runs only published images, as every deployment in AWS does. A workstation reload under it builds locally, because only `published-or-local` turns on the lookup.

## Tags resolved per run

Under a preset that admits tags, each run resolves every tagged image reference to a digest when it starts, in the same activity that records the run's models, and records the digests with the run's config pin. Every pod the run starts names the recorded digest, so a tag that moves during a run changes nothing for that run. A resolution failure is retried, and a run whose retries are exhausted fails at start naming the image. A run started before the upgrade has no recorded digests and runs its bundle's references, which are digests.

The worker re-resolves the tagged references of every run parked at a gate each `IMAGE_WATCH_SECONDS`, 300 by default. When a digest moved, the park's Slack message is refreshed to offer Redo, and Redo resolves the tags again, so a tag that moved twice lands on its newest digest. A resolution failure at Redo leaves the run parked and posts the reason.

## Where the preset is set

On a workstation, `config/local/image_policy.yaml` names the preset. The template `config/local/image_policy.yaml.example` names `platform-development`. A workstation whose `image_policy.yaml` predates the presets keeps the behavior it had until it adds the line below.

```yaml
preset: platform-development
```

In AWS, the `image_policy_preset` variable of the `private-bedrock` root writes the preset into the generated policy. It defaults to null, which writes no preset. `staging` and `production` need `image_scanning_enabled` and `image_signature_verification` set to true, and the plan refuses those presets otherwise.

## Without a preset

A policy that names no preset keeps the behavior from before the presets existed. Every image reference needs an `@sha256:` digest, `signatures.verification` and `scan.gate` keep the values the file writes, no provenance is required, and every image builds locally.

## Tightening for a tenant

A tenant's bundle may hold `image_policy_tenant.yaml`, which tightens the trust dimensions for that tenant alone. It sets any of `references`, `signatures.verification`, `provenance.required`, and `scan.gate`, and a value looser than the deployment's policy refuses the bundle. It may not set `preset`, `sources.low_churn`, or `provenance.catalog_publisher`, which only the deployment's policy sets.

```yaml
config_version: 1
references: digest
provenance:
  required: true
  tenant_images:
    required: true
    repository: example-org/example-images
    workflow: .github/workflows/publish.yml
    ref: refs/tags/v*
```

The two provenance requirements are independent. `provenance.required` requires provenance on the catalog images the tenant's runs use, against the deployment's catalog publisher. `provenance.tenant_images.required` requires provenance on the tenant's own images, against the publisher the `tenant_images` block declares, as [Build provenance](provenance.md#tenant-provenance) describes.

## Images that carry no provenance

Images pulled through the pull-through caches, under the `<name_prefix>-<upstream>/` prefixes the policy lists in `caches`, and images from any repository `registries` admits, carry neither a platform signature nor provenance. Neither requirement applies to them under any preset, including production.
