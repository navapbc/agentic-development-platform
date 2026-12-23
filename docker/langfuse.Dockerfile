# syntax=docker/dockerfile:1

# Langfuse web and worker on Amazon Linux 2023. LANGFUSE_WEB_IMAGE_MODE and
# LANGFUSE_WORKER_IMAGE_MODE select each image's stage. build compiles the release tag, following
# the upstream web and worker Dockerfiles, with the dependency versions upstream's lockfile pins.
# release copies the application from the pinned upstream image onto Node.js 26, the major
# version upstream runs, so its prebuilt native modules keep their ABI.

ARG AL2023_IMAGE
ARG LANGFUSE_WEB_IMAGE_MODE=release
ARG LANGFUSE_WEB_UPSTREAM_IMAGE=docker.langfuse.com/langfuse/langfuse:4.97.0@sha256:ed03010e8828b168dea6d14bad61550053f6ed7f60cf5e8e6bed87346bb20e9e
ARG LANGFUSE_WORKER_IMAGE_MODE=release
ARG LANGFUSE_WORKER_UPSTREAM_IMAGE=docker.langfuse.com/langfuse/langfuse-worker:4.97.0@sha256:4082c3b1e6af8b90c26cadf6315bab8d175fec28eb02b2240f86627a1eab968c

FROM ${LANGFUSE_WEB_UPSTREAM_IMAGE} AS langfuse-web-upstream

FROM ${LANGFUSE_WORKER_UPSTREAM_IMAGE} AS langfuse-worker-upstream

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
COPY --chmod=0555 docker/al2023/go-component.sh /usr/local/bin/go-component

FROM go AS migrate
ARG GOLANG_MIGRATE_VERSION=v4.19.1
ARG GOFIPS140=v1.0.0
ENV GOFIPS140=${GOFIPS140}
RUN GOBIN=/out go install -trimpath -tags clickhouse -ldflags="-s -w" \
      "github.com/golang-migrate/migrate/v4/cmd/migrate@${GOLANG_MIGRATE_VERSION}"

FROM go AS dumb-init
ARG DUMB_INIT_VERSION=v1.2.5
ARG DUMB_INIT_SHA256_AMD64=e874b55f3279ca41415d290c512a7ba9d08f98041b28ae7c2acb19a545f1c4df
ARG DUMB_INIT_SHA256_ARM64=b7d648f97154a99c539b63c55979cd29f005f88430fb383007fe3458340b795e
ARG TARGETARCH
RUN case "${TARGETARCH}" in \
      amd64) arch=x86_64; sum="${DUMB_INIT_SHA256_AMD64}" ;; \
      arm64) arch=aarch64; sum="${DUMB_INIT_SHA256_ARM64}" ;; \
      *) exit 1 ;; \
    esac \
 && curl -fsSLo /out/dumb-init --create-dirs \
      "https://github.com/Yelp/dumb-init/releases/download/${DUMB_INIT_VERSION}/dumb-init_${DUMB_INIT_VERSION#v}_${arch}" \
 && echo "${sum}  /out/dumb-init" | sha256sum -c - \
 && chmod 0555 /out/dumb-init

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS source
USER root
ARG LANGFUSE_VERSION=v4.97.0
ARG LANGFUSE_PNPM_VERSION=12.23.0
ARG LANGFUSE_TURBO_VERSION=2.11.9
RUN dnf -y install nodejs24 nodejs24-npm git tar gzip gcc gcc-c++ make \
      python3 findutils \
 && dnf clean all \
 && npm install --global --prefix /usr/local "turbo@${LANGFUSE_TURBO_VERSION}" "pnpm@${LANGFUSE_PNPM_VERSION}"
ENV NEXT_TELEMETRY_DISABLED=1
RUN git clone --quiet --depth 1 --branch "${LANGFUSE_VERSION}" https://github.com/langfuse/langfuse /app
WORKDIR /app

FROM source AS web-prune
RUN turbo prune web --docker \
 && mkdir /build \
 && cp -r out/json/. /build/ \
 && cp out/pnpm-lock.yaml out/pnpm-workspace.yaml /build/
WORKDIR /build

FROM web-prune AS web-build
RUN pnpm install --frozen-lockfile \
 && cp -r /app/out/full/. /build/ \
 && cp /app/scripts/docker/prune-node-modules.sh /usr/local/bin/prune-node-modules \
 && node ./packages/shared/clickhouse/scripts/prepare-migrations.mjs materialize ./packages/shared/clickhouse/migrations \
 && chmod 755 ./packages/shared/clickhouse/migrations/clustered ./packages/shared/clickhouse/migrations/unclustered \
 && rm -f ./web/src/middleware.ts
RUN mkdir -p ./scripts/vitest \
 && cp /app/scripts/vitest/ci-reporter.ts ./scripts/vitest/ci-reporter.ts
ENV pnpm_config_verify_deps_before_run=false \
    DOCKER_BUILD=1 \
    NEXT_MANUAL_SIG_HANDLE=true \
    CI=true
