# syntax=docker/dockerfile:1

ARG AL2023_IMAGE
FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS build
USER root
ARG GO_VERSION=1.27.5
ARG GO_SHA256_AMD64=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
ARG GO_SHA256_ARM64=6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb
ARG TARGETARCH
RUN dnf -y install tar gzip \
 && dnf clean all \
 && case "${TARGETARCH}" in amd64) sum="${GO_SHA256_AMD64}" ;; arm64) sum="${GO_SHA256_ARM64}" ;; *) exit 1 ;; esac \
 && curl -fsSLo /tmp/go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-${TARGETARCH}.tar.gz" \
 && echo "${sum}  /tmp/go.tgz" | sha256sum -c - \
 && tar -C /usr/local -xzf /tmp/go.tgz \
 && rm /tmp/go.tgz
ENV PATH=/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    CGO_ENABLED=0 \
    GOTOOLCHAIN=local
WORKDIR /src/tls-sidecar
COPY docker/tls-sidecar/ ./
RUN go build -trimpath -ldflags="-s -w" -o /out/tls-sidecar .
WORKDIR /src/healthprobe
COPY docker/healthprobe/ ./
RUN go build -trimpath -ldflags="-s -w" -o /out/healthprobe .

FROM scratch
LABEL org.opencontainers.image.licenses="Apache-2.0"
COPY --from=build /out/tls-sidecar /out/healthprobe /usr/local/bin/
USER 10001:10001
HEALTHCHECK NONE
ENTRYPOINT ["/usr/local/bin/tls-sidecar"]
