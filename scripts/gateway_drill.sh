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
#       (docs/hosting.md). Layer 3 needs $SPRITES_TOKEN (an org token). Options: --kill-policy and --live-policy
#       (reviewed files, default docs/hosting/connector-policy-{kill,live}.json), --put-path generic|custom_api
#       (which PUT form the API accepts, confirmed on the throwaway), --data-dir (default /srv/srd-playtest/data).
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
run_sprite() {
  local name="" org="" conn="" gateway_url="" live=0 confirmed=0 gw_cmd="srdgw" inner_port=8080
  local kill_policy="$REPO_ROOT/docs/hosting/connector-policy-kill.json" live_policy="$REPO_ROOT/docs/hosting/connector-policy-live.json"
  local put_path="generic" data_dir="/srv/srd-playtest/data"
  while [ $# -gt 0 ]; do
    case "$1" in
      --sprite) name="${2:-}"; shift 2 ;;
      --org) org="${2:-}"; shift 2 ;;
      --connection) conn="${2:-}"; shift 2 ;;
      --gateway-url) gateway_url="${2:-}"; shift 2 ;;
      --gw-cmd) gw_cmd="${2:-}"; shift 2 ;;
      --port) inner_port="${2:-}"; shift 2 ;;
      --kill-policy) kill_policy="${2:-}"; shift 2 ;;
      --live-policy) live_policy="${2:-}"; shift 2 ;;
      --put-path) put_path="${2:-}"; shift 2 ;;
      --data-dir) data_dir="${2:-}"; shift 2 ;;
      --live) live=1; shift ;;
      --i-understand-this-takes-the-playtest-down) confirmed=1; shift ;;
      *) echo "unknown argument: $1" >&2; usage ;;
    esac
  done
  [[ "$name" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || { echo "--sprite must be a Sprite name" >&2; exit 2; }
  [[ "$org" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$ ]] || { echo "--org must be an org slug" >&2; exit 2; }
  [[ "$conn" =~ ^[A-Za-z0-9_-]{1,80}$ ]] || { echo "--connection must be the connector id (e.g. conn_...)" >&2; exit 2; }
  [[ "$gateway_url" =~ ^https://api\.sprites\.dev/v1/gateway/[A-Za-z0-9_./-]+$ ]] ||
    { echo "--gateway-url must be the connector's https://api.sprites.dev/v1/gateway/... chat-completions URL" >&2; exit 2; }
  [[ "$gw_cmd" =~ ^[A-Za-z0-9_./-]+$ ]] || { echo "--gw-cmd must be a plain command" >&2; exit 2; }
  [[ "$inner_port" =~ ^[0-9]{1,5}$ ]] || { echo "--port must be a number" >&2; exit 2; }
  [[ "$put_path" == generic || "$put_path" == custom_api ]] || { echo "--put-path must be generic or custom_api" >&2; exit 2; }
  [[ "$data_dir" =~ ^/[A-Za-z0-9_./-]+$ ]] || { echo "--data-dir must be an absolute path" >&2; exit 2; }
  local api="https://api.sprites.dev/v1/oauth/connections/$conn"
  [ "$put_path" = custom_api ] && api="https://api.sprites.dev/v1/oauth/connections/custom_api/$conn"
  if [ "$live" -eq 1 ] && [ "$confirmed" -ne 1 ]; then
    echo "Refusing: --live takes the playtest down. Add --i-understand-this-takes-the-playtest-down." >&2
    exit 2
  fi
  if [ "$live" -eq 1 ]; then
    command -v sprite >/dev/null || { echo "the sprite CLI is required" >&2; exit 2; }
    [ -n "${SPRITES_TOKEN:-}" ] || { echo "layer 3 needs \$SPRITES_TOKEN (an org token)" >&2; exit 2; }
    local f
    for f in "$kill_policy" "$live_policy"; do
      "$PY" -c 'import json,sys; p=json.load(open(sys.argv[1]))["access_policy"]; assert isinstance(p, dict)' "$f" 2>/dev/null ||
        { echo "policy file missing or not {\"access_policy\": {...}}: $f" >&2; exit 2; }
    done
    # The kill must be a deny that can't match the live Sprite: allow_all false, a name prefix the live one
    # doesn't start with (and vice versa), and none of the live labels. Selector-only (CTO): endpoint lists optional.
    "$PY" - "$kill_policy" "$live_policy" <<'PY' >&2 || exit 2
import json, sys
k = json.load(open(sys.argv[1]))["access_policy"]
live = json.load(open(sys.argv[2]))["access_policy"]
kp, lp = str(k.get("name_prefix") or ""), str(live.get("name_prefix") or "")
problems = []
if k.get("allow_all") is not False:
    problems.append("allow_all must be false")
if not kp or lp.startswith(kp) or kp.startswith(lp):
    problems.append("name_prefix must be set and must not overlap the live prefix")
if set(k.get("sprite_labels") or []) & set(live.get("sprite_labels") or []):
    problems.append("must not carry a live label")
if problems:
    print("the kill policy must be a deny that can't match the live Sprite: " + "; ".join(problems))
    sys.exit(1)
PY
  fi
  local url="https://$name-<org-id>.sprites.app"
  if [ "$live" -eq 1 ]; then # the URL carries a generated org id: take it from `sprite info` (a dry run makes no calls)
    url="$(sprite info -o "$org" -s "$name" 2>/dev/null | grep -o 'https://[A-Za-z0-9.-]*\.sprites\.app' | head -n 1)"
    [ -n "$url" ] || { echo "could not read the Sprite URL from 'sprite info'" >&2; exit 2; }
  fi
  local sx=(sprite exec -o "$org" -s "$name" --no-stdin --)
  # run <description> <command...>: run it live, or print it in a dry run. Never echoes $SPRITES_TOKEN.
  run() {
    local what="$1"
    shift
    if [ "$live" -eq 1 ]; then "$@"; else echo "DRY $what: $*"; fi
  }
  inner_status() { "${sx[@]}" curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:$inner_port${1:-/healthz}" 2>/dev/null; }
  anon_status() { http_status "$url/healthz"; }
  model_status() {
    "${sx[@]}" curl -s -o /dev/null -w '%{http_code}' --max-time 15 -X POST -H 'Content-Type: application/json' \
      --data '{"model":"x","messages":[]}' "$gateway_url" 2>/dev/null
  }
  [ "$live" -eq 1 ] || echo "DRY RUN: no Sprite, connector or provider calls are made. Add --live --i-understand-this-takes-the-playtest-down to run."

  echo "== layer 1 (app kill switch) on $name"
  run "kill on" "${sx[@]}" "$gw_cmd" kill on
  if [ "$live" -eq 1 ]; then
    check "kill on: /healthz 503 inside the Sprite" "got ${LAST_STATUS:-?}" wait_eq 15 503 inner_status
    check "kill on: no srd-web children" "srd-web still running in the Sprite" \
      sh -c '! "$@" pgrep -f "srd-web --gateway" >/dev/null 2>&1' _ "${sx[@]}"
    check "kill on: audit records it" "no kill_on in $data_dir/audit.jsonl" \
      sh -c '"$@" sudo grep -c kill_on "'"$data_dir"'/audit.jsonl" | grep -q "[1-9]"' _ "${sx[@]}"
  fi

  echo "== layer 2 (URL back to org-only) on $name"
  run "url-auth sprite" sprite config update -o "$org" -s "$name" --url-auth sprite
  if [ "$live" -eq 1 ]; then
    LAST_STATUS="$(anon_status)"
    if [ "$LAST_STATUS" != 200 ] && [ "$LAST_STATUS" != 503 ] && [ "$LAST_STATUS" != 000 ]; then
      pass "url-auth sprite: anonymous request stopped at the Sprites edge ($LAST_STATUS)"
    else
      fail "url-auth sprite: anonymous request stopped at the Sprites edge" "anonymous /healthz answered $LAST_STATUS"
    fi
  fi

  echo "== layer 3 (connector: full PUT of the reviewed deny policy) for $conn"
  # put_policy <file>: full PUT, then read back and diff. Prints POLICY MATCHES or POLICY MISMATCH; returns non-zero on any problem.
  put_policy() {
    local file="$1" readback
    readback="$(mktemp "${TMPDIR:-/tmp}/srd-connector-readback.XXXXXX.json")"
    chmod 600 "$readback"
    curl -s --fail --max-time 20 -X PUT -H "Authorization: Bearer $SPRITES_TOKEN" -H 'Content-Type: application/json' \
      --data @"$file" "$api" >/dev/null || { echo "PUT failed"; rm -f "$readback"; return 1; }
    curl -s --fail --max-time 20 -H "Authorization: Bearer $SPRITES_TOKEN" "$api" >"$readback" ||
      { echo "read-back GET failed"; rm -f "$readback"; return 1; }
    "$PY" - "$file" "$readback" <<'PY'
import json, sys
want = json.load(open(sys.argv[1]))["access_policy"]
got = json.load(open(sys.argv[2])).get("access_policy") or {}
extra = {k: v for k, v in got.items() if k not in want and v not in (None, False, [], "")}
bad = {k: (want[k], got.get(k)) for k in want if got.get(k) != want[k]}
print("POLICY MATCHES" if not bad and not extra else f"POLICY MISMATCH: differs={bad} unexpected={extra}")
sys.exit(1 if bad or extra else 0)
PY
    local rc=$?
    rm -f "$readback"
    return $rc
  }
  if [ "$live" -eq 1 ]; then
    local saved
    saved="$(mktemp "${TMPDIR:-/tmp}/srd-connector-policy-before.XXXXXX.json")"
    chmod 600 "$saved"
    curl -s --fail --max-time 20 -H "Authorization: Bearer $SPRITES_TOKEN" "$api" >"$saved" ||
      { fail "connector: read the current policy" "GET failed; nothing changed"; finish; }
    pass "connector: current policy recorded at $saved (for the record; restore uses the reviewed live file)"
    check "connector: full PUT of the kill policy, read back and diffed" "see the POLICY line above" put_policy "$kill_policy"
    check "connector: model gateway answers 403 from inside the Sprite" "got ${LAST_STATUS:-?}" wait_eq 30 403 model_status
    check "connector: restore = full PUT of the live policy, read back and diffed" "see the POLICY line above; RESTORE BY HAND" \
      put_policy "$live_policy"
    not_403() { local s; s="$(model_status)"; [ "$s" != 403 ] && [ "$s" != 000 ] && echo ok || echo "$s"; }
    check "connector: restored (the model gateway no longer answers 403)" "still ${LAST_STATUS:-?}" wait_eq 30 ok not_403
  else
    echo "DRY record:   curl -H 'Authorization: Bearer \$SPRITES_TOKEN' $api > <0600 temp file>"
    echo "DRY kill:     curl -X PUT -H 'Authorization: Bearer \$SPRITES_TOKEN' -H 'Content-Type: application/json' --data @$kill_policy $api   (full PUT, then GET and diff)"
    echo "DRY verify:   ${sx[*]} curl -X POST $gateway_url   # expect 403"
    echo "DRY restore:  curl -X PUT ... --data @$live_policy $api   (full PUT, then GET and diff)"
    echo "DRY verify:   ${sx[*]} curl -X POST $gateway_url   # expect no longer 403"
  fi
  echo "== the connector is never deleted here: deleting it destroys the stored key (teardown only)"

  echo "== layer 4 (destroy) is the last resort and is never run by this script. If it's ever needed:"
  echo "   sprite destroy -o $org $name    # irreversible: filesystem, checkpoints and URL are gone"
  echo "== stopping the service is NOT a kill: any request to $url wakes it"
  [ "$live" -eq 1 ] || { echo "---"; echo "DRY RUN COMPLETE (no calls made)"; exit 0; }
  finish
}

case "${1:-}" in
  local) shift; run_local "$@" ;;
  sprite) shift; run_sprite "$@" ;;
  *) usage ;;
esac
