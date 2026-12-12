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

STAGE="$WORK/stage"
mkdir -p "$STAGE"

REMOTE_ZIP=""
NAME="$(basename "${SRC%%\?*}")"

if [[ "$SRC" =~ ^https?:// && -n "${DONOR_ZIP_MEMBERS:-}" ]]; then
    # Vendor firmware packs run 5-10 GB because they carry every regional
    # add-on partition. A transplant needs a handful of members, so pull
    # those by byte range instead of downloading the archive.
    need curl
    REMOTE_ZIP=1
    say "remote zip $NAME"
    say "members    $DONOR_ZIP_MEMBERS"
    # shellcheck disable=SC2086
    python3 "$(dirname "$0")/f22_remotezip.py" "$SRC" $DONOR_ZIP_MEMBERS \
        -o "$STAGE" -j "${DONOR_ZIP_JOBS:-6}"
elif [[ "$SRC" =~ ^https?:// ]]; then
    need curl
    FILE="$WORK/download"
    say "fetch $SRC"
    curl -fL --retry 3 --retry-delay 5 -o "$FILE" "$SRC"
else
    FILE="$SRC"
    [[ -f "$FILE" ]] || { say "not a file: $SRC"; exit 1; }
fi

if [[ -z "$REMOTE_ZIP" ]]; then
    say "input $NAME ($(stat -c%s "$FILE" 2>/dev/null || stat -f%z "$FILE") bytes)"

    if have sha256sum; then
        say "sha256 $(sha256sum "$FILE" | cut -d' ' -f1)"
    else
        say "sha256 $(shasum -a 256 "$FILE" | cut -d' ' -f1)"
    fi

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
fi

# firmware packs carry region-stamped add-on names (my_manifest.00011011.img);
# normalise them to the plain partition name the rest of the pipeline expects
find "$STAGE" -type f -name 'my_manifest.*.img' | while IFS= read -r f; do
    base="$(basename "$f")"
    case "$base" in
        my_manifest.img) continue ;;
    esac
    cp -f "$f" "$(dirname "$f")/my_manifest.img"
    say "alias  $base -> my_manifest.img"
done

# an OTA zip carries payload.bin instead of images; dump the partitions
PAYLOAD="$(find "$STAGE" -maxdepth 3 -type f -name 'payload.bin' | head -1 || true)"
if [[ -n "$PAYLOAD" ]]; then
    need curl
    need tar
    say "payload $(basename "$PAYLOAD")"
    # pinned release, no GitHub API call: an unauthenticated API lookup from a
    # shared runner IP is rate limited and returns 403
    PD_VER="${PAYLOAD_DUMPER_VERSION:-2.1.0}"
    PD_SHA="${PAYLOAD_DUMPER_SHA256:-bbbb53a71955c69272afdef7bc7e83a1bb1770f453d0c21dcaf61a3ba0463c11}"
    PD_URL="${PAYLOAD_DUMPER_URL:-https://github.com/ssut/payload-dumper-go/releases/download/${PD_VER}/payload-dumper-go_${PD_VER}_linux_amd64.tar.gz}"
    mkdir -p "$WORK/pd"
    say "fetch  payload-dumper-go $PD_VER"
    curl -fL --retry 5 --retry-delay 5 -o "$WORK/pd.tar.gz" "$PD_URL"
    if have sha256sum; then
        got="$(sha256sum "$WORK/pd.tar.gz" | cut -d' ' -f1)"
        [[ "$got" = "$PD_SHA" ]] || { say "payload-dumper-go sha256 mismatch: $got"; exit 1; }
        say "sha256 ok"
    fi
    tar -xzf "$WORK/pd.tar.gz" -C "$WORK/pd"
    PD="$(find "$WORK/pd" -type f -name 'payload-dumper-go' -perm -111 | head -1)"
    [[ -n "$PD" ]] || { say "payload-dumper-go binary missing"; exit 1; }
    PARTS="${DONOR_PAYLOAD_PARTS:-system,system_ext,product,my_manifest}"
    say "dump   $PARTS"
    mkdir -p "$STAGE/payload"
    "$PD" -o "$STAGE/payload" -p "$PARTS" -no-fec "$PAYLOAD"
    # free the container and the payload before the images grow
    rm -f "$PAYLOAD" "$STAGE/$NAME"
    rm -rf "$WORK/pd" "$WORK/pd.tar.gz"
fi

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
for part in system system_ext product vendor odm my_manifest; do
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
