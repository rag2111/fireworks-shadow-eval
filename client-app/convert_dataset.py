#!/usr/bin/env python3
"""
Convert a customer's data into the demo dataset format (JSONL, one request per line).

Accepted inputs
  CSV  with columns: id (optional), system (optional), prompt, expected (optional), category (optional)
  JSONL of chat requests: {"messages": [...], ...}  (e.g. exported from app logs) - "expected" optional

  python client-app/convert_dataset.py my_prompts.csv  client-app/datasets/customer.jsonl
  python client-app/convert_dataset.py app_logs.jsonl  client-app/datasets/customer.jsonl --system-file prompt.txt

Output line: {"id", "category", "messages", "expected"?, "response_format"?, "max_tokens"?, "temperature"?}
Remove or mask personal data before sharing a dataset outside the customer tenant.
"""
import argparse
import csv
import json
import pathlib

KEEP = ("expected", "category", "response_format", "max_tokens", "max_completion_tokens", "temperature",
        "top_p", "tools", "tool_choice")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--system-file", help="system prompt to prepend when the source has none")
    ap.add_argument("--max-tokens", type=int, default=None)
    a = ap.parse_args()
    system = pathlib.Path(a.system_file).read_text(encoding="utf-8").strip() if a.system_file else None
    out = []
    src = pathlib.Path(a.src)
    if src.suffix.lower() == ".csv":
        with open(src, newline="", encoding="utf-8-sig") as fh:
            for i, row in enumerate(csv.DictReader(fh), 1):
                sys_prompt = (row.get("system") or system or "").strip()
                msgs = ([{"role": "system", "content": sys_prompt}] if sys_prompt else []) + \
                       [{"role": "user", "content": row["prompt"]}]
                rec = {"id": row.get("id") or f"item-{i:04d}", "category": row.get("category") or "general", "messages": msgs}
                if row.get("expected"):
                    rec["expected"] = row["expected"]
                out.append(rec)
    else:
        for i, line in enumerate(src.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            req = json.loads(line)
            msgs = req["messages"]
            if system and not any(m.get("role") in ("system", "developer") for m in msgs):
                msgs = [{"role": "system", "content": system}] + msgs
            rec = {"id": str(req.get("id") or f"item-{i:04d}"), "messages": msgs}
            rec.update({k: req[k] for k in KEEP if k in req})
            rec.setdefault("category", "general")
            out.append(rec)
    if a.max_tokens:
        for r in out:
            r.setdefault("max_tokens", a.max_tokens)
    with open(a.dst, "w", encoding="utf-8") as fh:
        for r in out:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"Wrote {len(out)} item(s) to {a.dst}")


if __name__ == "__main__":
    main()
