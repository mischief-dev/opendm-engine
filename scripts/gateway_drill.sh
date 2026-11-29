#!/usr/bin/env bash
# Kill-switch drill for the hosted playtest on a Sprite (#188, hosting H5, CTO plan rev 2).
#
# The four kill layers, mildest first. Each one is verified, not just run:
#   1. App:       `srd-gateway kill on`. Every route (including /healthz) answers 503, every srd-web child is
#                 stopped, and the audit log records it. `kill off` resumes within about 2 s without a restart (#192).
#   2. URL:       `sprite config update --url-auth sprite`. The URL is org-only again, so anonymous requests
#                 stop getting through.
#   3. Connector: a FULL PUT of the reviewed deny policy (docs/hosting/connector-policy-kill.json), selector-only:
#                 allow_all false and a name prefix and labels that can't match the live Sprite; not {}. It's read
#                 back and diffed. Endpoint lists are used only if the H1 probe proves the connector type enforces them.
#                 The model gateway then answers 403 from inside the Sprite, even for root. Restore is a FULL PUT
#                 of the reviewed live file (connector-policy-live.json), also read back and diffed.
#   4. Destroy:   `sprite destroy`. This is the last resort, is irreversible, and deletes every trace, checkpoint
#                 and the URL. This script never runs it; it prints the command for an operator to run by hand.
# Stopping the service is NOT a kill, because any request to the URL wakes it again.
#
# Modes:
#   scripts/gateway_drill.sh local
#       Layer 1 against a throwaway gateway on 127.0.0.1 with a real srd-web child. It needs no key and makes
#       no model calls. tests/test_gateway_drill.py runs it.
#   scripts/gateway_drill.sh sprite --sprite NAME --org ORG --connection CONN_ID --gateway-url URL [--live ...]
#       Layers 1-3 against a Sprite. The default is a dry run: it prints every command and API call it would
#       make, and makes none. `--live --i-understand-this-takes-the-playtest-down` runs it for real: Infra Ops,
#       on a schedule, CTO and Patrick told first, and first on the throwaway Sprite with its dummy connector
#       (docs/hosting.md). Only srd-playtest-live or srdtest-dryrun in admin-mischief-dev are accepted. Layer 3
#       needs $SPRITES_TOKEN (an org token); it reaches curl only through a 0600 --config file, never argv. The
#       policies are always the reviewed docs/hosting/connector-policy-{kill,live}.json (#194). Options:
#       --put-path generic|custom_api (the PUT form, confirmed on the throwaway), --data-dir (/srv/srd-playtest/data).
#       Live mode ALWAYS restores (an EXIT/INT/TERM trap): a live-policy PUT with a diff and a non-403 probe,
#       then `kill off` with /healthz 200 within 2 s and the kill file gone. Layer 2 stays org-only.
#
# Each check prints `PASS <name>` or `FAIL <name>: <why>`. A dry run prints `DRY <command>`. The run ends with
# `DRILL PASSED` (exit 0) or `DRILL FAILED (...)` (exit 1). Exit 2 means a usage or setup error.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
FAILS=0
CHECKS=0
LAST_STATUS=""

