"""Shared helpers: settings (.env), trace store (SQLite), pricing and small utilities."""
from __future__ import annotations

import json
import os
import pathlib
import re
import sqlite3
from typing import Any, Optional

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "traces.db"


# --------------------------------------------------------------------------- settings
def load_env(path: Optional[str] = None) -> None:
    """Minimal .env loader (KEY=VALUE lines). Existing environment variables win."""
    p = pathlib.Path(path) if path else ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = re.split(r"\s+#", v, maxsplit=1)[0]      # drop inline comments ("KEY=value   # note")
        v = v.strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


def env(name: str, default: Optional[str] = None, required: bool = False) -> Optional[str]:
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"Missing setting {name}. Set it in .env or the environment.")
    return v


# --------------------------------------------------------------------------- store
SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    request_id        TEXT PRIMARY KEY,
    correlation_id    TEXT NOT NULL,
    kind              TEXT NOT NULL,          -- primary | shadow | direct | judge
    model             TEXT,
    alias             TEXT,
    response_model    TEXT,
    primary_model     TEXT,
    eval_item_id      TEXT,
    client_app        TEXT,
    ts                TEXT,
    status_code       INTEGER,
    stream            INTEGER,
    backend_ms        REAL,
    gateway_ms        REAL,
    prompt_tokens     INTEGER,
    cached_tokens     INTEGER,
    completion_tokens INTEGER,
    reasoning_tokens  INTEGER,
    finish_reason     TEXT,
    request_json      TEXT,
    content           TEXT,
    tool_calls        TEXT,
    error             TEXT,
    raw               TEXT
);
CREATE INDEX IF NOT EXISTS ix_traces_corr ON traces(correlation_id);
CREATE TABLE IF NOT EXISTS judgments (
    request_id   TEXT NOT NULL,               -- the judged call
    judge_model  TEXT NOT NULL,
    reference    TEXT NOT NULL,               -- 'primary' or 'expected'
    score        REAL,
    passed       INTEGER,
    reasons      TEXT,
    checks       TEXT,
    ts           TEXT,
    PRIMARY KEY (request_id, judge_model)
);
CREATE TABLE IF NOT EXISTS dataset (
    item_id   TEXT PRIMARY KEY,
    category  TEXT,
    expected  TEXT,
    raw       TEXT
);
"""


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    p = pathlib.Path(db_path or env("TRACE_DB", str(DEFAULT_DB)))
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def _int(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def upsert_trace(con: sqlite3.Connection, rec: dict) -> bool:
    """Insert one llm-trace/v1 record. Returns True when it is new."""
    if not rec.get("requestId") or not rec.get("correlationId"):
        return False
    usage = rec.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    cdetails = usage.get("completion_tokens_details") or {}
    cur = con.execute(
        """INSERT OR IGNORE INTO traces VALUES
           (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            rec["requestId"], rec["correlationId"], rec.get("kind", "primary"), rec.get("model"),
            rec.get("alias"), rec.get("responseModel"), rec.get("primaryModel"),
            (rec.get("evalItemId") or "").strip("-") or None, rec.get("clientApp"), rec.get("timestamp"),
            _int(rec.get("statusCode")), 1 if rec.get("stream") else 0,
            rec.get("backendLatencyMs"), rec.get("gatewayLatencyMs"),
            _int(usage.get("prompt_tokens")), _int(details.get("cached_tokens")) or 0,
            _int(usage.get("completion_tokens")), _int(cdetails.get("reasoning_tokens")),
            rec.get("finishReason"), rec.get("request"), rec.get("content"), rec.get("toolCalls"),
            rec.get("error"), json.dumps(rec, ensure_ascii=False),
        ),
    )
    return cur.rowcount > 0


def load_dataset(con: sqlite3.Connection, path: str) -> int:
    n = 0
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        con.execute("INSERT OR REPLACE INTO dataset VALUES (?,?,?,?)",
                    (str(item["id"]), item.get("category"), item.get("expected"), json.dumps(item, ensure_ascii=False)))
        n += 1
    con.commit()
    return n


# --------------------------------------------------------------------------- pricing
class Pricing:
    def __init__(self, path: Optional[str] = None):
        import yaml  # PyYAML
        p = pathlib.Path(path or env("PRICING_FILE", str(ROOT / "config" / "pricing.yaml")))
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        self.currency = cfg.get("currency", "USD")
        self.models = {k.lower(): v for k, v in (cfg.get("models") or {}).items()}
        self.aliases = {k.lower(): v.lower() for k, v in (cfg.get("aliases") or {}).items()}
        # Foundry deployment name -> catalog model name, written by scripts/write-env.sh from the
        # Terraform outputs (so custom deployment names are priced without editing this file).
        dep_file = pathlib.Path(env("DEPLOYMENTS_FILE", str(ROOT / "config" / "deployments.json")))
        if dep_file.exists():
            for dep, info in json.loads(dep_file.read_text(encoding="utf-8")).items():
                model = info.get("model_name") if isinstance(info, dict) else info
                if model:
                    self.aliases.setdefault(dep.lower(), model.lower())
        self.unknown: set[str] = set()

    def lookup(self, *names: Optional[str]) -> Optional[dict]:
        for name in names:
            if not name:
                continue
            n = name.lower()
            if n in self.models:
                return self.models[n]
            if n in self.aliases and self.aliases[n] in self.models:
                return self.models[self.aliases[n]]
        for name in names:  # longest prefix, e.g. gpt-5.4-2026-03-05 -> gpt-5.4
            if not name:
                continue
            n = name.lower()
            best = max((k for k in self.models if n.startswith(k)), key=len, default=None)
            if best:
                return self.models[best]
        self.unknown.add(" / ".join(x for x in names if x))
        return None

    def cost(self, row: sqlite3.Row) -> Optional[float]:
        price = self.lookup(row["model"], row["alias"], row["response_model"])
        if price is None or row["prompt_tokens"] is None:
            return None
        cached = row["cached_tokens"] or 0
        uncached = max((row["prompt_tokens"] or 0) - cached, 0)
        out = row["completion_tokens"] or 0
        return (uncached * price["input"] + cached * price.get("cached_input", price["input"])
                + out * price["output"]) / 1_000_000


# --------------------------------------------------------------------------- text helpers
THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)


def clean_answer(text: Optional[str]) -> str:
    """Remove inline reasoning blocks some open-weight models emit before the answer."""
    if not text:
        return ""
    return THINK_RE.sub("", text).strip()


def last_user_turn(request_json: Optional[str]) -> str:
    try:
        msgs = json.loads(request_json or "{}").get("messages", [])
    except json.JSONDecodeError:
        return ""
    for m in reversed(msgs):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
            return c or ""
    return ""


def percentile(values: list[float], p: float) -> Optional[float]:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = (len(vals) - 1) * p / 100
    f, c = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[f] + (vals[c] - vals[f]) * (k - f)
