#!/usr/bin/env python3
"""
Collect llm-trace/v1 records into the local trace store (SQLite).

  Azure:   python evaluator/collect.py --source eventhub          (reads the 'llm-traces' hub)
  Offline: python evaluator/collect.py --source jsonl --path data/emulator-traces.jsonl

Settings (.env): EVENTHUB_CONNECTION_STRING (Listen rule), EVENTHUB_NAME, EVENTHUB_CONSUMER_GROUP
"""
from __future__ import annotations

import argparse
import json
import threading
import time

from common import connect, env, load_dataset, load_env, upsert_trace


def from_jsonl(con, path: str) -> tuple[int, int]:
    total = new = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            total += 1
            new += upsert_trace(con, json.loads(line))
    con.commit()
    return total, new


def from_eventhub(con, idle_seconds: int, max_seconds: int) -> tuple[int, int]:
    try:
        from azure.eventhub import EventHubConsumerClient
    except ImportError:
        raise SystemExit("Install the Event Hubs SDK first: pip install -r requirements.txt")

    conn = env("EVENTHUB_CONNECTION_STRING", required=True)
    hub = env("EVENTHUB_NAME", "llm-traces")
    group = env("EVENTHUB_CONSUMER_GROUP", "evaluator")
    client = EventHubConsumerClient.from_connection_string(conn, consumer_group=group, eventhub_name=hub)
    state = {"total": 0, "new": 0, "bad": 0, "last": time.time()}
    lock = threading.Lock()

    def on_batch(_ctx, events):
        with lock:
            for ev in events:
                state["total"] += 1
                try:
                    state["new"] += upsert_trace(con, json.loads(ev.body_as_str(encoding="UTF-8")))
                except (json.JSONDecodeError, KeyError, TypeError):
                    state["bad"] += 1  # truncated (>200 KB) or foreign message
            con.commit()
            if events:
                state["last"] = time.time()

    # Always read the retained window from the beginning; duplicates are ignored by request id.
    worker = threading.Thread(target=client.receive_batch, kwargs=dict(
        on_event_batch=on_batch, starting_position="-1", max_wait_time=3, max_batch_size=200), daemon=True)
    worker.start()
    started = time.time()
    while time.time() - state["last"] < idle_seconds and time.time() - started < max_seconds:
        time.sleep(1)
    client.close()
    if state["bad"]:
        print(f"  skipped {state['bad']} unreadable message(s)")
    return state["total"], state["new"]


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["eventhub", "jsonl"], default="eventhub")
    ap.add_argument("--path", help="JSONL file when --source jsonl")
    ap.add_argument("--dataset", default=env("DATASET_FILE"), help="dataset JSONL (adds expected answers)")
    ap.add_argument("--idle-seconds", type=int, default=15, help="stop after this many seconds without new events")
    ap.add_argument("--max-seconds", type=int, default=300)
    ap.add_argument("--db")
    a = ap.parse_args()

    con = connect(a.db)
    if a.dataset:
        print(f"Dataset items loaded: {load_dataset(con, a.dataset)}")
    total, new = from_jsonl(con, a.path) if a.source == "jsonl" else from_eventhub(con, a.idle_seconds, a.max_seconds)
    print(f"Read {total} trace(s), {new} new.")
    for r in con.execute("SELECT kind, COALESCE(alias, model) m, COUNT(*) n FROM traces GROUP BY kind, m ORDER BY kind, m"):
        print(f"  {r['kind']:8s} {r['m']:45s} {r['n']:5d}")


if __name__ == "__main__":
    main()
