#!/usr/bin/env bash
# engine self test: build a throwaway image, generate a manifest, apply it,
# verify every byte and confirm the filesystem guard refuses raw writes.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

make -C "$ROOT/patcher" >/dev/null

python3 - "$WORK" <<'PY'
import json, sys
from pathlib import Path

work = Path(sys.argv[1])
img = bytearray(b"\x00" * 4096)
img[100:104] = b"AB\x00\x11"
img[200:212] = b"ro.product.d"
(work / "blob.img").write_bytes(img)
spec = {
    "patches": [
        {"id": "scan.replace", "description": "scanned marker",
         "scan": "4142 0011", "delta": 0, "expect": "41420011",
         "payload": "deadbeef", "flags": ["raw_ok", "required", "unique"]},
        {"id": "scan.absent", "description": "absent marker",
         "scan": "7f7f7f7f7f", "payload": "00"},
        {"id": "fixed.offset", "description": "fixed offset",
         "offset": 200, "expect": "726f2e70726f647563742e64",
         "payload": "726f2e70726f647563742e78", "flags": ["raw_ok"]},
    ]
}
(work / "spec.json").write_text(json.dumps(spec))

# fake ext4 superblock magic at 1024 + 0x38
fs = bytearray(b"\x00" * 8192)
fs[1080:1082] = b"\x53\xef"
(work / "fs.img").write_bytes(fs)
PY

python3 "$ROOT/tools/gen_manifest.py" --spec "$WORK/spec.json" \
    --out "$ROOT/patcher/f22_manifest_generated.h" >/dev/null
make -C "$ROOT/patcher" clean all >/dev/null

cp "$WORK/blob.img" "$WORK/applied.img"
"$ROOT/patcher/patcher" --image "$WORK/applied.img" --quiet --report "$WORK/r.json"

python3 - "$WORK/applied.img" <<'PY'
import sys
from pathlib import Path
img = Path(sys.argv[1]).read_bytes()
assert img[100:104] == bytes.fromhex("deadbeef"), "scan patch did not land"
assert img[200:212] == b"ro.product.x", "fixed patch did not land"
print("selftest: bytes ok")
PY

# raw patch into a filesystem image must be skipped unless the flag allows it
python3 - "$WORK" <<'PY'
import json, sys
from pathlib import Path
work = Path(sys.argv[1])
spec = {"patches": [{"id": "fs.guard", "description": "raw write into ext4",
        "offset": 0, "expect": "0000", "payload": "1111",
        "flags": ["required"]}]}
(work / "guard.json").write_text(json.dumps(spec))
PY
python3 "$ROOT/tools/gen_manifest.py" --spec "$WORK/guard.json" \
    --out "$ROOT/patcher/f22_manifest_generated.h" >/dev/null
make -C "$ROOT/patcher" clean all >/dev/null
"$ROOT/patcher/patcher" --image "$WORK/fs.img" --quiet | grep -q "skipped=1" \
    || { echo "selftest: filesystem guard failed" >&2; exit 1; }
python3 - "$WORK/fs.img" <<'PY'
import sys
from pathlib import Path
img = Path(sys.argv[1]).read_bytes()
assert img[0:2] == b"\x00\x00", "filesystem image was modified"
PY
echo "selftest: fs guard ok"

# a changed expect byte must fail closed
python3 - "$WORK" <<'PY'
import json, sys
from pathlib import Path
work = Path(sys.argv[1])
spec = {"patches": [{"id": "bad.expect", "description": "wrong expect",
        "offset": 0, "expect": "ff", "payload": "00",
        "flags": ["raw_ok", "required"]}]}
(work / "bad.json").write_text(json.dumps(spec))
PY
python3 "$ROOT/tools/gen_manifest.py" --spec "$WORK/bad.json" \
    --out "$ROOT/patcher/f22_manifest_generated.h" >/dev/null
make -C "$ROOT/patcher" clean all >/dev/null
if "$ROOT/patcher/patcher" --image "$WORK/blob.img" --quiet >/dev/null; then
    echo "selftest: expect mismatch did not fail" >&2
    exit 1
fi
echo "selftest: expect guard ok"

# restore the empty manifest state
rm -f "$ROOT/patcher/f22_manifest_generated.h"
make -C "$ROOT/patcher" clean all >/dev/null
echo "selftest: pass"
