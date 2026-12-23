# syntax=docker/dockerfile:1

# The third-party Go commands the platform images copy, each from its upstream release or built from
# its tag by go-component.sh, as its <NAME>_MODE pin selects. GO_BUILDER_IMAGE names the hardened
# base at build time, and this file names no base pin, so its tag follows the Go pins alone. The
# image holds only the static binaries, which a later base change leaves as they are.
ARG GO_BUILDER_IMAGE

FROM ${GO_BUILDER_IMAGE:?set_to_the_go_builder_image} AS go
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

FROM go AS kubectl
ARG KUBECTL_MODE=source
ARG KUBECTL_VERSION=v1.37.4
ARG KUBECTL_SHA256_AMD64=dbb78632a3ce9f64c5dbe98bf4200d3063ef67f806745cdf95caf0e1497f4ca8
ARG KUBECTL_SHA256_ARM64=266da77a984d697e61062c7e37ddfee81b95804913ea7e564a9188a04784d871
ARG TARGETARCH
RUN NAME=kubectl \
    MODE="${KUBECTL_MODE}" \
    VERSION="${KUBECTL_VERSION}" \
    SHA256_AMD64="${KUBECTL_SHA256_AMD64}" \
    SHA256_ARM64="${KUBECTL_SHA256_ARM64}" \
    RELEASE_URL='https://dl.k8s.io/release/{version}/bin/linux/{arch}/kubectl' \
    REPOSITORY=https://github.com/kubernetes/kubernetes \
    PACKAGE=./cmd/kubectl \
    LDFLAGS='-X k8s.io/component-base/version.gitVersion={version} -X k8s.io/client-go/pkg/version.gitVersion={version}' \
    go-component

FROM go AS helm
ARG HELM_MODE=source
ARG HELM_VERSION=v4.3.0-rc.1.0.20261212131652-3d66be15b64b
ARG HELM_SHA256_AMD64=6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656
ARG HELM_SHA256_ARM64=4df87b2eb63600185b960efb3eb16524e4cc50a0165555943639fae4ca462637
ARG TARGETARCH
RUN NAME=helm \
    MODE="${HELM_MODE}" \
    VERSION="${HELM_VERSION}" \
    SHA256_AMD64="${HELM_SHA256_AMD64}" \
    SHA256_ARM64="${HELM_SHA256_ARM64}" \
    RELEASE_URL='https://get.helm.sh/helm-{version}-linux-{arch}.tar.gz' \
    RELEASE_MEMBER='linux-{arch}/helm' \
    REPOSITORY=https://github.com/helm/helm \
    PACKAGE=./cmd/helm \
    LDFLAGS='-X helm.sh/helm/v4/internal/version.version={version}' \
    go-component

FROM go AS opa
ARG OPA_MODE=release
ARG OPA_VERSION=v1.23.3
ARG OPA_SHA256_AMD64=eb9f15fa31dcef64b0becae753dbd3e27ec6fe7641748614d4ea7903af50bd1c
ARG OPA_SHA256_ARM64=74ebcc877967025eefbf609436ae620470ddb6a504547d577b717c5610fc85c5
ARG TARGETARCH
RUN NAME=opa \
    MODE="${OPA_MODE}" \
    VERSION="${OPA_VERSION}" \
    SHA256_AMD64="${OPA_SHA256_AMD64}" \
    SHA256_ARM64="${OPA_SHA256_ARM64}" \
    RELEASE_URL='https://github.com/open-policy-agent/opa/releases/download/{version}/opa_linux_{arch}_static' \
    REPOSITORY=https://github.com/open-policy-agent/opa \
    PACKAGE=. \
    LDFLAGS='' \
    go-component

FROM go AS notation
ARG NOTATION_MODE=source
ARG NOTATION_VERSION=v1.3.2
ARG NOTATION_SHA256_AMD64=e1a0f060308086bf8020b2d31defb7c5348f133ca0dba6a1a7820ef3cbb6dfe5
ARG NOTATION_SHA256_ARM64=34143c7b816a50104824278080a5cf12bbf855488e003f62e6acf27ed25c423c
ARG TARGETARCH
RUN NAME=notation \
    MODE="${NOTATION_MODE}" \
    VERSION="${NOTATION_VERSION}" \
    SHA256_AMD64="${NOTATION_SHA256_AMD64}" \
    SHA256_ARM64="${NOTATION_SHA256_ARM64}" \
    RELEASE_URL='https://github.com/notaryproject/notation/releases/download/{version}/notation_{v}_linux_{arch}.tar.gz' \
    RELEASE_MEMBER='notation' \
    REPOSITORY=https://github.com/notaryproject/notation \
    PACKAGE=./cmd/notation \
    LDFLAGS='' \
    go-component

FROM go AS scip
ARG SCIP_MODE=source
ARG SCIP_VERSION=v0.10.1-0.20261212073658-7eaf79dc9117
ARG SCIP_SHA256_AMD64=eeb28ebbff443c01609fb1691809958f3f0c7a8651af689a5bc8560061cd8ab0
ARG SCIP_SHA256_ARM64=6ab677dc2c4bf2955975d0530766152e45daaa988f9404068d8adecacd0bb24c
ARG TARGETARCH
RUN NAME=scip \
    MODE="${SCIP_MODE}" \
    VERSION="${SCIP_VERSION}" \
    SHA256_AMD64="${SCIP_SHA256_AMD64}" \
    SHA256_ARM64="${SCIP_SHA256_ARM64}" \
    RELEASE_URL='https://github.com/scip-code/scip/releases/download/{version}/scip-linux-{arch}.tar.gz' \
    RELEASE_MEMBER='scip' \
    REPOSITORY=https://github.com/scip-code/scip \
    PACKAGE=./cmd/scip \
    LDFLAGS='' \
    go-component

