#!/usr/bin/env bash
# Checks Fireworks on Foundry registration, model availability and quota for infra/terraform.tfvars.
#   bash scripts/check-readiness.sh                 # read-only check
#   bash scripts/check-readiness.sh --register      # also registers providers + Fireworks.EnableDeploy
#   bash scripts/check-readiness.sh --register --wait
set -euo pipefail
cd "$(dirname "$0")/.."
python3 tools/check_readiness.py "$@"
