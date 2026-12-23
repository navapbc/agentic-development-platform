# syntax=docker/dockerfile:1

ARG AL2023_IMAGE
ARG GO_COMPONENTS_IMAGE
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85

FROM ${GO_COMPONENTS_IMAGE:?set_to_the_go_components_image} AS go-components

FROM ${UV_IMAGE} AS uv

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS downloads
USER root
ARG SCIP_JAVA_VERSION=v0.14.2
ARG SCIP_JAVA_SHA256=6620a8f2af822ccfa23fbf8a852560edd05c3834dc8cf779ca507abce71586dc
ARG PHPACTOR_VERSION=2026.10.07.0
ARG PHPACTOR_SHA256=b28bf6166e016d539fc2f2aec18ef918b12590e436a6f1ccbdf30b5bbdbdb16b
ARG SCIP_RUBY_VERSION=scip-ruby-v0.5.1
ARG SCIP_RUBY_SHA256=3b0eec58c00d2c742e182fc9070a048d933ff6485098bcc3e3c8b28fbcf32c8e
RUN mkdir -p /out/bin \
 && curl -fsSLo /out/bin/scip-java "https://github.com/scip-code/scip-java/releases/download/${SCIP_JAVA_VERSION}/scip-java-${SCIP_JAVA_VERSION}" \
 && echo "${SCIP_JAVA_SHA256}  /out/bin/scip-java" | sha256sum -c - \
 && curl -fsSLo /out/bin/phpactor "https://github.com/phpactor/phpactor/releases/download/${PHPACTOR_VERSION}/phpactor.phar" \
 && echo "${PHPACTOR_SHA256}  /out/bin/phpactor" | sha256sum -c - \
 && curl -fsSLo /out/bin/scip-ruby "https://github.com/sourcegraph/scip-ruby/releases/download/${SCIP_RUBY_VERSION}/scip-ruby-x86_64-linux" \
 && echo "${SCIP_RUBY_SHA256}  /out/bin/scip-ruby" | sha256sum -c - \
 && chmod 0555 /out/bin/*

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS runtime
USER root
ARG AST_GREP_VERSION=0.51.2
ARG SCIP_PYTHON_VERSION=0.6.8
ARG SCIP_TYPESCRIPT_VERSION=0.6.2
# The TypeScript release npm resolves for the ts-node peer of scip-python. The build fails when npm
# resolves another release, so a new one is raised here and rebuilds the image.
ARG TYPESCRIPT_VERSION=7.1.2
LABEL org.opencontainers.image.licenses="Apache-2.0"
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLATFORM_IN_CONTAINER=1 \
    BIND_HOST=0.0.0.0 \
    VIRTUAL_ENV=/opt/venv \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON=/usr/bin/python3.14 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    JAVA_HOME=/usr/lib/jvm/java-21-amazon-corretto \
    PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN dnf -y upgrade \
 && dnf -y install python3.14 git nodejs24 nodejs24-npm \
      php8.4-cli php8.4-mbstring php8.4-xml java-21-amazon-corretto-devel maven-amazon-corretto21 shadow-utils \
 && npm install --global --prefix /usr/local "@ast-grep/cli@${AST_GREP_VERSION}" \
 && npm install --global --prefix /usr/local "@sourcegraph/scip-typescript@${SCIP_TYPESCRIPT_VERSION}" \
 && npm install --global --prefix /usr/local "@sourcegraph/scip-python@${SCIP_PYTHON_VERSION}" \
 && resolved="$(node -p 'require("/usr/local/lib/node_modules/@sourcegraph/scip-python/node_modules/typescript/package.json").version')" \
 && { [ "${resolved}" = "${TYPESCRIPT_VERSION}" ] || { echo "scip-python resolved TypeScript ${resolved}, not TYPESCRIPT_VERSION ${TYPESCRIPT_VERSION}" >&2; exit 1; }; } \
 && npm cache clean --force \
 && useradd --create-home --uid 10001 appuser \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
COPY --from=go-components /zoekt /zoekt-index /usr/local/bin/
COPY --from=go-components /scip /usr/local/bin/scip
COPY --from=go-components /terraform-ls /usr/local/bin/terraform-ls
COPY --from=downloads /out/bin/ /usr/local/bin/
WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
# basedpyright, a type checker in the dev extra, ships a Node runtime the service never runs.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --extra=dev --extra=storage --no-install-project \
      --no-install-package basedpyright --no-install-package nodejs-wheel-binaries
COPY services ./services
COPY adapters ./adapters
COPY schemas ./schemas
COPY database ./database
COPY scripts ./scripts
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --extra=dev --extra=storage \
      --no-install-package basedpyright --no-install-package nodejs-wheel-binaries \
 && rm /usr/local/bin/uv \
 && mkdir -p /app/repository_indexes \
 && chown -R 10001:10001 /app/repository_indexes
COPY --chmod=0555 docker/platform-entrypoint.sh /usr/local/bin/platform-entrypoint
RUN cis-harden
USER appuser
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 CMD ["python", "-m", "services.healthcheck", "http", "8120"]
ENTRYPOINT ["/usr/local/bin/platform-entrypoint"]
CMD ["python", "-m", "services.repository_intelligence.server"]
