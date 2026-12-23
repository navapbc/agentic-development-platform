# agentic-dev-platform

A Docker-based agentic software delivery platform. Given a ticket it plans, writes code, runs tests, scans for security issues, and delivers a change against an allowlisted repository, with human approvals, a full audit trail, and observability. Parallel multi-agent execution is a design goal.

The ticket source and the source-control target are pluggable and selected independently. The platform reads work from a Jira project or a git-backed rebar ticket store, and it delivers to GitHub as a draft pull request or to a local git folder as a promoted branch with a summary and patch. See [Ticket and source-control backends](docs/config/configuration.md#ticket-and-source-control-backends).

The end goal is a hosted deployment on AWS. The Docker Compose stack in this repository is the development environment that stands the platform up on a workstation. Components are built to move to AWS without changing platform code. Inference targets Amazon Bedrock through a swappable connectivity provider, so the same code path runs in development and in the hosted environment.

This README is the entry point. The [documentation index](docs/README.md) holds the step-by-step guides, the image presets, and a reference for every config file. Contribution rules are in [CONTRIBUTING.md](CONTRIBUTING.md).

## What you will be running

The stack runs under Docker Compose and the local Kubernetes cluster, and talks to Amazon Bedrock over a connectivity provider you choose. The activity worker, the review worker, LiteLLM, and OPA run in the cluster, and everything else runs in Compose. The pieces are described in [System components](#system-components) below, and [docs/architecture.md](docs/architecture.md) diagrams the local and AWS deployments with the connections between components. Inference always passes through the LiteLLM container, which is the single path to Bedrock.

## Quick start on a workstation

[Local setup](docs/setup/local.md) walks through each step. In short:

1. Install the [prerequisites](docs/setup/local.md#prerequisites), including Docker Desktop with Kubernetes enabled, Python, and uv.
2. Copy `config/local/platform.env.example`, the platform config templates, and one tenant template, then fill in the placeholders, as [First-time setup](docs/setup/local.md#first-time-setup) lists.
3. Keep `preset: platform-development` in `config/local/image_policy.yaml`, which admits image tags and reuses the published low-churn images on a reload. [Image presets](docs/images/presets.md) describes the other presets.
4. Run `uv sync --locked --all-extras`, open the Bedrock path with `inv tunnel-start`, and start the stack with `inv local-up`.
5. Confirm the stack with `inv smoke-test`.

## Quick start in AWS

[AWS setup](docs/setup/aws.md) walks through each step. In short:

1. Apply the bootstrap root and the `infra/terraform/examples/private-bedrock` composition root with the target account's profile, as [Deploying to AWS](docs/setup/aws.md#deploying-to-aws) lists.
2. Choose the deployment's preset with `image_policy_preset`. A production deployment runs only catalog images carrying build provenance, as [Build provenance](docs/images/provenance.md) describes.
3. Publish the platform images, then onboard each tenant and publish its config bundle with `inv tenant-config-publish`.
4. Verify the tenant boundary with `inv tenant-verify-aws`.

## System components

The [architecture diagrams](docs/architecture.md) show how these components connect locally and in AWS.

| Component | Backed by | Built here |
| --- | --- | --- |
| Repository Intelligence | SCIP, Zoekt, LSP, ast-grep, coverage and build-metadata readers | The router, index worker, per-repo registry, and context package |
| Orchestration | Temporal, LangGraph | The workflows, budget caps, suspend and resume, and the write pipeline |
| Coordination | PostgreSQL | The whole component, claims, exactly-once effects, ordering, and reaping |
| Integration | Jira or rebar, GitHub or a local git folder, Jenkins, OPA | The adapters, backend selection, snapshot, recheck, and linkback |
| Review | rebar as a library | The kernel wrapper, verdict and attestation logic, and the gate |
| Agent runtime | OpenHands, LiteLLM to Bedrock | The spend and time caps, request tagging, and connectivity options |

## Repository layout

```text
config/            services/          repository_indexes/  adapters/
schemas/           database/          observability/       openhands/
fixtures/          scripts/           tests/               docker/
```

## Documentation

The [documentation index](docs/README.md) lists every guide and reference.

## License

This project is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for the license text and [NOTICE](NOTICE) for the copyright notice and third-party components.
