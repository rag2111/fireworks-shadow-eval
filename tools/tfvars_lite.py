"""
Tiny reader for the subset of HCL used in terraform.tfvars (strings, numbers, bools, null,
objects, lists, comments). Lets the Python tools read the same settings as Terraform without
extra packages. Not a general HCL parser: no expressions, functions or heredocs.
"""
from __future__ import annotations

import pathlib
import re
from typing import Any

TOKEN = re.compile(r'''
    (?P<ws>\s+) | (?P<comment>\#[^\n]*|//[^\n]*|/\*.*?\*/) |
    (?P<string>"(?:\\.|[^"\\])*") | (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?) |
    (?P<ident>[A-Za-z_][A-Za-z0-9_.-]*) | (?P<punct>[{}\[\]=,:])
''', re.X | re.S)


def _tokens(src: str):
    pos = 0
    while pos < len(src):
        m = TOKEN.match(src, pos)
        if not m:
            raise ValueError(f"tfvars: unexpected character {src[pos]!r} at offset {pos}")
        pos = m.end()
        kind = m.lastgroup
        if kind in ("ws", "comment"):
            continue
        yield kind, m.group(kind)


class _Parser:
    def __init__(self, src: str):
        self.toks = list(_tokens(src))
        self.i = 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self, value=None):
        tok = self.peek()
        if value is not None and tok[1] != value:
            raise ValueError(f"tfvars: expected {value!r}, got {tok[1]!r}")
        self.i += 1
        return tok

    def value(self) -> Any:
        kind, val = self.peek()
        if val == "{":
            self.take("{")
            obj = {}
            while self.peek()[1] != "}":
                k_kind, key = self.take()
                key = key[1:-1] if k_kind == "string" else key
                if self.peek()[1] not in ("=", ":"):
                    raise ValueError(f"tfvars: expected '=' after {key!r}")
                self.take()
                obj[key] = self.value()
                if self.peek()[1] == ",":
                    self.take(",")
            self.take("}")
            return obj
        if val == "[":
            self.take("[")
            arr = []
            while self.peek()[1] != "]":
                arr.append(self.value())
                if self.peek()[1] == ",":
                    self.take(",")
            self.take("]")
            return arr
        self.take()
        if kind == "string":
            return bytes(val[1:-1], "utf-8").decode("unicode_escape")
        if kind == "number":
            return float(val) if any(c in val for c in ".eE") else int(val)
        if val in ("true", "false"):
            return val == "true"
        if val == "null":
            return None
        raise ValueError(f"tfvars: unsupported value {val!r} (expressions are not supported)")

    def document(self) -> dict:
        out = {}
        while self.i < len(self.toks):
            _, key = self.take()
            self.take("=")
            out[key] = self.value()
        return out


def load(path: str | pathlib.Path) -> dict:
    return _Parser(pathlib.Path(path).read_text(encoding="utf-8")).document()