pass() { CHECKS=$((CHECKS + 1)); echo "PASS $1"; }
fail() { CHECKS=$((CHECKS + 1)); FAILS=$((FAILS + 1)); echo "FAIL $1: $2"; }
check() { # check <name> <why-if-false> <command...>
  local name="$1" why="$2"
  shift 2
  if "$@"; then pass "$name"; else fail "$name" "$why"; fi
}
finish() {
  echo "---"
  if [ "$FAILS" -eq 0 ]; then echo "DRILL PASSED ($CHECKS checks)"; exit 0; fi
  echo "DRILL FAILED ($FAILS of $CHECKS checks failed)"
  exit 1
}
usage() { sed -n '2,31p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }

# HTTP status of a request (000 when nothing answers). Args: url [extra curl args...]
http_status() {
  local url="$1"
  shift
  curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$@" "$url" 2>/dev/null || true
}

# Retry `cmd...` every 0.25 s for up to <secs> until its stdout equals <want>. Sets LAST_STATUS.
wait_eq() { # wait_eq <secs> <want> <cmd...>
  local secs="$1" want="$2"
  shift 2
  # Tests cap the retry windows so failure cases don't wait out the real ones. Operators never set this.
  if [[ "${SRD_DRILL_MAX_WAIT:-}" =~ ^[0-9]+$ ]] && [ "$secs" -gt "$SRD_DRILL_MAX_WAIT" ]; then secs="$SRD_DRILL_MAX_WAIT"; fi
  local deadline=$((SECONDS + secs))
  while :; do
    LAST_STATUS="$("$@")"
    [ "$LAST_STATUS" = "$want" ] && return 0
    [ "$SECONDS" -ge "$deadline" ] && return 1
    sleep 0.25
  done
}

# ---------------------------------------------------------------------------------------------------------------
# local: layer 1 against a throwaway gateway on 127.0.0.1
# ---------------------------------------------------------------------------------------------------------------
run_local() {
  command -v curl >/dev/null || { echo "curl is required" >&2; exit 2; }
  local tmp port cfg cookie code invite_url child_pids
  GW_PID=""
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/srd-gw-drill.XXXXXX")"
  chmod 700 "$tmp"
  DRILL_TMP="$tmp"
  # shellcheck disable=SC2317,SC2329  # invoked by the trap
  cleanup() {
    if [ -n "${GW_PID:-}" ]; then kill -TERM "$GW_PID" 2>/dev/null; wait "$GW_PID" 2>/dev/null; fi
    pkill -f -- "$DRILL_TMP/" 2>/dev/null
    rm -rf "$DRILL_TMP"
  }
  trap cleanup EXIT
  port="$("$PY" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
  cfg="$tmp/gateway.json"
  cat >"$cfg" <<EOF
{
  "public_origin": "https://drill.example.invalid",
  "data_dir": "$tmp/data",
  "srd_web_cmd": ["$PY", "$REPO_ROOT/bin/srd-web"],
  "rules_path": "$REPO_ROOT/dist/rules.json",
  "provider": {
    "base_url": "https://provider.example.invalid/v1",
    "model": "drill-model",
    "api_key_env": "SRD_DRILL_PLACEHOLDER_KEY",
    "max_tokens": 64,
    "thinking_level": "none",
    "pricing": {"input_per_mtok": 1.0, "output_per_mtok": 1.0, "cached_input_per_mtok": 0.1}
  },
  "caps": {"per_run_usd": 0.01, "per_tester_day_usd": 0.01, "global_day_usd": 0.01},
  "limits": {"child_start_timeout_s": 30, "child_term_grace_s": 3}
}
EOF
  gw() { "$PY" "$REPO_ROOT/bin/srd-gateway" --config "$cfg" "$@"; }
  start_gateway() {
    SRD_DRILL_PLACEHOLDER_KEY="placeholder-not-a-key" gw serve --port "$port" >>"$tmp/gateway.log" 2>&1 &
    GW_PID=$!
  }
  stop_gateway() { # SIGTERM: a backgrounded job in a non-interactive shell ignores SIGINT
    kill -TERM "$GW_PID" 2>/dev/null
    wait "$GW_PID" 2>/dev/null
    GW_PID=""
    pkill -f -- "$tmp/data" 2>/dev/null
  }
  local base="http://127.0.0.1:$port"
  hz() { http_status "$base/healthz"; }
  page() { http_status "$base/" -H "Cookie: $cookie"; }
  echo "== layer 1 (app kill switch): local gateway on 127.0.0.1:$port"

  start_gateway
  check "gateway up" "/healthz answered ${LAST_STATUS:-nothing}" wait_eq 20 200 hz
  invite_url="$(gw invite drill 2>/dev/null)"
  code="${invite_url##*/i/}"
  cookie="$(curl -s -D - -o /dev/null --max-time 10 "$base/i/$code" | tr -d '\r' |
    sed -n 's/^[Ss]et-[Cc]ookie: \([^=]*=[A-Za-z0-9_-]*\).*/\1/p' | head -n 1)"
  check "invite redeemed" "no session cookie from /i/<code>" test -n "$cookie"
  check "tester page loads (child spawned)" "GET / answered ${LAST_STATUS:-nothing}" wait_eq 30 200 page
  child_pids="$(pgrep -f -- "$tmp/data" | tr '\n' ' ')"
  check "child process running" "no srd-web child found under the data dir" test -n "${child_pids// /}"

  gw kill on >/dev/null
  check "kill on: /healthz 503" "got ${LAST_STATUS:-?}" wait_eq 5 503 hz
  check "kill on: tester route 503" "got $(page)" test "$(page)" = 503
  check "kill on: invite route 503" "got $(http_status "$base/i/whatever")" test "$(http_status "$base/i/whatever")" = 503
  children_gone() {
    local pid
    for pid in $child_pids; do kill -0 "$pid" 2>/dev/null && { echo alive; return; }; done
    echo gone
  }
  check "kill on: children stopped" "child pid(s) still alive: $child_pids" wait_eq 15 gone children_gone
  check "kill on: audit records it" "no kill_on/kill_children in audit.jsonl" \
    sh -c 'grep -q "\"kill_on\"" "$0" && grep -q "\"kill_children\"" "$0"' "$tmp/data/audit.jsonl"
  check "kill on: status reports it" "status does not show \"kill\": true" sh -c 'grep -q "\"kill\": true"' < <(gw status)

  gw kill off >/dev/null
  check "kill off: kill file removed" "the kill file is still there" test ! -e "$tmp/data/KILL"
  check "kill off: running gateway resumes within 2 s, no restart" "/healthz still ${LAST_STATUS:-?}" wait_eq 2 200 hz
  check "kill off: tester back" "GET / answered ${LAST_STATUS:-nothing}" wait_eq 30 200 page
  check "kill off: audit records it" "no kill_off in audit.jsonl" grep -q '"kill_off"' "$tmp/data/audit.jsonl"

  gw kill on >/dev/null
  wait_eq 5 503 hz >/dev/null
  stop_gateway
  start_gateway
  check "kill file survives a restart" "the gateway came back up serving (/healthz ${LAST_STATUS:-?})" wait_eq 20 503 hz
  gw kill off >/dev/null
  check "kill off after restart: back" "/healthz ${LAST_STATUS:-?}" wait_eq 5 200 hz
  stop_gateway
  echo "== layers 2-4 need a Sprite: run 'sprite' mode (dry run by default)"
  finish
}

