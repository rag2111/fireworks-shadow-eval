#!/usr/bin/env bash
# Deploy the shadow-evaluation stack with Terraform and write .env for the demo.
#
#   cp infra/terraform.tfvars.example infra/terraform.tfvars   # edit it
#   bash scripts/check-readiness.sh                             # Fireworks registration, models, quota
#   bash scripts/deploy.sh [--skip-check] [extra terraform apply args, e.g. -auto-approve]
#
# Requires: Terraform >= 1.6, Azure CLI signed in (az login). Works in Azure Cloud Shell.
# Primary model kept outside Foundry with a key? export TF_VAR_primary_external_api_key=... first.
set -euo pipefail
cd "$(dirname "$0")/.."

SKIP_CHECK=false; EXTRA=()
for a in "$@"; do
  case "$a" in
    --skip-check) SKIP_CHECK=true;;
    *) EXTRA+=("$a");;
  esac
done

[[ -f infra/terraform.tfvars ]] || { echo "Create infra/terraform.tfvars first (copy infra/terraform.tfvars.example)."; exit 1; }

if [[ "$SKIP_CHECK" != true ]]; then
  echo ">> Readiness check (Fireworks feature, model catalog, quota)"
  python3 tools/check_readiness.py || { echo "Fix the blocking items above (or re-run with --skip-check)."; exit 1; }
fi

echo ">> Checking policies render correctly"
python3 tools/render_policies.py >/dev/null

echo ">> terraform init / apply (new BasicV2 APIM ~5-10 min; Fireworks deployments up to ~30 min)"
terraform -chdir=infra init -upgrade -input=false
terraform -chdir=infra apply -input=false -parallelism=4 "${EXTRA[@]}"

bash scripts/write-env.sh