RUN NODE_OPTIONS='--max-old-space-size-percentage=75' turbo run build --filter=web... \
 && find ./web/.next/standalone -type f -name '*.nft.json' -delete \
 && sh /usr/local/bin/prune-node-modules ./web/.next/standalone/node_modules

FROM source AS prisma-cli
ARG LANGFUSE_PRISMA_VERSION=6.19.3
RUN mkdir -p /opt/prisma-cli \
 && printf '{"private":true,"dependencies":{"prisma":"%s"}}' "${LANGFUSE_PRISMA_VERSION}" \
      > /opt/prisma-cli/package.json \
 && npm install --prefix /opt/prisma-cli --omit=dev --no-fund --no-audit \
 && rm -rf /opt/prisma-cli/node_modules/prisma/prisma-client /opt/prisma-cli/node_modules/prisma/build/public \
 && sh /app/scripts/docker/prune-node-modules.sh /opt/prisma-cli/node_modules

FROM source AS worker-build
ARG RUST_VERSION=1.98.0
ARG RUST_SHA256_AMD64=aa30409afa67bd1ada244cefd82c7980e6a65bc113bb978e934b2413c75e3900
ARG RUST_SHA256_ARM64=5fbb4282403046d52a4672765c6761a809bf9f33e699b17e6eb7a93ab7770cc3
ARG CARGO_ABOUT_VERSION=0.9.2
ARG CARGO_AUDITABLE_VERSION=0.7.7
ARG TARGETARCH
RUN case "${TARGETARCH}" in \
      amd64) triple=x86_64-unknown-linux-gnu; sum="${RUST_SHA256_AMD64}" ;; \
      arm64) triple=aarch64-unknown-linux-gnu; sum="${RUST_SHA256_ARM64}" ;; \
      *) exit 1 ;; \
    esac \
 && curl -fsSLo /tmp/rust.tar.gz "https://static.rust-lang.org/dist/rust-${RUST_VERSION}-${triple}.tar.gz" \
 && echo "${sum}  /tmp/rust.tar.gz" | sha256sum -c - \
 && tar -xzf /tmp/rust.tar.gz -C /tmp \
 && "/tmp/rust-${RUST_VERSION}-${triple}/install.sh" --prefix=/usr/local --components="rustc,cargo,rust-std-${triple}" \
 && rm -rf /tmp/rust.tar.gz "/tmp/rust-${RUST_VERSION}-${triple}" \
 && cargo install --locked --root /usr/local --features cli "cargo-about@${CARGO_ABOUT_VERSION}" \
 && cargo install --locked --root /usr/local "cargo-auditable@${CARGO_AUDITABLE_VERSION}" \
 && rm -rf "${HOME}/.cargo/registry" \
 && printf '#!/bin/sh\nexec /usr/local/bin/cargo auditable "$@"\n' > /usr/local/bin/cargo-auditable-shim \
 && chmod 0755 /usr/local/bin/cargo-auditable-shim
RUN turbo prune worker --docker \
 && mkdir /build \
 && cp -r out/json/. /build/ \
 && cp out/pnpm-lock.yaml out/pnpm-workspace.yaml /build/
WORKDIR /build
ENV pnpm_config_verify_deps_before_run=false
# Cargo starts one rustc job per CPU, and beside the shared package's TypeScript build those jobs
# exceed the 5.5 GiB an 8 GiB Docker VM leaves for a build. Four jobs peak at about 4.7 GiB.
RUN pnpm install --frozen-lockfile \
 && cp -r /app/out/full/. /build/ \
 && CARGO_BUILD_JOBS=4 CARGO=/usr/local/bin/cargo-auditable-shim turbo run build --filter=worker... \
 && (cd packages/native \
     && mkdir -p /usr/share/licenses/langfuse-native \
     && cargo fetch --locked \
     && cargo about generate --frozen --fail about.hbs -o /usr/share/licenses/langfuse-native/THIRD_PARTY_LICENSES.txt) \
 && pnpm --filter worker deploy --prod /prod/worker \
 && builder_client="$(find /build/node_modules/.pnpm -path '*/node_modules/@prisma/client' -type d | head -n 1)" \
 && deployed_client="$(find /prod/worker/node_modules/.pnpm -path '*/node_modules/@prisma/client' -type d | head -n 1)" \
 && rm -rf "${deployed_client}" "$(dirname "$(dirname "${deployed_client}")")/.prisma" \
 && cp -R "${builder_client}" "${deployed_client}" \
 && cp -R "$(dirname "$(dirname "${builder_client}")")/.prisma" "$(dirname "$(dirname "${deployed_client}")")/.prisma" \
 && sh /app/scripts/docker/prune-node-modules.sh /prod/worker/node_modules \
 && ! ls /prod/worker/node_modules/.pnpm | grep -E '^(next|prisma|@prisma\+engines)@'

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS runtime
USER root
RUN dnf -y upgrade \
 && dnf -y install bash sed tzdata crypto-policies wget shadow-utils \
 && groupadd --gid 1001 nodejs \
 && useradd --uid 1001 --gid 1001 --home-dir /home/nextjs --shell /sbin/nologin nextjs \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf \
 && sed 's#/etc/crypto-policies/back-ends/opensslcnf.config#/usr/share/crypto-policies/FIPS/opensslcnf.txt#' \
      /etc/pki/tls/openssl.cnf > /etc/pki/tls/openssl-fips.cnf \
 && grep -q '/usr/share/crypto-policies/FIPS/opensslcnf.txt' /etc/pki/tls/openssl-fips.cnf
