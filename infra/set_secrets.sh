#!/usr/bin/env bash
# Store secrets in Key Vault before the first deploy.
# Run once after foundation.bicep is deployed.
set -euo pipefail

KV="hopehill-apps-kv"

az keyvault secret set --vault-name "$KV" --name "ms-client-secret-ytdl" \
  --value "${MS_CLIENT_SECRET:?Set MS_CLIENT_SECRET}"

az keyvault secret set --vault-name "$KV" --name "flask-secret-key-ytdl" \
  --value "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"

echo "✓ Secrets stored."
