# syntax=docker/dockerfile:1

ARG AL2023_IMAGE
ARG GO_COMPONENTS_IMAGE
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85

FROM ${GO_COMPONENTS_IMAGE:?set_to_the_go_components_image} AS go-components

FROM ${UV_IMAGE} AS uv

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
RUN dnf -y upgrade \
 && dnf -y install python3.14 \
 && dnf clean all \
 && rm -rf /var/cache/dnf \
 && ln -s /usr/bin/python3.14 /usr/local/bin/python
COPY docker/eks-deployer/requirements.txt /tmp/eks-deployer-requirements.txt
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv venv --quiet --python /usr/bin/python3.14 /opt/eks-deployer/.venv \
 && VIRTUAL_ENV=/opt/eks-deployer/.venv uv pip sync --quiet --no-cache --require-hashes /tmp/eks-deployer-requirements.txt \
 && rm /tmp/eks-deployer-requirements.txt

LABEL org.opencontainers.image.licenses="Apache-2.0"

COPY --from=go-components /kubectl /usr/local/bin/kubectl
COPY --from=go-components /helm /usr/local/bin/helm
# ADD --chmod also applies its mode to the directories it creates, so they exist first.
RUN mkdir -p /opt/eks-deployer/charts /opt/eks-deployer/manifests
# The AWS Load Balancer Controller chart, vendored because DNS Firewall resolves no chart repository.
ADD --chmod=0444 --checksum=sha256:9255bf39873b6cb31106dbe61dc87c3617bff4197783b5b94381811a13f99c3c https://aws.github.io/eks-charts/aws-load-balancer-controller-3.6.2.tgz /opt/eks-deployer/charts/aws-load-balancer-controller.tgz
ARG AGENT_SANDBOX_VERSION=v1.0.14
ARG AGENT_SANDBOX_MANIFEST_SHA256=7cabe92916d420097f3f540f4b7e8b5bd93fcd38ed9a159e00e8b8a5f9489a40
ADD --chmod=0444 --checksum=sha256:${AGENT_SANDBOX_MANIFEST_SHA256} https://github.com/kubernetes-sigs/agent-sandbox/releases/download/${AGENT_SANDBOX_VERSION}/sandbox-with-extensions.yaml /opt/eks-deployer/manifests/agent-sandbox.yaml

COPY LICENSE NOTICE /usr/share/doc/agentic-dev-platform/
COPY scripts/__init__.py scripts/agent_sandbox.py scripts/kube_api.py scripts/eks_render.py scripts/tenant_render.py scripts/tenant_registry.py scripts/tenant_settings.py scripts/webhook_eks_render.py scripts/validation_job.py scripts/worker_slots.py scripts/eks_deploy_task.py scripts/eks_token.py /opt/eks-deployer/scripts/
COPY services/__init__.py services/litellm_ca.py services/process.py /opt/eks-deployer/services/
COPY deploy/kubernetes /opt/eks-deployer/deploy/kubernetes
COPY openhands/policies /opt/eks-deployer/openhands/policies
COPY config/platform/litellm-config.yaml config/platform/litellm_redaction.py /opt/eks-deployer/config/platform/
COPY config/policies /opt/eks-deployer/config/policies

WORKDIR /opt/eks-deployer
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 EKS_DEPLOYER_ROOT=/opt/eks-deployer \
    PATH=/opt/eks-deployer/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN cis-harden
USER 65534:65534
HEALTHCHECK NONE
ENTRYPOINT ["python", "-m", "scripts.eks_deploy_task"]
CMD ["deploy"]
