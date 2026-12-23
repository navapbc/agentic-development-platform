# syntax=docker/dockerfile:1

# The builder the gate, checks, and scanner pods start from: buildah, sandbox-job, which runs the
# pod's one job from the transfer store, and notation with the AWS Signer plugin, which verify a
# signed image's signature immediately before the pod pulls it.
# The plugin is published only under a "latest" path, so its checksum pins the release, and a new
# release fails the build until the checksum is updated.

ARG AL2023_IMAGE
ARG GO_COMPONENTS_IMAGE
ARG SIGNER_PLUGIN_SHA256_ARM64=b416954ac98a20d71f968c4f7cd7b13905328352f43298a405a8261016a8be51
ARG SIGNER_PLUGIN_SHA256_AMD64=f8efa548932edc4851f4ba464496994bad753cdf21cd32baa575f7291a26c7b9
ARG SIGNER_ROOT_SHA256=0ccf529561f610b9eb7f9b0ee02fffe2f74f7ffdf0ac56348ca224e879461c9b

FROM ${GO_COMPONENTS_IMAGE:?set_to_the_go_components_image} AS go-components

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS signer-plugin
USER root
ARG SIGNER_PLUGIN_SHA256_ARM64
ARG SIGNER_PLUGIN_SHA256_AMD64
ARG SIGNER_ROOT_SHA256
ARG TARGETARCH
RUN dnf -y install unzip \
 && dnf clean all \
 && case "${TARGETARCH}" in amd64) sum="${SIGNER_PLUGIN_SHA256_AMD64}" ;; arm64) sum="${SIGNER_PLUGIN_SHA256_ARM64}" ;; *) exit 1 ;; esac \
 && curl -fsSLo /tmp/plugin.zip "https://d2hvyiie56hcat.cloudfront.net/linux/${TARGETARCH}/plugin/latest/notation-aws-signer-plugin.zip" \
 && echo "${sum}  /tmp/plugin.zip" | sha256sum -c - \
 && curl -fsSLo /tmp/aws-signer-notation-root.crt https://d2hvyiie56hcat.cloudfront.net/aws-signer-notation-root.cert \
 && echo "${SIGNER_ROOT_SHA256}  /tmp/aws-signer-notation-root.crt" | sha256sum -c - \
 && mkdir -p /out/notation/plugins/com.amazonaws.signer.notation.plugin /out/notation/truststore/x509/signingAuthority/aws-signer-ts \
 && unzip -q /tmp/plugin.zip notation-com.amazonaws.signer.notation.plugin -d /out/notation/plugins/com.amazonaws.signer.notation.plugin \
 && chmod 0555 /out/notation/plugins/com.amazonaws.signer.notation.plugin/notation-com.amazonaws.signer.notation.plugin \
 && cp /tmp/aws-signer-notation-root.crt /out/notation/truststore/x509/signingAuthority/aws-signer-ts/

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
LABEL org.opencontainers.image.licenses="Apache-2.0"
RUN dnf -y upgrade \
 && dnf -y install buildah git tar gzip findutils diffutils gawk shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
ENV BUILDAH_ISOLATION=chroot
COPY --from=go-components /notation /usr/local/bin/notation
COPY --chmod=0555 docker/buildah/sandbox-job.sh /usr/local/bin/sandbox-job
COPY --from=signer-plugin /out/notation /usr/local/etc/notation
RUN useradd --uid 10001 --user-group --create-home builder \
 && install -d -m 0755 /root/.config /home/builder/.config \
 && ln -s /usr/local/etc/notation /root/.config/notation \
 && ln -s /usr/local/etc/notation /home/builder/.config/notation \
 && chown -h builder:builder /home/builder/.config /home/builder/.config/notation \
 && notation version \
 && notation plugin list | grep -q com.amazonaws.signer.notation.plugin \
 && buildah --version
RUN cis-harden
HEALTHCHECK NONE
USER 10001:10001
