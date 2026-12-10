#!/usr/bin/env bash
# upload a file to Gofile and print the download page
#
# usage: gofile.sh <file>
# env:   GOFILE_TOKEN  optional account token; empty means guest upload
set -euo pipefail

FILE="${1:?usage: gofile.sh <file>}"
[[ -f "$FILE" ]] || { echo "gofile: no such file: $FILE" >&2; exit 1; }

SERVER="$(curl -fsS https://api.gofile.io/servers |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["servers"][0]["name"])')"
echo "gofile: server $SERVER" >&2

RESP="$(mktemp)"
trap 'rm -f "$RESP"' EXIT

if [[ -n "${GOFILE_TOKEN:-}" ]]; then
    curl -fsS -X POST \
        -H "Authorization: Bearer ${GOFILE_TOKEN}" \
        -F "file=@${FILE}" \
        "https://${SERVER}.gofile.io/contents/uploadfile" -o "$RESP"
else
    curl -fsS -X POST \
        -F "file=@${FILE}" \
        "https://${SERVER}.gofile.io/contents/uploadfile" -o "$RESP"
fi

python3 - "$RESP" <<'PY'
import json, sys
raw = open(sys.argv[1]).read()
try:
    data = json.loads(raw)
except json.JSONDecodeError:
    print("gofile: unparseable response", file=sys.stderr)
    print(raw[:500], file=sys.stderr)
    raise SystemExit(1)
if data.get("status") != "ok":
    print("gofile: upload rejected", file=sys.stderr)
    print(raw[:500], file=sys.stderr)
    raise SystemExit(1)
page = data.get("data", {}).get("downloadPage", "")
if not page:
    print("gofile: no downloadPage in response", file=sys.stderr)
    raise SystemExit(1)
print(page)
PY
