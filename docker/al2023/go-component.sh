#!/bin/sh
# Install one third-party Go command at /out/$NAME from its upstream release or built from source.
#
# MODE release downloads RELEASE_URL, verifies it against the SHA256 for TARGETARCH, and takes
# RELEASE_MEMBER from it when the release is a tar.gz or a zip. MODE source checks out REPOSITORY at
# VERSION, a tag or the Go pseudo-version of a commit, and builds PACKAGE with the image's Go
# toolchain against the module versions upstream's go.mod requires. {version}, {v} (VERSION without its leading v), and {arch} expand in
# RELEASE_URL, RELEASE_MEMBER, and LDFLAGS. {release_arch} expands to the name ARCH_NAMES, such as
# "amd64=64bit,arm64=ARM64", gives TARGETARCH, for a project that names its assets its own way.
set -eu
: "${NAME:?}" "${MODE:?}" "${VERSION:?}" "${TARGETARCH:?}"

release_arch="${TARGETARCH}"
for pair in $(printf '%s' "${ARCH_NAMES:-}" | tr , ' '); do
    [ "${pair%%=*}" = "${TARGETARCH}" ] && release_arch="${pair#*=}"
done

expand() {
    printf '%s' "$1" | sed "s|{version}|${VERSION}|g; s|{v}|${VERSION#v}|g; s|{release_arch}|${release_arch}|g; s|{arch}|${TARGETARCH}|g"
}

mkdir -p /out
case "${MODE}" in
release)
    case "${TARGETARCH}" in
    amd64) sum="${SHA256_AMD64:?}" ;;
    arm64) sum="${SHA256_ARM64:?}" ;;
    *) echo "go-component: no release checksum for ${TARGETARCH}" >&2; exit 1 ;;
    esac
    curl -fsSLo /tmp/release "$(expand "${RELEASE_URL:?}")"
    echo "${sum}  /tmp/release" | sha256sum -c -
    if [ -n "${RELEASE_MEMBER:-}" ]; then
        mkdir -p /tmp/unpacked
        case "$(expand "${RELEASE_URL}")" in
        *.zip) unzip -q /tmp/release -d /tmp/unpacked ;;
        *) tar -xzf /tmp/release -C /tmp/unpacked ;;
        esac
        cp "/tmp/unpacked/$(expand "${RELEASE_MEMBER}")" "/out/${NAME}"
    else
        cp /tmp/release "/out/${NAME}"
    fi
    ;;
source)
    case "${VERSION}" in
    v*-*[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-*)
        commit="${VERSION##*-}"
        git clone --quiet --filter=blob:none --no-checkout "${REPOSITORY:?}" /src
        git -C /src checkout --quiet "${commit}"
        case "$(git -C /src rev-parse HEAD)" in
        "${commit}"*) ;;
        *) echo "go-component: ${VERSION} names no commit of ${REPOSITORY}" >&2; exit 1 ;;
        esac
        ;;
    *) git clone --quiet --depth 1 --branch "${VERSION}" "${REPOSITORY:?}" /src ;;
    esac
    cd "/src/${MODULE_DIR:-.}"
    GOWORK=off go build -trimpath -ldflags="-s -w $(expand "${LDFLAGS:-}")" \
        -o "/out/${NAME}" "${PACKAGE:?}"
    ;;
*)
    echo "go-component: MODE must be release or source, not ${MODE}" >&2
    exit 1
    ;;
esac
chmod 0555 "/out/${NAME}"
