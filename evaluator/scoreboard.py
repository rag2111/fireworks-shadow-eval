#!/usr/bin/env python3
"""
Scoreboard: latency, cost and pass rate of the production model vs every open-weight shadow model.

  python evaluator/scoreboard.py                     # console + reports/scoreboard.html, .json, calls.csv
  python evaluator/scoreboard.py --target-pass 0.9   # quality bar for the recommendation

Latency = backend latency measured by APIM (time from forwarding the request to the model until the
full response was received), so gateway overhead is excluded for both primary and shadow calls.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import pathlib
import statistics
from collections import defaultdict

from common import ROOT, Pricing, clean_answer, connect, env, last_user_turn, load_env, percentile


def fmt_ms(v):
    return "-" if v is None else (f"{v/1000:.2f} s" if v >= 1000 else f"{v:.0f} ms")


def fmt_money(v, digits=4):
    return "-" if v is None else f"${v:,.{digits}f}"


def fmt_pct(v, signed=False):
    if v is None:
        return "-"
    return f"{v*100:+.0f}%" if signed else f"{v*100:.0f}%"


def build(con, pricing: Pricing, judge_model: str | None, target_pass: float):
    rows = con.execute("SELECT * FROM traces WHERE kind IN ('primary','shadow') ORDER BY ts").fetchall()
    jq = "SELECT * FROM judgments" + (" WHERE judge_model = ?" if judge_model else "")
    judgments = {}
    for j in con.execute(jq, (judge_model,) if judge_model else ()):
        judgments[j["request_id"]] = j  # last one wins when several judges exist
    judges_used = sorted({j["judge_model"] for j in judgments.values()})
    dataset = {r["item_id"]: r for r in con.execute("SELECT * FROM dataset")}

    primaries = {r["correlation_id"]: r for r in rows if r["kind"] == "primary"}
    by_model = defaultdict(list)
    for r in rows:
        label = r["model"] if r["kind"] == "primary" else (r["alias"] or r["model"])
        by_model[(r["kind"], label)].append(r)

    def ok(r):
        return r["status_code"] is not None and 200 <= r["status_code"] < 300

    board = []
    for (kind, label), calls in by_model.items():
        succ = [c for c in calls if ok(c)]
        lat = [c["backend_ms"] for c in succ if c["backend_ms"] is not None and not c["stream"]]
        costs = [pricing.cost(c) for c in succ]
        known_costs = [x for x in costs if x is not None]
        tps = [c["completion_tokens"] / (c["backend_ms"] / 1000) for c in succ
               if c["completion_tokens"] and c["backend_ms"] and not c["stream"]]
        judged = [judgments[c["request_id"]] for c in succ if c["request_id"] in judgments]
        # pass rate counts failed calls as failures (an error is not an acceptable answer)
        judged_or_failed = len(judged) + (len(calls) - len(succ) if kind == "shadow" else 0)
        passed = sum(j["passed"] for j in judged)
        entry = {
            "kind": kind, "model": label,
            "provider_model": calls[0]["model"],
            "calls": len(calls), "errors": len(calls) - len(succ),
            "success_rate": len(succ) / len(calls) if calls else None,
            "p50_ms": percentile(lat, 50), "p95_ms": percentile(lat, 95),
            "mean_ms": statistics.fmean(lat) if lat else None,
            "tokens_per_s": percentile(tps, 50),
            "avg_in": statistics.fmean([c["prompt_tokens"] or 0 for c in succ]) if succ else None,
            "avg_out": statistics.fmean([c["completion_tokens"] or 0 for c in succ]) if succ else None,
            "cost_per_call": statistics.fmean(known_costs) if known_costs else None,
            "cost_per_1k": statistics.fmean(known_costs) * 1000 if known_costs else None,
            "judged": len(judged),
            "pass_rate": (passed / judged_or_failed) if judged_or_failed else None,
            "avg_score": statistics.fmean([j["score"] for j in judged]) if judged else None,
        }
        # paired comparison with the primary call that triggered the shadow
        if kind == "shadow":
            d_lat, c_sh, c_pr, faster = [], 0.0, 0.0, 0
            for c in succ:
                p = primaries.get(c["correlation_id"])
                if not p or not ok(p) or p["stream"] or c["backend_ms"] is None or p["backend_ms"] is None:
                    continue
                d_lat.append(c["backend_ms"] - p["backend_ms"])
                faster += c["backend_ms"] < p["backend_ms"]
                cs, cp = pricing.cost(c), pricing.cost(p)
                if cs is not None and cp:
                    c_sh += cs; c_pr += cp
            entry["paired"] = len(d_lat)
            entry["latency_delta_p50_ms"] = percentile(d_lat, 50)
            entry["faster_share"] = faster / len(d_lat) if d_lat else None
            entry["cost_saving"] = (1 - c_sh / c_pr) if c_pr else None
        board.append(entry)

    board.sort(key=lambda e: (e["kind"] != "primary", e["cost_per_1k"] if e["cost_per_1k"] is not None else 9e9))
    shadows = [e for e in board if e["kind"] == "shadow"]
    ready = [e for e in shadows if (e["pass_rate"] or 0) >= target_pass and (e["success_rate"] or 0) >= 0.98]
    for e in shadows:
        e["verdict"] = "meets quality bar" if e in ready else ("below quality bar" if e["judged"] else "not judged")
    best_value = min(ready, key=lambda e: (e["cost_per_1k"] or 9e9, e["p50_ms"] or 9e9)) if ready else None
    fastest = min(ready, key=lambda e: e["p50_ms"] or 9e9) if ready else None
    if best_value:
        best_value["badge"] = "BEST VALUE"
    if fastest and fastest is not best_value:
        fastest["badge"] = "FASTEST"

    # per-call matrix
    shadow_labels = [e["model"] for e in shadows]
    calls = []
    for corr, p in primaries.items():
        item = dataset.get(p["eval_item_id"] or "")
        line = {
            "correlation_id": corr, "item_id": p["eval_item_id"], "category": item["category"] if item else None,
            "question": last_user_turn(p["request_json"])[:300], "primary_model": p["model"],
            "primary": cell(p, pricing, judgments), "expected": item["expected"] if item else None, "shadows": {},
        }
        for r in by_model_corr(rows, corr):
            line["shadows"][r["alias"] or r["model"]] = cell(r, pricing, judgments)
        calls.append(line)
    calls.sort(key=lambda c: (c["item_id"] or "~", c["correlation_id"]))
    return {
        "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "judges": judges_used, "target_pass": target_pass, "currency": pricing.currency,
        "board": board, "shadow_labels": shadow_labels, "calls": calls,
        "best_value": best_value["model"] if best_value else None,
        "unpriced_models": sorted(pricing.unknown),
    }


def by_model_corr(rows, corr):
    return [r for r in rows if r["kind"] == "shadow" and r["correlation_id"] == corr]


def cell(r, pricing, judgments):
    j = judgments.get(r["request_id"])
    return {
        "status": r["status_code"], "latency_ms": r["backend_ms"], "cost": pricing.cost(r),
        "in": r["prompt_tokens"], "out": r["completion_tokens"],
        "score": j["score"] if j else None, "passed": (bool(j["passed"]) if j else None),
        "reasons": j["reasons"] if j else None, "checks": json.loads(j["checks"]) if j and j["checks"] else [],
        "answer": clean_answer(r["content"])[:4000] if r["content"] else (r["tool_calls"] or r["error"] or ""),
    }


# --------------------------------------------------------------------------- outputs
def print_console(rep):
    headers = ["Model", "Role", "Calls", "OK", "p50", "p95", "Δp50 vs prod", "tok/s", "$/1k calls",
               "Saving", "Pass rate", "Score", "Verdict"]
    data = []
    for e in rep["board"]:
        data.append([
            e["model"] + (f"  [{e['badge']}]" if e.get("badge") else ""),
            "production" if e["kind"] == "primary" else "shadow",
            str(e["calls"]), fmt_pct(e["success_rate"]), fmt_ms(e["p50_ms"]), fmt_ms(e["p95_ms"]),
            "-" if e.get("latency_delta_p50_ms") is None else f"{e['latency_delta_p50_ms']:+.0f} ms",
            "-" if e["tokens_per_s"] is None else f"{e['tokens_per_s']:.0f}",
            fmt_money(e["cost_per_1k"], 2), fmt_pct(e.get("cost_saving")),
            fmt_pct(e["pass_rate"]) if e["pass_rate"] is not None else ("baseline" if e["kind"] == "primary" else "-"),
            "-" if e["avg_score"] is None else f"{e['avg_score']:.2f}",
            e.get("verdict", "reference"),
        ])
    try:
        from rich.console import Console
        from rich.table import Table
        t = Table(title=f"LLM shadow evaluation scoreboard  (judge: {', '.join(rep['judges']) or 'none'}; "
                        f"quality bar {rep['target_pass']*100:.0f}%)")
        for h in headers:
            t.add_column(h, justify="left" if h in ("Model", "Role", "Verdict") else "right")
        for row in data:
            t.add_row(*row)
        console = Console()
        if console.width < 170 and not console.is_jupyter:
            console = Console(width=170)
        console.print(t)
    except ImportError:
        print(" | ".join(headers))
        for row in data:
            print(" | ".join(row))
    if rep["unpriced_models"]:
        print(f"WARNING no price for: {', '.join(rep['unpriced_models'])} -> add them to config/pricing.yaml")


def write_csv(rep, path):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["item_id", "category", "correlation_id", "model", "role", "status", "latency_ms", "cost",
                    "prompt_tokens", "completion_tokens", "score", "passed", "judge_reasons", "checks"])
        for c in rep["calls"]:
            for role, label, x in [("production", c["primary_model"], c["primary"])] + \
                                  [("shadow", k, v) for k, v in c["shadows"].items()]:
                w.writerow([c["item_id"], c["category"], c["correlation_id"], label, role, x["status"],
                            x["latency_ms"], x["cost"], x["in"], x["out"], x["score"], x["passed"],
                            x["reasons"], "; ".join(x["checks"])])


def write_html(rep, path):
    e = html.escape
    board = rep["board"]
    max_p50 = max([b["p50_ms"] or 0 for b in board] or [1]) or 1
    max_cost = max([b["cost_per_1k"] or 0 for b in board] or [1]) or 1
    mock = any(j.startswith("mock") for j in rep["judges"])

    def bar(v, vmax, cls):
        w = 0 if v is None else max(2, int(100 * v / vmax))
        return f'<div class="bar {cls}"><span style="width:{w}%"></span></div>'

    cards = []
    for b in board:
        prod = b["kind"] == "primary"
        badge = f'<div class="badge">{e(b["badge"])}</div>' if b.get("badge") else ""
        pr = "baseline" if prod and b["pass_rate"] is None else fmt_pct(b["pass_rate"])
        verdict_cls = "good" if b.get("verdict") == "meets quality bar" else ("bad" if b.get("verdict") == "below quality bar" else "")
        cards.append(f"""
