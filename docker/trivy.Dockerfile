# syntax=docker/dockerfile:1

# The trivy scanner image the scanner pods run. The pod runs `trivy` from PATH against the
# mounted workspace, and trivy downloads its vulnerability database at run time. TRIVY_IMAGE_MODE
# selects the stage. build installs the binary the Go components image holds, and release copies
# the binary from the pinned upstream image.

ARG AL2023_IMAGE
ARG GO_COMPONENTS_IMAGE
ARG TRIVY_IMAGE_MODE=build
ARG TRIVY_UPSTREAM_IMAGE=docker.io/aquasec/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb

FROM ${GO_COMPONENTS_IMAGE:?set_to_the_go_components_image} AS go-components

FROM ${TRIVY_UPSTREAM_IMAGE} AS trivy-upstream

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS runtime
USER root
LABEL org.opencontainers.image.licenses="Apache-2.0"
RUN dnf -y upgrade \
 && dnf -y install shadow-utils \
 && groupadd --gid 10001 trivy \
 && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/trivy --shell /sbin/nologin trivy \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf

FROM runtime AS trivy-build
COPY --from=go-components /trivy /usr/local/bin/trivy

FROM runtime AS trivy-release
COPY --from=trivy-upstream /usr/local/bin/trivy /usr/local/bin/trivy

FROM trivy-${TRIVY_IMAGE_MODE}
RUN cis-harden
USER 10001:10001
HEALTHCHECK NONE
ENTRYPOINT ["/usr/local/bin/trivy"]