FROM go AS terraform-ls
ARG TERRAFORM_LS_MODE=source
ARG TERRAFORM_LS_VERSION=v0.39.1
ARG TERRAFORM_LS_SHA256_AMD64=fe2a158e4a1a8ec8047dae9e06c439b468412aa579929ba28b2e1258cedef9c0
ARG TERRAFORM_LS_SHA256_ARM64=a72a6d9f72580cfc30cc06d3c973fd5f55790f62e3ddb195998435070d9af36d
ARG TARGETARCH
RUN NAME=terraform-ls \
    MODE="${TERRAFORM_LS_MODE}" \
    VERSION="${TERRAFORM_LS_VERSION}" \
    SHA256_AMD64="${TERRAFORM_LS_SHA256_AMD64}" \
    SHA256_ARM64="${TERRAFORM_LS_SHA256_ARM64}" \
    RELEASE_URL='https://releases.hashicorp.com/terraform-ls/{v}/terraform-ls_{v}_linux_{arch}.zip' \
    RELEASE_MEMBER='terraform-ls' \
    REPOSITORY=https://github.com/hashicorp/terraform-ls \
    PACKAGE=. \
    LDFLAGS='' \
    go-component

FROM go AS zoekt
ARG ZOEKT_VERSION=v0.0.0-20261211025200-273b279f1963
# zoekt tags no releases, so the pin is the Go pseudo-version of a commit. The default GOSUMDB
# verifies every module download, and a checksum mismatch fails the build.
WORKDIR /src
RUN go mod init zoekt-build \
 && GOFLAGS=-mod=mod go get "github.com/sourcegraph/zoekt@${ZOEKT_VERSION}" \
 && GOFLAGS=-mod=mod go build -trimpath -ldflags="-s -w" -o /out/zoekt github.com/sourcegraph/zoekt/cmd/zoekt \
 && GOFLAGS=-mod=mod go build -trimpath -ldflags="-s -w" -o /out/zoekt-index github.com/sourcegraph/zoekt/cmd/zoekt-index

FROM go AS trivy
ARG TRIVY_MODE=source
ARG TRIVY_VERSION=v0.77.1-0.20261211142237-775a5e4b4ce7
ARG TRIVY_SHA256_AMD64=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
ARG TRIVY_SHA256_ARM64=fd74c0251b136a68532f1cdbe38c3a52c2da1b4f11b0b81f643babfbc36ca595
ARG TARGETARCH
RUN NAME=trivy \
    MODE="${TRIVY_MODE}" \
    VERSION="${TRIVY_VERSION}" \
    SHA256_AMD64="${TRIVY_SHA256_AMD64}" \
    SHA256_ARM64="${TRIVY_SHA256_ARM64}" \
    RELEASE_URL='https://github.com/aquasecurity/trivy/releases/download/{version}/trivy_{v}_Linux-{release_arch}.tar.gz' \
    RELEASE_MEMBER='trivy' \
    ARCH_NAMES=amd64=64bit,arm64=ARM64 \
    REPOSITORY=https://github.com/aquasecurity/trivy \
    PACKAGE=./cmd/trivy \
    LDFLAGS='-X github.com/aquasecurity/trivy/pkg/version/app.ver={v}' \
    go-component

FROM go AS osv-scanner
ARG OSV_SCANNER_MODE=source
ARG OSV_SCANNER_VERSION=v2.7.2-0.20261214003655-12e48eaaf7ce
ARG OSV_SCANNER_SHA256_AMD64=fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8
ARG OSV_SCANNER_SHA256_ARM64=983d22fbad9724514e3fcc6acc83b5fa64c5ffa6b0d9f510028f22c1b223ff81
ARG TARGETARCH
RUN NAME=osv-scanner \
    MODE="${OSV_SCANNER_MODE}" \
    VERSION="${OSV_SCANNER_VERSION}" \
    SHA256_AMD64="${OSV_SCANNER_SHA256_AMD64}" \
    SHA256_ARM64="${OSV_SCANNER_SHA256_ARM64}" \
    RELEASE_URL='https://github.com/google/osv-scanner/releases/download/{version}/osv-scanner_linux_{arch}' \
    REPOSITORY=https://github.com/google/osv-scanner \
    PACKAGE=./cmd/osv-scanner \
    go-component


FROM scratch
COPY --from=kubectl /out/kubectl /kubectl
COPY --from=helm /out/helm /helm
COPY --from=opa /out/opa /opa
COPY --from=notation /out/notation /notation
COPY --from=scip /out/scip /scip
COPY --from=terraform-ls /out/terraform-ls /terraform-ls
COPY --from=zoekt /out/zoekt /zoekt
COPY --from=zoekt /out/zoekt-index /zoekt-index
COPY --from=trivy /out/trivy /trivy
COPY --from=osv-scanner /out/osv-scanner /osv-scanner
USER 65532:65532
HEALTHCHECK NONE
