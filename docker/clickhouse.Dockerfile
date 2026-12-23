# syntax=docker/dockerfile:1

# ClickHouse for Langfuse on Amazon Linux 2023. The server binary, its configuration, and its
# entrypoint come from the pinned upstream release image, whose Ubuntu packages stay behind.
# CLICKHOUSE_IMAGE_MODE selects the stage. The platform compiles no ClickHouse, so build installs
# the same release binary that release does.

ARG AL2023_IMAGE
ARG CLICKHOUSE_IMAGE=docker.io/clickhouse/clickhouse-server:26.9.25.15@sha256:19bfacb135479a892551a8155cfbbc8211aedf2aa888cd91950b9ee7e76cc7e3
ARG CLICKHOUSE_IMAGE_MODE=release

FROM ${CLICKHOUSE_IMAGE} AS clickhouse-upstream

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS clickhouse-release
USER root
LABEL org.opencontainers.image.licenses="Apache-2.0"
RUN dnf -y upgrade \
 && dnf -y install bash grep findutils glibc-langpack-en wget shadow-utils \
 && groupadd --system --gid 101 clickhouse \
 && useradd --system --uid 101 --gid 101 --home-dir /nonexistent --shell /sbin/nologin clickhouse \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
COPY --from=clickhouse-upstream /usr/bin/clickhouse /usr/bin/clickhouse
COPY --from=clickhouse-upstream /etc/clickhouse-server /etc/clickhouse-server
COPY --from=clickhouse-upstream /entrypoint.sh /entrypoint.sh
RUN for tool in server client keeper local format compressor extract-from-config; do \
      ln -s /usr/bin/clickhouse "/usr/bin/clickhouse-${tool}"; \
    done \
 && mkdir -p /var/lib/clickhouse /var/log/clickhouse-server /docker-entrypoint-initdb.d \
 && chown clickhouse:clickhouse /var/lib/clickhouse /var/log/clickhouse-server \
 && chmod 0777 /var/lib/clickhouse

FROM clickhouse-release AS clickhouse-build

FROM clickhouse-${CLICKHOUSE_IMAGE_MODE}
RUN cis-harden
USER 101:101
ENV LANG=en_US.UTF-8 \
    TZ=UTC \
    CLICKHOUSE_CONFIG=/etc/clickhouse-server/config.xml
EXPOSE 8123 9000 9009
VOLUME /var/lib/clickhouse
HEALTHCHECK --interval=5s --timeout=5s --start-period=1s --retries=10 CMD ["wget", "--no-verbose", "--tries=1", "--spider", "http://localhost:8123/ping"]
ENTRYPOINT ["/entrypoint.sh"]
