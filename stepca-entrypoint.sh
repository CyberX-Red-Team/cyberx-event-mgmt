#!/bin/sh
set -e

STEPPATH="${STEPPATH:-/home/step}"
CONFIG_DIR="${STEPPATH}/config"
CERTS_DIR="${STEPPATH}/certs"
SECRETS_DIR="${STEPPATH}/secrets"
CA_JSON="${CONFIG_DIR}/ca.json"
PASSWORD_FILE="${SECRETS_DIR}/password"

# Use PORT env var from Render if set, otherwise 9000
STEPCA_PORT="${PORT:-9000}"
LISTEN_ADDRESS="${STEPCA_LISTEN_ADDRESS:-:${STEPCA_PORT}}"
PROVISIONER_NAME="${STEPCA_PROVISIONER_NAME:-cyberx}"

echo "=== CyberX step-ca entrypoint ==="

# Ensure directories exist
mkdir -p "${CONFIG_DIR}" "${CERTS_DIR}" "${SECRETS_DIR}"

# Write provisioner password file
if [ -n "${STEPCA_PROVISIONER_PASSWORD}" ]; then
    echo "${STEPCA_PROVISIONER_PASSWORD}" > "${PASSWORD_FILE}"
    chmod 600 "${PASSWORD_FILE}"
else
    echo "ERROR: STEPCA_PROVISIONER_PASSWORD env var is required"
    exit 1
fi

# Check if CA files are provided via base64 env vars
# STEPCA_ROOT_CERT_B64: root CA cert (trust anchor)
# STEPCA_SIGNING_CERT_B64: the CA cert that will sign end-entity certs
# STEPCA_SIGNING_KEY_B64: its private key
if [ -z "${STEPCA_ROOT_CERT_B64}" ] || [ -z "${STEPCA_SIGNING_CERT_B64}" ] || [ -z "${STEPCA_SIGNING_KEY_B64}" ]; then
    echo "ERROR: Required env vars not set: STEPCA_ROOT_CERT_B64, STEPCA_SIGNING_CERT_B64, STEPCA_SIGNING_KEY_B64"
    exit 1
fi

# Phase 1: Initialize with throwaway CA if not already initialized
if [ ! -f "${CA_JSON}" ]; then
    echo ">>> Phase 1: Initializing step-ca with throwaway CA..."
    step ca init \
        --name="throwaway" \
        --provisioner="${PROVISIONER_NAME}" \
        --dns="localhost" \
        --address="${LISTEN_ADDRESS}" \
        --password-file="${PASSWORD_FILE}" \
        --provisioner-password-file="${PASSWORD_FILE}"
    echo ">>> Throwaway CA initialized"
else
    echo ">>> step-ca already initialized, skipping init"
fi

# Phase 2: Save provisioners from init-generated ca.json
# step ca init writes the JWK provisioner (with its encrypted private key) to
# ca.json's authority.provisioners array. The provisioner only migrates to the
# badgerv2 DB when step-ca actually starts — but we need to overwrite ca.json
# before that happens. So we extract and re-inject the provisioners.
echo ">>> Phase 2: Extracting provisioners from init ca.json..."
INIT_PROVISIONERS=$(jq '.authority.provisioners // []' "${CA_JSON}" 2>/dev/null || echo '[]')
PROVISIONER_COUNT=$(echo "${INIT_PROVISIONERS}" | jq 'length' 2>/dev/null || echo '0')
echo "  - Found ${PROVISIONER_COUNT} provisioner(s) to preserve"

# Phase 3: Decode and replace CA files from base64 env vars
echo ">>> Phase 3: Importing CA files from environment..."

echo "${STEPCA_ROOT_CERT_B64}" | base64 -d > "${CERTS_DIR}/root_ca.crt"
echo "  - root_ca.crt written (trust anchor)"

echo "${STEPCA_SIGNING_CERT_B64}" | base64 -d > "${CERTS_DIR}/signing_ca.crt"
echo "  - signing_ca.crt written (signs end-entity certs)"

echo "${STEPCA_SIGNING_KEY_B64}" | base64 -d > "${SECRETS_DIR}/signing_ca_key"
chmod 600 "${SECRETS_DIR}/signing_ca_key"
echo "  - signing_ca_key written"

# Phase 4: Rewrite ca.json with imported CA files + preserved provisioners
echo ">>> Phase 4: Writing ca.json configuration..."

# Build dnsNames array — always include localhost, plus service name if provided
if [ -n "${STEPCA_SERVICE_NAME}" ]; then
    DNS_NAMES_JSON='["localhost", "'"${STEPCA_SERVICE_NAME}"'"]'
    echo "  - dnsNames: localhost, ${STEPCA_SERVICE_NAME}"
else
    DNS_NAMES_JSON='["localhost"]'
    echo "  - dnsNames: localhost"
fi

cat > "${CA_JSON}" << CAJSON
{
    "root": "${CERTS_DIR}/root_ca.crt",
    "federatedRoots": [],
    "crt": "${CERTS_DIR}/signing_ca.crt",
    "key": "${SECRETS_DIR}/signing_ca_key",
    "address": "${LISTEN_ADDRESS}",
    "insecureAddress": "",
    "dnsNames": ${DNS_NAMES_JSON},
    "logger": {"format": "text"},
    "db": {
        "type": "badgerv2",
        "dataSource": "${STEPPATH}/db",
        "badgerFileLoadingMode": ""
    },
    "authority": {
        "provisioners": ${INIT_PROVISIONERS},
        "claims": {
            "maxTLSCertDuration": "8760h",
            "defaultTLSCertDuration": "2160h"
        }
    },
    "tls": {
        "cipherSuites": [
            "TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256",
            "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256",
            "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256",
            "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384"
        ],
        "minVersion": 1.2,
        "maxVersion": 1.3,
        "renegotiation": false
    }
}
CAJSON

echo ">>> Configuration updated (${PROVISIONER_COUNT} provisioner(s) preserved)"

# Phase 4b (Cloudflare only): plain-HTTP relay in front of step-ca.
# On Cloudflare Containers the portal reaches step-ca through a Worker, which
# connects to the container over plain HTTP; step-ca itself only speaks HTTPS.
# STEPCA_PLAIN_PROXY_PORT (set by the portal Worker, never on Render) starts a
# local socat relay: plain HTTP in on that port -> TLS to step-ca on localhost.
# Certificate checks are off for this loopback hop only (the portal already
# talks to step-ca with verify=False; trust comes from the provisioner JWT).
if [ -n "${STEPCA_PLAIN_PROXY_PORT:-}" ]; then
    echo ">>> Phase 4b: plain-HTTP relay on :${STEPCA_PLAIN_PROXY_PORT} -> https://localhost:${STEPCA_PORT}"
    socat "TCP-LISTEN:${STEPCA_PLAIN_PROXY_PORT},fork,reuseaddr" \
          "OPENSSL:localhost:${STEPCA_PORT},verify=0" &
fi

# Phase 5: Start step-ca
echo ">>> Phase 5: Starting step-ca on ${LISTEN_ADDRESS}..."
# Use full path — exec may fail on some runtimes due to capability inheritance
STEPCA_BIN=$(which step-ca 2>/dev/null || echo "/usr/local/bin/step-ca")
exec "${STEPCA_BIN}" "${CA_JSON}" --password-file="${PASSWORD_FILE}"
