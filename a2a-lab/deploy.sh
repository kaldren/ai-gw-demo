#!/usr/bin/env bash
# Deploys the lab into the resource group of ../main.bicep. Run it again after a code change: it builds a new image tag.
set -euo pipefail
cd "$(dirname "$0")"

RG="${RG:-rg-ai-gw-demo}"
TAG="$(date +%Y%m%d%H%M%S)"

echo "1/5 Raise the model limits so that a multi-agent question fits (30 requests a minute, 200k tokens a day)"
az deployment group create -g "$RG" -n main --template-file ../main.bicep \
  -p requestsPerMinute=30 tokensPerDay=200000 -o none

echo "2/5 Registry, identities and the Container Apps environment"
az deployment group create -g "$RG" -n a2a-lab --template-file infra.bicep -p deployApps=false -o none
ACR="$(az deployment group show -g "$RG" -n a2a-lab --query properties.outputs.registryName.value -o tsv)"

echo "3/5 Entra Agent ID: blueprints that trust the managed identities, agent identities and the Orders.Read app role"
uv run agent_id.py "$RG" # writes .agent-id.json for the next Bicep pass

echo "4/5 Build the image in the registry (no local Docker needed)"
az acr build -r "$ACR" -t "a2a-lab:$TAG" --platform linux/amd64 . -o none

echo "5/5 Apps, the gateway's MCP servers and the role grants"
# Keep the gateway-to-MCP key across deployments, so that calls don't fail while both sides change.
# Set ROTATE_MCP_KEY=1 to get a new one.
KEY_PARAM=()
MCP_APP="$(az containerapp list -g "$RG" --query "[?starts_with(name, 'ca-mcp-')].name | [0]" -o tsv)"
if [ -n "$MCP_APP" ] && [ -z "${ROTATE_MCP_KEY:-}" ]; then
  KEY_PARAM=(mcpBackendKey="$(az containerapp secret show -g "$RG" -n "$MCP_APP" --secret-name mcp-backend-key --query value -o tsv)")
fi
az deployment group create -g "$RG" -n a2a-lab --template-file infra.bicep \
  -p deployApps=true imageTag="$TAG" developerPrincipalId="$(az ad signed-in-user show --query id -o tsv)" "${KEY_PARAM[@]}" \
  -p @.agent-id.json -o none

az deployment group show -g "$RG" -n a2a-lab --query properties.outputs -o jsonc
