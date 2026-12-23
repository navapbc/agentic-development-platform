#!/bin/sh
set -eu

: "${SQL_PLUGIN:=postgres12}"
: "${DBNAME:=temporal}"
: "${VISIBILITY_DBNAME:=temporal_visibility}"
: "${PLATFORM_NAMESPACE:=platform}"
: "${PLATFORM_NAMESPACE_RETENTION:=24h}"
export SQL_PLUGIN

SCHEMA_ROOT=/etc/temporal/schema/postgresql/v12

# The namespace task registers the platform namespace through the server's internal frontend,
# which admits a caller by the internode client certificate, because the public frontend refuses
# every call that carries no platform identity. The Temporal CLI reads its TLS settings from
# flags, not from the environment. A deployed task injects the certificates as PEM values, and the
# local stack mounts them as the files TEMPORAL_TLS_CA_FILE, TEMPORAL_TLS_CLIENT_CERT_FILE, and
# TEMPORAL_TLS_CLIENT_KEY_FILE name.
TLS_FLAGS=""
if [ -n "${TEMPORAL_TLS_CA_FILE:-}" ]; then
    TLS_FLAGS="--tls --tls-ca-path $TEMPORAL_TLS_CA_FILE --tls-cert-path ${TEMPORAL_TLS_CLIENT_CERT_FILE:?TEMPORAL_TLS_CLIENT_CERT_FILE must name the internode certificate} --tls-key-path ${TEMPORAL_TLS_CLIENT_KEY_FILE:?TEMPORAL_TLS_CLIENT_KEY_FILE must name the internode key} --tls-server-name ${TEMPORAL_TLS_SERVER_NAME:?TEMPORAL_TLS_SERVER_NAME must name the internode certificate}"
elif [ -n "${TEMPORAL_TLS_CA_PEM:-}" ]; then
    umask 077
    runtime="${TMPDIR:-/tmp}"
    printf '%s\n' "$TEMPORAL_TLS_CA_PEM" > "$runtime/temporal-ca.pem"
    printf '%s\n' "${TEMPORAL_TLS_CLIENT_CERT_PEM:?TEMPORAL_TLS_CLIENT_CERT_PEM must hold the internode certificate}" > "$runtime/temporal-client.pem"
    printf '%s\n' "${TEMPORAL_TLS_CLIENT_KEY_PEM:?TEMPORAL_TLS_CLIENT_KEY_PEM must hold the internode key}" > "$runtime/temporal-client-key.pem"
    TLS_FLAGS="--tls --tls-ca-path $runtime/temporal-ca.pem --tls-cert-path $runtime/temporal-client.pem --tls-key-path $runtime/temporal-client-key.pem --tls-server-name ${TEMPORAL_TLS_SERVER_NAME:?TEMPORAL_TLS_SERVER_NAME must name the internode certificate}"
fi
unset TEMPORAL_TLS_CLIENT_CERT_PEM TEMPORAL_TLS_CLIENT_KEY_PEM

apply_schema() {
    database=$1
    schema_dir=$2
    temporal-sql-tool --db "$database" setup-schema -v 0.0
    temporal-sql-tool --db "$database" update-schema -d "$SCHEMA_ROOT/$schema_dir/versioned"
}

register_namespace() {
    attempt=1
    until temporal operator cluster health $TLS_FLAGS >/dev/null 2>&1; do
        if [ "$attempt" -ge 30 ]; then
            echo "Temporal at ${TEMPORAL_ADDRESS} did not report healthy" >&2
            exit 1
        fi
        attempt=$((attempt + 1))
        sleep 2
    done
    ensure_namespace "$PLATFORM_NAMESPACE" "Platform governance workflows."
    # The local stack names its tenants here, because it has no onboarding to register them.
    for tenant in $(printf '%s' "${TENANTS:-}" | tr ',' ' '); do
        ensure_namespace "tenant-${tenant}" "Runs of tenant ${tenant}."
    done
}

ensure_namespace() {
    name=$1
    description=$2
    if temporal operator namespace describe -n "$name" $TLS_FLAGS >/dev/null 2>&1; then
        echo "Namespace ${name} is registered"
    else
        temporal operator namespace create -n "$name" --retention "$PLATFORM_NAMESPACE_RETENTION" --description "$description" $TLS_FLAGS
    fi
}

case "${1:-}" in
    schema)
        apply_schema "$DBNAME" temporal
        apply_schema "$VISIBILITY_DBNAME" visibility
        ;;
    namespace)
        register_namespace
        ;;
    *)
        echo "usage: $0 schema|namespace" >&2
        exit 2
        ;;
esac