COPY --from=dumb-init /out/dumb-init /usr/bin/dumb-init
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    DOCKER_BUILD=0 \
    NEXT_MANUAL_SIG_HANDLE=true

FROM runtime AS runtime-node24
RUN dnf -y install nodejs24 nodejs24-full-i18n \
 && dnf clean all \
 && rm -rf /var/cache/dnf

FROM runtime AS runtime-node26
RUN dnf -y install nodejs26 nodejs26-full-i18n \
 && dnf clean all \
 && rm -rf /var/cache/dnf

FROM runtime-node24 AS langfuse-web-build
COPY --from=prisma-cli /opt/prisma-cli /opt/prisma-cli
RUN ln -s /opt/prisma-cli/node_modules/.bin/prisma /usr/local/bin/prisma
COPY --from=migrate /out/migrate /usr/bin/migrate
COPY --from=web-build --chown=nextjs:nodejs /build/web/next.config.mjs /build/web/package.json ./
COPY --from=web-build --chown=nextjs:nodejs /build/web/.next/standalone ./
COPY --from=web-build --chown=nextjs:nodejs /build/web/.next/static ./web/.next/static
COPY --from=web-build --chown=nextjs:nodejs /build/web/public ./web/public
COPY --from=web-build --chown=nextjs:nodejs /build/packages/shared/prisma ./packages/shared/prisma
COPY --from=web-build --chown=nextjs:nodejs /build/packages/shared/clickhouse ./packages/shared/clickhouse
COPY --from=web-build --chown=nextjs:nodejs /build/web/entrypoint.sh ./web/entrypoint.sh
COPY --from=web-build --chown=nextjs:nodejs /build/packages/shared/scripts/cleanup.sql ./packages/shared/scripts/cleanup.sql

# The inputs of the web build, which scripts/build_mode_findings.py scans to compare with the
# release. No stage it copies from may run the web compile, which needs about 12 GiB.
FROM scratch AS langfuse-web-build-inputs
COPY --from=migrate /out/migrate /usr/bin/migrate
COPY --from=prisma-cli /opt/prisma-cli /opt/prisma-cli
COPY --from=web-prune /build /app

FROM runtime-node26 AS langfuse-web-release
COPY --from=langfuse-web-upstream /usr/local/lib/node_modules/prisma /usr/local/lib/node_modules/prisma
RUN ln -s ../lib/node_modules/prisma/build/index.js /usr/local/bin/prisma
COPY --from=langfuse-web-upstream /usr/bin/migrate /usr/bin/migrate
COPY --from=langfuse-web-upstream --chown=nextjs:nodejs /app /app

FROM langfuse-web-${LANGFUSE_WEB_IMAGE_MODE} AS langfuse-web
LABEL org.opencontainers.image.licenses="MIT"
RUN chmod +x ./web/entrypoint.sh
RUN cis-harden
USER 1001
ENV PORT=3000
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 CMD ["wget", "-q", "--spider", "http://127.0.0.1:3000/api/public/health"]
ENTRYPOINT ["dumb-init", "--", "./web/entrypoint.sh"]
CMD ["node", "./web/server.js", "--keepAliveTimeout", "110000"]

FROM runtime-node24 AS langfuse-worker-build
COPY --from=worker-build --chown=nextjs:nodejs /prod/worker ./worker
COPY --from=worker-build /usr/share/licenses/langfuse-native /usr/share/licenses/langfuse-native

FROM runtime-node26 AS langfuse-worker-release
COPY --from=langfuse-worker-upstream --chown=nextjs:nodejs /app/worker ./worker
COPY --from=langfuse-worker-upstream /usr/share/licenses/langfuse-native /usr/share/licenses/langfuse-native

FROM langfuse-worker-${LANGFUSE_WORKER_IMAGE_MODE} AS langfuse-worker
LABEL org.opencontainers.image.licenses="MIT"
RUN chmod +x ./worker/entrypoint.sh
RUN cis-harden
USER 1001
EXPOSE 3030
ENV PORT=3030
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 CMD ["wget", "-q", "--spider", "http://127.0.0.1:3030/api/health"]
ENTRYPOINT ["dumb-init", "--", "./worker/entrypoint.sh"]
CMD ["node", "worker/dist/index.js"]
