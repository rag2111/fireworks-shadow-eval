#!/usr/bin/env python3
"""
Customer application emulator.

Replays the customer's dataset against their CURRENT model exactly like their production app does:
  - through APIM (the shadow evaluation is transparent: the app only sees the production answer), or
  - directly against the model (to capture a "before" baseline).

Only the endpoint and key change between "direct" and "through APIM" - this is the point of the demo.

  python client-app/customer_app.py --dataset client-app/datasets/contoso_support.jsonl
  python client-app/customer_app.py --concurrency 8 --repeat 3 --client sdk

Settings (.env):
  APP_API_STYLE    azure  -> POST {APP_ENDPOINT}/openai/deployments/{APP_MODEL}/chat/completions?api-version=...
                   openai -> POST {APP_ENDPOINT}/chat/completions  (APP_ENDPOINT ends in /v1, e.g. <gateway>/openai/v1)
  APP_ENDPOINT     APIM gateway URL (or the model endpoint for a direct baseline)
  APP_API_KEY      APIM subscription key (or the model key)
  APP_AUTH_HEADER  api-key (APIM, Azure OpenAI) | bearer (OpenAI direct)
  APP_MODEL        Azure OpenAI deployment name or model name
  APP_API_VERSION  default 2024-10-21
  APP_TOKEN_LIMIT_PARAM  max_completion_tokens (default) | max_tokens (legacy endpoints)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import pathlib
import sys
import time

import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evaluator"))
from common import env, load_env  # noqa: E402

PASSTHROUGH = ("temperature", "top_p", "max_tokens", "max_completion_tokens", "response_format",
               "tools", "tool_choice", "seed", "stop", "reasoning_effort")


def request_body(item: dict, token_limit_param: str) -> dict:
    body = {"messages": item["messages"], **{k: item[k] for k in PASSTHROUGH if k in item}}
    if "max_tokens" in body and "max_completion_tokens" in body:
        raise ValueError(f"Dataset item {item.get('id', '?')}: specify only one of max_tokens or max_completion_tokens")
    other = "max_tokens" if token_limit_param == "max_completion_tokens" else "max_completion_tokens"
    if other in body:
        body[token_limit_param] = body.pop(other)
    return body


def load_items(path: str) -> list[dict]:
    items = []
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            it = json.loads(line)
            if "messages" not in it:  # simple format: {"id","system","prompt"}
                msgs = ([{"role": "system", "content": it["system"]}] if it.get("system") else [])
                it["messages"] = msgs + [{"role": "user", "content": it["prompt"]}]
            items.append(it)
    return items


class HttpClient:
    """Raw REST client - same wire format as the OpenAI / Azure OpenAI SDKs."""

    def __init__(self, style, endpoint, key, auth_header, model, api_version):
        self.style, self.endpoint, self.model = style, endpoint.rstrip("/"), model
        self.api_version = api_version
        self.headers = {"Content-Type": "application/json"}
        if auth_header == "bearer":
            self.headers["Authorization"] = f"Bearer {key}"
        else:
            self.headers["api-key"] = key
        self.session = requests.Session()

    def chat(self, body: dict, extra_headers: dict) -> tuple[int, dict]:
        if self.style == "azure":
            url = f"{self.endpoint}/openai/deployments/{self.model}/chat/completions?api-version={self.api_version}"
        else:
            url = f"{self.endpoint}/chat/completions"
            body = {**body, "model": self.model}
        r = self.session.post(url, headers={**self.headers, **extra_headers}, json=body, timeout=300)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"error": r.text[:500]}


class SdkClient:
    """Official openai SDK (what most customer apps use)."""

    def __init__(self, style, endpoint, key, auth_header, model, api_version):
        import openai  # noqa: F401
        self.model = model
        if style == "azure":
            self.client = openai.AzureOpenAI(azure_endpoint=endpoint, api_key=key, api_version=api_version)
        else:
            hdrs = {"api-key": key} if auth_header == "api-key" else {}
            self.client = openai.OpenAI(base_url=endpoint, api_key=key, default_headers=hdrs)

    def chat(self, body: dict, extra_headers: dict) -> tuple[int, dict]:
        import openai
        try:
            resp = self.client.chat.completions.create(model=self.model, extra_headers=extra_headers, **body)
            return 200, resp.model_dump()
        except openai.APIStatusError as e:
            return e.status_code, {"error": str(e)[:500]}


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=env("DATASET_FILE", str(ROOT / "client-app/datasets/contoso_support.jsonl")))
    ap.add_argument("--client", choices=["auto", "sdk", "http"], default="auto")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--repeat", type=int, default=1, help="replay the dataset N times")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--app-name", default="contoso-support-bot")
    ap.add_argument("--force-shadow", action="store_true", help="mirror every call regardless of the sample rate")
    a = ap.parse_args()

    token_limit_param = env("APP_TOKEN_LIMIT_PARAM", "max_completion_tokens")
    if token_limit_param not in ("max_completion_tokens", "max_tokens"):
        ap.error("APP_TOKEN_LIMIT_PARAM must be max_completion_tokens or max_tokens")
    style = env("APP_API_STYLE", "azure")
    cfg = dict(style=style, endpoint=env("APP_ENDPOINT", required=True), key=env("APP_API_KEY", required=True),
               auth_header=env("APP_AUTH_HEADER", "api-key"), model=env("APP_MODEL", required=True),
               api_version=env("APP_API_VERSION", "2024-10-21"))
    use_sdk = a.client == "sdk" or (a.client == "auto" and _has_openai())
    client = SdkClient(**cfg) if use_sdk else HttpClient(**cfg)

    items = load_items(a.dataset)
    if a.limit:
        items = items[: a.limit]
    requests_ = [(it, request_body(it, token_limit_param)) for it in items]
    work = [(it, body, n) for n in range(a.repeat) for it, body in requests_]
    print(f"Replaying {len(work)} call(s) from {pathlib.Path(a.dataset).name} -> {cfg['endpoint']} "
          f"[{style} style, {'openai SDK' if use_sdk else 'REST'}, model={cfg['model']}, concurrency={a.concurrency}]")

    def call(job):
        it, body, n = job
        headers = {"x-eval-item-id": str(it["id"]), "x-client-app": a.app_name}
        if a.force_shadow:
            headers["x-shadow-force"] = "true"
        t0 = time.perf_counter()
        try:
            status, data = client.chat(body, headers)
        except Exception as e:  # noqa: BLE001
            status, data = 0, {"error": str(e)[:300]}
        ms = (time.perf_counter() - t0) * 1000
        return it, n, status, data, ms

    out_dir = ROOT / "data" / "runs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"run-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl"
    errors, lat = 0, []
    with cf.ThreadPoolExecutor(max_workers=a.concurrency) as pool, open(out_file, "w", encoding="utf-8") as fh:
        for it, n, status, data, ms in pool.map(call, work):
            ok = 200 <= status < 300
            errors += not ok
            lat.append(ms)
            content = ""
            if ok:
                msg = (data.get("choices") or [{}])[0].get("message") or {}
                content = (msg.get("content") or json.dumps(msg.get("tool_calls") or ""))
            usage = data.get("usage") or {}
            snippet = (content or json.dumps(data.get("error", ""))).replace("\n", " ")[:70]
            print(f"  {it['id']:14s} #{n} HTTP {status:3d} {ms:7.0f} ms  in={usage.get('prompt_tokens', '-'):>5} "
                  f"out={usage.get('completion_tokens', '-'):>5}  {snippet}")
            fh.write(json.dumps({"item_id": it["id"], "iteration": n, "status": status, "client_latency_ms": ms,
                                 "usage": usage, "content": content}, ensure_ascii=False) + "\n")
    lat.sort()
    p50 = lat[len(lat) // 2] if lat else 0
    print(f"\nDone: {len(work) - errors}/{len(work)} OK, client-side p50 {p50:.0f} ms. Log: {out_file}")
    print("The app only received production-model answers; shadow copies ran asynchronously in the gateway.")
    sys.exit(1 if errors else 0)


def _has_openai() -> bool:
    try:
        import openai  # noqa: F401
        return True
    except ImportError:
        return False


if __name__ == "__main__":
    main()
