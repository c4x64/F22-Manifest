#!/bin/bash
# Pull boot diagnostics from a device that is up, or from the previous
# boot via pstore when the current kernel never reached adbd.
# usage: f22_bootdiag.sh <outdir>
set -uo pipefail
OUT="${1:-/tmp/f22diag.$(date +%H%M%S)}"
mkdir -p "$OUT"

if adb get-state 2>/dev/null | grep -q device; then
  adb shell 'getprop' > "$OUT/getprop.txt" 2>/dev/null
  adb shell 'getprop sys.boot_completed; getprop init.svc.zygote; getprop init.svc.surfaceflinger; getprop init.svc.servicemanager; getprop ro.boot.veritymode' > "$OUT/boot-state.txt" 2>/dev/null
  adb shell 'dmesg' > "$OUT/dmesg.txt" 2>/dev/null
  adb shell 'logcat -d -b all -v threadtime' > "$OUT/logcat.txt" 2>/dev/null
  adb shell 'dmesg | grep -iE "avb|verity|selinux|init:|avc:|denied|fatal|panic|watchdog"' > "$OUT/kernel-critical.txt" 2>/dev/null
  adb shell 'logcat -d -b all | grep -iE "avc: *denied|fatal|AndroidRuntime|avb|verity|vintf|Failed to (start|open)|cannot" | tail -400' > "$OUT/logcat-critical.txt" 2>/dev/null
  adb shell 'mount' > "$OUT/mount.txt" 2>/dev/null
  adb shell 'ls -la /; ls -la /system | head -30; ls -la /product | head -20' > "$OUT/layout.txt" 2>/dev/null
  echo "pulled from live device -> $OUT"
else
  echo "no live adb; switching to pstore read (boot TWRP first)"
  exit 2
fi
