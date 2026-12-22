"""The exo CLI commands and flags exo-v2v calls exist in a given exo binary.

The calls are read from the source (src/exo_v2v/exo.py and creds.py: every list or call whose first
item is an exo command group), so a new call is checked without editing this file. Run against a
binary with EXO_BIN=/path/to/exo (CI does it for the oldest supported version and the latest); with
EXO_BIN unset, only the extraction itself is tested.

Commands that need a newer CLI than the oldest supported one are listed in NEWER: they are skipped
for an older binary, so the minimums the docs state are checked too.
"""
import ast
import os
import re
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src", "exo_v2v")
GROUPS = {"compute", "networking", "dns", "iam", "x", "storage", "limits", "zone"}
FLAG = re.compile(r"--?[a-z][a-z0-9-]*")
# exo command path (or "path --flag") -> first exo version that has it
NEWER = {
    "compute instance create --vpc": (1, 104),
    "compute instance create --vpc-subnet": (1, 104),
    "compute instance create --ip-forwarding": (1, 104),   # rehearsal relays on a VPC (1.104+)
}


def _strs(node):
    """String constants anywhere under node, in source order."""
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _head(elts):
    """(path, flags) of a literal argument list: the path is the leading string constants that are
    not flags; the flags are every string constant starting with '-'."""
    path = []
    for e in elts:
        if isinstance(e, ast.Constant) and isinstance(e.value, str) and not e.value.startswith("-"):
            path.append(e.value)
        else:
            break
    flags = [s for e in elts for s in _strs(e) if FLAG.fullmatch(s)]
    return path, flags


def calls():
    """{"compute instance create": {"--template", ...}, ...} from exo-v2v's source."""
    out = {}

    def add(path, flags):
        if path and path[0] in GROUPS:
            out.setdefault(" ".join(path), set()).update(flags)

    for fname in sorted(f for f in os.listdir(SRC) if f.endswith(".py")):
        tree = ast.parse(open(os.path.join(SRC, fname)).read())
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            current = None                                  # the command `args = [...]` started
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign) and \
                        any(isinstance(t, ast.Name) and t.id == "args" for t in node.targets):
                    v = node.value                          # [..] or [..] + (.. if .. else ..)
                    lst, rest = (v, None) if isinstance(v, ast.List) else \
                        (v.left, v.right) if isinstance(v, ast.BinOp) and isinstance(v.left, ast.List) else (None, None)
                    if lst is not None:
                        path, flags = _head(lst.elts)
                        if path and path[0] in GROUPS:
                            current = " ".join(path)
                            add(path, flags + ([x for x in _strs(rest) if FLAG.fullmatch(x)] if rest else []))
                elif isinstance(node, ast.For) and current and any(
                        isinstance(b, ast.AugAssign) and getattr(b.target, "id", "") == "args" for b in ast.walk(node)):
                    out[current].update(x for x in _strs(node.iter) if FLAG.fullmatch(x))   # (flag, values) pairs
                elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) \
                        and node.target.id == "args" and current:
                    out[current].update(x for x in _strs(node.value) if FLAG.fullmatch(x))
                elif isinstance(node, ast.Call):
                    f = node.func
                    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                    if name == "run" and node.args:
                        add(*_head(node.args))
                    elif name in ("append", "extend") and current and \
                            getattr(f.value, "id", "") == "args":    # args.append("--flag")
                        out[current].update(x for x in _strs(node) if FLAG.fullmatch(x))
    return out


def test_extraction_finds_the_calls():
    c = calls()
    for cmd in ("compute instance create", "compute instance attach-to-subnet", "networking vpc create",
                "compute elastic-ip create", "dns update A"):
        assert cmd in c, f"{cmd} not found in the source"
    assert "--template" in c["compute instance create"]
    assert {"--vpc", "--ip-forwarding"} <= c["compute instance create"]
    assert "--ipv4-block" in c["networking vpc subnet create"]
    assert {"--dns-server", "--ntp-server", "--domain-search"} <= c["networking vpc create"]
    assert {"--security-group", "--network", "--icmp-type", "--port"} <= c["compute security-group rule add"]
    assert "-n" in c["dns show"] and "limits" in c


def _version(exo):
    out = subprocess.run([exo, "version"], capture_output=True, text=True).stdout
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def _help(exo, path):
    p = subprocess.run([exo, *path.split(), "--help"], capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


@pytest.mark.skipif(not os.environ.get("EXO_BIN"), reason="EXO_BIN not set (path to an exo binary)")
def test_exo_cli_has_every_command_and_flag():
    exo = os.environ["EXO_BIN"]
    ver = _version(exo)
    problems = []
    for path, flags in sorted(calls().items()):
        if NEWER.get(path, (0, 0)) > ver[:2]:
            continue
        rc, text = _help(exo, path)
        usage = re.search(r"Usage:\s*\n\s*(exo [^\n\[]*)", text)
        words = usage.group(1).split() if usage else []
        if rc or words[1:1 + len(path.split())] != path.split():     # cobra shows the parent's help
            problems.append(f"exo {path}: no such command (usage: {usage.group(1).strip() if usage else '?'})")
            continue
        for fl in sorted(flags - {"-O", "--use-account"}):
            if NEWER.get(f"{path} {fl}", (0, 0)) > ver[:2]:
                continue
            pat = rf"(^|[\s,]){re.escape(fl)}([\s,=]|$)"
            if not re.search(pat, text, re.M):
                problems.append(f"exo {path}: no flag {fl}")
    assert not problems, f"exo {'.'.join(map(str, ver))}:\n" + "\n".join(problems)
