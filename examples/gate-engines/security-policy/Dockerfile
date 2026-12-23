ARG AL2023_IMAGE

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
RUN dnf -y upgrade \
 && dnf -y install python3.14 git shadow-utils \
 && ln -s /usr/bin/python3.14 /usr/local/bin/python3 \
 && useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin engine \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf

COPY bin /engine/bin
COPY policy.py rules.toml /engine/

RUN cis-harden
USER engine
WORKDIR /workspace
HEALTHCHECK NONE
