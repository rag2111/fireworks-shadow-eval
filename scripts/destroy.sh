#!/usr/bin/env bash
# Removes everything Terraform created, then purges the soft-deleted Foundry resource so its
# name and quota are released immediately.
set -euo pipefail
cd "$(dirname "$0")/.."
NAME=$(terraform -chdir=infra output -raw foundry_name 2>/dev/null || true)
RG=$(terraform -chdir=infra output -raw resource_group 2>/dev/null || true)
LOC=$(az group show -n "$RG" --query location -o tsv 2>/dev/null || true)
terraform -chdir=infra destroy -input=false "$@"
if [[ -n "$NAME" && -n "$LOC" ]]; then
  echo ">> Purging soft-deleted Foundry resource $NAME"
  az cognitiveservices account purge --name "$NAME" --resource-group "$RG" --location "$LOC" || true
fi
