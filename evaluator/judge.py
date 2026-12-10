#!/usr/bin/env python3
"""
LLM-as-judge: grades every open-weight (shadow) answer against the production model's answer
(and against the dataset's expected answer when one exists). Primary answers are graded only
when an expected answer exists - otherwise the primary model is the baseline.

  python evaluator/judge.py                    # judge everything not judged yet
  python evaluator/judge.py --rejudge          # judge again (e.g. after changing the rubric)

Settings (.env):
  JUDGE_PROVIDER   foundry | azure | openai | mock   (mock = word-overlap heuristic, pipeline tests only)
  JUDGE_ENDPOINT   foundry: https://<resource>.services.ai.azure.com   (OpenAI v1 API, written by write-env.sh)
                   azure:   https://<resource>.openai.azure.com (deployment route + api-version)
                   openai:  base URL that ends in /v1 (e.g. https://api.openai.com/v1)
  JUDGE_MODEL      deployment name (foundry / azure) or model name (openai)
  JUDGE_API_KEY    optional for foundry / azure: empty = keyless, uses your `az login` (Entra ID token)
  JUDGE_API_VERSION  azure only, default 2024-10-21
  PASS_THRESHOLD   minimum score (1-5) that counts as a pass, default 4
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import re
import shutil
import subprocess
import threading
import time

import requests

from common import clean_answer, connect, env, load_env

RUBRIC = """You are an impartial evaluator for an enterprise migration study. A production application
currently uses a frontier model. We are testing whether a cheaper open-weight model can answer the
same requests with acceptable quality.

You receive the conversation sent to the model, optionally an EXPECTED answer (ground truth written
by the business), optionally a REFERENCE answer (produced by the current production model), and the
CANDIDATE answer to grade.

Grading rules:
- If an EXPECTED answer is given, it is the ground truth. Otherwise use the REFERENCE answer as the bar.
- Judge substance: factual correctness, completeness of the key points, compliance with the system
  prompt and with the requested format/language, safety. Ignore wording, style and length differences
  unless the instructions ask for a specific style or length.
- Penalise hallucinated facts, missing required fields, wrong language, ignored constraints.
- A candidate may be better than the reference; score it accordingly.

Score scale (integer):
5 = equivalent or better than the bar; no meaningful issue
4 = minor differences an end user would not care about
3 = noticeable omission or issue; usable with edits
2 = significant error or omission; not acceptable
1 = wrong, unsafe, empty or unusable

