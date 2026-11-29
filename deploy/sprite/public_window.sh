#!/usr/bin/env bash
# H1 (#189) client-IP probe: the ONLY way to open the throwaway Sprite's URL to the public, and only briefly.
#
#   deploy/sprite/public_window.sh <org> <sprite: srdtest-dryrun*> <your-public-ip>
#
# 1. Refuses any Sprite outside the srdtest-dryrun prefix (never the live one).
# 2. Installs the bounded echo server as the `ipprobe` service (it answers at most 2 requests, then exits, and quits at
#    60 s anyway), then checks ipprobe is the ONLY service: no other HTTP service can be exposed.
# 3. Sets the URL public and runs the 2 GETs under a 60 s deadline.
# 4. A trap on EXIT/INT/TERM ALWAYS sets url-auth back to `sprite` and deletes ipprobe, then FAILS (exit 1)
#    unless url-auth reads back `sprite` AND an unauthenticated GET gets 401 or 403.
#
# Commands are overridable for tests: SPRITE_BIN, CURL_BIN, PROBE_CLIENT.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPRITE_BIN="${SPRITE_BIN:-sprite}"
CURL_BIN="${CURL_BIN:-curl}"
PROBE_CLIENT="${PROBE_CLIENT:-python3 $HERE/ip_probe_server.py --client}"
DEADLINE=60

if [ "$#" -ne 3 ]; then
  echo "usage: $0 <org> <sprite> <your-public-ip>" >&2
  exit 2
fi
ORG="$1"; SPRITE="$2"; MYIP="$3"
case "$SPRITE" in
  srdtest-dryrun*) ;;
  *) echo "refusing: $SPRITE is not a srdtest-dryrun throwaway" >&2; exit 2 ;;
esac

sp() { "$SPRITE_BIN" "$@" -o "$ORG" -s "$SPRITE"; }

info_field() {  # url | auth, parsed from `sprite info`; empty if not found (callers fail closed)
  sp info 2>/dev/null | python3 -c '
import re, sys
text = sys.stdin.read()
if sys.argv[1] == "url":
    m = re.search(r"https://[A-Za-z0-9.-]+\.sprites\.app/?", text)
else:
    m = re.search(r"(?im)^\s*url[ _-]*auth\w*\s*[:=]\s*(\S+)", text) or re.search(r"(?im)auth\w*\s*[:=]\s*(\S+)", text)
print((m.group(1) if m.groups() else m.group(0)).strip().rstrip("/") if m else "")
' "$1"
}

URL="$(info_field url)"
if [ -z "$URL" ]; then
  echo "refusing: couldn't read the Sprite URL from 'sprite info'" >&2
  exit 1
fi

# Restore steps run through this guard (#189 r3 MF1): it ignores INT/TERM, puts the command in its own session so a
# terminal Ctrl-C can't reach it (GNU timeout would forward a second SIGINT and kill the restore), and enforces a
# timeout. Usage: guarded <seconds> <cmd...>
GUARD='import signal, subprocess, sys
signal.signal(signal.SIGINT, signal.SIG_IGN); signal.signal(signal.SIGTERM, signal.SIG_IGN)
try:
    sys.exit(subprocess.run(sys.argv[2:], timeout=float(sys.argv[1]), start_new_session=True).returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)'
guarded() { python3 -c "$GUARD" "$@"; }

OPENED=0
cleanup() {
  local rc=$?
  set +e
  trap - EXIT
  trap '' INT TERM  # a second Ctrl-C while restoring must not leave the URL public
  guarded 30 "$SPRITE_BIN" config update --url-auth sprite -o "$ORG" -s "$SPRITE" >/dev/null 2>&1
  guarded 30 "$SPRITE_BIN" exec --no-stdin -o "$ORG" -s "$SPRITE" -- sprite-env services delete ipprobe >/dev/null 2>&1
  local auth code
  auth="$(guarded 30 "$SPRITE_BIN" info -o "$ORG" -s "$SPRITE" 2>/dev/null | python3 -c '
import re, sys
m = re.search(r"(?im)^\s*url[ _-]*auth\w*\s*[:=]\s*(\S+)", sys.stdin.read())
print(m.group(1).strip() if m else "")')"
  code="$(guarded 30 "$CURL_BIN" -s -o /dev/null -w '%{http_code}' --max-time 20 "$URL/")"
  echo "teardown: url-auth=${auth:-?} unauthenticated GET=${code:-?}" >&2
  if [ "$auth" != "sprite" ] || { [ "$code" != "401" ] && [ "$code" != "403" ]; }; then
    echo "TEARDOWN FAILED: the Sprite URL may still be public. Run: $SPRITE_BIN config update -o $ORG -s $SPRITE --url-auth sprite" >&2
    exit 1
  fi
  [ "$OPENED" = 1 ] && echo "window closed; URL is private again" >&2
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# The bounded echo server as the only service (re-created fresh).
sp exec --no-stdin -- sprite-env services delete ipprobe >/dev/null 2>&1 || true
sp exec --no-stdin --file "$HERE/ip_probe_server.py:/tmp/ip_probe_server.py" -- \
  sprite-env services create ipprobe --cmd python3 \
  --args "/tmp/ip_probe_server.py,--serve,--max-requests,2,--deadline,$DEADLINE" --http-port 8080 --no-stream
services="$(sp exec --no-stdin -- sprite-env services list)"
others="$(printf '%s\n' "$services" | python3 -c '
import sys
names = set()
for line in sys.stdin:
    cols = line.split()
    if not cols or cols[0].upper() in ("NAME", "SERVICE", "SERVICES:") or set(cols[0]) <= set("-=|"):
        continue
    names.add(cols[0].strip(",:"))
print(" ".join(sorted(names - {"ipprobe"})) if "ipprobe" in names else "MISSING-ipprobe")
')"
if [ -n "$others" ]; then
  echo "refusing to open the URL: ipprobe must be the only service (found: $others)" >&2
  exit 1
fi

OPENED=1
sp config update --url-auth public >/dev/null
timeout "$DEADLINE" $PROBE_CLIENT "$URL" "$MYIP"
