# Fireworks open-weight shadow evaluation on Microsoft Foundry

Use this demo to show a customer, **on their own use case and data**, that open-weight models served
by **Fireworks AI on Microsoft Foundry** can match their current frontier model on quality, with lower
latency and cost.

Terraform deploys a **new-generation Microsoft Foundry resource** (with a project) that hosts the
customer's current model (named in `terraform.tfvars`) and several **Fireworks open-weight models**
(`FW-*` catalog models). **Azure API Management (APIM)** fronts the current model. For every production
call, an APIM policy fires **shadow copies** of the request to the Fireworks deployments. The shadow calls
are fire-and-forget, so the customer's app still gets only the production answer and sees no extra latency.
Every call is traced to Event Hubs; an **LLM-as-judge** grades the open-weight answers and a **scoreboard**
compares latency, cost and pass rate per model and per call.

**Visual guide:** open [`docs/guide.html`](docs/guide.html) for the step-by-step walkthrough.

```
 Customer app ──► APIM  customer-llm API ───────────────────────────► Foundry: primary deployment (e.g. gpt-5.4)
 (unchanged SDK,    │  inbound: llm-shadow-fanout                       (managed identity, keyless)
  new endpoint)     │    └─ send-one-way-request × N ──► APIM fireworks-openweight API ──► Foundry: FW-* deployments
                    │                                       (shadow, same correlation id)     DeepSeek / GLM / Kimi …
                    └─ outbound: llm-trace-log ─┐                    outbound: llm-trace-log ─┐
                                                ▼                                              ▼
                                         Event Hubs  "llm-traces"  (1 JSON trace per call)
                                                │
                     evaluator/collect.py ──► SQLite ──► judge.py (LLM-as-judge on Foundry) ──► scoreboard.py
```

## What is in the box

| Path | What it does |
|---|---|
| `infra/*.tf` | Terraform (azurerm + azapi): resource group, Foundry resource + project + deployments, APIM (new **or existing**), Event Hubs, role assignments |
| `infra/terraform.tfvars.example` | All settings: primary model, Fireworks models, judge, APIM mode, sampling |
| `infra/policies/fragment-shadow-fanout.xml` | **Shadow policy**: captures the request, samples it, removes provider-specific parameters and fires one copy per Fireworks deployment |
| `infra/policies/shadow-call.xml` | Template for one shadow call. Terraform renders one per entry in `shadow_models` |
| `infra/policies/fragment-trace-log.xml` / `fragment-trace-error.xml` | Trace of every call (latency, tokens, request, answer) to Event Hubs |
| `infra/policies/customer-api-policy.xml` | Policy for the current model: fan-out, managed-identity auth, trace |
| `infra/policies/fireworks-api-policy.xml` | Facade over the Fireworks deployments in Foundry (OpenAI v1 API, managed identity) |
| `tools/check_readiness.py` + `scripts/check-readiness.sh` | **Readiness check**: Fireworks feature registration, providers, roles, model catalog, quota per pool |
| `tools/tf_static_check.py` | Offline consistency check of the Terraform code (no terraform binary needed) |
| `tools/render_policies.py` | Renders and validates the final policy XML, including APIM's single-policy backend constraint (ready to paste into an existing APIM) |
| `config/pricing.yaml` | USD per 1M tokens. Fireworks = Foundry Global Standard prices |
| `config/deployments.json`, `config/shadow-models.json` | Written from the Terraform outputs; used for pricing and by the emulator |
| `client-app/customer_app.py` | Emulates the customer app: replays the dataset through APIM |
| `client-app/convert_dataset.py` | Turns the customer's CSV or chat-log JSONL into the dataset format |
| `client-app/datasets/contoso_support.jsonl` | Sample dataset (16 requests: FAQ ES/EN, calculations, JSON extraction, classification, summary, drafting, guardrail, multi-turn) |
| `evaluator/collect.py`, `judge.py`, `scoreboard.py` | Trace collection, LLM-as-judge (keyless on Foundry) and scoreboard (HTML / CSV / JSON / console) |
| `emulator/mock_gateway.py` | Local emulator of the gateway and models: test the pipeline with no Azure |
| `scripts/*.sh` | `check-readiness.sh`, `deploy.sh`, `write-env.sh`, `run-demo.sh`, `local-dry-run.sh`, `destroy.sh` |
| `docs/guide.html` | Visual step-by-step guide |
| `docs/sample-scoreboard-emulator.html` | Example report from the emulator (simulated numbers) |

## Prerequisites

