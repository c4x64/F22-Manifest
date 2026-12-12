#!/usr/bin/env python3
"""Make a foreign-generation SELinux policy merge compile.

A transplant merges the donor platform policy with the target device's
vendor policy.  When the two come from different Android generations the
donor side carries rules that reference types only the donor *vendor*
defined (oplus charger HAL, oplus postman, ...).  Those types do not exist
in the target vendor policy, so secilc refuses to build a binary policy and
init fatal-reboots before second stage.

Dropping those rules is safe: they grant access between two donor-internal
domains, neither of which exists on the target device.  Dropping a *type
declaration* would not be safe, and this tool never does that - it only
blanks statements whose resolution failed.

Strategy: compile, read secilc's error list, blank the offending statement
spans, recompile.  Repeat until clean or the drop budget is exhausted.
Statements are located with a string/comment aware paren tokenizer so a
rule that spans lines is blanked in full and line numbers stay stable.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# init loads these in exactly this order; class/attribute order matters.
CIL_ORDER = (
    ("system", "plat_sepolicy.cil"),
    ("dm", "{placeholder}"),
)

SECILC_ERROR = re.compile(
    r"(?:Failed to resolve (?P<kind>\w+) statement|"
    r"(?P<kind2>\w+) statement) at (?P<path>[^:\s]+):(?P<line>\d+)"
)

# Statements whose failure means "this rule points at something absent".
# Blanking them cannot remove a symbol another rule depends on.
DROPPABLE_KINDS = {
    "allow", "allowxperm", "auditallow", "auditallowxperm", "dontaudit",
    "dontauditxperm", "neverallow", "neverallowxperm", "typeattributeset",
    "type_transition", "type_member", "type_change", "typebounds",
    "typepermissive", "typealias", "role_transition", "roleattributeset",
    "rangetransition", "context", "filecon", "genfscon", "portcon",
    "nodecon", "netifcon", "fsuse", "constrain", "validatetrans",
    "mlsconstrain", "mlsvalidatetrans", "ioportcon", "iomemcon", "pcidevicecon",
    "devicetreecon", "usersidrange", "initialsid", "sidcontext",
    "sidorder", "classpermission", "classpermissionset", "ipv4_assignment",
    "ipv4_assignmentmap", "boolif",
}

# Declaration-ish statements: losing one breaks other rules. Never blank.
PROTECTED_KINDS = {
    "type", "typeattribute", "class", "classorder", "common", "role",
    "rolename", "roleattribute", "user", "sensitivity", "category",
    "sensitivityorder", "sensitivitycategory", "categoryorder", "level",
    "levelrange", "userlevel", "userrange", "block", "optional", "macro",
    "call", "in", "gen_require", "gen_bool", "handleunknown", "mls",
    "policycap", "expandtypeattribute", "mapping",
}


@dataclass
class Stmt:
    start: int          # char offset of '('
    end: int            # char offset just past ')'
    depth: int
    kind: str
    line: int           # 1-based line of '('


def tokenize_statements(text: str) -> list[Stmt]:
    """Return every parenthesised statement, nested ones included."""
    out: list[Stmt] = []
    stack: list[tuple[int, int]] = []   # (offset, depth)
    depth = 0
    line = 1
    in_str = False
    in_comment = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            in_comment = False
            i += 1
            continue
        if in_comment:
            i += 1
            continue
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == ";":
            in_comment = True
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "(":
            stack.append((i, depth))
            depth += 1
            i += 1
            continue
        if ch == ")":
            if stack:
                start, d = stack.pop()
                depth -= 1
                kind = first_atom(text, start + 1)
                out.append(Stmt(start, i + 1, d, kind, text.count("\n", 0, start) + 1))
            i += 1
            continue
        i += 1

    return out


def first_atom(text: str, pos: int) -> str:
    n = len(text)
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    start = pos
    while pos < n and text[pos] not in " \t\r\n()\"":
        pos += 1
    return text[start:pos]


def statement_for_line(stmts: list[Stmt], line: int) -> Stmt | None:
    """The rule statement covering `line`.

    secilc points at the line the failing rule starts on, but that line also
    lies inside nested class/permission lists such as (service_manager
    (find)).  Those nested nodes are never the culprit, so prefer a statement
    whose kind is a droppable rule and take the tightest such span; fall back
    to the tightest statement of any kind.
    """
    candidates = [s for s in stmts if s.line <= line <= s.line + s._lines]
    if not candidates:
        return None
    rules = [s for s in candidates if s.kind in DROPPABLE_KINDS]
    pool = rules or candidates
    return min(pool, key=lambda s: (s.end - s.start))


def build_index(text: str) -> list[Stmt]:
    stmts = tokenize_statements(text)
    for s in stmts:
        s._lines = text.count("\n", s.start, s.end)
    return stmts


def blank(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    buf = list(text)
    for start, end in spans:
        for i in range(start, end):
            if buf[i] != "\n":
                buf[i] = " "
    return "".join(buf)


def vendor_selinux_dir(root: Path, overlay: Path | None) -> Path:
    """Where the target vendor policy lives.

    It is not part of the system image: the device keeps /vendor, so the
    merge has to be checked against that partition's policy.  When the staged
    root has no vendor/ (the normal case) an extracted copy is used instead.
    """
    native = root / "vendor/etc/selinux"
    if (native / "vendor_sepolicy.cil").is_file():
        return native
    if overlay is not None:
        candidate = overlay / "etc/selinux"
        if candidate.is_dir():
            return candidate
        if (overlay / "vendor/etc/selinux").is_dir():
            return overlay / "vendor/etc/selinux"
    return native


def vend_plat_vers(root: Path, overlay: Path | None = None) -> str:
    """The vendor's platform API level, which selects the mapping file."""
    p = vendor_selinux_dir(root, overlay) / "plat_sepolicy_vers.txt"
    if p.is_file():
        for line in p.read_text(errors="replace").splitlines():
            line = line.strip()
            if line:
                return line
    return "31.0"


