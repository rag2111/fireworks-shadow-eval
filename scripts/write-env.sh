#!/usr/bin/env bash
# Reads the Terraform outputs and writes .env, config/shadow-models.json and config/deployments.json.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data && terraform -chdir=infra output -json > data/.tf-outputs.json
python3 - <<'PY'
import json, pathlib
o = {k: v["value"] for k, v in json.loads(pathlib.Path("data/.tf-outputs.json").read_text()).items()}
pathlib.Path("data/.tf-outputs.json").unlink()   # contains secrets; .env keeps only what the demo needs

env_path = pathlib.Path(".env")
if not env_path.exists() or not env_path.read_text().strip():
    env_path.write_text(pathlib.Path(".env.example").read_text())
lines = env_path.read_text().splitlines()
values = {
    "APP_API_STYLE": "azure",
    "APP_ENDPOINT": o["apim_gateway_url"],
    "APP_MODEL": o["primary_deployment"],
    "EVENTHUB_CONNECTION_STRING": o["eventhub_listen_connection_string"],
    "EVENTHUB_NAME": o["eventhub_name"],
    "JUDGE_PROVIDER": "foundry",
    "JUDGE_ENDPOINT": o["foundry_endpoint"],
    "JUDGE_MODEL": o["judge_deployment"],
    "JUDGE_API_KEY": "",
}
if o.get("client_subscription_key"):
    values["APP_API_KEY"] = o["client_subscription_key"]
seen = set()
for i, line in enumerate(lines):
    key = line.split("=", 1)[0].strip()
    if key in values and not line.lstrip().startswith("#"):
        lines[i] = f"{key}={values[key]}"
        seen.add(key)
lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
env_path.write_text("\n".join(lines) + "\n")

pathlib.Path("config/shadow-models.json").write_text(json.dumps(o["shadow_models"], indent=2) + "\n")
pathlib.Path("config/deployments.json").write_text(json.dumps(o["deployments"], indent=2) + "\n")

deps = ", ".join("%s [%s: %s]" % (k, v["role"], v["model_name"]) for k, v in o["deployments"].items())
customer = o["customer_api_base_url"] or "(not deployed - add the include-fragment lines to your API)"
print("")
print("Foundry resource  : %s  (%s)  project %s" % (o["foundry_name"], o["foundry_endpoint"], o["foundry_project"]))
print("Deployments       : " + deps)
print("APIM gateway      : " + o["apim_gateway_url"])
print("Customer LLM API  : " + customer)
print("Open-weight API   : %s/v1/chat/completions" % o["fireworks_api_base_url"])
print("Judge             : %s (keyless, uses your az login)" % o["judge_deployment"])
print(".env, config/shadow-models.json and config/deployments.json updated.")
print("Next: bash scripts/run-demo.sh")
PY
