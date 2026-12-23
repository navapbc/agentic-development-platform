ARG AL2023_IMAGE

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
RUN dnf -y upgrade \
 && dnf clean all \
 && rm -rf /var/cache/dnf
LABEL org.opencontainers.image.licenses="Apache-2.0"

COPY LICENSE NOTICE /usr/share/doc/agentic-dev-platform/
COPY docker/jumphost-base/entrypoint.sh /bin/entrypoint.sh
RUN chmod 0755 /bin/entrypoint.sh

RUN cis-harden
USER 65534:65534
HEALTHCHECK NONE

ENTRYPOINT ["/bin/entrypoint.sh"]
