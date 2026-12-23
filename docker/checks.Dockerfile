# syntax=docker/dockerfile:1

# The catalog checks images a checks pod runs a repository's checks command in, one target per
# runtime profile, each with its toolchain from the Amazon Linux packages. The command runs as the
# checks user, which owns the workspace the pod hands it and installs packages under its home.

ARG AL2023_IMAGE

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image} AS checks-base
USER root
RUN dnf -y upgrade \
 && dnf -y install bash git-core findutils tar gzip unzip which diffutils procps-ng shadow-utils \
 && useradd --uid 10001 --user-group --create-home --home-dir /home/checks checks \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf \
 && install -d -o 10001 -g 10001 /workspace
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PATH=/home/checks/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /workspace
HEALTHCHECK NONE

FROM checks-base AS checks-python
LABEL org.opencontainers.image.licenses="PSF-2.0"
RUN dnf -y install python3.14 python3.14-pip \
 && dnf clean all \
 && rm -rf /var/cache/dnf \
 && ln -s /usr/bin/python3.14 /usr/local/bin/python3 \
 && ln -s /usr/bin/python3.14 /usr/local/bin/python \
 && ln -s /usr/bin/pip3.14 /usr/local/bin/pip3 \
 && ln -s /usr/bin/pip3.14 /usr/local/bin/pip
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
RUN cis-harden
USER 10001:10001

FROM checks-base AS checks-node
LABEL org.opencontainers.image.licenses="MIT"
RUN dnf -y install nodejs24 nodejs24-npm \
 && dnf clean all \
 && rm -rf /var/cache/dnf
ENV NPM_CONFIG_UPDATE_NOTIFIER=false \
    NPM_CONFIG_PREFIX=/home/checks/.local
RUN cis-harden
USER 10001:10001

FROM checks-base AS checks-jvm
LABEL org.opencontainers.image.licenses="GPL-2.0-with-classpath-exception"
RUN dnf -y install java-21-amazon-corretto-devel maven-amazon-corretto21 \
 && dnf clean all \
 && rm -rf /var/cache/dnf
ENV JAVA_HOME=/usr/lib/jvm/java-21-amazon-corretto
RUN cis-harden
USER 10001:10001

FROM checks-base AS checks-go
LABEL org.opencontainers.image.licenses="BSD-3-Clause"
# golang-bin recommends mercurial, which would add the system Python, and subversion. Go modules
# fetch with the git-core of checks-base.
RUN dnf -y --setopt=install_weak_deps=0 install golang \
 && dnf clean all \
 && rm -rf /var/cache/dnf
ENV GOTOOLCHAIN=local \
    PATH=/home/checks/go/bin:/home/checks/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN cis-harden
USER 10001:10001
