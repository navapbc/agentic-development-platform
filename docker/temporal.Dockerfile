# syntax=docker/dockerfile:1

# The Temporal server built on Amazon Linux 2023 from docker/temporal-server, whose main is
# upstream's with this platform's ClaimMapper and Authorizer, against the release TEMPORAL_VERSION
# names, with the Go cryptographic module GOFIPS140 names, so GODEBUG=fips140=on runs it on that
# module. The server runs the internal frontend, so its own system worker keeps working while the
# public frontend authorizes every call.

ARG AL2023_IMAGE
ARG RDS_CA_BUNDLE_URL=https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
ARG RDS_CA_BUNDLE_SHA256=90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS go
USER root
ARG GO_VERSION=1.27.5
ARG GO_SHA256_AMD64=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
ARG GO_SHA256_ARM64=6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb
ARG TARGETARCH
RUN dnf -y install tar gzip git gawk grep \
 && dnf clean all \
 && case "${TARGETARCH}" in amd64) sum="${GO_SHA256_AMD64}" ;; arm64) sum="${GO_SHA256_ARM64}" ;; *) exit 1 ;; esac \
 && curl -fsSLo /tmp/go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-${TARGETARCH}.tar.gz" \
 && echo "${sum}  /tmp/go.tgz" | sha256sum -c - \
 && tar -C /usr/local -xzf /tmp/go.tgz \
 && rm /tmp/go.tgz
ENV PATH=/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    CGO_ENABLED=0 \
    GOTOOLCHAIN=local

FROM go AS healthprobe
ARG GOFIPS140=v1.0.0
WORKDIR /src
COPY docker/healthprobe/ ./
RUN GOFIPS140="${GOFIPS140}" go build -trimpath -ldflags="-s -w" -o /out/healthprobe .

# The embedded template takes one TEMPORAL_TLS_REQUIRE_CLIENT_AUTH for the internode and the
# frontend listeners. The deployed server requires client certificates on internode traffic
# only, so the frontend listener reads its own variable.
FROM go AS server
ARG TEMPORAL_VERSION=v1.33.0
ARG GOFIPS140=v1.0.0
RUN git clone --quiet --depth 1 --branch "${TEMPORAL_VERSION}" https://github.com/temporalio/temporal /src
WORKDIR /src
RUN mkdir -p /out \
 && awk '/requireClientAuth:/ { seen++; if (seen == 2) sub(/TEMPORAL_TLS_REQUIRE_CLIENT_AUTH/, "TEMPORAL_TLS_FRONTEND_REQUIRE_CLIENT_AUTH") } { print }' \
      common/config/config_template_embedded.yaml > /out/platform-config.yaml \
 && [ "$(grep -c TEMPORAL_TLS_FRONTEND_REQUIRE_CLIENT_AUTH /out/platform-config.yaml)" = 1 ] \
 && cp docker/scripts/sh/entrypoint.sh /out/entrypoint.sh
WORKDIR /server
COPY docker/temporal-server/go.mod docker/temporal-server/go.sum ./
RUN grep -q "go.temporal.io/server ${TEMPORAL_VERSION}\$" go.mod \
 && go mod download
COPY docker/temporal-server/ ./
RUN GOFIPS140="${GOFIPS140}" go build -trimpath -tags disable_grpc_modules -ldflags="-s -w" \
      -o /out/temporal-server .

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS rds-ca
USER root
ARG RDS_CA_BUNDLE_URL
ARG RDS_CA_BUNDLE_SHA256
RUN mkdir /out \
 && curl -fsSLo /out/rds-global-bundle.pem "${RDS_CA_BUNDLE_URL}" \
 && echo "${RDS_CA_BUNDLE_SHA256}  /out/rds-global-bundle.pem" | sha256sum -c -

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
LABEL org.opencontainers.image.licenses="MIT"
RUN dnf -y upgrade \
 && dnf -y install gawk hostname tzdata shadow-utils \
 && groupadd --gid 1000 temporal \
 && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /etc/temporal --shell /sbin/nologin temporal \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
COPY --from=server --chmod=0555 /out/temporal-server /usr/local/bin/temporal-server
COPY --from=server --chmod=0555 /out/entrypoint.sh /etc/temporal/entrypoint.sh
COPY --from=server --chmod=0444 /out/platform-config.yaml /etc/temporal/platform-config.yaml
COPY --from=healthprobe /out/healthprobe /usr/local/bin/healthprobe
COPY --from=rds-ca --chmod=0444 /out/rds-global-bundle.pem /etc/ssl/rds-global-bundle.pem
COPY --chmod=0555 docker/temporal-server-start.sh /etc/temporal/platform-start.sh
WORKDIR /etc/temporal
RUN cis-harden
USER temporal
ENV USE_INTERNAL_FRONTEND=1 \
    TEMPORAL_SERVICES=frontend,internal-frontend,history,matching,worker
HEALTHCHECK --interval=15s --timeout=10s --start-period=30s --retries=15 CMD ["/usr/local/bin/healthprobe", "http://127.0.0.1:7243/api/v1/system-info"]
CMD ["/etc/temporal/entrypoint.sh"]
