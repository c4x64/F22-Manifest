#!/bin/bash
# Fetch a GitHub Actions artifact in ranged chunks.
# usage: fetch_artifact.sh <run-id> <artifact-id> <outdir>
set -uo pipefail
RUN="${1:?run id}"
ART="${2:?artifact id}"
OUT="${3:?output dir}"
REPO="${REPO:-c4x64/F22-Manifest}"
CHUNK=33554432
PARALLEL=6

mkdir -p "$OUT"
URL=$(gh api "repos/$REPO/actions/artifacts/$ART" --jq .archive_download_url)
TOTAL=$(gh api "repos/$REPO/actions/artifacts/$ART" --jq .size_in_bytes)
TOK=$(gh auth token)
N=$(( (TOTAL + CHUNK - 1) / CHUNK ))
echo "artifact=$ART size=$TOTAL chunks=$N"

fetch_one() {
  local i="$1"
  local off=$(( i * CHUNK ))
  local end=$(( off + CHUNK - 1 ))
  [ "$end" -ge "$TOTAL" ] && end=$(( TOTAL - 1 ))
  local want=$(( end - off + 1 ))
  local f="$OUT/chunk.$(printf '%05d' "$i")"
  local attempt
  [ -f "$f" ] && [ "$(stat -f%z "$f")" -eq "$want" ] && return 0
  for attempt in 1 2 3 4 5 6 7 8; do
    rm -f "$f"
    curl -fsSL --connect-timeout 30 --max-time 900 \
      -H "Authorization: Bearer $TOK" -r "$off-$end" -o "$f" "$URL"
    [ "$(stat -f%z "$f" 2>/dev/null || echo 0)" -eq "$want" ] && return 0
    sleep $(( attempt * 2 ))
  done
  echo "FAILED chunk $i"
  return 1
}
export -f fetch_one
export URL TOK TOTAL CHUNK OUT

seq 0 $(( N - 1 )) | xargs -P "$PARALLEL" -I{} bash -c 'fetch_one "$@"' _ {}

for i in $(seq 0 $(( N - 1 ))); do
  f="$OUT/chunk.$(printf '%05d' "$i")"
  [ -f "$f" ] || { echo "missing $(basename "$f")"; exit 1; }
done

ZIP="$OUT/artifact.zip"
cat "$OUT"/chunk.* > "$ZIP"
got=$(stat -f%z "$ZIP")
[ "$got" -eq "$TOTAL" ] || { echo "size $got != $TOTAL"; exit 1; }
echo "assembled $ZIP"
unzip -t "$ZIP" | tail -2
