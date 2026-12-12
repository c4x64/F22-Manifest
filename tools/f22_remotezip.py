#!/usr/bin/env python3
"""Extract selected members from a remote ZIP without downloading the archive.

Vendor firmware packs are 5-10 GB: the whole thing holds every OPLUS add-on
partition (my_bigball, my_heytap, my_stock, ...) plus preloader and baseband
images we never touch.  A transplant needs four partitions.  Pulling them by
byte range costs ~1.5 GB instead of 7 GB, which is the difference between a
runner that finishes and a runner that fills its disk.

Handles ZIP64, stored and deflated members, and CDNs that ignore Accept-Ranges
on HEAD (size is probed with a 1-byte GET when the header is missing).

All HTTP goes through curl: some vendor CDNs drop Python's TLS handshake.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CHUNK = 16 << 20
TAIL = 1 << 20
EOCD_SIG = b"PK\x05\x06"
EOCD64_SIG = b"PK\x06\x06"
EOCD64_LOC_SIG = b"PK\x06\x07"
CD_SIG = b"PK\x01\x02"


def curl(url: str, a: int | None = None, b: int | None = None, out: Path | None = None) -> bytes:
    cmd = ["curl", "-fsSL", "--retry", "6", "--retry-delay", "3",
           "--retry-all-errors",
           "--connect-timeout", "30", "--max-time", "1800"]
    if a is not None:
        cmd += ["-r", f"{a}-{b}"]
    if out is not None:
        cmd += ["-o", str(out)]
    else:
        cmd += ["-o", "-"]
    cmd.append(url)
    last = ""
    for attempt in range(4):
        if out is not None:
            out.unlink(missing_ok=True)
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode == 0:
            return proc.stdout if out is None else b""
        last = proc.stderr.decode(errors="replace")[:300]
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"curl failed range {a}-{b}: {last}")


def remote_size(url: str) -> int:
    proc = subprocess.run(["curl", "-fsSI", "-L", url], capture_output=True, text=True)
    for line in (proc.stdout or "").splitlines():
        if line.lower().startswith("content-length:"):
            return int(line.split(":", 1)[1].strip())
    # some CDNs drop Content-Length on HEAD; ask for a single byte
    proc = subprocess.run(["curl", "-fsSL", "-r", "0-0", "-D", "-", "-o", "/dev/null", url],
                          capture_output=True, text=True)
    total = None
    for line in (proc.stdout or "").splitlines():
        low = line.lower()
        if low.startswith("content-range:") and "/" in line:
            total = int(line.rsplit("/", 1)[1].strip())
    if total is None:
        raise RuntimeError("could not determine remote size")
    return total


def zip64_offsets(extra: bytes, csize: int, usize: int, lho: int):
    i = 0
    while i + 4 <= len(extra):
        hid, hsz = struct.unpack("<HH", extra[i:i + 4])
        body = extra[i + 4:i + 4 + hsz]
        if hid == 1:
            q = 0
            if usize == 0xFFFFFFFF and q + 8 <= len(body):
                usize, = struct.unpack("<Q", body[q:q + 8]); q += 8
            if csize == 0xFFFFFFFF and q + 8 <= len(body):
                csize, = struct.unpack("<Q", body[q:q + 8]); q += 8
            if lho == 0xFFFFFFFF and q + 8 <= len(body):
                lho, = struct.unpack("<Q", body[q:q + 8])
            return csize, usize, lho
        i += 4 + hsz
    return csize, usize, lho


def find_central_directory(url: str, size: int) -> tuple[int, int]:
    lo = max(0, size - TAIL)
    tail = curl(url, lo, size - 1)
    i = tail.rfind(EOCD_SIG)
    if i < 0:
        raise RuntimeError("no EOCD in tail")
    cdsize, cdoff = struct.unpack("<II", tail[i + 12:i + 20])
    if cdoff != 0xFFFFFFFF and cdsize != 0xFFFFFFFF:
        return cdoff, cdsize
    z = tail.rfind(EOCD64_SIG, 0, i)
    if z < 0:
        raise RuntimeError("ZIP64 EOCD missing from tail window")
    vals = struct.unpack("<IQHHIIQQQQ", tail[z:z + 56])
    return vals[9], vals[8]


def parse_central(cd: bytes) -> dict[str, dict]:
    out: dict[str, dict] = {}
    p = 0
    while p + 46 <= len(cd) and cd[p:p + 4] == CD_SIG:
        method, = struct.unpack("<H", cd[p + 10:p + 12])
        csize, usize = struct.unpack("<II", cd[p + 20:p + 28])
        nlen, elen, clen = struct.unpack("<HHH", cd[p + 28:p + 34])
        lho, = struct.unpack("<I", cd[p + 42:p + 46])
        name = cd[p + 46:p + 46 + nlen].decode("latin1")
        extra = cd[p + 46 + nlen:p + 46 + nlen + elen]
        csize, usize, lho = zip64_offsets(extra, csize, usize, lho)
        out[name] = {"method": method, "csize": csize, "usize": usize, "lho": lho}
        p += 46 + nlen + elen + clen
    return out


def data_offset(url: str, entry: dict) -> int:
    lho = entry["lho"]
    lh = curl(url, lho, lho + 1023)
    if lh[:4] != b"PK\x03\x04":
        raise RuntimeError(f"bad local header at {lho}")
    nlen, elen = struct.unpack("<HH", lh[26:30])
    return lho + 30 + nlen + elen


def fetch_member(url: str, name: str, entry: dict, out: Path, jobs: int) -> None:
    start = data_offset(url, entry)
    end = start + entry["csize"] - 1
    tmpdir = Path(tempfile.mkdtemp(prefix="rz."))
    try:
        ranges = [(i, min(i + CHUNK - 1, end)) for i in range(start, end + 1, CHUNK)]

        def grab(idx_range):
            idx, (a, b) = idx_range
            part = tmpdir / f"{idx:05d}"
            want = b - a + 1
            for attempt in range(5):
                try:
                    curl(url, a, b, out=part)
                    if part.stat().st_size == want:
                        return part
                    raise RuntimeError(f"short chunk {idx}: {part.stat().st_size}/{want}")
                except Exception:
                    if attempt == 4:
                        raise
                    time.sleep(2 * (attempt + 1))
            raise RuntimeError(f"chunk {idx} failed")

        parts: list[Path] = []
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            for part in pool.map(grab, enumerate(ranges)):
                parts.append(part)

        raw_total = sum(p.stat().st_size for p in parts)
        if raw_total != entry["csize"]:
            raise RuntimeError(f"member {name}: got {raw_total}, expected {entry['csize']}")

        if entry["method"] == 0:
            with out.open("wb") as fp:
                for p in parts:
                    with p.open("rb") as src:
                        shutil.copyfileobj(src, fp, 1 << 20)
        elif entry["method"] == 8:
            d = zlib.decompressobj(-15)
            written = 0
            with out.open("wb") as fp:
                for p in parts:
                    with p.open("rb") as src:
                        while True:
                            blob = src.read(1 << 20)
                            if not blob:
                                break
                            fp.write(d.decompress(blob))
                fp.write(d.flush())
            written = out.stat().st_size
            if written != entry["usize"]:
                raise RuntimeError(f"member {name}: inflated {written}, expected {entry['usize']}")
        else:
            raise RuntimeError(f"member {name}: unsupported compression method {entry['method']}")

        if out.stat().st_size != entry["usize"]:
            raise RuntimeError(f"member {name}: size {out.stat().st_size} != {entry['usize']}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("members", nargs="*", help="member names or basenames")
    ap.add_argument("-o", "--outdir", type=Path, required=True)
    ap.add_argument("-j", "--jobs", type=int, default=6)
    ap.add_argument("--list", action="store_true", help="print members and exit")
    ap.add_argument("--name-map", default="", help="comma list of basename=member overrides")
    args = ap.parse_args()

    size = remote_size(args.url)
    cdoff, cdsize = find_central_directory(args.url, size)
    entries = parse_central(curl(args.url, cdoff, cdoff + cdsize - 1))

    if args.list:
        for n in sorted(entries, key=lambda n: -entries[n]["usize"]):
            e = entries[n]
            if e["usize"]:
                print(f"{e['usize']:>14d}  {n}")
        return 0

    overrides: dict[str, str] = {}
    for pair in filter(None, args.name_map.split(",")):
        k, v = pair.split("=", 1)
        overrides[k] = v

    args.outdir.mkdir(parents=True, exist_ok=True)
    resolved: dict[str, dict] = {}
    for want in args.members:
        if want in entries:
            name = want
        else:
            hits = [n for n in entries if n.rsplit("/", 1)[-1] == want]
            if len(hits) > 1:
                hits = [n for n in hits if not n.rsplit("/", 1)[-1].startswith("my_")]
            if not hits:
                raise SystemExit(f"member not found: {want}")
            name = overrides.get(want, hits[0])
        entry = entries[name]
        dest = args.outdir / (overrides.get(want) and Path(overrides[want]).name or name.rsplit("/", 1)[-1])
        print(f"fetch {name} ({entry['usize']} bytes)", flush=True)
        fetch_member(args.url, name, entry, dest, args.jobs)
        resolved[dest.name] = {"member": name, "size": entry["usize"]}
        print(f"  -> {dest} ok", flush=True)

    (args.outdir / "remotezip.json").write_text(json.dumps(resolved, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
