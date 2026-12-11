#!/usr/bin/env python3
"""Build a flashable ext4 image from an extracted Android tree.

The F22 vendor fstab mounts system and product as ext4, so the transplant
output has to match that. This tool builds the image the same way the stock
image is built:

  Linux/root:  mke2fs, loop-mount, cp -a (ownership, modes, xattrs, SELinux
               labels preserved), sync, umount, e2fsck.
  Other hosts: mke2fs -d fallback for structure checks only. It does not
               guarantee security.selinux xattrs, so it refuses to claim the
               image is bootable.

Usage:
  sudo python3 tools/f22_build_image.py \
      --root /work/system-root \
      --out out/system.img \
      --label / \
      [--size-mb N] [--max-mb N]
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ORPHAN_FILE = "orphan_file"


def fail(msg: str) -> "NoReturn":
    print(f"f22_build_image: {msg}", file=sys.stderr)
    raise SystemExit(1)


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        fail(f"missing tool: {tool}")
    return path


def need_e2fs(tool: str) -> str:
    """Locate an e2fsprogs sibling, including Homebrew's sbin-only tools."""
    path = shutil.which(tool)
    if path:
        return path
    mke2fs = shutil.which("mke2fs")
    if mke2fs:
        real = Path(mke2fs).resolve().parent
        for cand in (real / tool, real.parent / "sbin" / tool,
                     Path("/opt/homebrew/opt/e2fsprogs/sbin") / tool):
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    fail(f"missing tool: {tool}")


def run(cmd: list[str], check: bool = True) -> int:
    print("+ " + " ".join(cmd))
    proc = subprocess.run(cmd)
    if check and proc.returncode != 0:
        fail(f"command failed: {' '.join(cmd)}")
    return proc.returncode


def tree_kb(root: Path) -> int:
    r = subprocess.run(["du", "-sk", str(root)], capture_output=True, text=True)
    if r.returncode != 0:
        fail(f"du failed: {r.stderr.strip()}")
    return int(r.stdout.split()[0])


def mke2fs_supports_orphan_file() -> bool:
    r = subprocess.run([need("mke2fs"), "-V"], capture_output=True, text=True)
    blob = (r.stdout + r.stderr).lower()
    for token in blob.replace("(", " ").replace(")", " ").split():
        if token.startswith("1."):
            parts = token.split(".")
            try:
                major, minor = int(parts[0]), int(parts[1])
            except (IndexError, ValueError):
                continue
            return (major, minor) >= (1, 47)
    return False


def build_linux(root: Path, out: Path, label: str, size_mb: int) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".building")
    if tmp.exists():
        tmp.unlink()
    run(["truncate", "-s", f"{size_mb}M", str(tmp)])

    features = "^orphan_file,^casefold" if mke2fs_supports_orphan_file() else "^casefold"
    run([
        need("mke2fs"), "-t", "ext4", "-F", "-q",
        "-L", label,
        "-O", features,
        "-E", "lazy_itable_init=0,lazy_journal_init=0",
        str(tmp),
    ])

    mnt = Path(tempfile.mkdtemp(prefix="f22mnt-"))
    try:
        run([need("mount"), "-o", "loop", str(tmp), str(mnt)])
        try:
            run(["cp", "-a", f"{root}/.", f"{mnt}/"])
            run(["sync"])
        finally:
            run([need("umount"), str(mnt)])
    finally:
        shutil.rmtree(mnt, ignore_errors=True)

    run([need_e2fs("e2fsck"), "-fn", str(tmp)])
    tmp.replace(out)
    print(f"ext4    {out}  {size_mb} MB  label={label}")


def build_fallback(root: Path, out: Path, label: str, size_mb: int) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".building")
    if tmp.exists():
        tmp.unlink()
    run(["truncate", "-s", f"{size_mb}M", str(tmp)])
    features = "^orphan_file,^casefold" if mke2fs_supports_orphan_file() else "^casefold"
    run([
        need("mke2fs"), "-t", "ext4", "-F", "-q",
        "-L", label, "-O", features,
        "-E", "lazy_itable_init=0,lazy_journal_init=0",
        "-d", str(root),
        str(tmp),
    ])
    run([need_e2fs("e2fsck"), "-fn", str(tmp)])
    tmp.replace(out)
    print(f"ext4    {out}  {size_mb} MB  label={label}  (fallback -d copy)")
    print("warning: fallback copy does not guarantee security.selinux xattrs")


# Files that always carry a security.selinux label on a real Android image.
# A partition image root is the partition's own filesystem, so /bin/init only
# exists on system; product and system_ext use their own first entries.
XATTR_SENTINELS = (
    "/bin/init", "/system/bin/init", "/build.prop",
    "/etc/build.prop", "/app", "/priv-app", "/overlay",
)


def verify_xattrs(image: Path) -> None:
    """Fail when the image has no security.selinux labels at all.

    mke2fs -d on a macOS host silently drops the labels: it copies the tree
    with the host xattr API, and the loop-mount path that preserves them only
    exists on Linux. An image without labels mounts but never starts init, so
    the builder checks instead of trusting the copy path.
    """
    debugfs = need_e2fs("debugfs")

    def ea(path: str) -> str:
        r = subprocess.run([debugfs, "-R", f"ea_list {path}", str(image)],
                           capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else ""

    for sentinel in XATTR_SENTINELS:
        out = ea(sentinel)
        if "security.selinux" in out:
            print(f"xattr   {sentinel} carries security.selinux")
            return

    # None of the usual paths exist: read the root directory and probe the
    # first few entries so an unusual partition layout still gets checked.
    listing = subprocess.run([debugfs, "-R", "ls -l /", str(image)],
                             capture_output=True, text=True).stdout
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[-1] in (".", ".."):
            continue
        name = parts[-1]
        out = ea("/" + name)
        if "security.selinux" in out:
            print(f"xattr   /{name} carries security.selinux")
            return
    fail("image has no security.selinux labels; ownership/xattr copy failed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--label", default="/")
    ap.add_argument("--size-mb", type=int, default=0,
                    help="image size in MiB; 0 computes from the tree")
    ap.add_argument("--max-mb", type=int, default=0,
                    help="refuse an auto size above this")
    ap.add_argument("--allow-fallback", action="store_true",
                    help="permit the non-root mke2fs -d path")
    args = ap.parse_args()

    root: Path = args.root
    if not root.is_dir():
        fail(f"tree not found: {root}")

    size_mb = args.size_mb
    if size_mb <= 0:
        kb = tree_kb(root)
        size_mb = int(kb / 1024 * 1.12) + 96
        size_mb = max(size_mb, 256)
    print(f"tree    {root}  {tree_kb(root)} KB -> {size_mb} MB image")

    if args.max_mb and size_mb > args.max_mb:
        fail(f"image {size_mb} MB exceeds limit {args.max_mb} MB")

    linux = sys.platform.startswith("linux") and os.geteuid() == 0
    if linux:
        build_linux(root, args.out, args.label, size_mb)
    elif args.allow_fallback:
        build_fallback(root, args.out, args.label, size_mb)
    else:
        fail("root on Linux is required to preserve ownership and SELinux xattrs; "
             "pass --allow-fallback only for structure checks")

    verify_xattrs(args.out)
    run([need_e2fs("dumpe2fs"), "-h", str(args.out)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
