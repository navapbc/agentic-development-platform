#!/bin/sh
# Starts the Temporal UI in a deployed task. The UI calls the server's internal frontend, which
# admits a caller by the internode client certificate, because the public frontend's authorizer
# admits no operator identity. ECS injects the CA bundle as TEMPORAL_TLS_CA_PEM and the internode
# certificate and key as TEMPORAL_TLS_CLIENT_CERT_PEM and TEMPORAL_TLS_CLIENT_KEY_PEM, and the UI
# reads each from a file. The UI serves the certificate the Temporal CA issued for its name, which
# inv temporal-certs put stores and ECS injects as TEMPORAL_UI_TLS_CERT_PEM and
# TEMPORAL_UI_TLS_KEY_PEM. Operators reach it only through the forward inv temporal-ui opens.
set -eu

runtime="${TEMPORAL_UI_RUNTIME_DIR:?TEMPORAL_UI_RUNTIME_DIR must name a writable directory}"
umask 077
mkdir -p "$runtime"

if [ -n "${TEMPORAL_TLS_CA_PEM:-}" ]; then
    printf '%s\n' "$TEMPORAL_TLS_CA_PEM" > "$runtime/ca.pem"
    export TEMPORAL_TLS_CA="$runtime/ca.pem"
fi
if [ -n "${TEMPORAL_TLS_CLIENT_CERT_PEM:-}" ]; then
    printf '%s\n' "$TEMPORAL_TLS_CLIENT_CERT_PEM" > "$runtime/client.pem"
    printf '%s\n' "${TEMPORAL_TLS_CLIENT_KEY_PEM:?TEMPORAL_TLS_CLIENT_KEY_PEM must hold the internode key}" > "$runtime/client-key.pem"
    export TEMPORAL_TLS_CERT="$runtime/client.pem" TEMPORAL_TLS_KEY="$runtime/client-key.pem"
fi
printf '%s\n' "${TEMPORAL_UI_TLS_CERT_PEM:?TEMPORAL_UI_TLS_CERT_PEM must hold the UI certificate}" > "$runtime/ui.pem"
printf '%s\n' "${TEMPORAL_UI_TLS_KEY_PEM:?TEMPORAL_UI_TLS_KEY_PEM must hold the UI key}" > "$runtime/ui-key.pem"
export TEMPORAL_UI_SERVER_TLS_CERT="$runtime/ui.pem" TEMPORAL_UI_SERVER_TLS_KEY="$runtime/ui-key.pem"
unset TEMPORAL_TLS_CA_PEM TEMPORAL_TLS_CLIENT_CERT_PEM TEMPORAL_TLS_CLIENT_KEY_PEM TEMPORAL_UI_TLS_CERT_PEM TEMPORAL_UI_TLS_KEY_PEM

cd /home/ui-server
exec ./ui-server --env docker start
