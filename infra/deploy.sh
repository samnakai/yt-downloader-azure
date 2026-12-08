#!/usr/bin/env bash
# Build, push, and deploy the YT Downloader to Azure Container Apps.
# Prerequisites: az CLI logged in, Docker running, ACR access.
set -euo pipefail

REGISTRY="hopehillapps.azurecr.io"
IMAGE="$REGISTRY/yt-downloader:latest"
RG="hopehill-apps-rg"
MS_CLIENT_ID="${MS_CLIENT_ID:?Set MS_CLIENT_ID env var}"

cd "$(dirname "$0")/.."

echo "→ Building Docker image…"
docker build -t "$IMAGE" .

echo "→ Logging in to ACR…"
az acr login --name hopehillapps

echo "→ Pushing image…"
docker push "$IMAGE"

echo "→ Deploying Bicep…"
az deployment group create \
  --resource-group "$RG" \
  --template-file infra/yt-downloader.bicep \
  --parameters msClientId="$MS_CLIENT_ID" \
  --query "properties.outputs"

echo "✓ Done."
