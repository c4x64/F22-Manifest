#!/usr/bin/env bash
# Flash transplant partition images from a TWRP session over adb.
#
# usage: f22_flash.sh <system.img> <product.img>
#
# The F22 exposes system and product as logical (dm) partitions with no
# by-name links, so they are located by capacity: system is 4884439040 bytes
# and product is 1397653504. A size that matches more than one dm device, or
# none, aborts before anything is written. Every write is verified by reading
# the blocks back and hashing them, because `dd` returning success means the
# kernel accepted the write, not that the bytes landed.
set -euo pipefail

SYSTEM_IMG="${1:?usage: f22_flash.sh <system.img> <product.img>}"
PRODUCT_IMG="${2:?usage: f22_flash.sh <system.img> <product.img>}"
STAGE=/sdcard/f22flash

SYSTEM_BYTES=${SYSTEM_BYTES:-4884439040}
PRODUCT_BYTES=${PRODUCT_BYTES:-1397653504}

say() { printf '[flash] %s\n' "$*"; }
die() { printf '[flash] %s\n' "$*" >&2; exit 1; }

for f in "$SYSTEM_IMG" "$PRODUCT_IMG"; do
    [ -f "$f" ] || die "not a file: $f"
done

adb wait-for-device
state="$(adb shell getprop ro.bootmode 2>/dev/null | tr -d '\r')"
twrp="$(adb shell getprop ro.twrp.version 2>/dev/null | tr -d '\r')"
say "bootmode=${state:-?} twrp=${twrp:-?}"
[ -n "$twrp" ] || die "device is not in TWRP"

sha_host() { shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1 || sha256sum "$1" | cut -d' ' -f1; }

say "staging on device"
adb shell "mkdir -p $STAGE"

for img in "$SYSTEM_IMG" "$PRODUCT_IMG"; do
    base="$(basename "$img")"
    want="$(sha_host "$img")"
    say "push $base ($(stat -f%z "$img" 2>/dev/null || stat -c%s "$img") bytes)"
    adb push "$img" "$STAGE/$base"
    got="$(adb shell "sha256sum $STAGE/$base" | awk '{print $1}' | tr -d '\r')"
    [ "$want" = "$got" ] || die "$base hash mismatch after push: $want != $got"
    say "  hash ok $want"
done

resolve_dm() {
    local want="$1" label="$2"
    local hits=""
    for dev in $(adb shell 'ls /dev/block/dm-* 2>/dev/null' | tr -d '\r'); do
        local size
        size="$(adb shell "blockdev --getsize64 $dev" 2>/dev/null | tr -d '\r')"
        [ "$size" = "$want" ] && hits="$hits $dev"
    done
    set -- $hits
    [ "$#" -eq 1 ] || die "$label: expected one dm device of $want bytes, found $#:$hits"
    printf '%s\n' "$1"
}

SYS_DM="$(resolve_dm "$SYSTEM_BYTES" system)"
PROD_DM="$(resolve_dm "$PRODUCT_BYTES" product)"
say "system -> $SYS_DM"
say "product -> $PROD_DM"

write_and_verify() {
    local img="$1" dev="$2" label="$3" bytes="$4"
    local base want got
    base="$(basename "$img")"
    want="$(sha_host "$img")"
    say "write $base -> $dev"
    adb shell "dd if=$STAGE/$base of=$dev bs=4M conv=fsync 2>/dev/null && sync"
    say "  verifying readback"
    got="$(adb shell "dd if=$dev bs=4M 2>/dev/null | head -c $bytes | sha256sum" | awk '{print $1}' | tr -d '\r')"
    [ "$want" = "$got" ] || die "$label readback mismatch: $want != $got"
    say "  readback ok $got"
}

write_and_verify "$SYSTEM_IMG" "$SYS_DM" system "$SYSTEM_BYTES"
write_and_verify "$PRODUCT_IMG" "$PROD_DM" product "$PRODUCT_BYTES"

adb shell "sync"
say "done. reboot to system from TWRP, then capture logs with tools/f22_bootdiag.sh"