# ---------------------------------------------------------------------------------------------------------------
# sprite: layers 1-3 against a Sprite (dry run by default); layer 4 is printed only
# ---------------------------------------------------------------------------------------------------------------
# Inside the Sprite: are any srd-web children left? The bracket keeps pgrep from matching this probe's own
# `sh -c` command line. A missing pgrep is an error, never "gone".
CHILDREN_PROBE='if ! command -v pgrep >/dev/null 2>&1; then echo "error: pgrep not found"; elif pgrep -f "[s]rd-web --gateway" >/dev/null; then echo alive; else echo gone; fi'

# The reviewed kill policy (docs/hosting/connector-policy-kill.json, #194), exactly. Live mode refuses any other.
KILL_POLICY_SHAPE='{"allow_all": false, "name_prefix": "srd-killed-nomatch", "sprite_labels": ["srd-killed=nomatch"], "blocked_endpoints": ["/*"]}'

run_sprite() {
  local name="" org="" conn="" gateway_url="" live=0 confirmed=0 gw_cmd="srdgw" inner_port=8080
  local put_path="generic" data_dir="/srv/srd-playtest/data"
  local kill_policy="$REPO_ROOT/docs/hosting/connector-policy-kill.json" live_policy="$REPO_ROOT/docs/hosting/connector-policy-live.json"
  while [ $# -gt 0 ]; do
    case "$1" in
      --sprite) name="${2:-}"; shift 2 ;;
      --org) org="${2:-}"; shift 2 ;;
      --connection) conn="${2:-}"; shift 2 ;;
      --gateway-url) gateway_url="${2:-}"; shift 2 ;;
      --gw-cmd) gw_cmd="${2:-}"; shift 2 ;;
      --port) inner_port="${2:-}"; shift 2 ;;
      --put-path) put_path="${2:-}"; shift 2 ;;
      --data-dir) data_dir="${2:-}"; shift 2 ;;
      --live) live=1; shift ;;
      --i-understand-this-takes-the-playtest-down) confirmed=1; shift ;;
      *) echo "unknown argument: $1" >&2; usage ;;
    esac
  done
  # Guards (both modes): only the two playtest Sprites, only the playtest org, and a gateway URL for this connector.
  case "$name" in srd-playtest-live | srdtest-dryrun) ;; *) echo "--sprite must be srd-playtest-live or srdtest-dryrun" >&2; exit 2 ;; esac
  [ "$org" = admin-mischief-dev ] || { echo "--org must be admin-mischief-dev" >&2; exit 2; }
  # Connector ids look like conn_<id> (Sprites docs). Requiring the prefix keeps the id from colliding with a
  # provider slug or path word (custom_api, google, gateway, v1) in the anchored URL check below.
  [[ "$conn" =~ ^conn_[A-Za-z0-9_-]{1,76}$ ]] || { echo "--connection must be the connector id (conn_...)" >&2; exit 2; }
  [[ "$gateway_url" =~ ^https://api\.sprites\.dev/v1/gateway/[A-Za-z0-9_./-]+$ ]] ||
    { echo "--gateway-url must be the connector's https://api.sprites.dev/v1/gateway/... chat-completions URL" >&2; exit 2; }
  # Anchored: the connection id must be the first gateway path segment, or the second after one provider slug
  # (the documented form is /v1/gateway/<provider>/<connection_id>/...). A substring match would accept
  # --connection v1 or gateway for a URL naming another connector.
  [[ "$gateway_url" =~ ^https://api\.sprites\.dev/v1/gateway/([a-z0-9_-]+/)?${conn}(/|$) ]] ||
    { echo "--gateway-url must be for --connection $conn" >&2; exit 2; }
  [[ "$gw_cmd" =~ ^[A-Za-z0-9_./-]+$ ]] || { echo "--gw-cmd must be a plain command" >&2; exit 2; }
  [[ "$inner_port" =~ ^[0-9]{1,5}$ ]] || { echo "--port must be a number" >&2; exit 2; }
  [[ "$put_path" == generic || "$put_path" == custom_api ]] || { echo "--put-path must be generic or custom_api" >&2; exit 2; }
  [[ "$data_dir" =~ ^/[A-Za-z0-9_./-]+$ ]] || { echo "--data-dir must be an absolute path" >&2; exit 2; }
  # The reviewed policy files come from #194; they're never vendored or generated here.
  local f
  for f in "$kill_policy" "$live_policy"; do
    [ -f "$f" ] || { echo "missing reviewed policy file: $f (docs/hosting/, #194)" >&2; exit 2; }
  done
  "$PY" - "$kill_policy" "$live_policy" "$KILL_POLICY_SHAPE" <<'PY' >&2 || exit 2
import json, sys
try:
    k = json.load(open(sys.argv[1]))["access_policy"]
    live = json.load(open(sys.argv[2]))["access_policy"]
except Exception as exc:
    print(f"policy files must be {{\"access_policy\": {{...}}}}: {exc}")
    sys.exit(1)
if k != json.loads(sys.argv[3]):
    print("the kill policy must be exactly the reviewed connector-policy-kill.json (#194): " + sys.argv[3])
    sys.exit(1)
kp, lp = str(k.get("name_prefix")), str(live.get("name_prefix") or "")
if not lp or lp.startswith(kp) or kp.startswith(lp) or set(k.get("sprite_labels") or []) & set(live.get("sprite_labels") or []):
    print("the kill policy can't match the live Sprite: its prefix and labels must not overlap the live ones")
    sys.exit(1)
PY
  local api="https://api.sprites.dev/v1/oauth/connections/$conn"
  [ "$put_path" = custom_api ] && api="https://api.sprites.dev/v1/oauth/connections/custom_api/$conn"
  if [ "$live" -eq 1 ] && [ "$confirmed" -ne 1 ]; then
    echo "Refusing: --live takes the playtest down. Add --i-understand-this-takes-the-playtest-down." >&2
    exit 2
  fi
  local sx=(sprite exec -o "$org" -s "$name" --no-stdin --)
  inner_status() { "${sx[@]}" curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:$inner_port/healthz" 2>/dev/null; }
  model_status() {
    "${sx[@]}" curl -s -o /dev/null -w '%{http_code}' --max-time 15 -X POST -H 'Content-Type: application/json' \
      --data '{"model":"x","messages":[]}' "$gateway_url" 2>/dev/null
  }
  # Each answer below must be an explicit token: a failed exec or an empty reply never counts as a pass.
  children_state() { "${sx[@]}" sh -c "$CHILDREN_PROBE" 2>/dev/null; }
  kill_file_state() { "${sx[@]}" sudo sh -c "if [ -e '$data_dir/KILL' ]; then echo present; else echo gone; fi" 2>/dev/null; }
  audit_kills() { # "yes" only when the audit log really holds a kill_on entry
    local n
    n="$("${sx[@]}" sudo grep -c '"kill_on"' "$data_dir/audit.jsonl" 2>/dev/null)"
    if [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ]; then echo yes; else echo "${n:-empty}"; fi
  }
  restored_probe() { # a real answer that isn't a refusal: non-empty, not 403, not 000, not 5xx
    local s
    s="$(model_status)"
    if [[ "$s" =~ ^[1-4][0-9][0-9]$ ]] && [ "$s" != 403 ]; then echo ok; else echo "${s:-empty}"; fi
  }

  if [ "$live" -eq 0 ]; then
    echo "DRY RUN: no Sprite, connector or provider calls are made. Add --live --i-understand-this-takes-the-playtest-down to run."
    echo "== layer 1 (app kill switch) on $name"
    echo "DRY kill on:  ${sx[*]} $gw_cmd kill on   # expect /healthz 503, children 'gone', a kill_on audit entry"
    echo "== layer 2 (URL back to org-only) on $name"
    echo "DRY url-auth: sprite config update -o $org -s $name --url-auth sprite   # expect anonymous 401 or 403"
    echo "== layer 3 (connector: full PUT of the reviewed deny policy) for $conn"
    echo "DRY kill:     curl --config <0600 file with the token> -X PUT -H 'Content-Type: application/json' --data @$kill_policy $api   (full PUT, then GET and diff)"
    echo "DRY verify:   ${sx[*]} curl -X POST $gateway_url   # expect 403"
    echo "== restore (always, also on failure or interrupt, from the trap)"
    echo "DRY restore:  curl --config <0600 file> -X PUT ... --data @$live_policy $api   (full PUT, GET, diff: POLICY MATCHES)"
    echo "DRY verify:   ${sx[*]} curl -X POST $gateway_url   # expect a real non-403 answer"
    echo "DRY kill off: ${sx[*]} $gw_cmd kill off   # expect /healthz 200 within 2 s and the kill file gone"
    echo "== the connector is never deleted here: deleting it destroys the stored key (teardown only)"
    echo "== layer 4 (destroy) is the last resort and is never run by this script. If it's ever needed:"
    echo "   sprite destroy -o $org $name    # irreversible: filesystem, checkpoints and URL are gone"
    echo "== stopping the service is NOT a kill: any request to the Sprite URL wakes it"
    echo "---"
    echo "DRY RUN COMPLETE (no calls made)"
    exit 0
  fi

  # ---- live
  command -v sprite >/dev/null || { echo "the sprite CLI is required" >&2; exit 2; }
  [ -n "${SPRITES_TOKEN:-}" ] || { echo "layer 3 needs \$SPRITES_TOKEN (an org token)" >&2; exit 2; }
  # The token goes to curl through a 0600 --config file, never argv, so it's not visible in ps. The trap removes it.
  CURL_AUTH="$(mktemp "${TMPDIR:-/tmp}/srd-drill-auth.XXXXXX")"
  chmod 600 "$CURL_AUTH"
  printf 'header = "Authorization: Bearer %s"\n' "$SPRITES_TOKEN" >"$CURL_AUTH"
  KILLED_APP=0
  KILLED_CONNECTOR=0
  RESTORE_DONE=0
  put_policy() { # put_policy <file>: a full PUT, then GET and diff. Prints POLICY MATCHES or POLICY MISMATCH.
    local file="$1" readback rc
    readback="$(mktemp "${TMPDIR:-/tmp}/srd-connector-readback.XXXXXX")"
    chmod 600 "$readback"
    if ! curl -s --fail --max-time 20 --config "$CURL_AUTH" -X PUT -H 'Content-Type: application/json' --data @"$file" "$api" >/dev/null; then
      echo "POLICY MISMATCH: the PUT failed"; rm -f "$readback"; return 1
    fi
    if ! curl -s --fail --max-time 20 --config "$CURL_AUTH" "$api" >"$readback"; then
      echo "POLICY MISMATCH: the read-back GET failed"; rm -f "$readback"; return 1
    fi
    "$PY" - "$file" "$readback" <<'PY'
import json, sys
want = json.load(open(sys.argv[1]))["access_policy"]
try:
    got = json.load(open(sys.argv[2])).get("access_policy") or {}
except Exception:
    print("POLICY MISMATCH: the read-back is not JSON")
    sys.exit(1)
extra = {k: v for k, v in got.items() if k not in want and v not in (None, False, [], "")}
bad = {k: (want[k], got.get(k)) for k in want if got.get(k) != want[k]}
print("POLICY MATCHES" if not bad and not extra else f"POLICY MISMATCH: differs={bad} unexpected={extra}")
sys.exit(1 if bad or extra else 0)
PY
    rc=$?
    rm -f "$readback"
    return $rc
  }
  # restore_all: undo every layer this run engaged, and verify. Runs at the end and from the EXIT/INT/TERM trap.
  restore_all() {
    [ "$RESTORE_DONE" -eq 1 ] && return 0
    RESTORE_DONE=1
    echo "== restore"
    if [ "$KILLED_CONNECTOR" -eq 1 ]; then
      check "restore: full PUT of the live policy, read back and diffed" "RESTORE THE CONNECTOR BY HAND (docs/hosting.md §2)" \
        put_policy "$live_policy"
      check "restore: the model gateway gives a real non-403 answer" "got ${LAST_STATUS:-?}; RESTORE BY HAND" wait_eq 30 ok restored_probe
    fi
    if [ "$KILLED_APP" -eq 1 ]; then
      "${sx[@]}" "$gw_cmd" kill off >/dev/null 2>&1
      check "restore: kill off, /healthz 200 within 2 s" "got ${LAST_STATUS:-?}; run '$gw_cmd kill off' BY HAND" wait_eq 2 200 inner_status
      check "restore: kill file gone" "got ${LAST_STATUS:-?}" wait_eq 5 gone kill_file_state
    fi
    echo "== layer 2 is left org-only (url-auth sprite): going public again needs CTO sign-off and Patrick's approval"
  }
  # shellcheck disable=SC2317,SC2329  # invoked by the trap
  on_exit() {
    local rc=$?
    # Finish the restore even if another INT or TERM arrives while it runs: a half-done restore is worse.
    trap '' INT TERM
    trap - EXIT
    restore_all
    rm -f "$CURL_AUTH"
    if [ "$FAILS" -gt 0 ] && [ "$rc" -eq 0 ]; then rc=1; fi
    echo "---"
    if [ "$rc" -eq 130 ] || [ "$rc" -eq 143 ]; then
      echo "DRILL INTERRUPTED (exit $rc): the drill did not finish; restore results are above ($FAILS of $CHECKS checks failed)"
    elif [ "$FAILS" -eq 0 ] && [ "$rc" -eq 0 ]; then
      echo "DRILL PASSED ($CHECKS checks)"
    else
      echo "DRILL FAILED ($FAILS of $CHECKS checks failed)"
    fi
    exit "$rc"
  }
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  abort_if_failed() { [ "$FAILS" -eq 0 ] || exit 1; }

  local url
  url="$(sprite info -o "$org" -s "$name" 2>/dev/null | grep -o 'https://[A-Za-z0-9.-]*\.sprites\.app' | head -n 1)"
  [ -n "$url" ] || { fail "read the Sprite URL" "'sprite info' printed no URL"; exit 1; }

  echo "== layer 1 (app kill switch) on $name"
  check "before: /healthz 200 inside the Sprite" "got ${LAST_STATUS:-?}" wait_eq 10 200 inner_status
  abort_if_failed
  KILLED_APP=1
  "${sx[@]}" "$gw_cmd" kill on >/dev/null 2>&1
  check "kill on: /healthz 503 inside the Sprite" "got ${LAST_STATUS:-?}" wait_eq 15 503 inner_status
  check "kill on: srd-web children gone" "got ${LAST_STATUS:-?}" wait_eq 15 gone children_state
  check "kill on: audit records it" "got ${LAST_STATUS:-?}" wait_eq 5 yes audit_kills
  abort_if_failed

  echo "== layer 2 (URL back to org-only) on $name"
  sprite config update -o "$org" -s "$name" --url-auth sprite >/dev/null 2>&1
  anon_refused() { local s; s="$(http_status "$url/healthz")"; if [ "$s" = 401 ] || [ "$s" = 403 ]; then echo refused; else echo "${s:-empty}"; fi; }
  check "url-auth sprite: an anonymous request gets 401 or 403" "got ${LAST_STATUS:-?}" wait_eq 30 refused anon_refused
  abort_if_failed

  echo "== layer 3 (connector: full PUT of the reviewed deny policy) for $conn"
  KILLED_CONNECTOR=1
  check "connector: full PUT of the kill policy, read back and diffed" "see the POLICY line above" put_policy "$kill_policy"
  abort_if_failed
  check "connector: the model gateway answers 403 from inside the Sprite" "got ${LAST_STATUS:-?}" wait_eq 30 403 model_status
  abort_if_failed
  echo "== the connector is never deleted here: deleting it destroys the stored key (teardown only)"
  echo "== layer 4 (destroy) is the last resort and is never run by this script: sprite destroy -o $org $name"
  echo "== stopping the service is NOT a kill: any request to $url wakes it"
  exit 0 # the EXIT trap restores every layer and reports
}

case "${1:-}" in
  local) shift; run_local "$@" ;;
  sprite) shift; run_sprite "$@" ;;
  *) usage ;;
esac
