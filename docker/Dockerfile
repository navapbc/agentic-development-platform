# syntax=docker/dockerfile:1

ARG AL2023_IMAGE
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85

FROM ${UV_IMAGE} AS uv

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS build
USER root
RUN dnf -y install python3.14 git tar gzip \
 && dnf clean all
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON=/usr/bin/python3.14 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE NOTICE alembic.ini ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --extra worker --no-install-project


COPY services ./services
COPY adapters ./adapters
COPY schemas ./schemas
COPY database ./database
COPY scripts ./scripts
COPY observability ./observability
COPY openhands ./openhands
COPY vendor ./vendor
COPY config/platform ./config/platform

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --extra worker


FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS rds-ca
USER root
ARG RDS_CA_BUNDLE_URL=https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
ARG RDS_CA_BUNDLE_SHA256=90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b
RUN mkdir /out \
 && curl -fsSLo /out/rds-global-bundle.pem "${RDS_CA_BUNDLE_URL}" \
 && echo "${RDS_CA_BUNDLE_SHA256}  /out/rds-global-bundle.pem" | sha256sum -c -

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
LABEL org.opencontainers.image.licenses="Apache-2.0"
RUN dnf -y upgrade \
 && dnf -y install python3.14 git openssh-clients tar shadow-utils \
 && useradd --create-home --uid 10001 appuser \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLATFORM_IN_CONTAINER=1 \
    BIND_HOST=0.0.0.0 \
    PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
COPY --from=rds-ca --chmod=0444 /out/rds-global-bundle.pem /etc/ssl/rds-global-bundle.pem
COPY --from=build /opt/venv /opt/venv
COPY --from=build /app /app
WORKDIR /app
ARG AGENT_BUILD_ID=0.3.0
ENV AGENT_BUILD_ID=${AGENT_BUILD_ID}
COPY --chmod=0555 docker/platform-entrypoint.sh /usr/local/bin/platform-entrypoint
RUN cis-harden
USER appuser
# The HEALTHCHECK probes the default CMD. Every other role declares its own probe where it runs.
ENV HEALTH_HEARTBEAT_FILE=/tmp/worker.heartbeat
HEALTHCHECK --interval=30s --timeout=10s --start-period=180s --retries=3 CMD ["python", "-m", "services.healthcheck", "heartbeat", "/tmp/worker.heartbeat", "--max-age", "60"]
ENTRYPOINT ["/usr/local/bin/platform-entrypoint"]
CMD ["python", "-m", "services.orchestration.worker"]
