#!/usr/bin/env python3
"""
Render the APIM policies exactly as infra/apim.tf (Terraform) does, and check their structure.

Why: customers that already run APIM (create_apim=false, deploy_customer_api=false) often prefer to
review / paste the fragments in the portal. This script writes ready-to-paste XML to infra/rendered/.
config/shadow-models.json is rewritten from the Terraform outputs by scripts/write-env.sh.

Usage:
  python tools/render_policies.py [--models config/shadow-models.json] [--auth api-key|bearer|managed-identity]
                                  [--fireworks-path fireworks] [--timeout 180]
"""
import argparse, base64, json, pathlib, re, sys
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parents[1]
POL = ROOT / "infra" / "policies"

AUTH = {
    "api-key": '\t\t<set-header name="api-key" exists-action="override">\n\t\t\t<value>{{primary-api-key}}</value>\n\t\t</set-header>',
    "bearer": '\t\t<set-header name="api-key" exists-action="delete" />\n\t\t<set-header name="Authorization" exists-action="override">\n\t\t\t<value>Bearer {{primary-api-key}}</value>\n\t\t</set-header>',
    "managed-identity": '\t\t<set-header name="api-key" exists-action="delete" />\n\t\t<authentication-managed-identity resource="https://cognitiveservices.azure.com" />',
}


def render(models, auth, fw_path, timeout):
    tpl = (POL / "shadow-call.xml").read_text()
    calls = []
    for m in models:
        extra = json.dumps(m.get("extraBody") or {}, separators=(",", ":"))
        calls.append(tpl.replace("__ALIAS__", m["alias"]).replace("__MODEL_ID__", m["modelId"])
                     .replace("__MIN_MAX_TOKENS__", str(m.get("minMaxTokens") or 0))
                     .replace("__EXTRA_B64__", base64.b64encode(extra.encode()).decode())
                     .replace("__FIREWORKS_PATH__", fw_path).replace("__TIMEOUT__", str(timeout)))
    return {
        "fragment-llm-shadow-fanout.xml": (POL / "fragment-shadow-fanout.xml").read_text().replace("__SHADOW_CALLS__", "\n".join(calls)),
        "fragment-llm-trace-log.xml": (POL / "fragment-trace-log.xml").read_text(),
        "fragment-llm-trace-error.xml": (POL / "fragment-trace-error.xml").read_text(),
        "api-customer-llm.xml": (POL / "customer-api-policy.xml").read_text().replace("__PRIMARY_AUTH__", AUTH[auth]),
        "api-fireworks-openweight.xml": (POL / "fireworks-api-policy.xml").read_text().replace("__FW_TIMEOUT__", str(timeout))
                                        .replace("__FOUNDRY_AUTH__", AUTH["managed-identity"]),
    }


def mask_expressions(xml: str) -> str:
    """Replace @( ... ) and @{ ... } policy expressions by a placeholder (balanced-brace scan),
    so the remaining document can be validated as plain XML - the same thing APIM does for rawxml."""
    out, i, n = [], 0, len(xml)
    while i < n:
        if xml[i] == "@" and i + 1 < n and xml[i + 1] in "({":
            open_c = xml[i + 1]; close_c = ")" if open_c == "(" else "}"
            depth, j, in_str = 0, i + 1, None
            while j < n:
                c = xml[j]
                if in_str:
                    if c == "\\": j += 2; continue
                    if c == in_str: in_str = None
                elif c in "\"'":
                    in_str = c
                elif c == open_c: depth += 1
                elif c == close_c:
                    depth -= 1
                    if depth == 0: break
                j += 1
            if depth != 0:
                raise ValueError(f"unbalanced policy expression starting at offset {i}")
            out.append("EXPR"); i = j + 1
        else:
            out.append(xml[i]); i += 1
    return "".join(out)


def check(name, xml):
    leftovers = re.findall(r"__[A-Z_]+__", xml)
    if leftovers:
        raise ValueError(f"{name}: unreplaced placeholders {set(leftovers)}")
    root = ET.fromstring(mask_expressions(xml))
    expected = "fragment" if name.startswith("fragment") else "policies"
    if root.tag != expected:
        raise ValueError(f"{name}: root element is <{root.tag}>, expected <{expected}>")
    if expected == "policies":
        sections = [c.tag for c in root]
        if sections != ["inbound", "backend", "outbound", "on-error"]:
            raise ValueError(f"{name}: unexpected sections {sections}")
        if len(root.find("backend")) > 1:
            raise ValueError(f"{name}: backend section allows only one policy to be specified")
    named_values = sorted(set(re.findall(r"\{\{([a-z0-9\-]+)\}\}", xml)))
    return root, named_values


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=str(ROOT / "config" / "shadow-models.json"))
    ap.add_argument("--auth", default="managed-identity", choices=list(AUTH))
    ap.add_argument("--fireworks-path", default="fireworks")
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--out", default=str(ROOT / "infra" / "rendered"))
    a = ap.parse_args()
    models = json.loads(pathlib.Path(a.models).read_text())
    out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)
    ok = True
    for name, xml in render(models, a.auth, a.fireworks_path, a.timeout).items():
        try:
            root, nvs = check(name, xml)
            shadows = len(root.findall(".//send-one-way-request"))
            extra = f", {shadows} shadow call(s)" if shadows else ""
            print(f"OK   {name:34s} named values: {', '.join(nvs) or '-'}{extra}")
        except Exception as e:  # noqa
            ok = False
            print(f"FAIL {name}: {e}")
        (out / name).write_text(xml)
    print(f"\nRendered policies written to {out}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
