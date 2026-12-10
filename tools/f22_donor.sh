#!/usr/bin/env bash
# unpack a donor package or a Samsung firmware into plain partition images
#
# usage: f22_donor.sh <url|path> <outdir>
#
# accepts: raw .img, erofs/ext4 image, sparse image, lz4, zip, tar/tar.md5,
#          super.img (unpacked with lpunpack)
# output:  <outdir>/*.img plus <outdir>/parts.json
set -euo pipefail

SRC="${1:?usage: f22_donor.sh <url|path> <outdir>}"
OUT="${2:?usage: f22_donor.sh <url|path> <outdir>}"

mkdir -p "$OUT"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

say() { printf '[donor] %s\n' "$*"; }

have() { command -v "$1" >/dev/null 2>&1; }

need() {
    if ! have "$1"; then
        say "missing tool: $1"
        exit 1
    fi
}

if [[ "$SRC" =~ ^https?:// ]]; then
    need curl
    FILE="$WORK/download"
    say "fetch $SRC"
    curl -fL --retry 3 --retry-delay 5 -o "$FILE" "$SRC"
    NAME="$(basename "${SRC%%\?*}")"
else
    FILE="$SRC"
    NAME="$(basename "$SRC")"
    [[ -f "$FILE" ]] || { say "not a file: $SRC"; exit 1; }
fi

say "input $NAME ($(stat -c%s "$FILE" 2>/dev/null || stat -f%z "$FILE") bytes)"

if have sha256sum; then
    say "sha256 $(sha256sum "$FILE" | cut -d' ' -f1)"
else
    say "sha256 $(shasum -a 256 "$FILE" | cut -d' ' -f1)"
fi

STAGE="$WORK/stage"
mkdir -p "$STAGE"
cp -f "$FILE" "$STAGE/$NAME"

extract_container() {
    local f="$1"
    case "$f" in
        *.zip)
            need unzip
            unzip -q -o "$f" -d "$STAGE"
            ;;
        *.tar|*.tar.md5|*.tgz|*.tar.gz)
            tar -xf "$f" -C "$STAGE"
            ;;
    esac
}
extract_container "$STAGE/$NAME"

# decompress lz4 chains: super.img.lz4, system.img.lz4 ...
while IFS= read -r -d '' f; do
    need lz4
    say "lz4  $(basename "$f")"
    lz4 -d -f "$f" "${f%.lz4}"
    rm -f "$f"
done < <(find "$STAGE" -type f -name '*.lz4' -print0)

# sparse -> raw
while IFS= read -r -d '' f; do
    magic="$(od -An -tx1 -N4 "$f" | tr -d ' \n')"
    if [[ "$magic" == "3aff26ed" ]]; then
        need simg2img
        say "sparse $(basename "$f")"
        simg2img "$f" "${f%.img}.raw.img"
        mv -f "${f%.img}.raw.img" "$f"
    fi
done < <(find "$STAGE" -type f -name '*.img' -print0)

# a super image becomes its logical partitions
SUPER="$(find "$STAGE" -maxdepth 3 -type f -name 'super*.img' | head -1 || true)"
if [[ -n "$SUPER" ]]; then
    need lpunpack
    say "super  $(basename "$SUPER")"
    mkdir -p "$STAGE/lp"
    lpunpack "$SUPER" "$STAGE/lp"
    rm -f "$SUPER"
fi

# collect the partition images we know how to use
for part in system system_ext product vendor odm; do
    found="$(find "$STAGE" -type f -name "${part}.img" | head -1 || true)"
    if [[ -n "$found" ]]; then
        cp -f "$found" "$OUT/${part}.img"
        say "part   $part.img"
    fi
done

python3 - "$OUT" <<'PY'
import hashlib, json, sys
from pathlib import Path

out = Path(sys.argv[1])
parts = {}
for img in sorted(out.glob("*.img")):
    h = hashlib.sha256()
    with img.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            h.update(chunk)
    parts[img.name] = {"size": img.stat().st_size, "sha256": h.hexdigest()}
(out / "parts.json").write_text(json.dumps(parts, indent=2) + "\n")
print(json.dumps(parts, indent=2))
PY

if [[ -z "$(find "$OUT" -maxdepth 1 -name '*.img' -print -quit)" ]]; then
    say "no partition images produced, check the input layout"
    exit 1
fi

say "done: $OUT"