def ordered_cil_files(root: Path, overlay: Path | None = None) -> list[Path]:
    """Exactly the file set and order init's LoadSplitPolicy() compiles.

    From system/core/init/selinux.cpp (lineage-20.0): the platform policy and
    the single mapping file for the vendor's api level, then system_ext,
    product, plat_pub_versioned, vendor, odm.  Loading every mapping file
    instead would compile against a policy set the device never uses.
    """
    files: list[Path] = []

    def add(p: Path) -> None:
        if p.is_file():
            files.append(p)

    sysdir = root / "system/etc/selinux"
    if not (sysdir / "plat_sepolicy.cil").is_file():
        return []
    files.append(sysdir / "plat_sepolicy.cil")

    v = vend_plat_vers(root, overlay)
    add(sysdir / "mapping" / f"{v}.cil")
    add(sysdir / "mapping" / f"{v}.compat.cil")

    ext = root / "system_ext/etc/selinux"
    add(ext / "system_ext_sepolicy.cil")
    add(ext / "mapping" / f"{v}.compat.cil")

    prod = root / "product/etc/selinux"
    add(prod / "product_sepolicy.cil")
    add(prod / "mapping" / f"{v}.cil")

    vend = vendor_selinux_dir(root, overlay)
    add(vend / "plat_pub_versioned.cil")
    add(vend / "vendor_sepolicy.cil")

    add(root / "odm/etc/selinux" / "odm_sepolicy.cil")
    return files


def relpath(p: Path, base: Path) -> str:
    """Relative path when possible; overlay files live outside the root."""
    try:
        return str(p.relative_to(base))
    except ValueError:
        return str(p)


