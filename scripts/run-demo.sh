#!/usr/bin/env bash
# End-to-end demo against Azure: replay the customer dataset through APIM, collect traces,
# judge the open-weight answers and print the scoreboard.
#   ./scripts/run-demo.sh [--repeat 3] [--concurrency 8] [--dataset client-app/datasets/customer.jsonl]
set -euo pipefail
cd "$(dirname "$0")/.."
DATASET=$(grep -E '^DATASET_FILE=' .env 2>/dev/null | cut -d= -f2- || true)
DATASET=${DATASET:-client-app/datasets/contoso_support.jsonl}
ARGS=("$@")
for ((i=0; i<${#ARGS[@]}; i++)); do [[ "${ARGS[$i]}" == "--dataset" ]] && DATASET="${ARGS[$((i+1))]}"; done

echo "== 1/4 Customer app -> APIM (production model; shadows fire in the gateway)"
python3 client-app/customer_app.py "$@" || echo "!! some client calls failed - see above"

echo "== 2/4 Waiting for shadow calls to finish"
sleep "${SHADOW_WAIT_SECONDS:-45}"

echo "== 3/4 Collecting traces from Event Hubs"
python3 evaluator/collect.py --source eventhub --dataset "$DATASET"

echo "== 4/4 LLM-as-judge + scoreboard"
python3 evaluator/judge.py
python3 evaluator/scoreboard.py
