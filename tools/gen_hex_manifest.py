#!/usr/bin/env python3
"""Resolve fixed byte offsets inside an ext4 image and emit a compile-time
manifest for hexpatcher.c.

Offsets are never guessed. For every entry the tool:

  1. asks debugfs for the file's data blocks (block maps / extents),
  2. refuses files stored as ext4 inline data (no stable block offset),
  3. reads the blocks back from the image,
  4. searches for the exact `old` bytes, requires a single hit,
  5. emits HP_PATCH(offset, old, new, desc, HP_FS_WRITE_OK).

Spec (config/f22.offsets.json):

{
  "entries": [
    {
      "file": "/system/build.prop",
      "old":  "ro.product.device=OP15",
      "new":  "ro.product.device=f22_",
      "desc": "product device identity"
    }
  ]
}

`old` and `new` must be the same length. Binary content can be given as
"old_hex" / "new_hex". erofs is rejected here: it has no stable per-file
block map, so those images go through f22_fileops.py extract+rebuild.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

INLINE_MARK = "Inline data: 1"


def die(msg: str) -> "None":
    print(f"gen_hex_manifest: {msg}", file=sys.stderr)
    raise SystemExit(1)


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        die(f"missing tool: {tool}")
    return path


def sh(cmd: list[str]) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        die(f"{' '.join(cmd)}: {r.stderr.strip()}")
    return r.stdout


def block_size(image: Path) -> int:
    out = sh([need("dumpe2fs"), "-h", str(image)])
    m = re.search(r"^Block size:\s+(\d+)", out, re.MULTILINE)
    if not m:
        die("cannot read ext4 block size")
    return int(m.group(1))


def file_blocks(image: Path, path: str) -> tuple[list[int], str]:
    out = sh([need("debugfs"), "-R", f"stat {path}", str(image)])
    if INLINE_MARK in out:
        die(f"{path}: stored as inline data, no block offset; use fileops")
    blocks: list[int] = []

    def add_range(token: str) -> None:
        token = token.strip()
        if not token:
            return
        if "-" in token:
            a, b = token.split("-", 1)
            blocks.extend(range(int(a), int(b) + 1))
        else:
            blocks.append(int(token))

    for line in out.splitlines():
        line = line.strip()
        m = re.match(r"^\((\d+)(?:-(\d+))?\):(.+)$", line)
        if m:
            for token in re.split(r"[,\s]+", m.group(3)):
                add_range(token)
            continue
        if line.startswith("BLOCKS:"):
            for token in re.split(r"[,\s]+", line[len("BLOCKS:"):]):
                add_range(token)
    if not blocks:
        die(f"{path}: no data blocks in debugfs stat output")
    return sorted(set(blocks)), out


def file_size(image: Path, path: str) -> int:
    out = sh([need("debugfs"), "-R", f"stat {path}", str(image)])
    m = re.search(r"^Size:\s+(\d+)", out, re.MULTILINE)
    if not m:
        die(f"{path}: cannot read size")
    return int(m.group(1))


def load_entry(e: dict) -> tuple[bytes, bytes]:
    if "old_hex" in e or "new_hex" in e:
        old = bytes.fromhex(e.get("old_hex", ""))
        new = bytes.fromhex(e.get("new_hex", ""))
    else:
        old = e["old"].encode("utf-8")
        new = e["new"].encode("utf-8")
    if len(old) != len(new):
        die(f"{e.get('desc', e['file'])}: length change {len(old)} -> {len(new)} refused")
    if not old:
        die(f"{e.get('desc', e['file'])}: empty pattern")
    return old, new


def c_string(data: bytes) -> str:
    out = []
    for b in data:
        if b == 0x22:
            out.append('\\"')
        elif b == 0x5C:
            out.append("\\\\")
        elif 0x20 <= b < 0x7F:
            out.append(chr(b))
        else:
            out.append(f"\\x{b:02x}")
    return '"' + "".join(out) + '"'


def resolve(image: Path, bs: int, entry: dict) -> tuple[int, bytes, bytes]:
    path = entry["file"]
    old, new = load_entry(entry)
    blocks, _ = file_blocks(image, path)
    size = file_size(image, path)

    # Build a virtual contiguous view of the file data, block by block, so a
    # pattern crossing a block boundary is still found. offset map keeps the
    # image offset for every virtual byte.
    data = bytearray()
    offset_map: list[int] = []
    with image.open("rb") as f:
        for block in blocks:
            base = block * bs
            f.seek(base)
            chunk = f.read(bs)
            data.extend(chunk)
            offset_map.extend(range(base, base + len(chunk)))
    data = data[:size]
    offset_map = offset_map[:size]

    hits = []
    start = 0
    while True:
        i = data.find(old, start)
        if i < 0:
            break
        hits.append(i)
        start = i + 1
    if not hits:
        die(f"{path}: pattern not found ({entry.get('desc', '')})")
    if len(hits) > 1:
        die(f"{path}: pattern is not unique ({len(hits)} hits)")
    return offset_map[hits[0]], old, new


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True, type=Path)
    ap.add_argument("--spec", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--header", default="f22_manifest_generated.h")
    args = ap.parse_args()

    spec = json.loads(args.spec.read_text())
    entries = spec.get("entries", [])
    if not entries:
        die("spec has no entries")

    need("debugfs")
    bs = block_size(args.image)
    lines = [
        f"/* generated by tools/gen_hex_manifest.py from {args.image.name} */",
        f"/* block size {bs} */",
    ]
    report = []
    for e in entries:
        offset, old, new = resolve(args.image, bs, e)
        flags = "HP_FS_WRITE_OK" + (" | HP_REQUIRED" if e.get("required", True) else "")
        lines.append(
            f"HP_PATCH(0x{offset:08x}, {c_string(old)}, {c_string(new)}, "
            f"{c_string(e.get('desc', e['file']).encode())}, {flags}),"
        )
        report.append({"file": e["file"], "offset": hex(offset), "len": len(old)})
        e.pop("_hits", None)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n")
    print(f"wrote {args.out} ({len(report)} patches)")
    for r in report:
        print(f"  {r['offset']}  {r['len']:>3}  {r['file']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
