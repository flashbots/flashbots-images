#!/bin/bash
# Vault GCP auth and secret reads. Sourced by flashbox-observability-setup
# (and by image-specific setup scripts such as jit-router-setup).
#
# vault_login logs in with the GCE instance-identity JWT and keeps the token in
# VAULT_ADDR_/VAULT_TOKEN_/VAULT_KV_/VAULT_SUFFIX_. vault_read NAME prints the
# JSON data of <vault_kv_path>/NAME/<vault_kv_common_suffix>.
#
# vault_fetch reads the shared "node" secret and exports the four
# METRICS_FLASHBOTS_* vars. Each value is format-checked before export; any
# failure returns non-zero and the caller writes no config.

vault_login() {
    local mount role jwt

    # curl --retry: this runs early in boot, so the metadata server and Vault
    # may not be reachable on the first try. Without retries a transient miss
    # would disable metrics until the next reboot.

    # 1. Bootstrap config from GCE instance metadata.
    VAULT_ADDR_=$(curl -sf --retry 5 --retry-connrefused --header "Metadata-Flavor: Google" \
        "http://metadata/computeMetadata/v1/instance/attributes/vault_addr") || return 1
    mount=$(curl -sf --retry 5 --retry-connrefused --header "Metadata-Flavor: Google" \
        "http://metadata/computeMetadata/v1/instance/attributes/vault_auth_mount_gcp") || return 1
    role=$(curl -sf --retry 5 --retry-connrefused --header "Metadata-Flavor: Google" \
        "http://metadata/computeMetadata/v1/instance/attributes/vault_role") || return 1
    VAULT_KV_=$(curl -sf --retry 5 --retry-connrefused --header "Metadata-Flavor: Google" \
        "http://metadata/computeMetadata/v1/instance/attributes/vault_kv_path") || return 1
    VAULT_SUFFIX_=$(curl -sf --retry 5 --retry-connrefused --header "Metadata-Flavor: Google" \
        "http://metadata/computeMetadata/v1/instance/attributes/vault_kv_common_suffix") || return 1

    # 2. Authenticate: GCE identity JWT -> Vault token.
    jwt=$(curl -sf --retry 5 --retry-connrefused --header "Metadata-Flavor: Google" \
        --data-urlencode "audience=http://vault/${role}" \
        --data-urlencode "format=full" \
        "http://metadata/computeMetadata/v1/instance/service-accounts/default/identity") || return 1
    VAULT_TOKEN_=$(curl -sf --retry 5 --retry-connrefused \
        --data "$(printf '{"role":"%s","jwt":"%s"}' "$role" "$jwt")" \
        "${VAULT_ADDR_}/v1/${mount}/login" | jq -re .auth.client_token) || return 1
}

vault_read() {
    curl -sf --retry 5 --retry-connrefused --header "X-Vault-Token: ${VAULT_TOKEN_}" \
        "${VAULT_ADDR_}/v1/${VAULT_KV_}/$1/${VAULT_SUFFIX_}" | jq -ce .data.data
}

vault_fetch() {
    local data

    vault_login || return 1

    # 3. Read the shared secret blob.
    data=$(vault_read node) || return 1

    # 4. Extract each variable and validate it against its expected format.
    METRICS_FLASHBOTS_WORKSPACE=$(echo "$data" | jq -re .METRICS_FLASHBOTS_WORKSPACE) || return 1
    echo "$METRICS_FLASHBOTS_WORKSPACE" | grep -qE '^ws-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' \
        || { echo "vault_fetch: WORKSPACE is not an AMP workspace id" >&2; return 1; }

    METRICS_FLASHBOTS_REGION=$(echo "$data" | jq -re .METRICS_FLASHBOTS_REGION) || return 1
    echo "$METRICS_FLASHBOTS_REGION" | grep -qE '^[a-z]{2}-[a-z]+-[0-9]+$' \
        || { echo "vault_fetch: REGION is not an AWS region" >&2; return 1; }

    METRICS_FLASHBOTS_ACCESS_KEY=$(echo "$data" | jq -re .METRICS_FLASHBOTS_ACCESS_KEY) || return 1
    echo "$METRICS_FLASHBOTS_ACCESS_KEY" | grep -qE '^[A-Z0-9]{20}$' \
        || { echo "vault_fetch: ACCESS_KEY is not an AWS access key id" >&2; return 1; }

    METRICS_FLASHBOTS_SECRET_KEY=$(echo "$data" | jq -re .METRICS_FLASHBOTS_SECRET_KEY) || return 1
    echo "$METRICS_FLASHBOTS_SECRET_KEY" | grep -qE '^[A-Za-z0-9/+]{40}$' \
        || { echo "vault_fetch: SECRET_KEY is not an AWS secret key" >&2; return 1; }

    # 5. All present and well-formed — publish to the environment for envsubst.
    export METRICS_FLASHBOTS_WORKSPACE METRICS_FLASHBOTS_REGION \
           METRICS_FLASHBOTS_ACCESS_KEY METRICS_FLASHBOTS_SECRET_KEY
}
