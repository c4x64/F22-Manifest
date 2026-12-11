#!/usr/bin/env python3
"""File-level transplant for ext4 and erofs images.

Raw byte patching cannot safely touch files inside a filesystem: ext4 keeps
block maps and checksums, erofs keeps an inode table. This tool applies a
declarative plan to a mounted (or extracted) image instead.

Plan format (config/f22.transplant.json):

{
  "props": {
    "system/build.prop": {
      "ro.product.device": "f22",
      "ro.product.model": "SM-E225F"
    }
  },
  "append": {
    "vendor/etc/fstab.mt6769t": "dev/block/by-name/userdata ..."
  },
  "files": {
    "system/etc/permissions/privapp-permissions-f22.xml": "config/files/x.xml"
  },
  "remove": ["system/app/Unused"],
  "chmod": {"system/bin/foo": "0755"}
}

ext4 is edited in place through a loop mount. erofs is extracted to a
directory, edited, then rebuilt with mkfs.erofs; the output image is a new
file, so pass --out when the source is erofs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

EXT4_MAGIC = b"\x53\xef"
EROFS_MAGIC = b"\xe2\xe1\xf5\xe0"


def fail(msg: str) -> "NoReturn":
    print(f"fileops: {msg}", file=sys.stderr)
    raise SystemExit(1)


def need(tool: str) -> str:
    path = shutil.which(tool)
    if path is None:
        fail(f"missing tool: {tool}")
    return path


def detect_fs(image: Path) -> str:
    try:
        with image.open("rb") as fp:
            fp.seek(1024)
            head = fp.read(8)
    except OSError as exc:
        fail(f"cannot read {image}: {exc}")
    if head[:2] == EXT4_MAGIC:
        return "ext4"
    if head[:4] == EROFS_MAGIC:
        return "erofs"
    return "raw"


def sudo_prefix() -> list[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def run(cmd: list[str], check: bool = True) -> int:
    printable = " ".join(str(c) for c in cmd)
    print(f"+ {printable}", flush=True)
    proc = subprocess.run(cmd)
    if check and proc.returncode != 0:
        fail(f"command failed ({proc.returncode}): {printable}")
    return proc.returncode


def set_prop(text: str, key: str, value: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    line = f"{key}={value}"
    if pattern.search(text):
        return pattern.sub(lambda _m: line, text, count=1)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + line + "\n"


def edit_props(root: Path, path: str, props: dict[str, str], dry: bool) -> None:
    target = root / path.lstrip("/")
    if not target.is_file():
        name = Path(path).name
        found = [str(p.relative_to(root)) for p in root.rglob(name)
                 if p.is_file()][:10]
        hint = ", ".join(found) if found else "no file with that name"
        fail(f"prop file missing in image: {path} (found: {hint})")
    raw = target.read_bytes()
    text = raw.decode("utf-8", errors="surrogateescape")
    for key, value in props.items():
        text = set_prop(text, key, str(value))
    if dry:
        print(f"props   {path}: would set {len(props)} keys")
        return
    target.write_bytes(text.encode("utf-8", errors="surrogateescape"))
    print(f"props   {path}: set {len(props)} keys")


def edit_append(root: Path, path: str, line: str, dry: bool) -> None:
    target = root / path.lstrip("/")
    if not target.is_file():
        fail(f"append target missing in image: {path}")
    text = target.read_text(encoding="utf-8", errors="surrogateescape")
    if line in text:
        print(f"append  {path}: already present")
        return
    if dry:
        print(f"append  {path}: would append")
        return
    if text and not text.endswith("\n"):
        text += "\n"
    text += line + "\n"
    target.write_text(text, encoding="utf-8", errors="surrogateescape")
    print(f"append  {path}")


def apply_plan(root: Path, plan: dict, dry: bool = False) -> None:
    for path, props in plan.get("props", {}).items():
        edit_props(root, path, props, dry)

    for path, line in plan.get("append", {}).items():
        edit_append(root, path, line, dry)

    for dest, src in plan.get("files", {}).items():
        source = Path(src)
        if not source.is_file():
            fail(f"source file missing: {src}")
        target = root / dest.lstrip("/")
        if dry:
            print(f"file    {dest} <- {src} (would copy)")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        print(f"file    {dest} <- {src}")

    for path in plan.get("remove", []):
        target = root / path.lstrip("/")
        if target.is_dir() and not target.is_symlink():
            if dry:
                print(f"remove  {path}/ (would remove)")
                continue
            shutil.rmtree(target)
            print(f"remove  {path}/")
        elif target.exists() or target.is_symlink():
            if dry:
                print(f"remove  {path} (would remove)")
                continue
            target.unlink()
            print(f"remove  {path}")
        else:
            print(f"remove  {path}: absent")

    for path, mode in plan.get("chmod", {}).items():
        target = root / path.lstrip("/")
        if not target.exists():
            fail(f"chmod target missing: {path}")
        if dry:
            print(f"chmod   {path} {mode} (would set)")
            continue
        os.chmod(target, int(str(mode), 8))
        print(f"chmod   {path} {mode}")


def apply_ext4(image: Path, plan: dict, dry: bool) -> None:
    need("mount")
    need("e2fsck")
    mountpoint = Path(tempfile.mkdtemp(prefix="f22fs-"))
    sudo = sudo_prefix()
    try:
        mode = "loop,ro" if dry else "loop,rw"
        run(sudo + ["mount", "-o", mode, str(image), str(mountpoint)])
        try:
            apply_plan(mountpoint, plan, dry)
        finally:
            run(sudo + ["umount", str(mountpoint)], check=False)
        if dry:
            return
        rc = run(["e2fsck", "-fy", str(image)], check=False)
        if rc > 1:
            fail(f"e2fsck reported errors ({rc})")
    finally:
        shutil.rmtree(mountpoint, ignore_errors=True)


def extract_erofs(image: Path, dest: Path) -> None:
    fsck = need("fsck.erofs")
    run([fsck, f"--extract={dest}", str(image)])


def build_erofs(image: Path, root: Path) -> None:
    mkfs = need("mkfs.erofs")
    run([mkfs, "--quiet", "-b", "4096", "-zlz4hc,9", str(image), str(root)])


def apply_erofs(image: Path, plan: dict, out: Path | None, dry: bool) -> None:
    work = Path(tempfile.mkdtemp(prefix="f22erofs-"))
    root = work / "root"
    root.mkdir()
    try:
        extract_erofs(image, root)
        apply_plan(root, plan, dry)
        if dry:
            print("erofs   dry run, no image written")
            return
        target = out or image
        if target == image:
            backup = image.with_suffix(image.suffix + ".orig")
            shutil.copy2(image, backup)
            print(f"erofs   original saved as {backup.name}")
        build_erofs(target, root)
        print(f"erofs   wrote {target}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--spec", required=True)
    ap.add_argument("--out", help="output image for erofs (default: replace in place)")
    ap.add_argument("--check", action="store_true", help="print fs type and exit")
    ap.add_argument("--dry-run", action="store_true", help="verify the plan, write nothing")
    args = ap.parse_args()

    image = Path(args.image)
    if not image.is_file():
        fail(f"image not found: {image}")

    fs = detect_fs(image)
    print(f"image   {image}  fs={fs}  size={image.stat().st_size}")

    if args.check:
        return 0

    if fs == "raw":
        fail("raw image, use patcher for byte patches")

    spec_path = Path(args.spec)
    if not spec_path.is_file():
        fail(f"spec not found: {spec_path}")
    plan = json.loads(spec_path.read_text())

    if fs == "ext4":
        if os.geteuid() != 0 and shutil.which("sudo") is None:
            fail("ext4 edit needs root or sudo")
        apply_ext4(image, plan, args.dry_run)
    else:
        apply_erofs(image, plan, Path(args.out) if args.out else None,
                    args.dry_run)

    return 0


if __name__ == "__main__":
    sys.exit(main())