<div class="card {'prod' if prod else ''}">{badge}
  <div class="role">{'Production model' if prod else 'Open-weight on Fireworks'}</div>
  <div class="name">{e(b['model'])}</div>
  <div class="sub">{e(b['provider_model'] if not prod else '')}</div>
  <div class="kpis">
    <div><label>Pass rate</label><b class="{verdict_cls}">{pr}</b><small>{b['judged']} judged · avg {('-' if b['avg_score'] is None else f"{b['avg_score']:.2f}")}/5</small></div>
    <div><label>p50 latency</label><b>{fmt_ms(b['p50_ms'])}</b><small>p95 {fmt_ms(b['p95_ms'])}</small></div>
    <div><label>Cost / 1k calls</label><b>{fmt_money(b['cost_per_1k'], 2)}</b><small>{'' if prod else 'saving ' + fmt_pct(b.get('cost_saving'))}</small></div>
  </div>
  <div class="bars">
    <span>latency</span>{bar(b['p50_ms'], max_p50, 'lat')}
    <span>cost</span>{bar(b['cost_per_1k'], max_cost, 'cost')}
  </div>
  <div class="foot">{b['calls']} calls · {fmt_pct(b['success_rate'])} OK · {('-' if b['tokens_per_s'] is None else f"{b['tokens_per_s']:.0f}")} tok/s
   {'' if prod else ' · Δp50 ' + ('-' if b.get('latency_delta_p50_ms') is None else f"{b['latency_delta_p50_ms']:+.0f} ms") + ' · faster on ' + fmt_pct(b.get('faster_share'))}</div>
