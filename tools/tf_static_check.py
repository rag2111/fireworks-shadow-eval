#!/usr/bin/env python3
"""
Offline sanity check for the Terraform module (no terraform binary or network needed).
Checks bracket balance, that every var./local./resource reference is defined, and that
terraform.tfvars(.example) only sets declared variables. Run `terraform validate` for the real thing.
"""
import pathlib, re, sys

ROOT = pathlib.Path(__file__).resolve().parents[1] / "infra"


def strip_strings_and_comments(src: str) -> str:
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c == "#" or src.startswith("//", i):
            j = src.find("\n", i); i = n if j < 0 else j; continue
        if src.startswith("<<-EOT", i) or src.startswith("<<EOT", i):
            j = src.find("EOT", src.find("\n", i)); i = j + 3; out.append('""'); continue
        if c == '"':
            j = i + 1; depth = 0
            while j < n:
                if src[j] == "\\": j += 2; continue
                if src.startswith("${", j): depth += 1; j += 2; continue
                if src[j] == "}" and depth: depth -= 1
                elif src[j] == '"' and not depth: break
                j += 1
            out.append('"' + re.sub(r'[^${}]', "", src[i + 1:j]).replace("{", "").replace("}", "") + '"')
            # keep interpolations for reference checks
            out.append(" " + " ".join(re.findall(r"\$\{([^}]*)\}", src[i + 1:j])) + " ")
            i = j + 1; continue
        out.append(c); i += 1
    return "".join(out)


def main() -> int:
    errors, files = [], sorted(ROOT.glob("*.tf"))
    code = {f.name: f.read_text() for f in files}
    clean = {k: strip_strings_and_comments(v) for k, v in code.items()}
    for name, src in clean.items():
        for o, c in ("{}", "[]", "()"):
            if src.count(o) != src.count(c):
                errors.append(f"{name}: unbalanced {o}{c} ({src.count(o)} vs {src.count(c)})")
    allsrc = "\n".join(code.values())
    variables = set(re.findall(r'^variable\s+"([^"]+)"', allsrc, re.M))
    locals_ = set()
    for block in re.findall(r"^locals\s*\{(.*?)^\}", allsrc, re.M | re.S):
        locals_ |= set(re.findall(r"^\s{2}([a-z_][a-z0-9_]*)\s*=", block, re.M))
    resources = set(re.findall(r'^resource\s+"([^"]+)"\s+"([^"]+)"', allsrc, re.M))
    datas = set(re.findall(r'^data\s+"([^"]+)"\s+"([^"]+)"', allsrc, re.M))
    joined = "\n".join(clean.values())
    for v in set(re.findall(r"\bvar\.([a-z_][a-z0-9_]*)", joined)) - variables:
        errors.append(f"undefined variable var.{v}")
    for l in set(re.findall(r"\blocal\.([a-z_][a-z0-9_]*)", joined)) - locals_:
        errors.append(f"undefined local local.{l}")
    for t, n in set(re.findall(r"(?<!data\.)\b((?:azurerm|azapi|random|terraform)_[a-z0-9_]+)\.([a-z_][a-z0-9_]*)\b", joined)):
        if (t, n) not in resources:
            errors.append(f"undefined resource {t}.{n}")
    for t, n in set(re.findall(r"\bdata\.([a-z0-9_]+)\.([a-z_][a-z0-9_]*)", joined)):
        if (t, n) not in datas:
            errors.append(f"undefined data source data.{t}.{n}")
    for f in ROOT.glob("*.tfvars*"):
        for k in re.findall(r"^([a-z_][a-z0-9_]*)\s*=", f.read_text(), re.M):
            if k not in variables:
                errors.append(f"{f.name}: '{k}' is not a declared variable")
    print(f"files={len(files)} variables={len(variables)} locals={len(locals_)} resources={len(resources)} data={len(datas)}")
    for e in errors:
        print("ERROR", e)
    print("OK" if not errors else f"{len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