* Azure subscription where you are **Owner** (or Contributor + User Access Administrator): Terraform
  creates role assignments for the APIM managed identity and for you.
* The subscription feature **`Fireworks.EnableDeploy`** registered (Subscription > Preview features).
  An admin must enable it once; it can take up to 30 minutes. `check-readiness.sh --register` does it for you.
* Terraform ≥ 1.6, Azure CLI (`az login`), Python 3.10+ (`pip install -r requirements.txt`).
  Azure Cloud Shell has everything except the Python packages.
* Quota for the primary model and the Fireworks pool in the chosen region (the readiness check shows it).

> **Data governance:** Fireworks on Foundry is **excluded from the EU Data Boundary**, and Global Standard
> deployments can process data in any Azure region. Shadow traffic sends the customer's prompts to the
> Fireworks deployments: get the customer's approval first, or use a sanitised or synthetic dataset.

## 0. Dry run on your laptop (2 minutes, no cloud)

```bash
pip install -r requirements.txt
bash scripts/local-dry-run.sh            # emulator + client + collect + mock judge + scoreboard
open reports/local-dry-run/scoreboard.html
```

## 1. Configure and check

```bash
cp infra/terraform.tfvars.example infra/terraform.tfvars    # set subscription_id, location, models
bash scripts/check-readiness.sh                             # read-only
bash scripts/check-readiness.sh --register --wait           # registers providers + Fireworks.EnableDeploy
```
The check reads `terraform.tfvars` and reports, with a READY / NOT READY verdict:

* sign-in and subscription; resource providers (CognitiveServices, ApiManagement, EventHub);
* `Fireworks.EnableDeploy` state (after registration it re-registers the provider so it propagates);
* your role on the subscription;
* every model in the tfvars (primary, judge, shadows): present in the region's catalog, right format,
  version and deployment type, not retired, capacity within the model maximum;
* quota: free capacity per quota pool vs. the sum of the capacities you request in that pool;
* the full list of Fireworks models and Fireworks quota lines visible in the region.

Model choice: Fireworks pay-per-token models come as **Global Standard** (any public region) or
**Data Zone Standard** (US regions only). Pay-per-token models can retire with 15 days' notice, so run
the check before every demo.

## 2. Deploy

### Scenario A: no APIM today (Terraform creates everything)
```bash
bash scripts/deploy.sh            # readiness check -> terraform apply -> write .env
```
Creates the Foundry resource + project + deployments, a **BasicV2** APIM, Event Hubs, the APIs
`customer-llm` (path `/openai`) and `fireworks-openweight` (path `/fireworks`), and writes `.env`
(gateway URL, `demo-client` key, Event Hubs Listen string, keyless judge settings).

The customer only changes the endpoint and key in their app:

| SDK | Before | After |
|---|---|---|
| Azure OpenAI | `azure_endpoint=https://<aoai>.openai.azure.com`, `api_key=<aoai key>` | `azure_endpoint=https://<apim>.azure-api.net`, `api_key=<APIM key>` |
| OpenAI | `base_url=https://api.openai.com/v1` | `base_url=https://<apim>.azure-api.net/openai/v1`, `default_headers={"api-key": <APIM key>}` |

Keep the customer's existing endpoint instead of deploying the model in Foundry: set
`primary_model.source = "external"` (see the commented block in the tfvars) and
`export TF_VAR_primary_external_api_key=...`.

### Scenario B: the customer already uses APIM
In `terraform.tfvars`: `create_apim = false`, `existing_apim_name`, `existing_apim_resource_group`, and
usually `deploy_customer_api = false`. The APIM needs a **system-assigned managed identity**. Terraform adds
only the named values, logger, backend, `fireworks-openweight` API and the three policy fragments. Then add
these lines to the policy of the customer's LLM API:
```xml
<inbound>  <base /> <include-fragment fragment-id="llm-shadow-fanout" /> ...their auth/backend... <set-variable name="llmBackendStartTicks" value="@(DateTime.UtcNow.Ticks)" /> </inbound>
<backend>  <base /> </backend>
<outbound> <base /> <include-fragment fragment-id="llm-trace-log" /> </outbound>
<on-error> <base /> <include-fragment fragment-id="llm-trace-error" /> </on-error>
```
Put `llm-shadow-fanout` **before** any policy that rewrites the body.
The optional latency timer goes at the **end of inbound**: APIM allows only one policy in
`backend`, so do not put a timer alongside `<base />` or the forwarding policy there.

## 3. Run the demo

1. Bring the customer's data:
   `python client-app/convert_dataset.py their_prompts.csv client-app/datasets/customer.jsonl` and set `DATASET_FILE` in `.env`.
   The `expected` column is optional; without it the production answer is the reference.
