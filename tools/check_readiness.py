#!/usr/bin/env python3
"""
Readiness check for Fireworks on Microsoft Foundry - run it BEFORE terraform apply.

Checks, for the subscription and region in infra/terraform.tfvars:
  1. Azure CLI sign-in and the target subscription.
  2. Resource providers: Microsoft.CognitiveServices, Microsoft.ApiManagement, Microsoft.EventHub.
  3. The Fireworks.EnableDeploy subscription feature (Fireworks on Foundry), state Registered.
  4. Your role on the subscription (Owner, or Contributor + User Access Administrator).
  5. Every model in the tfvars (primary, judge, Fireworks shadows) exists in the region's catalog with
     the requested format / version / deployment type (SKU), and is not retired.
  6. Quota: free capacity of each quota pool vs. the capacity the tfvars asks for (summed per pool).
It also lists every Fireworks model and quota line visible to the subscription in that region.

Usage:
  python3 tools/check_readiness.py [--tfvars infra/terraform.tfvars] [--subscription <id>] [--location <region>]
                                   [--register] [--wait] [--json report.json]
  --register  registers missing resource providers and the Fireworks.EnableDeploy feature
              (requires Owner/Contributor on the subscription; you accept the Fireworks terms).
  --wait      after --register, polls until the feature shows Registered (up to 40 minutes).

Exit code: 0 = ready, 1 = blocking issue found, 2 = Azure CLI not available / not signed in.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import tfvars_lite  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
FEATURE = "Fireworks.EnableDeploy"
FEATURE_NAMESPACE_GUESS = "Microsoft.CognitiveServices"
PROVIDERS = ["Microsoft.CognitiveServices", "Microsoft.ApiManagement", "Microsoft.EventHub"]
DATA_ZONE_US = {"eastus", "eastus2", "centralus", "northcentralus", "southcentralus", "westus", "westus3"}
EU_REGIONS = {"westeurope", "northeurope", "swedencentral", "francecentral", "germanywestcentral", "italynorth",
              "spaincentral", "polandcentral", "norwayeast", "switzerlandnorth", "belgiumcentral", "denmarkeast",
              "austriaeast", "germanynorth", "francesouth", "switzerlandwest", "norwaywest", "swedensouth"}
OWNER_LIKE = {"Owner", "User Access Administrator", "Role Based Access Control Administrator"}


# --------------------------------------------------------------------------- az runner
class Az:
    """Runs az CLI commands. READINESS_FIXTURES=<dir> replays saved JSON instead (offline tests)."""

    def __init__(self):
        self.fixtures = os.environ.get("READINESS_FIXTURES")
        self.az = None if self.fixtures else (shutil.which("az") or shutil.which("az.cmd"))

    def available(self) -> bool:
        return bool(self.fixtures or self.az)

    def run(self, key: str, *args: str, default=None, check=False):
        if self.fixtures:
            f = pathlib.Path(self.fixtures) / f"{key}.json"
            return json.loads(f.read_text()) if f.exists() else default
        cmd = [self.az, *args, "-o", "json", "--only-show-errors"]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            if check:
                raise RuntimeError(p.stderr.strip() or p.stdout.strip())
            return default
        out = p.stdout.strip()
        return json.loads(out) if out else default


# --------------------------------------------------------------------------- report
class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, str]] = []   # (status, check, detail)
        self.tables: list[tuple[str, list[str], list[list[str]]]] = []

    def add(self, status: str, check: str, detail: str = ""):
        self.rows.append((status, check, detail))

    def table(self, title: str, header: list[str], rows: list[list[str]]):
        self.tables.append((title, header, rows))

    @property
    def blocking(self) -> int:
        return sum(1 for s, *_ in self.rows if s == "FAIL")

    def print(self):
        try:
            from rich.console import Console
            from rich.table import Table
            con = Console(width=max(140, shutil.get_terminal_size((160, 40)).columns))
            colour = {"OK": "green", "WARN": "yellow", "FAIL": "red", "INFO": "cyan"}
            t = Table(title="Fireworks on Foundry - readiness", show_lines=False)
            for h in ("Status", "Check", "Detail"):
                t.add_column(h, overflow="fold")
            for s, c, d in self.rows:
                t.add_row(f"[{colour.get(s, 'white')}]{s}[/]", c, d)
            con.print(t)
            for title, header, rows in self.tables:
                tt = Table(title=title)
                for h in header:
                    tt.add_column(h, overflow="fold")
                for r in rows:
                    tt.add_row(*[str(x) for x in r])
                con.print(tt)
        except ImportError:
            for s, c, d in self.rows:
                print(f"[{s:4}] {c}: {d}")
            for title, header, rows in self.tables:
                print(f"\n{title}\n  " + " | ".join(header))
                for r in rows:
                    print("  " + " | ".join(str(x) for x in r))
        verdict = "READY" if not self.blocking else f"NOT READY - {self.blocking} blocking issue(s)"
        print(f"\n==> {verdict}")


# --------------------------------------------------------------------------- helpers
def requested_deployments(cfg: dict) -> list[dict]:
    out = []
    p = cfg.get("primary_model") or {}
    if p and p.get("source", "foundry") == "foundry":
        out.append({"role": "primary", "name": p.get("deployment_name"), "model": p.get("model_name") or p.get("deployment_name"),
                    "format": p.get("model_format", "OpenAI"), "version": p.get("model_version"),
                    "sku": p.get("sku_name", "GlobalStandard"), "capacity": p.get("capacity", 50)})
    j = cfg.get("judge_model")
    if j:
        out.append({"role": "judge", "name": j.get("deployment_name"), "model": j.get("model_name"),
                    "format": j.get("model_format", "OpenAI"), "version": j.get("model_version"),
                    "sku": j.get("sku_name", "GlobalStandard"), "capacity": j.get("capacity", 50)})
    for m in cfg.get("shadow_models") or []:
        out.append({"role": "shadow", "name": m.get("name"), "model": m.get("model_name"),
                    "format": m.get("model_format", "Fireworks"), "version": m.get("model_version"),
                    "sku": m.get("sku_name", "GlobalStandard"), "capacity": m.get("capacity", 1000)})
    return out


def is_fireworks(entry: dict) -> bool:
    m = entry.get("model") or {}
    return (m.get("format") or "").lower() == "fireworks" or (m.get("name") or "").upper().startswith("FW-")


def parse_date(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def fmt_cap(v) -> str:
    if v is None:
        return "-"
    return f"{int(v):,}" if float(v).is_integer() else f"{v:,}"


# --------------------------------------------------------------------------- checks
def check_identity(az: Az, rep: Report, sub: str | None) -> dict | None:
    acct = az.run("account_show", "account", "show", *(["--subscription", sub] if sub else []))
    if not acct:
        rep.add("FAIL", "Azure CLI sign-in", "run 'az login' (and 'az account set -s <subscription>')")
        return None
    user = acct.get("user") or {}
    rep.add("OK", "Azure CLI sign-in", f"{user.get('name')} ({user.get('type')}) - tenant {acct.get('tenantId')}")
    rep.add("OK", "Subscription", f"{acct.get('name')} ({acct.get('id')})")
    return acct


def check_providers(az: Az, rep: Report, sub: str, register: bool):
    for ns in PROVIDERS:
        prov = az.run(f"provider_{ns}", "provider", "show", "-n", ns, "--subscription", sub) or {}
        state = prov.get("registrationState", "Unknown")
        if state == "Registered":
            rep.add("OK", f"Resource provider {ns}", state)
        elif register:
            az.run(f"provider_register_{ns}", "provider", "register", "-n", ns, "--subscription", sub)
            rep.add("WARN", f"Resource provider {ns}", f"{state} -> registration requested (takes a few minutes)")
        else:
            rep.add("FAIL", f"Resource provider {ns}", f"{state} - run with --register or: az provider register -n {ns}")


def find_feature(az: Az, sub: str) -> list[dict]:
    feats = az.run("feature_list", "feature", "list", "--subscription", sub,
                   "--query", "[?contains(name, 'Fireworks')]", default=[]) or []
    if not feats:  # fall back to a direct lookup in the most likely namespace
        f = az.run("feature_show", "feature", "show", "--namespace", FEATURE_NAMESPACE_GUESS, "--name", FEATURE,
                   "--subscription", sub)
        if f:
            feats = [f]
    return feats


def check_feature(az: Az, rep: Report, sub: str, register: bool, wait: bool) -> bool:
    feats = find_feature(az, sub)
    target = next((f for f in feats if (f.get("name") or "").split("/")[-1].lower() == FEATURE.lower()), None)
    for f in feats:
        if f is not target:
            rep.add("INFO", "Other Fireworks feature", f"{f.get('name')}: {(f.get('properties') or {}).get('state')}")
    if not target:
        rep.add("FAIL", f"Feature {FEATURE}",
                "not visible to this subscription. Register it in the portal: Subscriptions > Preview features > "
                f"'{FEATURE}' > Register (Owner/Contributor), then re-run this check.")
        return False
    full = target.get("name", f"{FEATURE_NAMESPACE_GUESS}/{FEATURE}")
    namespace = full.split("/")[0] if "/" in full else FEATURE_NAMESPACE_GUESS
    state = (target.get("properties") or {}).get("state", "Unknown")
    if state == "Registered":
        rep.add("OK", f"Feature {FEATURE}", f"{full}: Registered")
        return True
    if register and state in ("NotRegistered", "Unregistered", "Unknown"):
        az.run("feature_register", "feature", "register", "--namespace", namespace, "--name", FEATURE, "--subscription", sub)
        state = "Registering"
    if state in ("Registering", "Pending") and wait:
        deadline = time.time() + 40 * 60
        while time.time() < deadline:
            time.sleep(30)
            f = az.run("feature_show_poll", "feature", "show", "--namespace", namespace, "--name", FEATURE,
                       "--subscription", sub) or {}
            state = (f.get("properties") or {}).get("state", state)
            print(f"   ... {FEATURE}: {state}")
            if state == "Registered":
                break
    if state == "Registered":
        az.run("provider_reregister", "provider", "register", "-n", namespace, "--subscription", sub)
        rep.add("OK", f"Feature {FEATURE}", f"{full}: Registered (provider {namespace} re-registered to propagate it)")
        return True
    if state in ("Registering", "Pending"):
        rep.add("FAIL", f"Feature {FEATURE}", f"{full}: {state}. It can take up to 30 minutes; then run "
                f"'az provider register -n {namespace}' and re-run this check (or use --wait).")
    else:
        rep.add("FAIL", f"Feature {FEATURE}", f"{full}: {state}. Run with --register (you accept the Fireworks terms) "
                f"or: az feature register --namespace {namespace} --name {FEATURE}")
    return False


def check_roles(az: Az, rep: Report, sub: str, acct: dict):
    user = acct.get("user") or {}
    if user.get("type") == "servicePrincipal":
        sp = az.run("sp_show", "ad", "sp", "show", "--id", user.get("name", "")) or {}
        oid = sp.get("id")
    else:
        me = az.run("signed_in_user", "ad", "signed-in-user", "show") or {}
        oid = me.get("id")
    if not oid:
        rep.add("WARN", "Role on subscription", "could not resolve your object id; check you are Owner "
                "(or Contributor + User Access Administrator) on the subscription / resource group")
        return
    ras = az.run("role_assignments", "role", "assignment", "list", "--assignee", oid, "--scope", f"/subscriptions/{sub}",
                 "--include-inherited", "--include-groups", default=None)
    if ras is None:
        rep.add("WARN", "Role on subscription", "could not list role assignments (permissions); verify manually")
        return
    roles = sorted({r.get("roleDefinitionName") for r in ras if r.get("roleDefinitionName")})
    can_deploy = bool({"Owner", "Contributor"} & set(roles))
    can_assign = bool(OWNER_LIKE & set(roles))
    detail = ", ".join(roles) or "none at subscription scope"
    if can_deploy and can_assign:
        rep.add("OK", "Role on subscription", detail)
    elif can_deploy:
        rep.add("WARN", "Role on subscription", f"{detail}. Terraform also creates role assignments (APIM identity -> "
                "Foundry): you need Owner or User Access Administrator on the resource group")
    else:
        rep.add("WARN", "Role on subscription", f"{detail}. Owner/Contributor needed to register the feature and deploy "
                "(a resource-group scoped role may be enough for deployment)")


def check_models(az: Az, rep: Report, sub: str, location: str, wanted: list[dict]) -> list[dict]:
    catalog = az.run("model_list", "cognitiveservices", "model", "list", "-l", location, "--subscription", sub, default=None)
    if catalog is None:
        rep.add("FAIL", "Model catalog", f"could not list models in {location} (is the region name right?)")
        return []
    # prefer the AIServices (Foundry) view of the catalog
    entries = [e for e in catalog if (e.get("kind") or "").lower() == "aiservices"] or catalog
    today = dt.date.today()
    fw = [e for e in entries if is_fireworks(e)]
    rep.add("OK" if fw else "FAIL", "Fireworks models in catalog",
            f"{len({(e['model'].get('name'), e['model'].get('version')) for e in fw})} model version(s) visible in {location}"
            if fw else f"none visible in {location}: the feature is not active yet or the region is not supported")

    rows = []
    for e in sorted(fw, key=lambda x: (x["model"].get("name", ""), str(x["model"].get("version")))):
        m = e["model"]
        retire = parse_date((m.get("deprecation") or {}).get("inference"))
        for s in m.get("skus") or [{}]:
            cap = s.get("capacity") or {}
            rows.append([m.get("name"), m.get("version") or "-", m.get("format"), s.get("name", "-"),
                         s.get("usageName", "-"), fmt_cap(cap.get("default")), fmt_cap(cap.get("maximum")),
                         str(retire or "-"), "default" if m.get("isDefaultVersion") else ""])
    if rows:
        rep.table(f"Fireworks catalog in {location}", ["Model", "Version", "Format", "Deployment type", "Quota pool (usageName)",
                                                       "Default cap.", "Max cap.", "Retires", ""], rows)

    resolved = []
    for w in wanted:
        label = f"{w['role']}: {w['name']} -> {w['model']}"
        cands = [e for e in entries if (e["model"].get("name") or "").lower() == (w["model"] or "").lower()]
        if not cands:
            hint = "check the name in Foundry > Discover > Models" + (" and that the Fireworks feature is Registered"
                                                                      if w["role"] == "shadow" else "")
            rep.add("FAIL", label, f"not in the {location} catalog; {hint}")
            continue
        fmt = cands[0]["model"].get("format")
        if (fmt or "").lower() != (w["format"] or "").lower():
            rep.add("FAIL", label, f"catalog format is '{fmt}' but tfvars uses '{w['format']}' (set model_format = \"{fmt}\")")
        if w.get("version"):
            cands = [e for e in cands if str(e["model"].get("version")) == str(w["version"])]
            if not cands:
                rep.add("FAIL", label, f"version {w['version']} not available; omit model_version to use the default")
                continue
        else:
            cands = sorted(cands, key=lambda e: str(e["model"].get("version")), reverse=True)   # newest first
            cands = sorted(cands, key=lambda e: not e["model"].get("isDefaultVersion"))         # default version wins
        entry = cands[0]
        m = entry["model"]
        sku = next((s for s in m.get("skus") or [] if (s.get("name") or "").lower() == w["sku"].lower()), None)
        if not sku:
            avail = ", ".join(sorted({s.get("name") for s in m.get("skus") or [] if s.get("name")})) or "none"
            extra = " (Data Zone Standard is US-only)" if w["sku"] == "DataZoneStandard" and location not in DATA_ZONE_US else ""
            rep.add("FAIL", label, f"deployment type {w['sku']} not offered in {location}{extra}; available: {avail}")
            continue
        retire = parse_date((m.get("deprecation") or {}).get("inference")) or parse_date(sku.get("deprecationDate"))
        cap = sku.get("capacity") or {}
        detail = (f"version {m.get('version')}, {w['sku']}, capacity {fmt_cap(w['capacity'])} "
                  f"(default {fmt_cap(cap.get('default'))}, max {fmt_cap(cap.get('maximum'))})")
        if retire and retire <= today:
            rep.add("FAIL", label, f"retired on {retire} for this deployment type - pick a replacement")
            continue
        if cap.get("maximum") and w["capacity"] > cap["maximum"]:
            rep.add("FAIL", label, detail + " - capacity above the model maximum")
        elif retire and (retire - today).days <= 30:
            rep.add("WARN", label, detail + f" - retires {retire}")
        else:
            rep.add("OK", label, detail)
        resolved.append({**w, "usageName": sku.get("usageName"), "version_resolved": m.get("version")})
    return resolved


def check_quota(az: Az, rep: Report, sub: str, location: str, resolved: list[dict]):
    usages = az.run("usage_list", "cognitiveservices", "usage", "list", "-l", location, "--subscription", sub, default=None)
    if usages is None:
        rep.add("WARN", "Quota", f"could not read quota usage in {location}")
        return
    by_name = {(u.get("name") or {}).get("value"): u for u in usages}
    need: dict[str, list[dict]] = {}
    for r in resolved:
        if r.get("usageName"):
            need.setdefault(r["usageName"], []).append(r)
    for pool, reqs in need.items():
        u = by_name.get(pool)
        total = sum(r["capacity"] for r in reqs)
        who = ", ".join(r["name"] for r in reqs)
        if not u:
            rep.add("WARN", f"Quota {pool}", f"pool not reported in {location}; requested {fmt_cap(total)} for {who}")
            continue
        free = (u.get("limit") or 0) - (u.get("currentValue") or 0)
        detail = f"limit {fmt_cap(u.get('limit'))}, used {fmt_cap(u.get('currentValue'))}, free {fmt_cap(free)}; requested {fmt_cap(total)} ({who})"
        if (u.get("limit") or 0) == 0:
            rep.add("FAIL", f"Quota {pool}", detail + " - no quota in this region: request it (Foundry > Quota) or change region")
        elif total > free:
            rep.add("FAIL", f"Quota {pool}", detail + " - lower 'capacity' in tfvars or request more quota "
                    "(re-runs: existing deployments already count as used)")
        else:
            rep.add("OK", f"Quota {pool}", detail)
    fw_lines = [u for u in usages if any(k in ((u.get("name") or {}).get("value") or "").lower() for k in ("fireworks", "fw-"))]
    if fw_lines:
        rep.table(f"Fireworks quota lines in {location}", ["Quota pool", "Used", "Limit", "Free", "Unit"],
                  [[(u.get("name") or {}).get("value"), fmt_cap(u.get("currentValue")), fmt_cap(u.get("limit")),
                    fmt_cap((u.get("limit") or 0) - (u.get("currentValue") or 0)), u.get("unit", "")] for u in fw_lines])


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tfvars", default=None, help="default: infra/terraform.tfvars (falls back to the .example)")
    ap.add_argument("--subscription")
    ap.add_argument("--location")
    ap.add_argument("--register", action="store_true", help="register missing providers and the Fireworks feature")
    ap.add_argument("--wait", action="store_true", help="wait for the feature registration to complete")
    ap.add_argument("--json", help="also write the report as JSON to this file")
    a = ap.parse_args()

    tfvars = pathlib.Path(a.tfvars) if a.tfvars else ROOT / "infra" / "terraform.tfvars"
    if not tfvars.exists():
        fallback = ROOT / "infra" / "terraform.tfvars.example"
        print(f"!! {tfvars} not found - using {fallback.name}. Copy it to terraform.tfvars and edit.")
        tfvars = fallback
    cfg = tfvars_lite.load(tfvars)
    sub = a.subscription or cfg.get("subscription_id")
    if sub and set(sub.replace("-", "")) == {"0"}:
        sub = None  # placeholder in the example file -> use the az default subscription
    location = (a.location or cfg.get("location") or "").lower().replace(" ", "")

    az = Az()
    rep = Report()
    if not az.available():
        print("Azure CLI (az) not found. Install it or run this in Azure Cloud Shell.")
        return 2
    acct = check_identity(az, rep, sub)
    if not acct:
        rep.print()
        return 2
    sub = acct.get("id")
    rep.add("INFO", "Settings", f"{tfvars.relative_to(ROOT) if tfvars.is_relative_to(ROOT) else tfvars} - region {location}")

    wanted = requested_deployments(cfg)
    skus = {w["sku"] for w in wanted if w["role"] == "shadow"}
    if "DataZoneStandard" in skus and location not in DATA_ZONE_US:
        rep.add("FAIL", "Region vs deployment type", f"DataZoneStandard Fireworks deployments are US-only; {location} is not")
    if location in EU_REGIONS:
        rep.add("WARN", "EU Data Boundary", "Fireworks on Foundry is excluded from EU Data Boundary commitments, and "
                "Global Standard may process data in any region. Confirm with the customer's compliance team.")

    check_providers(az, rep, sub, a.register)
    check_feature(az, rep, sub, a.register, a.wait)
    check_roles(az, rep, sub, acct)
    resolved = check_models(az, rep, sub, location, wanted)
    check_quota(az, rep, sub, location, resolved)

    rep.print()
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps({
            "subscription": sub, "location": location, "ready": rep.blocking == 0,
            "checks": [{"status": s, "check": c, "detail": d} for s, c, d in rep.rows],
            "tables": [{"title": t, "header": h, "rows": r} for t, h, r in rep.tables]}, indent=2))
    return 1 if rep.blocking else 0


if __name__ == "__main__":
    sys.exit(main())
