#!/usr/bin/env python3
"""
Local gateway emulator - runs the whole demo with NO Azure and NO model keys.

It mimics what the APIM policies do, with simulated models:
  POST /openai/deployments/{deployment}/chat/completions   (customer-llm API, Azure OpenAI route)
  POST /openai/v1/chat/completions                          (customer-llm API, OpenAI route)
  POST /fireworks/v1/chat/completions                       (fireworks-openweight API)
For each primary call it fires shadow copies (same body transformation as llm-shadow-fanout) to its
own /fireworks route in background threads, and writes llm-trace/v1 records to a JSONL file instead
of Event Hubs. Answers are synthesised from the dataset's expected answers with per-model error rates.

  python emulator/mock_gateway.py --port 8080 --dataset client-app/datasets/contoso_support.jsonl

USE IT TO TEST THE PIPELINE ONLY - simulated latency/quality numbers mean nothing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import random
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLIENT_KEY = "local-dev-key"
SHADOW_KEY = "local-shadow-key"

# simulated behaviour: (mean latency ms, ms per output token, probability of a degraded answer)
PROFILES = {"primary": (1400, 9.0, 0.0)}
DEFAULT_SHADOW_PROFILES = [(450, 2.5, 0.06), (700, 4.0, 0.04), (500, 3.0, 0.15), (300, 1.8, 0.30)]
DROP = ["stream", "stream_options", "store", "metadata", "service_tier", "prediction", "modalities", "audio",
        "data_sources", "user_security_context", "reasoning_effort", "verbosity", "prompt_cache_key",
        "safety_identifier", "web_search_options", "logit_bias"]


class State:
    expected: dict[str, str] = {}
    shadow_models: list[dict] = []
    sample_rate = 100
    time_scale = 1.0
    trace_file: pathlib.Path
    lock = threading.Lock()
    port = 8080


def log_trace(rec: dict):
    with State.lock, open(State.trace_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def tokens(text: str) -> int:
    return max(1, len(text) // 4)


def degrade(answer: str, rnd: random.Random, wants_json: bool) -> str:
    if wants_json:
        try:
            obj = json.loads(answer)
            k = rnd.choice(list(obj))
            if rnd.random() < 0.5:
                obj.pop(k)
            else:
                obj[k] = "unknown"
            return json.dumps(obj, ensure_ascii=False)
        except (json.JSONDecodeError, IndexError):
            return answer
    choice = rnd.random()
    if choice < 0.4:  # drop the second half
        words = answer.split()
        return " ".join(words[: max(3, len(words) // 2)])
    if choice < 0.8:  # wrong numbers
        return re.sub(r"\d+", lambda m: str(int(m.group(0)) + rnd.randint(1, 9)), answer)
    return "I'm not sure about that. Please contact an agent."


def synthesize(item_id: str, model_key: str, profile, body: dict) -> tuple[str, float]:
    exp = State.expected.get(item_id) or "Thanks for your message. Let me transfer you to an agent who can help."
    seed = int(hashlib.sha256(f"{item_id}|{model_key}|{time.time_ns()}".encode()).hexdigest(), 16) % (2 ** 32)
    rnd = random.Random(seed)
    wants_json = (body.get("response_format") or {}).get("type") in ("json_object", "json_schema")
    answer = degrade(exp, rnd, wants_json) if rnd.random() < profile[2] else exp
    out_tok = tokens(answer)
    latency = max(80.0, rnd.gauss(profile[0], profile[0] * 0.25)) + out_tok * profile[1]
    return answer, latency


def completion(model: str, answer: str, body: dict) -> dict:
    prompt = json.dumps(body.get("messages", []), ensure_ascii=False)
    pt, ct = tokens(prompt), tokens(answer)
    return {"id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion", "created": int(time.time()),
            "model": model, "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": answer}}],
            "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct,
                      "prompt_tokens_details": {"cached_tokens": 0}}}


def trace(kind, corr, model, alias, primary_model, headers, status, backend_ms, gateway_ms, resp, req_text):
    msg = resp.get("choices", [{}])[0].get("message", {}) if status < 400 else {}
    log_trace({
        "schema": "llm-trace/v1", "kind": kind, "correlationId": corr, "requestId": str(uuid.uuid4()),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "gateway": "local-emulator",
        "api": "fireworks-openweight" if kind == "shadow" else "customer-llm", "operation": "chat-completions",
        "model": model, "alias": alias, "primaryModel": primary_model, "responseModel": resp.get("model"),
        "evalItemId": headers.get("x-eval-item-id", ""), "clientApp": headers.get("x-client-app", ""),
        "statusCode": status, "stream": False, "backendLatencyMs": round(backend_ms, 1),
        "gatewayLatencyMs": round(gateway_ms, 1), "usage": resp.get("usage"),
        "finishReason": (resp.get("choices") or [{}])[0].get("finish_reason") if status < 400 else None,
        "request": "" if kind == "shadow" else req_text, "content": msg.get("content"),
        "toolCalls": None, "error": None if status < 400 else json.dumps(resp)[:4000],
    })


def shadow_body(req: dict, model: dict) -> dict:
    b = json.loads(json.dumps(req))
    for k in DROP:
        b.pop(k, None)
    if "max_completion_tokens" in b:
        b.setdefault("max_tokens", b["max_completion_tokens"])
        b.pop("max_completion_tokens")
    for m in b.get("messages", []):
        if m.get("role") == "developer":
            m["role"] = "system"
    b["model"] = model["modelId"]
    b.update(model.get("extraBody") or {})
    floor = model.get("minMaxTokens") or 0
    if floor and (b.get("max_tokens") is None or b["max_tokens"] < floor):
        b["max_tokens"] = floor
    return b


def fire_shadows(req: dict, corr: str, primary_model: str, headers: dict):
    for m in State.shadow_models:
        def go(model=m):
            try:
                requests.post(f"http://127.0.0.1:{State.port}/fireworks/v1/chat/completions", timeout=180,
                              json=shadow_body(req, model),
                              headers={"api-key": SHADOW_KEY, "x-shadow-correlation-id": corr,
                                       "x-shadow-alias": model["alias"], "x-shadow-primary-model": primary_model,
                                       "x-eval-item-id": headers.get("x-eval-item-id", "-"),
                                       "x-client-app": headers.get("x-client-app", "-")})
            except requests.RequestException:
                pass  # fire-and-forget, like send-one-way-request
        threading.Thread(target=go, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # noqa: N802
        t0 = time.perf_counter()
        path = self.path.split("?")[0]
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
        headers = {k.lower(): v for k, v in self.headers.items()}
        try:
            body = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return self.reply(400, {"error": {"message": "invalid JSON"}})
        if body.get("stream"):
            return self.reply(400, {"error": {"message": "the emulator does not stream; use stream=false"}})

        m_dep = re.fullmatch(r"/openai/deployments/([^/]+)/chat/completions", path)
        if m_dep or path == "/openai/v1/chat/completions":
            if headers.get("api-key") != CLIENT_KEY:
                return self.reply(401, {"statusCode": 401, "message": "Access denied due to invalid subscription key."})
            model = m_dep.group(1) if m_dep else body.get("model", "unknown")
            corr = str(uuid.uuid4())
            kind = headers.get("x-llm-trace-kind", "primary")
            skip = headers.get("x-shadow-skip", "").lower() in ("true", "1")
            force = headers.get("x-shadow-force", "").lower() in ("true", "1")
            if kind == "primary" and not skip and (force or random.randrange(100) < State.sample_rate):
                fire_shadows(body, corr, model, headers)
            answer, sim_ms = synthesize(headers.get("x-eval-item-id", ""), "primary", PROFILES["primary"], body)
            b0 = time.perf_counter()
            time.sleep(sim_ms / 1000 * State.time_scale)
            backend_ms = (time.perf_counter() - b0) * 1000
            resp = completion(f"{model}-sim", answer, body)
            trace(kind, corr, model, model, "", headers, 200, backend_ms, (time.perf_counter() - t0) * 1000, resp, raw)
            return self.reply(200, resp)

        if path == "/fireworks/v1/chat/completions":
            if headers.get("api-key") != SHADOW_KEY:
                return self.reply(401, {"statusCode": 401, "message": "Access denied due to invalid subscription key."})
            alias = headers.get("x-shadow-alias", body.get("model", "unknown"))
            idx = next((i for i, m in enumerate(State.shadow_models) if m["alias"] == alias), 0)
            profile = DEFAULT_SHADOW_PROFILES[idx % len(DEFAULT_SHADOW_PROFILES)]
            answer, sim_ms = synthesize(headers.get("x-eval-item-id", ""), alias, profile, body)
            b0 = time.perf_counter()
            time.sleep(sim_ms / 1000 * State.time_scale)
            backend_ms = (time.perf_counter() - b0) * 1000
            resp = completion(body.get("model", "unknown"), answer, body)
            kind = "shadow" if "x-shadow-correlation-id" in headers else "direct"
            corr = headers.get("x-shadow-correlation-id", str(uuid.uuid4()))
            trace(kind, corr, body.get("model"), alias, headers.get("x-shadow-primary-model", ""), headers, 200,
                  backend_ms, (time.perf_counter() - t0) * 1000, resp, raw)
            return self.reply(200, resp)

        return self.reply(404, {"statusCode": 404, "message": "Resource not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--dataset", default=str(ROOT / "client-app/datasets/contoso_support.jsonl"))
    ap.add_argument("--models", default=str(ROOT / "config/shadow-models.json"))
    ap.add_argument("--traces", default=str(ROOT / "data/emulator-traces.jsonl"))
    ap.add_argument("--sample-rate", type=int, default=100)
    ap.add_argument("--time-scale", type=float, default=1.0, help="<1 to run faster (latencies scale too)")
    a = ap.parse_args()
    for line in pathlib.Path(a.dataset).read_text(encoding="utf-8").splitlines():
        if line.strip():
            it = json.loads(line)
            if it.get("expected"):
                State.expected[str(it["id"])] = it["expected"]
    State.shadow_models = json.loads(pathlib.Path(a.models).read_text())
    State.sample_rate, State.time_scale, State.port = a.sample_rate, a.time_scale, a.port
    State.trace_file = pathlib.Path(a.traces)
    State.trace_file.parent.mkdir(parents=True, exist_ok=True)
    print(f"Emulator on http://127.0.0.1:{a.port}  client key '{CLIENT_KEY}'  shadows: "
          f"{', '.join(m['alias'] for m in State.shadow_models)}  traces -> {State.trace_file}")
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