2. Check the prices in `config/pricing.yaml` (use the customer's contracted price).
3. Run:
```bash
bash scripts/run-demo.sh --concurrency 8 --repeat 3
open reports/scoreboard.html
```

The client translates dataset token limits to `max_completion_tokens` for the production call
(required by GPT-5 and reasoning models), for both REST and SDK clients. For a legacy endpoint
that requires `max_tokens`, set `APP_TOKEN_LIMIT_PARAM=max_tokens` in `.env`.
Use only one token-limit field per dataset item. The shadow policy converts the limit back to
`max_tokens` for Fireworks. Completion-token limits include reasoning tokens, so increase the
dataset budget if a reasoning model returns an empty or truncated answer.

## How it works

* **Keyless**: the Foundry resource is created with local auth disabled (`foundry_disable_local_auth`).
  APIM calls it with its managed identity (role *Cognitive Services User*); the judge uses your `az login`.
* **Fire-and-forget**: `send-one-way-request` starts the shadow calls in the inbound section; the client never
  waits for them, and a failing shadow call never affects the customer's response.
* **Self-call through APIM**: shadow calls go to the gateway's own `fireworks-openweight` API, which forwards
  to `https://<foundry>.services.ai.azure.com/openai/v1/chat/completions` with `model` = the Fireworks
  deployment name, and logs the answer (`send-one-way-request` cannot capture responses).
* **Correlation**: `x-shadow-correlation-id` (production request id), `x-shadow-alias`, `x-shadow-primary-model`, `x-eval-item-id`.
* **Body normalisation**: removes `stream`, `store`, `metadata`, `service_tier`, `reasoning_effort`, … ; maps
  `max_completion_tokens` → `max_tokens` and `developer` → `system`; sets the deployment, merges
  `extra_body_json` and raises `max_tokens` to `min_max_tokens` (reasoning models need room to think).
* **Controls**: `shadow_sample_rate` (named value `shadow-sample-rate`), per-call `x-shadow-force` / `x-shadow-skip`.
* **Latency**: backend latency is timed from the end of inbound processing, excluding earlier
  gateway work and the shadow hop; it includes the transition to backend and trace preparation.

## Quotas and rate limits (Fireworks on Foundry)

* Global Standard and Data Zone Standard are **separate quota pools**, shared by all Fireworks deployments.
  The `capacity` of each deployment is its allocation ("Tokens per Minute Rate Limit").
* On top of quota, Fireworks applies an **adaptive rate limit** per deployment: it starts lower than the
  allocation and grows as traffic grows, so a burst can get HTTP 429 even with quota available. For the demo,
  replay with moderate concurrency (`--concurrency 4-8`). 429s on shadows show up as failed calls in the
  scoreboard, not as customer impact.
* Model ceilings exist (large models such as FW-Kimi-K3 have a lower maximum input TPM).

## Scoreboard metrics

| Metric | Definition |
|---|---|
| p50 / p95 | Backend latency of successful, non-streamed calls |
| Δp50 vs prod | Median of (shadow − production) latency over the same requests (paired) |
| tok/s | Median output tokens per second |
| $/1k calls | Average cost per call × 1000 (uncached input, cached input and output priced separately) |
| Saving | 1 − Σ shadow cost / Σ production cost over the same requests |
| Pass rate | Share of shadow calls with judge score ≥ `PASS_THRESHOLD` (default 4/5) and no failed hard check |
| Recommendation | Cheapest model with pass rate ≥ `TARGET_PASS_RATE` (default 90%) and ≥ 98% success; the fastest qualifying model is also flagged |

## Notes and limits

* **Not yet validated on a live subscription**: the Terraform passes the offline consistency check and the
  policies render and parse, but run `terraform plan` first and expect to adjust API versions, capacity
  units or model versions to what the readiness check reports.
* **Streaming**: shadow calls are never streamed; streamed production calls are traced without the answer body.
* **Size**: APIM caps Event Hubs messages at 200 KB; traces truncate request and answer at 60k characters.
* **Responses API**: only `chat/completions` is mirrored (Fireworks deployments also support `/responses`).
* **Prices**: Foundry Global Standard list prices, checked Dec 2026. Replace with contracted prices.
* **Judge bias**: use a judge that differs from the production model and read a sample of FAIL cells.

## Clean up
```bash
bash scripts/destroy.sh     # terraform destroy + purge the soft-deleted Foundry resource
```
In Scenario B, also remove the `include-fragment` lines from the customer's API.
