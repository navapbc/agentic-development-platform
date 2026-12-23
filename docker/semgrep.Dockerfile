# syntax=docker/dockerfile:1

# The semgrep scanner image the scanner pods run. The pod runs `semgrep` from PATH against the
# mounted workspace with the rule packs under /opt/semgrep/rules, so a scan needs no network.
# docker/semgrep/requirements.txt locks semgrep and its dependencies by hash, and
# docker/semgrep/rules.lock pins each rule pack by the SHA-256 of its content.

ARG AL2023_IMAGE
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85

FROM ${UV_IMAGE} AS uv

FROM ${AL2023_IMAGE:?set_to_the_hardened_base_image}
USER root
LABEL org.opencontainers.image.licenses="Apache-2.0"
RUN dnf -y upgrade \
 && dnf -y install python3.14 git shadow-utils \
 && groupadd --gid 10001 semgrep \
 && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/semgrep --shell /sbin/nologin semgrep \
 && dnf -y remove shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf
# The scanner pod copies the workspace in owned by root. Without a safe.directory entry, git refuses
# that repository for the semgrep user, and semgrep then scans the files .gitignore excludes.
RUN git config --system --add safe.directory '*'
COPY docker/semgrep/requirements.txt /tmp/semgrep-requirements.txt
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv venv --quiet --python /usr/bin/python3.14 /opt/semgrep \
 && VIRTUAL_ENV=/opt/semgrep uv pip sync --quiet --no-cache --require-hashes /tmp/semgrep-requirements.txt \
 && rm /tmp/semgrep-requirements.txt \
 && ln -s /opt/semgrep/bin/semgrep /usr/local/bin/semgrep \
 && ln -s /opt/semgrep/bin/pysemgrep /usr/local/bin/pysemgrep
COPY docker/semgrep/rules.lock /tmp/semgrep-rules.lock
RUN mkdir -p /opt/semgrep/rules \
 && grep -v '^#' /tmp/semgrep-rules.lock | while read -r pack digest; do \
      [ -n "$pack" ] || continue; \
      file="/opt/semgrep/rules/$(printf '%s' "$pack" | tr / -).yaml"; \
      curl -fsSL --retry 3 -H 'Accept-Encoding: identity' -o "$file" "https://semgrep.dev/c/$pack" \
        || exit 1; \
      printf '%s  %s\n' "$digest" "$file" | sha256sum -c --quiet || exit 1; \
    done \
 && rm /tmp/semgrep-rules.lock \
 && chmod -R a+rX /opt/semgrep/rules
WORKDIR /src
RUN cis-harden
USER 10001:10001
HEALTHCHECK NONE
CMD ["semgrep", "--help"]
