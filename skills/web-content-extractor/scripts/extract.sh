#!/usr/bin/env sh
# Extract public page Markdown: Defuddle, then Jina Reader.
set -eu

TIMEOUT=20
URL=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --timeout)
      TIMEOUT="${2:?missing timeout value}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: extract.sh [--timeout SECONDS] <url>" >&2
      exit 0
      ;;
    *)
      URL="$1"
      shift
      ;;
  esac
done

if [ -z "$URL" ]; then
  echo "Usage: extract.sh [--timeout SECONDS] <url>" >&2
  exit 2
fi

case "$URL" in
  http://*|https://*) ;;
  *) URL="https://$URL" ;;
esac

case "$URL" in
  *://*:*@*)
    echo "[web-content-extractor] error: invalid_url" >&2
    exit 2
    ;;
esac

TMP_FILE="$(mktemp "${TMPDIR:-/tmp}/web_extract.XXXXXX")"
trap 'rm -f "$TMP_FILE"' EXIT

is_valid_content() {
  [ -s "$1" ] || return 1
  size="$(wc -c < "$1" | tr -d ' ')"
  [ "$size" -ge 80 ]
}

if curl -fsSL --connect-timeout 8 --max-time "$TIMEOUT" "https://defuddle.md/${URL}" -o "$TMP_FILE" 2>/dev/null && is_valid_content "$TMP_FILE"; then
  echo "[web-content-extractor] source=defuddle" >&2
  cat "$TMP_FILE"
  exit 0
fi

if curl -fsSL --connect-timeout 8 --max-time "$TIMEOUT" "https://r.jina.ai/${URL}" -o "$TMP_FILE" 2>/dev/null && is_valid_content "$TMP_FILE"; then
  echo "[web-content-extractor] source=jina" >&2
  cat "$TMP_FILE"
  exit 0
fi

echo "[web-content-extractor] error: both Defuddle and Jina Reader failed or returned empty content." >&2
exit 1