Return ONLY a JSON object: {"score": <1-5>, "reasons": "<max 60 words>"}"""


# --------------------------------------------------------------------------- judge clients
class JudgeClient:
    def __init__(self):
        self.provider = (env("JUDGE_PROVIDER", "foundry") or "foundry").lower()
        self.model = env("JUDGE_MODEL", "mock-judge" if self.provider == "mock" else None,
                         required=self.provider != "mock")
        if self.provider == "mock":
            return
        self.endpoint = env("JUDGE_ENDPOINT", required=True).rstrip("/")
        self.key = env("JUDGE_API_KEY", "") or ""
        if self.provider == "openai" and not self.key:
            raise SystemExit("Missing setting JUDGE_API_KEY (required for JUDGE_PROVIDER=openai).")
        self.api_version = env("JUDGE_API_VERSION", "2024-10-21")
        self.session = requests.Session()
        self._token, self._token_exp, self._lock = None, 0.0, threading.Lock()

    def _entra_token(self) -> str:
        """Keyless access to Foundry: Entra ID token from the Azure CLI login (cached ~45 min)."""
        with self._lock:
            if self._token and time.time() < self._token_exp:
                return self._token
            az = shutil.which("az") or shutil.which("az.cmd")
            if not az:
                raise SystemExit("JUDGE_API_KEY is empty and the Azure CLI is not available for a keyless token.")
            out = subprocess.run([az, "account", "get-access-token", "--resource", "https://cognitiveservices.azure.com",
                                  "--query", "accessToken", "-o", "tsv"], capture_output=True, text=True)
            if out.returncode != 0:
                raise SystemExit(f"Could not get an Entra ID token (run az login): {out.stderr.strip()}")
            self._token, self._token_exp = out.stdout.strip(), time.time() + 45 * 60
            return self._token

    def _auth(self, headers: dict):
        if self.key:
            headers["api-key"] = self.key
        else:
            headers["Authorization"] = f"Bearer {self._entra_token()}"

    def name(self) -> str:
        return f"{self.provider}:{self.model}"

    def grade(self, prompt: str) -> dict:
        if self.provider == "mock":
            raise RuntimeError("mock grading is done by heuristic_grade")
        headers = {"Content-Type": "application/json",
                   # if the judge is reached through the same APIM, never mirror or mix its calls
                   "x-shadow-skip": "true", "x-llm-trace-kind": "judge"}
        body = {"messages": [{"role": "system", "content": RUBRIC}, {"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"}}
        if env("JUDGE_TEMPERATURE"):
            body["temperature"] = float(env("JUDGE_TEMPERATURE"))
        if self.provider == "foundry":
            url = f"{self.endpoint}/openai/v1/chat/completions"
            body["model"] = self.model
            self._auth(headers)
        elif self.provider == "azure":
            url = f"{self.endpoint}/openai/deployments/{self.model}/chat/completions?api-version={self.api_version}"
            self._auth(headers)
        else:
            url = f"{self.endpoint}/chat/completions"
            headers["Authorization"] = f"Bearer {self.key}"
            body["model"] = self.model
        for attempt in range(4):
            r = self.session.post(url, headers=headers, json=body, timeout=180)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(float(r.headers.get("retry-after", 2 ** (attempt + 1))))
                continue
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"] or ""
            return parse_verdict(text)
        raise RuntimeError("judge unavailable")


def parse_verdict(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    data = json.loads(m.group(0) if m else text)
    score = float(data.get("score"))
    return {"score": max(1.0, min(5.0, score)), "reasons": str(data.get("reasons", ""))[:600]}


def _tokens(s: str) -> list[str]:
    return re.findall(r"[\w\-\.]+", s.lower())


def heuristic_grade(candidate: str, bar: str) -> dict:
    """Word-overlap F1 mapped to 1-5. ONLY for offline pipeline tests - not a quality measure."""
    c, b = _tokens(candidate), _tokens(bar)
    if not c or not b:
        return {"score": 1.0, "reasons": "mock judge: empty answer"}
    common = sum(min(c.count(w), b.count(w)) for w in set(c))
    if common == 0:
        return {"score": 1.0, "reasons": "mock judge: no overlap"}
    p, r = common / len(c), common / len(b)
    f1 = 2 * p * r / (p + r)
    score = 5 if f1 >= 0.95 else 4 if f1 >= 0.85 else 3 if f1 >= 0.7 else 2 if f1 >= 0.5 else 1
    if set(re.findall(r"\d+", candidate)) != set(re.findall(r"\d+", bar)):
        score = min(score, 2)  # numbers differ from the bar -> treat as a factual error
    return {"score": float(score), "reasons": f"mock judge: token F1={f1:.2f}"}


# --------------------------------------------------------------------------- deterministic checks
def wants_json(request: dict) -> bool:
    rf = request.get("response_format") or {}
    return isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema")


def tool_names(tool_calls_json: str | None) -> set[str]:
    try:
        return {c.get("function", {}).get("name") for c in json.loads(tool_calls_json or "[]")}
    except (json.JSONDecodeError, AttributeError):
        return set()


def hard_checks(row, request: dict, primary_row) -> list[str]:
    failures = []
    answer = clean_answer(row["content"])
    if not answer and not row["tool_calls"]:
        failures.append("empty answer")
    if row["finish_reason"] == "length":
        failures.append("truncated (max_tokens reached)")
    if wants_json(request) and answer:
        try:
            json.loads(answer)
        except json.JSONDecodeError:
            failures.append("invalid JSON while JSON output was requested")
    if primary_row is not None and primary_row["tool_calls"]:
        if tool_names(row["tool_calls"]) != tool_names(primary_row["tool_calls"]):
            failures.append("different tool call than the production model")
    return failures


def build_prompt(request: dict, expected: str | None, reference: str | None, candidate: str, cand_tools: str | None) -> str:
    convo = []
    for m in request.get("messages", []):
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
        convo.append(f"[{m.get('role')}]\n{c}")
    convo_txt = "\n\n".join(convo)
    if len(convo_txt) > 24000:
        convo_txt = convo_txt[:12000] + "\n...[truncated]...\n" + convo_txt[-12000:]
    parts = [f"## CONVERSATION\n{convo_txt}"]
    if request.get("response_format"):
        parts.append(f"## REQUESTED OUTPUT FORMAT\n{json.dumps(request['response_format'])[:2000]}")
    if expected:
        parts.append(f"## EXPECTED ANSWER (ground truth)\n{expected}")
    if reference:
        parts.append(f"## REFERENCE ANSWER (current production model)\n{reference}")
    cand = candidate + (f"\n[tool calls] {cand_tools}" if cand_tools else "")
    parts.append(f"## CANDIDATE ANSWER\n{cand}")
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- main
def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db")
    ap.add_argument("--rejudge", action="store_true")
    ap.add_argument("--workers", type=int, default=int(env("JUDGE_WORKERS", "4")))
    ap.add_argument("--limit", type=int, default=0, help="judge at most N calls (0 = all)")
    a = ap.parse_args()

    threshold = float(env("PASS_THRESHOLD", "4"))
    judge = JudgeClient()
    con = connect(a.db)
    if a.rejudge:
        con.execute("DELETE FROM judgments WHERE judge_model = ?", (judge.name(),))
        con.commit()

    primaries = {r["correlation_id"]: r for r in con.execute(
        "SELECT * FROM traces WHERE kind = 'primary' AND status_code BETWEEN 200 AND 299")}
    expected = {r["item_id"]: r["expected"] for r in con.execute("SELECT item_id, expected FROM dataset")}
    done = {r["request_id"] for r in con.execute("SELECT request_id FROM judgments WHERE judge_model = ?", (judge.name(),))}

    jobs = []
    rows = con.execute("SELECT * FROM traces WHERE kind IN ('primary','shadow') AND status_code BETWEEN 200 AND 299").fetchall()
    for row in rows:
        if row["request_id"] in done:
            continue
        prim = primaries.get(row["correlation_id"])
        if prim is None or prim["stream"]:
            continue  # no non-streamed baseline to compare with
        exp = expected.get(row["eval_item_id"] or "")
        if row["kind"] == "primary" and not exp:
            continue  # primary is the baseline when there is no ground truth
        try:
            request = json.loads(prim["request_json"] or "{}")
        except json.JSONDecodeError:
            request = {}
        ref = None if row["kind"] == "primary" else clean_answer(prim["content"]) or prim["tool_calls"]
        jobs.append((row, prim, request, exp, ref))
    if a.limit:
        jobs = jobs[: a.limit]
    print(f"Judge {judge.name()} | {len(jobs)} call(s) to grade | pass threshold {threshold:g}/5")

    def run(job):
        row, prim, request, exp, ref = job
        checks = hard_checks(row, request, None if row["kind"] == "primary" else prim)
        candidate = clean_answer(row["content"])
        if judge.provider == "mock":
            verdict = heuristic_grade(candidate or (row["tool_calls"] or ""), exp or ref or "")
        else:
            verdict = judge.grade(build_prompt(request, exp, ref, candidate, row["tool_calls"]))
        score = verdict["score"]
        if checks:
            score = min(score, 2.0)
        passed = score >= threshold and not checks
        return row["request_id"], ("expected" if exp else "primary"), score, passed, verdict["reasons"], checks

    ok = failed = 0
    with cf.ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        futures = {pool.submit(run, j): j for j in jobs}
        for fut in cf.as_completed(futures):
            try:
                rid, ref_kind, score, passed, reasons, checks = fut.result()
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"  judge error: {e}")
                continue
            con.execute("INSERT OR REPLACE INTO judgments VALUES (?,?,?,?,?,?,?,?)",
                        (rid, judge.name(), ref_kind, score, int(passed), reasons, json.dumps(checks),
                         dt.datetime.now(dt.timezone.utc).isoformat()))
            con.commit()
            ok += 1
    print(f"Graded {ok} call(s); {failed} error(s).")


if __name__ == "__main__":
    main()