def normalise_atom(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
        return tok[1:-1]
    return tok


def prune_conflicting_genfscons(files: list[Path]) -> tuple[int, dict[Path, int]]:
    """Drop genfscon rules that re-label a path a later policy file owns.

    libsepol accepts the same (filesystem, path) twice when the context is
    identical, but rejects the merge when two files disagree about the label.
    A donor system_ext policy and the target vendor policy both label OPPO
    kernel proc nodes, with different types.  Vendor policy is loaded last and
    describes the hardware actually present, so it wins and the earlier
    declaration is blanked.
    """
    entries: list[tuple[tuple[str, str], Path, Stmt, str]] = []
    texts: dict[Path, str] = {}

    for f in files:
        text = f.read_text(errors="surrogateescape")
        texts[f] = text
        for s in tokenize_statements(text):
            if s.kind != "genfscon":
                continue
            body = text[s.start + 1:s.end - 1].split()
            if len(body) < 3:
                continue
            key = (normalise_atom(body[1]), normalise_atom(body[2]))
            entries.append((key, f, s, " ".join(body[3:])))

    last_ctx: dict[tuple[str, str], str] = {}
    for key, _f, _s, ctx in entries:
        last_ctx[key] = ctx

    drop: dict[Path, list[tuple[int, int]]] = {}
    for key, f, s, ctx in entries:
        if last_ctx[key] != ctx:
            drop.setdefault(f, []).append((s.start, s.end))

    dropped = 0
    per_file: dict[Path, int] = {}
    for f, spans in drop.items():
        f.write_text(blank(texts[f], spans), errors="surrogateescape")
        dropped += len(spans)
        per_file[f] = len(spans)
    return dropped, per_file


def run_secilc(files: list[Path], out: Path, vers: int) -> tuple[int, str]:
    # flag set copied from init: -m multiple decls, -M true (android policy is
    # built mls), -G expand generated attributes, -N skip neverallow.
    cmd = ["secilc", "-m", "-M", "true", "-G", "-N",
           "-c", str(vers), "-o", str(out), "-f", "/dev/null"]
    cmd.extend(str(f) for f in files)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path, help="staged super root (contains system/, vendor/, ...)")
    ap.add_argument("--vers", type=int, default=33, help="binary policy version")
    ap.add_argument("--rounds", type=int, default=40)
    ap.add_argument("--budget", type=int, default=5000, help="max statements blanked")
    ap.add_argument("--report", type=Path, help="write a JSON summary here")
    ap.add_argument("--vendor-policy", type=Path, default=None,
                    help="extracted target vendor partition (etc/selinux/...)")
    ap.add_argument("--keep", type=Path, default=None,
                    help="directory for the compiled policy (default: a temp dir)")
    args = ap.parse_args()

    files = ordered_cil_files(args.root, args.vendor_policy)
    if not files:
        print("error: no .cil files found under", args.root, file=sys.stderr)
        return 2

    print(f"policy files in load order ({len(files)}):")
    for f in files:
        print("  ", relpath(f, args.root))

    import tempfile
    workdir = args.keep or Path(tempfile.mkdtemp(prefix="secilc."))
    workdir.mkdir(parents=True, exist_ok=True)
    out = workdir / "precompiled_sepolicy"

    total_dropped = 0
    dropped_by_file: dict[Path, int] = {}
    rounds_taken = 0

    # genfscon conflicts surface as an opaque post-process failure with no
    # file:line, so reconcile them before asking the compiler anything.
    gen_dropped, gen_by_file = prune_conflicting_genfscons(files)
    if gen_dropped:
        print(f"genfscon reconciliation: blanked {gen_dropped} conflicting rule(s)")
        for f, c in sorted(gen_by_file.items(), key=lambda kv: -kv[1]):
            print(f"  {c:6d}  {relpath(f, args.root)}")
            dropped_by_file[f] = dropped_by_file.get(f, 0) + c
        total_dropped += gen_dropped

    def write_report(status: str, detail: str = "") -> None:
        if not args.report:
            return
        payload = {
            "status": status,
            "detail": detail,
            "policy_version": args.vers,
            "rounds": rounds_taken,
            "statements_dropped": total_dropped,
            "dropped_by_file": {
                relpath(p, args.root): n for p, n in sorted(dropped_by_file.items())
            },
            "files": [relpath(p, args.root) for p in files],
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(payload, indent=2) + "\n")

    for rnd in range(1, args.rounds + 1):
        rounds_taken = rnd
        rc, log = run_secilc(files, out, args.vers)
        if rc == 0:
            print(f"\nround {rnd}: secilc clean, policy version {args.vers}")
            print(f"statements blanked: {total_dropped}")
            for f, c in sorted(dropped_by_file.items(), key=lambda kv: -kv[1]):
                print(f"  {c:6d}  {relpath(f, args.root)}")
            write_report("ok" if total_dropped == 0 else "ok-pruned",
                         "" if total_dropped == 0 else "unresolvable donor rules dropped")
            return 0

        errors = list(SECILC_ERROR.finditer(log))
        targets: dict[Path, set[int]] = {}
        unresolved: list[str] = []
        for m in errors:
            kind = (m.group("kind") or m.group("kind2") or "").lower()
            path = Path(m.group("path"))
            line = int(m.group("line"))
            if kind in PROTECTED_KINDS:
                unresolved.append(f"{path}:{line} protected {kind}")
                continue
            if kind not in DROPPABLE_KINDS:
                unresolved.append(f"{path}:{line} unknown kind {kind!r}")
                continue
            if not path.is_file():
                # secilc echoes the path we passed; resolve relative to cwd too
                alt = Path.cwd() / path
                if alt.is_file():
                    path = alt
            targets.setdefault(path, set()).add(line)

        if not targets:
            print(f"\nround {rnd}: secilc failed with no locatable statements", file=sys.stderr)
            print(log[-4000:], file=sys.stderr)
            for u in unresolved[:20]:
                print("  unresolved:", u, file=sys.stderr)
            write_report("fail", "secilc errors not locatable to a droppable statement")
            return 1

        round_dropped = 0
        for path, lines in targets.items():
            text = path.read_text(errors="surrogateescape")
            stmts = build_index(text)
            spans = []
            for line in sorted(lines):
                st = statement_for_line(stmts, line)
                if st is None:
                    continue
                spans.append((st.start, st.end))
                round_dropped += 1
            if spans:
                path.write_text(blank(text, spans), errors="surrogateescape")
            dropped_by_file[path] = dropped_by_file.get(path, 0) + len(spans)

        total_dropped += round_dropped
        print(f"round {rnd}: secilc reported {len(errors)} errors, blanked {round_dropped} statements")
        if round_dropped == 0:
            print(log[-4000:], file=sys.stderr)
            write_report("fail", "secilc error with no droppable statement")
            return 1
        if total_dropped > args.budget:
            print(f"error: exceeded drop budget {args.budget}", file=sys.stderr)
            write_report("fail", "drop budget exhausted")
            return 1

    print("error: did not converge", file=sys.stderr)
    write_report("fail", "did not converge")
    return 1


if __name__ == "__main__":
    sys.exit(main())
