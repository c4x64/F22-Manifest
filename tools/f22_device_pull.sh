#!/usr/bin/env bash
# Pull the F22 hardware truth straight off the device (root required).
#
#   tools/f22_device_pull.sh [outdir]
#
# Produces:
#   <outdir>/vendor.tar        vendor VINTF, props, init, permissions, sepolicy,
#                              fstab, media codecs, EGL
#   <outdir>/hal.tar           every vendor HAL service binary, the HAL libs,
#                              display/gralloc/composer configs, selinux, and
#                              bt / ims / radio / mali / gralloc libraries
#   <outdir>/props.txt         full getprop dump
#   <outdir>/props-interest.txt props the patch and shim work reads
#   <outdir>/cmdline.txt       /proc/cmdline
#   <outdir>/version.txt       /proc/version
#   <outdir>/config.gz         /proc/config.gz
#   <outdir>/partitions.txt    by-name symlinks
#   <outdir>/sizes.txt         byte size of every by-name block device
#   <outdir>/mounts.txt        live mount table
#   <outdir>/libs.txt          full vendor/lib64 + lib64/hw inventory
#   <outdir>/summary.json      machine readable inventory
#
# Nothing here is guessed: f22_halgen.py consumes <outdir>/vendor.tar, and the
# shim work consumes <outdir>/hal.tar plus the inventory text files.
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
say "device $($ADB shell getprop ro.product.device 2>/dev/null | tr -d '\r')"

say "vendor payload"
$ADB exec-out su -c '
  cd /
  tar -cf - \
    vendor/etc/vintf \
    vendor/build.prop vendor/default.prop \
    vendor/etc/init vendor/etc/permissions \
    vendor/etc/selinux vendor/etc/fstab.mt6769t \
    vendor/etc/media_codecs*.xml \
    vendor/etc/displayconfig vendor/etc/gralloc* vendor/etc/hwdata 2>/dev/null
' > "$OUT/vendor.tar"

say "hal payload"
# Only the pieces the HAL matrix and the IMS/BT/display shims touch. The whole
# vendor/lib64 is several hundred megabytes; this keeps the pull to what is
# actually read.
$ADB exec-out su -c '
  cd /
  {
    find vendor/bin/hw vendor/lib64/hw -maxdepth 1 \( -type f -o -type l \) 2>/dev/null
    find vendor/lib64 -maxdepth 1 \( -type f -o -type l \) \
      \( -name "*bluetooth*" -o -name "libbt-*" -o -name "*ims*" \
         -o -name "*radio*" -o -name "*mali*" -o -name "*gralloc*" \
         -o -name "*composer*" -o -name "*display*" -o -name "*mtk_ion*" \
         -o -name "android.hardware.graphics.*" -o -name "android.hardware.bluetooth*" \
         -o -name "android.hardware.radio*" \) 2>/dev/null
    find vendor/etc/selinux vendor/etc/displayconfig vendor/etc/gralloc* \
      -maxdepth 2 -type f 2>/dev/null
  } | sort -u | tar -cf - -T -
' > "$OUT/hal.tar"

say "props"
$ADB shell getprop > "$OUT/props.txt"
$ADB shell getprop | grep -iE \
  "ro\.(hardware|vendor|bluetooth|opengl|board|product)|persist\.(vendor|sys)\.(bluetooth|ims|radio|display|gralloc)|ro\.build\.version|ro\.vndk|ro\.sf|drm" \
  > "$OUT/props-interest.txt" 2>/dev/null || true

say "boot args"
$ADB shell su -c 'cat /proc/cmdline' > "$OUT/cmdline.txt"
$ADB shell su -c 'cat /proc/version' > "$OUT/version.txt"
$ADB exec-out su -c 'cat /proc/config.gz' > "$OUT/config.gz"

say "parts"
$ADB shell su -c 'ls -l /dev/block/by-name' > "$OUT/partitions.txt"
$ADB shell su -c 'cat /proc/mounts' > "$OUT/mounts.txt"
$ADB shell su -c '
  for n in system system_ext product vendor odm super boot userdata metadata; do
    t="$(readlink -f /dev/block/by-name/$n 2>/dev/null)"
    [ -b "$t" ] && printf "%s %s %s\n" "$n" "$t" "$(blockdev --getsize64 "$t" 2>/dev/null)"
  done' > "$OUT/sizes.txt" 2>/dev/null || true
$ADB shell su -c 'lpdump 2>/dev/null || lpdump 2>/dev/null' > "$OUT/super-layout.txt" 2>/dev/null || true

say "libraries"
$ADB shell su -c 'ls -l /vendor/lib64 /vendor/lib64/hw' > "$OUT/libs.txt" 2>/dev/null || true
$ADB shell su -c 'ls -lZ /vendor/bin/hw' > "$OUT/hal-services.txt" 2>/dev/null || true

python3 - "$OUT" <<'PY'
import json, sys
from pathlib import Path

out = Path(sys.argv[1])
props = {}
for line in (out / "props.txt").read_text(errors="replace").splitlines():
    if line.startswith("[") and "]: [" in line:
        k, v = line[1:].split("]: [", 1)
        props[k] = v[:-1] if v.endswith("]") else v

def count(name, needle):
    p = out / name
    if not p.exists():
        return 0
    return sum(1 for l in p.read_text(errors="replace").splitlines() if needle in l.lower())

sizes = {}
for line in (out / "sizes.txt").read_text(errors="replace").splitlines() if (out / "sizes.txt").exists() else []:
    f = line.split()
    if len(f) >= 3 and f[2].isdigit():
        sizes[f[0]] = int(f[2])

summary = {
    "model": props.get("ro.product.model"),
    "device": props.get("ro.product.device"),
    "bootloader": props.get("ro.boot.bootloader"),
    "vendor_api": props.get("ro.vendor.build.version.sdk"),
    "vendor_security_patch": props.get("ro.vendor.build.security_patch"),
    "vndk": props.get("ro.vndk.version"),
    "egl": props.get("ro.hardware.egl"),
    "gralloc": props.get("ro.hardware.gralloc"),
    "kernel": (out / "version.txt").read_text().strip(),
    "partition_sizes": sizes,
    "hal_services": (out / "hal-services.txt").read_text(errors="replace").splitlines()
        if (out / "hal-services.txt").exists() else [],
    "bt_vendor_libs": count("libs.txt", "bluetooth") + count("libs.txt", "libbt"),
    "ims_libs": count("libs.txt", "ims"),
    "radio_libs": count("libs.txt", "radio"),
    "mali_gralloc_libs": count("libs.txt", "mali") + count("libs.txt", "gralloc"),
    "composer_libs": count("libs.txt", "composer"),
    "compressed": {
        n: (Path(sys.argv[1]) / n).stat().st_size
        for n in ("vendor.tar", "hal.tar") if (Path(sys.argv[1]) / n).exists()
    },
}
(out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps({k: v for k, v in summary.items() if k != "hal_services"}, indent=2))
PY

say "done -> $OUT"