</div>""")

    head = "".join(f"<th>{e(lbl)}</th>" for lbl in rep["shadow_labels"])
    trs = []
    for c in rep["calls"]:
        p = c["primary"]
        pscore = "" if p["score"] is None else f' · {p["score"]:.0f}/5'
        tds = [f'<td class="q"><b>{e(c["item_id"] or c["correlation_id"][:8])}</b> <i>{e(c["category"] or "")}</i>'
               f'<details><summary>{e(c["question"][:110])}</summary>'
               f'<p><b>Production answer:</b><br>{e(p["answer"][:1500])}</p>'
               + (f'<p><b>Expected:</b><br>{e(c["expected"][:1500])}</p>' if c["expected"] else "")
               + "</details></td>",
               f'<td class="prod">{fmt_ms(p["latency_ms"])}<br>{fmt_money(p["cost"], 5)}{pscore}</td>']
        for lbl in rep["shadow_labels"]:
            x = c["shadows"].get(lbl)
            if not x:
                tds.append('<td class="na">no shadow</td>'); continue
            if not x["status"] or x["status"] >= 300:
                tds.append(f'<td class="fail">HTTP {x["status"]}<details><summary>error</summary>{e(x["answer"][:800])}</details></td>'); continue
            cls = "na" if x["passed"] is None else ("pass" if x["passed"] else "fail")
            mark = "" if x["passed"] is None else ("PASS" if x["passed"] else "FAIL")
            score = "" if x["score"] is None else f'{x["score"]:.0f}/5'
            faster = ""
            if x["latency_ms"] is not None and p["latency_ms"]:
                faster = f' ({(x["latency_ms"]/p["latency_ms"]-1)*100:+.0f}%)'
            tds.append(f'<td class="{cls}"><b>{mark}</b> {score}<br>{fmt_ms(x["latency_ms"])}{faster}<br>{fmt_money(x["cost"], 5)}'
                       f'<details><summary>answer</summary><p>{e(x["answer"][:1500])}</p>'
                       f'<p><i>{e(x["reasons"] or "")}</i> {e("; ".join(x["checks"]))}</p></details></td>')
        trs.append("<tr>" + "".join(tds) + "</tr>")

    rec = (f'<div class="rec">Recommendation: <b>{e(rep["best_value"])}</b> meets the {rep["target_pass"]*100:.0f}% quality bar at the lowest cost.</div>'
           if rep["best_value"] else f'<div class="rec warn">No open-weight model met the {rep["target_pass"]*100:.0f}% quality bar on this dataset yet.</div>')
    warn = '<div class="rec warn">Mock judge in use: scores are a word-overlap heuristic for pipeline testing, not a quality measure.</div>' if mock else ""
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>LLM shadow evaluation scoreboard</title>
<style>
body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;background:#f5f6f8;color:#1b1f24}}
h1{{margin:0 0 4px;font-size:24px}} .meta{{color:#5b6573;margin-bottom:16px}}
.rec{{background:#e8f5ec;border-left:4px solid #1a7f37;padding:10px 14px;margin:10px 0}} .rec.warn{{background:#fff4e5;border-color:#bf6c00}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:14px;margin:16px 0 26px}}
.card{{background:#fff;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,.08);position:relative}}
.card.prod{{border:2px solid #0f6cbd}} .role{{font-size:11px;text-transform:uppercase;color:#5b6573;letter-spacing:.05em}}
.name{{font-size:18px;font-weight:600;margin-top:2px}} .sub{{font-size:11px;color:#8a94a3;min-height:14px}}
.badge{{position:absolute;top:12px;right:12px;background:#1a7f37;color:#fff;font-size:11px;padding:3px 8px;border-radius:10px}}
.kpis{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:12px 0}} .kpis label{{display:block;font-size:11px;color:#5b6573}}
.kpis b{{font-size:20px}} .kpis small{{display:block;font-size:11px;color:#8a94a3}} b.good{{color:#1a7f37}} b.bad{{color:#c4314b}}
.bars{{display:grid;grid-template-columns:50px 1fr;gap:4px 8px;align-items:center;font-size:11px;color:#5b6573}}
.bar{{background:#eef0f3;height:8px;border-radius:4px}} .bar span{{display:block;height:8px;border-radius:4px}}
.bar.lat span{{background:#0f6cbd}} .bar.cost span{{background:#bf6c00}} .foot{{font-size:11px;color:#5b6573;margin-top:10px}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12px}} th,td{{border:1px solid #e1e4e8;padding:6px;vertical-align:top}}
th{{background:#eef0f3;position:sticky;top:0}} td.q{{max-width:360px}} td.prod{{background:#eaf2fb}}
td.pass{{background:#e8f5ec}} td.fail{{background:#fdecee}} td.na{{color:#8a94a3}} details summary{{cursor:pointer;color:#0f6cbd}}
details p{{white-space:pre-wrap;max-width:520px}}
</style></head><body>
<h1>LLM shadow evaluation scoreboard</h1>
<div class="meta">Generated {e(rep['generated'])} · judge: {e(', '.join(rep['judges']) or 'none')} · quality bar: pass rate ≥ {rep['target_pass']*100:.0f}% · prices in {e(rep['currency'])} from config/pricing.yaml · latency = model backend time measured at the gateway</div>
{warn}{rec}
<div class="grid">{''.join(cards)}</div>
<h2>Call by call</h2>
<table><thead><tr><th>Request</th><th>Production</th>{head}</tr></thead><tbody>{''.join(trs)}</tbody></table>
</body></html>"""
    pathlib.Path(path).write_text(doc, encoding="utf-8")


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db")
    ap.add_argument("--judge-model", help="restrict to one judge (provider:model)")
    ap.add_argument("--target-pass", type=float, default=float(env("TARGET_PASS_RATE", "0.9")))
    ap.add_argument("--out", default=str(ROOT / "reports"))
    a = ap.parse_args()
    con = connect(a.db)
    rep = build(con, Pricing(), a.judge_model, a.target_pass)
    if not rep["board"]:
        raise SystemExit("No traces yet. Run the client app, then evaluator/collect.py.")
    out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)
    print_console(rep)
    write_html(rep, out / "scoreboard.html")
    write_csv(rep, out / "calls.csv")
    (out / "scoreboard.json").write_text(json.dumps(rep, indent=2, default=str), encoding="utf-8")
    print(f"\nReports: {out/'scoreboard.html'} | {out/'calls.csv'} | {out/'scoreboard.json'}")


if __name__ == "__main__":
    main()
