"""Where a pod reads the CA that issues the LiteLLM model gateway's certificate.

The sandbox and gate pods mount the litellm-ca ConfigMap of the tenant's sandbox namespace here.
In the local stack the same CA issues the certificates of the registry the gate pods pull from
and of the object store their jobs move through.
"""

from __future__ import annotations

LITELLM_CA = "litellm-ca"
LITELLM_CA_KEY = "ca.pem"
LITELLM_CA_MOUNT = "/etc/litellm-ca"
LITELLM_CA_FILE = f"{LITELLM_CA_MOUNT}/{LITELLM_CA_KEY}"
LITELLM_CA_VOLUME = {"name": LITELLM_CA, "configMap": {"name": LITELLM_CA}}
LITELLM_CA_VOLUME_MOUNT = {"name": LITELLM_CA, "mountPath": LITELLM_CA_MOUNT, "readOnly": True}

# buildah verifies a registry against the roots SSL_CERT_FILE names, so a gate pod that holds the
# CA trusts it beside the builder's system roots before it pulls an image.
REGISTRY_TRUST = (
    f"if [ -f {LITELLM_CA_FILE} ]; then\n"
    "  for roots in /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt; do\n"
    '    [ -f "$roots" ] && break\n'
    "  done\n"
    f'  cat "$roots" {LITELLM_CA_FILE} > /tmp/registry-trust.pem\n'
    "  export SSL_CERT_FILE=/tmp/registry-trust.pem\n"
    "fi\n"
)
