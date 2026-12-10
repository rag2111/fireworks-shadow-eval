#!/usr/bin/env bash
# Full pipeline on your laptop with the gateway emulator (no Azure, no keys, simulated models).
set -euo pipefail
cd "$(dirname "$0")/.."
PORT=${PORT:-8080}
export TRACE_DB=data/local-dry-run.db JUDGE_PROVIDER=mock
export APP_API_STYLE=azure APP_ENDPOINT="http://127.0.0.1:$PORT" APP_API_KEY=local-dev-key APP_AUTH_HEADER=api-key APP_MODEL=gpt54-prod
rm -f data/emulator-traces.jsonl data/local-dry-run.db

python3 emulator/mock_gateway.py --port "$PORT" --time-scale "${TIME_SCALE:-0.25}" &
EMU=$!; trap 'kill $EMU 2>/dev/null' EXIT
sleep 1.5

python3 client-app/customer_app.py --client http --concurrency 4 --repeat "${REPEAT:-2}"
sleep "${SHADOW_WAIT_SECONDS:-3}"
python3 evaluator/collect.py --source jsonl --path data/emulator-traces.jsonl --dataset client-app/datasets/contoso_support.jsonl
python3 evaluator/judge.py
python3 evaluator/scoreboard.py --out reports/local-dry-run
