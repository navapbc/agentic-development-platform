# syntax=docker/dockerfile:1

ARG AL2023_IMAGE
ARG GO_COMPONENTS_IMAGE

FROM ${GO_COMPONENTS_IMAGE:?set_to_the_go_components_image} AS go-components

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS go
USER root
ARG GO_VERSION=1.27.5
ARG GO_SHA256_AMD64=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
ARG GO_SHA256_ARM64=6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb
ARG TARGETARCH
RUN dnf -y install tar gzip unzip git \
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
WORKDIR /src
COPY docker/healthprobe/ ./
RUN go build -trimpath -ldflags="-s -w" -o /out/healthprobe .

FROM scratch
LABEL org.opencontainers.image.licenses="Apache-2.0"
COPY --from=go /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt
COPY --from=go-components /opa /opa
COPY --from=healthprobe /out/healthprobe /usr/local/bin/healthprobe
USER 1000:1000
ENTRYPOINT ["/opa"]
CMD ["run"]
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 CMD ["/usr/local/bin/healthprobe", "http://127.0.0.1:8181/health"]
