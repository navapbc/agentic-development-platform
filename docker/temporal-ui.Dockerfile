# syntax=docker/dockerfile:1

# The Temporal UI server built from the ui-server release tag, which carries the built web
# assets, on Amazon Linux 2023 with the Go cryptographic module GOFIPS140 names.

ARG AL2023_IMAGE

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS go
USER root
ARG GO_VERSION=1.27.5
ARG GO_SHA256_AMD64=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
ARG GO_SHA256_ARM64=6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb
ARG TARGETARCH
RUN dnf -y install tar gzip git \
 && dnf clean all \
 && case "${TARGETARCH}" in amd64) sum="${GO_SHA256_AMD64}" ;; arm64) sum="${GO_SHA256_ARM64}" ;; *) exit 1 ;; esac \
 && curl -fsSLo /tmp/go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-${TARGETARCH}.tar.gz" \
 && echo "${sum}  /tmp/go.tgz" | sha256sum -c - \
 && tar -C /usr/local -xzf /tmp/go.tgz \
 && rm /tmp/go.tgz
ENV PATH=/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    CGO_ENABLED=0 \
    GOTOOLCHAIN=local

FROM go AS ui
ARG TEMPORAL_UI_VERSION=v2.60.1
ARG GOFIPS140=v1.0.0
RUN git clone --quiet --depth 1 --branch "${TEMPORAL_UI_VERSION}" https://github.com/temporalio/ui-server /src
WORKDIR /src
RUN GOFIPS140="${GOFIPS140}" go build -trimpath -ldflags="-s -w" -o /out/ui-server ./cmd/server \
 && cp config/docker.yaml /out/docker.yaml

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
LABEL org.opencontainers.image.licenses="MIT"
RUN dnf -y upgrade \
 && dnf -y install tzdata shadow-utils \
 && groupadd --gid 1000 temporal \
 && useradd --uid 1000 --gid 1000 --create-home --shell /sbin/nologin temporal \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
WORKDIR /home/ui-server
COPY --from=ui --chmod=0555 /out/ui-server ./ui-server
COPY --from=ui /out/docker.yaml ./config/docker.yaml
COPY --chmod=0555 docker/temporal-ui-start.sh /usr/local/libexec/temporal-ui-start.sh
ENV TEMPORAL_CLOUD_UI=false
RUN cis-harden
USER temporal
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 CMD curl -fsS -o /dev/null --cacert "${TEMPORAL_UI_RUNTIME_DIR}/ca.pem" --resolve "${TEMPORAL_UI_SERVER_NAME}:${TEMPORAL_UI_PORT:-8080}:127.0.0.1" "https://${TEMPORAL_UI_SERVER_NAME}:${TEMPORAL_UI_PORT:-8080}/api/v1/settings"
ENTRYPOINT ["/usr/local/libexec/temporal-ui-start.sh"]
