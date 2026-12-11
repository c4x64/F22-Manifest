#!/usr/bin/env python3
"""Resolve fixed byte offsets inside an ext4 or erofs image and emit a
compile-time manifest for hexpatcher.c.

Offsets are never guessed. For every entry the tool:

  ext4:
    1. asks debugfs for the file's data blocks (block maps / extents),
    2. refuses files stored as ext4 inline data (no stable block offset),
    3. reads the blocks back from the image,
    4. searches for the exact `old` bytes, requires a single hit,
    5. emits HP_PATCH(offset, old, new, desc, HP_FS_WRITE_OK).

  erofs:
    1. asks dump.erofs for the file's extent table (logical -> physical),
    2. extracts the file with dump.erofs --cat and requires `old` to occur
       exactly once in the file,
    3. maps that logical hit through the flat extent that contains it; a
       hit that falls inside a compressed extent is refused because no
       stable on-disk byte offset exists for it,
    4. reads the physical bytes back and requires them to equal `old`,
    5. emits the same HP_PATCH form.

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
"old_hex" / "new_hex". Files whose bytes are compressed (or stored inline
with no stable location) are refused here; use f22_fileops.py for those.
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
EROFS_MAGIC = b"\xe2\xe1\xf5\xe0"
EXT4_MAGIC = b"\x53\xef"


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


def image_fs(image: Path) -> str:
    with image.open("rb") as f:
        f.seek(1024)
        head = f.read(64)
    if head[:4] == EROFS_MAGIC:
        return "erofs"
    if len(head) >= 58 and head[56:58] == EXT4_MAGIC:
        return "ext4"
    die(f"{image}: neither erofs nor ext4 superblock at 1024")


# ---------------------------------------------------------------- ext4 ------

def block_size(image: Path) -> int:
    out = sh([need("dumpe2fs"), "-h", str(image)])
    m = re.search(r"^Block size:\s+(\d+)", out, re.MULTILINE)
    if not m:
        die("cannot read ext4 block size")
    return int(m.group(1))


def _add_range(token: str, out: list[int]) -> None:
    token = token.strip()
    if not token:
        return
    if "-" in token:
        a, b = token.split("-", 1)
        out.extend(range(int(a), int(b) + 1))
    else:
        out.append(int(token))


def file_blocks(image: Path, path: str) -> list[int]:
    out = sh([need("debugfs"), "-R", f"stat {path}", str(image)])
    if INLINE_MARK in out:
        die(f"{path}: stored as inline data, no block offset; use fileops")
    blocks: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        m = re.match(r"^\((\d+)(?:-(\d+))?\):(.+)$", line)
        if m:
            for token in re.split(r"[,\s]+", m.group(3)):
                _add_range(token, blocks)
            continue
        if line.startswith("BLOCKS:"):
            for token in re.split(r"[,\s]+", line[len("BLOCKS:"):]):
                _add_range(token, blocks)
    if not blocks:
        die(f"{path}: no data blocks in debugfs stat output")
    return sorted(set(blocks))


def file_size(image: Path, path: str) -> int:
    out = sh([need("debugfs"), "-R", f"stat {path}", str(image)])
    m = re.search(r"^Size:\s+(\d+)", out, re.MULTILINE)
    if not m:
        die(f"{path}: cannot read size")
    return int(m.group(1))


def resolve_ext4(image: Path, bs: int, entry: dict, old: bytes) -> int:
    path = entry["file"]
    blocks = file_blocks(image, path)
    size = file_size(image, path)

    # Virtual contiguous view of the file, block by block, so a pattern that
    # crosses a block boundary is still found. offset_map carries the image
    # offset for every virtual byte.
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
    return offset_map[hits[0]]


# --------------------------------------------------------------- erofs ------

EXTENT_RE = re.compile(
    r"^\s*(\d+):\s*(\d+)\.\.\s*(\d+)\s*\|\s*(\d+)\s*:\s*"
    r"(\d+)\.\.\s*(\d+)\s*\|\s*(\d+)\s*$"
)


def erofs_file(image: Path, path: str) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    """Return (size, layout, extents), extents as
    (logical_start, logical_len, physical_start, physical_len)."""
    out = sh([need("dump.erofs"), "-e", f"--path={path}", str(image)])
    m_size = re.search(r"^Size:\s+(\d+)", out, re.MULTILINE)
    m_layout = re.search(r"Layout:\s+(\d+)", out)
    if not m_size or not m_layout:
        die(f"{path}: cannot read erofs inode (missing?)")
    size = int(m_size.group(1))
    layout = int(m_layout.group(1))
    extents = []
    for line in out.splitlines():
        m = EXTENT_RE.match(line)
        if not m:
            continue
        logical_start = int(m.group(2))
        logical_len = int(m.group(4))
        physical_start = int(m.group(5))
        physical_len = int(m.group(7))
        extents.append((logical_start, logical_len, physical_start, physical_len))
    if not extents:
        die(f"{path}: no extents in dump.erofs output")
    if sum(e[1] for e in extents) != size:
        die(f"{path}: extent lengths do not add up to file size")
    return size, layout, extents


def erofs_cat(image: Path, path: str) -> bytes:
    r = subprocess.run(
        [need("dump.erofs"), "--cat", f"--path={path}", str(image)],
        capture_output=True,
    )
    if r.returncode != 0:
        die(f"{path}: dump.erofs --cat failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def resolve_erofs(image: Path, entry: dict, old: bytes) -> int:
    path = entry["file"]
    size, layout, extents = erofs_file(image, path)
    content = erofs_cat(image, path)
    if len(content) != size:
        die(f"{path}: extracted {len(content)} bytes, inode says {size}")

    hits = []
    start = 0
    while True:
        i = content.find(old, start)
        if i < 0:
            break
        hits.append(i)
        start = i + 1
    if not hits:
        die(f"{path}: pattern not found ({entry.get('desc', '')})")
    if len(hits) > 1:
        die(f"{path}: pattern is not unique in file ({len(hits)} hits)")
    logical = hits[0]

    # layout 0 = flat plain, 2 = flat inline; 1/3/4 carry compressed clusters
    if layout not in (0, 2):
        die(f"{path}: layout {layout} is compressed; no stable byte offset, use fileops")

    for log_start, log_len, phys_start, phys_len in extents:
        if logical < log_start or logical + len(old) > log_start + log_len:
            continue
        if phys_len != log_len:
            die(f"{path}: extent logical {log_len} != physical {phys_len}; use fileops")
        delta = logical - log_start
        offset = phys_start + delta
        with image.open("rb") as f:
            f.seek(offset)
            have = f.read(len(old))
        if have != old:
            die(f"{path}: bytes at 0x{offset:x} do not match pattern; refusing")
        return offset

    die(f"{path}: pattern crosses an extent boundary; use fileops")


# ------------------------------------------------------------------ main ----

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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True, type=Path)
    ap.add_argument("--spec", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    spec = json.loads(args.spec.read_text())
    entries = spec.get("entries", [])
    if not entries:
        die("spec has no entries")

    fs = image_fs(args.image)
    bs = block_size(args.image) if fs == "ext4" else 0

    lines = [
        f"/* generated by tools/gen_hex_manifest.py from {args.image.name} */",
        f"/* filesystem {fs}" + (f", block size {bs}" if fs == "ext4" else "") + " */",
    ]
    report = []
    for e in entries:
        old, new = load_entry(e)
        if fs == "ext4":
            offset = resolve_ext4(args.image, bs, e, old)
        else:
            offset = resolve_erofs(args.image, e, old)
        flags = "HP_FS_WRITE_OK" + (" | HP_REQUIRED" if e.get("required", True) else "")
        lines.append(
            f"HP_PATCH(0x{offset:08x}, {c_string(old)}, {c_string(new)}, "
            f"{c_string(e.get('desc', e['file']).encode())}, {flags}),"
        )
        report.append({"file": e["file"], "offset": hex(offset), "len": len(old)})

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n")
    print(f"wrote {args.out} ({len(report)} patches, {fs})")
    for r in report:
        print(f"  {r['offset']}  {r['len']:>3}  {r['file']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
