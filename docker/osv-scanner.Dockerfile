# syntax=docker/dockerfile:1

# The osv-scanner image the scanner pods run. It carries the OSV databases under
# /opt/osv-scanner/db, so a scan without egress still works, and a scan with egress downloads
# fresh ones into /opt/osv-scanner/fresh. OSV_SCANNER_IMAGE_MODE selects the stage. build installs
# the binary the Go components image holds, and release copies the binary from the pinned upstream
# image.

ARG AL2023_IMAGE
ARG GO_COMPONENTS_IMAGE
ARG OSV_SCANNER_IMAGE_MODE=build
ARG OSV_SCANNER_UPSTREAM_IMAGE=ghcr.io/google/osv-scanner:v2.7.1@sha256:a70ffffc2bfd33482953e5d6b64c6fcdb30239717a07b0f0d3ab2859ce3e4cde

FROM ${GO_COMPONENTS_IMAGE:?set_to_the_go_components_image} AS go-components

FROM ${OSV_SCANNER_UPSTREAM_IMAGE} AS osv-scanner-upstream

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS osv-db
USER root
RUN set -eu \
 && for ecosystem in npm PyPI Go Maven; do \
      mkdir -p "/opt/osv-scanner/db/osv-scalibr/${ecosystem}"; \
      curl -fsSLo "/opt/osv-scanner/db/osv-scalibr/${ecosystem}/all.zip" \
        "https://osv-vulnerabilities.storage.googleapis.com/${ecosystem}/all.zip"; \
    done \
 && chmod -R a+rX,go-w /opt/osv-scanner

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS runtime
USER root
LABEL org.opencontainers.image.licenses="Apache-2.0"
RUN dnf -y upgrade \
 && dnf -y install shadow-utils \
 && groupadd --gid 10001 osv-scanner \
 && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/osv-scanner --shell /sbin/nologin osv-scanner \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf

FROM runtime AS osv-scanner-build
COPY --from=go-components /osv-scanner /usr/local/bin/osv-scanner

FROM runtime AS osv-scanner-release
COPY --from=osv-scanner-upstream /osv-scanner /usr/local/bin/osv-scanner

FROM osv-scanner-${OSV_SCANNER_IMAGE_MODE}
COPY --from=osv-db /opt/osv-scanner /opt/osv-scanner
RUN install -d -o 10001 -g 10001 -m 0700 /opt/osv-scanner/fresh \
 && cis-harden
USER 10001:10001
HEALTHCHECK NONE
