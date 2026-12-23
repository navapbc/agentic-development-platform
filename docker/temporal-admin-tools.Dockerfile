# syntax=docker/dockerfile:1

# The Temporal admin tools the platform runs, built from their release tags on Amazon Linux 2023
# with the Go cryptographic module GOFIPS140 names: temporal-sql-tool and the PostgreSQL schemas
# for the schema step, the temporal CLI for the namespace step, and tdbg for an operator.

ARG AL2023_IMAGE
ARG RDS_CA_BUNDLE_URL=https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
ARG RDS_CA_BUNDLE_SHA256=90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b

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

FROM go AS tools
ARG TEMPORAL_VERSION=v1.33.0
ARG GOFIPS140=v1.0.0
RUN git clone --quiet --depth 1 --branch "${TEMPORAL_VERSION}" https://github.com/temporalio/temporal /src
WORKDIR /src
RUN for tool in sql:temporal-sql-tool tdbg:tdbg; do \
      GOFIPS140="${GOFIPS140}" go build -trimpath -tags disable_grpc_modules -ldflags="-s -w" \
        -o "/out/${tool#*:}" "./cmd/tools/${tool%%:*}" || exit 1; \
    done \
 && mkdir -p /out/schema \
 && cp -r schema/postgresql /out/schema/postgresql

FROM go AS cli
ARG TEMPORAL_CLI_VERSION=v1.11.0
ARG GOFIPS140=v1.0.0
RUN git clone --quiet --depth 1 --branch "${TEMPORAL_CLI_VERSION}" https://github.com/temporalio/cli /src
WORKDIR /src
RUN GOFIPS140="${GOFIPS140}" go build -trimpath \
      -ldflags="-s -w -X github.com/temporalio/cli/internal/temporalcli.Version=${TEMPORAL_CLI_VERSION#v}" \
      -o /out/temporal ./cmd/temporal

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
 && dnf -y install tzdata shadow-utils \
 && groupadd --gid 1000 temporal \
 && useradd --uid 1000 --gid 1000 --create-home --shell /sbin/nologin temporal \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
COPY --from=tools --chmod=0555 /out/temporal-sql-tool /out/tdbg /usr/local/bin/
COPY --from=cli --chmod=0555 /out/temporal /usr/local/bin/temporal
COPY --from=tools /out/schema /etc/temporal/schema
COPY --from=rds-ca --chmod=0444 /out/rds-global-bundle.pem /etc/ssl/rds-global-bundle.pem
COPY --chmod=0555 docker/temporal-admin-tools.sh /usr/local/libexec/temporal-admin-tools.sh
RUN cis-harden
USER temporal
HEALTHCHECK NONE
ENTRYPOINT ["/bin/sh", "/usr/local/libexec/temporal-admin-tools.sh"]
CMD ["schema"]
