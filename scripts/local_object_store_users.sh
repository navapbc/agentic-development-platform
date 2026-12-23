#!/bin/sh
# Create each local tenant's MinIO user tenant-<tenant>, whose policy admits only the tenant's prefix
# tenants/<tenant>/ of the evidence and sandbox transfer buckets. The minio-tenant-users Compose step
# runs it with mc as the MinIO root user before db-migrate. A tenant is a settings file
# TENANTS_DIR/<tenant>.env whose name does not end in .example. Its EVIDENCE_OBJECT_STORE_* and
# SANDBOX_TRANSFER_* access and secret keys are the user's login, which
# `uv run python -m scripts.local_secrets` generates. Every tenant is checked before any user
# changes, and a second run leaves MinIO unchanged.
set -eu

: "${TENANTS_DIR:?}" "${WORK_DIR:?}" "${MINIO_URL:?}" "${MINIO_ROOT_USER:?}" "${MINIO_ROOT_PASSWORD:?}"
EVIDENCE_OBJECT_STORE_BUCKET=${EVIDENCE_OBJECT_STORE_BUCKET:-}
SANDBOX_TRANSFER_BUCKET=${SANDBOX_TRANSFER_BUCKET:-}
ALIAS=platform
EXAMPLE_SECRET=change-me-locally

setting() {
    value=
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            "$2="*) value=${line#"$2="} ;;
        esac
    done < "$1"
    case "$value" in
        \"*\") value=${value#\"} && value=${value%\"} ;;
        \'*\') value=${value#\'} && value=${value%\'} ;;
    esac
    printf '%s' "$value"
}

tenants() {
    for file in "$TENANTS_DIR"/*.env; do
        [ -f "$file" ] || continue
        tenant=$(basename "$file" .env)
        case "$tenant" in
            *.example) continue ;;
        esac
        printf '%s\n' "$tenant"
    done
}

statement() {
    printf '{"Effect":"Allow","Action":[%s],"Resource":["arn:aws:s3:::%s"]}' "$1" "$2"
}

policy() {
    statements=
    if [ -n "$EVIDENCE_OBJECT_STORE_BUCKET" ]; then
        statements="$(statement '"s3:GetObject","s3:PutObject","s3:GetObjectRetention","s3:PutObjectRetention"' "$EVIDENCE_OBJECT_STORE_BUCKET/tenants/$1/*"),$(statement '"s3:HeadBucket","s3:GetBucketObjectLockConfiguration"' "$EVIDENCE_OBJECT_STORE_BUCKET")"
    fi
    if [ -n "$SANDBOX_TRANSFER_BUCKET" ]; then
        statements="${statements:+$statements,}$(statement '"s3:GetObject","s3:PutObject","s3:DeleteObject","s3:AbortMultipartUpload"' "$SANDBOX_TRANSFER_BUCKET/tenants/$1/*")"
    fi
    printf '{"Version":"2012-10-17","Statement":[%s]}\n' "$statements"
}

if [ -z "$EVIDENCE_OBJECT_STORE_BUCKET$SANDBOX_TRANSFER_BUCKET" ]; then
    echo "[minio-tenant-users] EVIDENCE_OBJECT_STORE_BUCKET and SANDBOX_TRANSFER_BUCKET are empty, so no tenant user is created."
    exit 0
fi

refuse() {
    echo "[minio-tenant-users] config/local/tenants/$1.env $2" >&2
    exit 1
}

for tenant in $(tenants); do
    user="tenant-$tenant"
    for name in EVIDENCE_OBJECT_STORE SANDBOX_TRANSFER; do
        access=$(setting "$TENANTS_DIR/$tenant.env" "${name}_ACCESS_KEY")
        secret=$(setting "$TENANTS_DIR/$tenant.env" "${name}_SECRET_KEY")
        if [ -z "$access" ] || [ -z "$secret" ] || [ "$secret" = "$EXAMPLE_SECRET" ]; then
            refuse "$tenant" "holds no ${name}_ACCESS_KEY and ${name}_SECRET_KEY of this install, the tenant's own MinIO login. Run \`uv run python -m scripts.local_secrets\` to generate this install's values."
        fi
        if [ "$access" != "$user" ]; then
            refuse "$tenant" "sets ${name}_ACCESS_KEY to $access, and the tenant's MinIO user is $user, which no other tenant or platform service shares. Set it to $user."
        fi
    done
    if [ "$(setting "$TENANTS_DIR/$tenant.env" EVIDENCE_OBJECT_STORE_SECRET_KEY)" != "$secret" ]; then
        refuse "$tenant" "sets EVIDENCE_OBJECT_STORE_SECRET_KEY and SANDBOX_TRANSFER_SECRET_KEY to different values, and both are the secret key of the one user $user. Set them to one value."
    fi
done

mc alias set "$ALIAS" "$MINIO_URL" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" > /dev/null
created=
for tenant in $(tenants); do
    user="tenant-$tenant"
    policy_name="$user-object-store"
    policy "$tenant" > "$WORK_DIR/$policy_name.json"
    mc admin policy create "$ALIAS" "$policy_name" "$WORK_DIR/$policy_name.json" > /dev/null
    mc admin user add "$ALIAS" "$user" "$(setting "$TENANTS_DIR/$tenant.env" SANDBOX_TRANSFER_SECRET_KEY)" > /dev/null
    case "$(mc admin user info "$ALIAS" "$user" --json)" in
        *"\"$policy_name\""* | *"\"$policy_name,"* | *",$policy_name\""* | *",$policy_name,"*) ;;
        *) mc admin policy attach "$ALIAS" "$policy_name" --user "$user" > /dev/null ;;
    esac
    created="${created:+$created }$user"
done
echo "[minio-tenant-users] tenant users ${created:-none}"
