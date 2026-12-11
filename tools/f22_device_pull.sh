#!/usr/bin/env bash
# Pull the F22 hardware truth straight off the device (root required).
#
#   tools/f22_device_pull.sh [outdir]
#
# Produces:
#   <outdir>/vendor.tar        vendor VINTF, props, init, permissions, sepolicy
#   <outdir>/props.txt         getprop dump
#   <outdir>/cmdline.txt       /proc/cmdline
#   <outdir>/config.gz         /proc/config.gz
#   <outdir>/partitions.txt    by-name map
#   <outdir>/mounts.txt        live mount table
#   <outdir>/libs.txt          bt/ims/display/camera/radio vendor libraries
#   <outdir>/summary.json      machine readable inventory
#
# Nothing here is guessed: the HAL generator consumes <outdir>/vendor.tar.
set -euo pipefail

OUT="${1:-f22-device}"
ADB="${ADB:-adb}"
mkdir -p "$OUT"

say() { printf '%s\n' "$*"; }
need_root() {
  if ! $ADB shell su -c true >/dev/null 2>&1; then
    say "device root not available; flash the SukiSU kernel first"
    exit 1
  fi
}

need_root

say "vendor payload"
$ADB exec-out su -c '
  cd /
  tar -cf - \
    vendor/etc/vintf \
    vendor/build.prop vendor/default.prop \
    vendor/etc/init vendor/etc/permissions \
    vendor/etc/selinux vendor/etc/fstab.mt6769t \
    vendor/etc/media_codecs*.xml \
    vendor/lib64/libGLES_mali.so vendor/lib64/egl 2>/dev/null
' > "$OUT/vendor.tar"

say "props"
$ADB shell getprop > "$OUT/props.txt"

say "boot args"
$ADB shell su -c 'cat /proc/cmdline' > "$OUT/cmdline.txt"
$ADB shell su -c 'cat /proc/version' > "$OUT/version.txt"
$ADB exec-out su -c 'cat /proc/config.gz' > "$OUT/config.gz"

say "partitions"
$ADB shell su -c 'ls -l /dev/block/by-name' > "$OUT/partitions.txt"
$ADB shell su -c 'cat /proc/mounts' > "$OUT/mounts.txt"

say "vendor libraries"
$ADB shell su -c 'ls -l /vendor/lib64 | grep -iE "bluetooth|ims|radio|mali|gralloc|composer|hwc|display|camera"' \
  > "$OUT/libs.txt" 2>/dev/null || true

python3 - "$OUT" <<'PY'
import json, sys
from pathlib import Path

out = Path(sys.argv[1])
props = {}
for line in (out / "props.txt").read_text(errors="replace").splitlines():
    if line.startswith("[") and "]: [" in line:
        k, v = line[1:].split("]: [", 1)
        props[k] = v[:-1] if v.endswith("]") else v

summary = {
    "model": props.get("ro.product.model"),
    "device": props.get("ro.product.device"),
    "bootloader": props.get("ro.boot.bootloader"),
    "kernel": props.get("ro.kernel.version") or (out / "version.txt").read_text().strip(),
    "vendor_api": props.get("ro.vendor.build.version.sdk"),
    "vendor_security_patch": props.get("ro.vendor.build.security_patch"),
    "hal_libs": len((out / "libs.txt").read_text().splitlines())
    if (out / "libs.txt").exists() else 0,
}
(out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps(summary, indent=2))
PY

say "done -> $OUT"
