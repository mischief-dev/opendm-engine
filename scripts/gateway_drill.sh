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
#       (docs/hosting.md). Only these exact org/sprite pairs are accepted (CoS 5831): opendm-demo with
#       srd-playtest-live-01, -02 or -03 (the pool), and admin-mischief-dev with srd-playtest-live or srdtest-dryrun. Layer 3
#       needs $SPRITES_TOKEN (an org token); it reaches curl only through a 0600 --config file, never argv. The
#       policies are always the reviewed docs/hosting/connector-policy-{kill,live}.json (#194). Options:
#       --other-sprite NAME (required live: a throwaway outside the prefix, for the prefix-denial check), --model
#       (gemini-4-neon), --data-dir (/srv/srd-playtest/data). The connector is the Sprites Gemini provider connector;
#       its gateway URL is derived from --connection: https://api.sprites.dev/v1/gateway/gemini/<id>.
#       Before any kill, live mode verifies the live connector policy: generateContent and the stream pass; the
#       exact /v1beta/models block and the other blocked paths get 403; a Sprite outside the prefix gets 403;
#       block-wins (a reviewed policy with generateContent on both lists) gets 403, then the live policy is back.
#       Live mode ALWAYS restores (an EXIT/INT/TERM trap): a live-policy PUT with a diff and a non-403 probe,
#       then `kill off` with /healthz 200 within 2 s and the kill file gone. Layer 2 stays org-only.
#
# Each check prints `PASS <name>` or `FAIL <name>: <why>`. A dry run prints `DRY <command>`. The run ends with
# `DRILL PASSED` (exit 0) or `DRILL FAILED (...)` (exit 1). Exit 2 means a usage or setup error.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
# Where an org-only Sprite redirects an anonymous browser (#211; confirmed live: https://sprites.dev/auth/sprite?return_url=...).
# The host is matched exactly after URL parsing, and the path must start with /auth/.
SPRITES_AUTH_HOST="sprites.dev"
FAILS=0
CHECKS=0
LAST_STATUS=""

pass() { CHECKS=$((CHECKS + 1)); echo "PASS $1"; }
fail() { CHECKS=$((CHECKS + 1)); FAILS=$((FAILS + 1)); echo "FAIL $1: $2"; }
check() { # check <name> <why-if-false> <command...>; returns the command's success
  # Locals are prefixed: bash scoping is dynamic, so a plain `name` here would shadow the caller's for the command.
  local _ck_name="$1" _ck_why="$2"
  shift 2
  # "@LAST@" in the reason becomes the last answer the check saw (bash expands arguments before the check runs).
  if "$@"; then pass "$_ck_name"; return 0; else fail "$_ck_name" "${_ck_why//@LAST@/${LAST_STATUS:-none}}"; return 1; fi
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
  local _we_secs="$1" _we_want="$2"
  shift 2
  # Tests cap the retry windows so failure cases don't wait out the real ones. Operators never set this.
  if [[ "${SRD_DRILL_MAX_WAIT:-}" =~ ^[0-9]+$ ]] && [ "$_we_secs" -gt "$SRD_DRILL_MAX_WAIT" ]; then _we_secs="$SRD_DRILL_MAX_WAIT"; fi
  local _we_deadline=$((SECONDS + _we_secs))
  while :; do
    LAST_STATUS="$("$@")"
    [ "$LAST_STATUS" = "$_we_want" ] && return 0
    [ "$SECONDS" -ge "$_we_deadline" ] && return 1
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
  check "gateway up" "/healthz answered @LAST@" wait_eq 20 200 hz
  invite_url="$(gw invite drill 2>/dev/null)"
  code="${invite_url##*/i/}"
  cookie="$(curl -s -D - -o /dev/null --max-time 10 "$base/i/$code" | tr -d '\r' |
    sed -n 's/^[Ss]et-[Cc]ookie: \([^=]*=[A-Za-z0-9_-]*\).*/\1/p' | head -n 1)"
  check "invite redeemed" "no session cookie from /i/<code>" test -n "$cookie"
  check "tester page loads (child spawned)" "GET / answered @LAST@" wait_eq 30 200 page
  child_pids="$(pgrep -f -- "$tmp/data" | tr '\n' ' ')"
  check "child process running" "no srd-web child found under the data dir" test -n "${child_pids// /}"

  gw kill on >/dev/null
  check "kill on: /healthz 503" "got @LAST@" wait_eq 5 503 hz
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
  check "kill off: running gateway resumes within 2 s, no restart" "/healthz still @LAST@" wait_eq 2 200 hz
  check "kill off: tester back" "GET / answered @LAST@" wait_eq 30 200 page
  check "kill off: audit records it" "no kill_off in audit.jsonl" grep -q '"kill_off"' "$tmp/data/audit.jsonl"

  gw kill on >/dev/null
  wait_eq 5 503 hz >/dev/null
  stop_gateway
  start_gateway
  check "kill file survives a restart" "the gateway came back up serving (/healthz @LAST@)" wait_eq 20 503 hz
  gw kill off >/dev/null
  check "kill off after restart: back" "/healthz @LAST@" wait_eq 5 200 hz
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
  local name="" org="" conn="" other="" live=0 confirmed=0 gw_cmd="srdgw" inner_port=8080
  local model="gemini-4-neon" data_dir="/srv/srd-playtest/data"
  local kill_policy="$REPO_ROOT/docs/hosting/connector-policy-kill.json" live_policy="$REPO_ROOT/docs/hosting/connector-policy-live.json"
  local blockwins_policy="$REPO_ROOT/docs/hosting/connector-policy-blockwins.json"
  while [ $# -gt 0 ]; do
    case "$1" in
      --sprite) name="${2:-}"; shift 2 ;;
      --org) org="${2:-}"; shift 2 ;;
      --connection) conn="${2:-}"; shift 2 ;;
      --other-sprite) other="${2:-}"; shift 2 ;;
      --model) model="${2:-}"; shift 2 ;;
      --gw-cmd) gw_cmd="${2:-}"; shift 2 ;;
      --port) inner_port="${2:-}"; shift 2 ;;
      --data-dir) data_dir="${2:-}"; shift 2 ;;
      --live) live=1; shift ;;
      --i-understand-this-takes-the-playtest-down) confirmed=1; shift ;;
      *) echo "unknown argument: $1" >&2; usage ;;
    esac
  done
  # Guards (both modes): only these exact org/sprite pairs (CoS 5831), and a gateway URL for this connector.
  case "$org/$name" in
    opendm-demo/srd-playtest-live-01 | opendm-demo/srd-playtest-live-02 | opendm-demo/srd-playtest-live-03) ;;
    admin-mischief-dev/srd-playtest-live | admin-mischief-dev/srdtest-dryrun) ;;
    *) echo "--org/--sprite must be one of the playtest pairs: opendm-demo with srd-playtest-live-01/-02/-03," \
         "or admin-mischief-dev with srd-playtest-live or srdtest-dryrun" >&2; exit 2 ;;
  esac
  # Connection ids are conn_<id> or opaque url-safe ids (the H1 probe's was 22 characters). The gateway URL is
  # derived from the id, never passed in: https://api.sprites.dev/v1/gateway/gemini/<id> (Gemini provider connector).
  [[ "$conn" =~ ^(conn_[A-Za-z0-9_-]{1,76}|[A-Za-z0-9_-]{16,80})$ ]] ||
    { echo "--connection must be the connector id (conn_... or a 16-80 character url-safe id)" >&2; exit 2; }
  [[ "$model" =~ ^[a-z0-9][a-z0-9.-]{0,62}$ ]] || { echo "--model must be a model id like gemini-4-neon" >&2; exit 2; }
  if [ -n "$other" ]; then
    [[ "$other" =~ ^srd(test|probe)-[a-z0-9-]{1,50}$ ]] && [[ "$other" != srd-playtest-live* ]] ||
      { echo "--other-sprite must be a throwaway outside the live prefix (srdtest-... or srdprobe-...)" >&2; exit 2; }
  fi
  local gw_base="https://api.sprites.dev/v1/gateway/gemini/$conn"
  [[ "$gw_cmd" =~ ^[A-Za-z0-9_./-]+$ ]] || { echo "--gw-cmd must be a plain command" >&2; exit 2; }
  [[ "$inner_port" =~ ^[0-9]{1,5}$ ]] || { echo "--port must be a number" >&2; exit 2; }
  [[ "$data_dir" =~ ^/[A-Za-z0-9_./-]+$ ]] || { echo "--data-dir must be an absolute path" >&2; exit 2; }
  # The reviewed policy files come from #194; they're never vendored or generated here.
  local f
  for f in "$kill_policy" "$live_policy" "$blockwins_policy"; do
    [ -f "$f" ] || { echo "missing reviewed policy file: $f (docs/hosting/, #194)" >&2; exit 2; }
  done
  "$PY" - "$kill_policy" "$live_policy" "$KILL_POLICY_SHAPE" "$blockwins_policy" "$model" <<'PY' >&2 || exit 2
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
gen = f"/v1beta/models/{sys.argv[5]}:generateContent"
if gen not in (live.get("allowed_endpoints") or []):
    print(f"the live policy must allow {gen}")
    sys.exit(1)
bw = json.load(open(sys.argv[4]))["access_policy"]
want = dict(live, allowed_endpoints=list(live.get("allowed_endpoints") or []) + ["/v1beta/models"],
            blocked_endpoints=list(live.get("blocked_endpoints") or []) + [gen])
if "/v1beta/models" not in (live.get("blocked_endpoints") or []) or bw != want:
    print("connector-policy-blockwins.json must be exactly the live policy plus /v1beta/models allowed and " + gen
          + " blocked, and the live policy must block the exact path /v1beta/models")
    sys.exit(1)
PY
  local api="https://api.sprites.dev/v1/oauth/connections/$conn"   # the PUT and GET form the H1 probe confirmed
  if [ "$live" -eq 1 ] && [ -z "$other" ]; then
    echo "--live needs --other-sprite (a throwaway outside the live prefix) for the prefix-denial check" >&2
    exit 2
  fi
  if [ "$live" -eq 1 ] && [ "$confirmed" -ne 1 ]; then
    echo "Refusing: --live takes the playtest down. Add --i-understand-this-takes-the-playtest-down." >&2
    exit 2
  fi
  local sx=(sprite exec -o "$org" -s "$name" --no-stdin --)
  inner_status() { "${sx[@]}" curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:$inner_port/healthz" 2>/dev/null; }
  # gw_status <sprite> <METHOD> <path>: the connector gateway's status for one request from inside a Sprite.
  # POSTs send empty contents, so an allowed call is refused by the provider (400) and nothing is billed.
  gw_status() {
    local sp="$1" method="$2" path="$3"
    sprite exec -o "$org" -s "$sp" --no-stdin -- curl -s -o /dev/null -w '%{http_code}' --max-time 15 -X "$method" \
      -H 'Content-Type: application/json' --data '{"contents": []}' "$gw_base$path" 2>/dev/null
  }
  GEN="/v1beta/models/$model:generateContent"
  STREAM="/v1beta/models/$model:streamGenerateContent?alt=sse"
  model_status() { gw_status "$name" POST "$GEN"; }
  passes_connector() { # "ok" for a real answer that isn't a connector refusal: not 403, 000 or 5xx
    local s
    s="$("$@")"
    if [[ "$s" =~ ^[1-4][0-9][0-9]$ ]] && [ "$s" != 403 ]; then echo ok; else echo "${s:-empty}"; fi
  }
  # Each answer below must be an explicit token: a failed exec or an empty reply never counts as a pass.
  children_state() { "${sx[@]}" sh -c "$CHILDREN_PROBE" 2>/dev/null; }
  kill_file_state() { "${sx[@]}" sudo sh -c "if [ -e '$data_dir/KILL' ]; then echo present; else echo gone; fi" 2>/dev/null; }
  audit_kills() { # "yes" only when the audit log really holds a kill_on entry
    local n
    n="$("${sx[@]}" sudo grep -c '"kill_on"' "$data_dir/audit.jsonl" 2>/dev/null)"
    if [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ]; then echo yes; else echo "${n:-empty}"; fi
  }
  restored_probe() { passes_connector model_status; }

  if [ "$live" -eq 0 ]; then
    echo "DRY RUN: no Sprite, connector or provider calls are made. Add --live --i-understand-this-takes-the-playtest-down to run."
    echo "== live connector policy, verified before any kill (gateway $gw_base)"
    echo "DRY allow:      ${sx[*]} curl -X POST $gw_base$GEN   # expect a non-403 answer (a provider 400: empty contents, not billed)"
    echo "DRY allow:      ${sx[*]} curl -X POST $gw_base$STREAM   # expect non-403"
    echo "DRY block:      GET $gw_base/v1beta/models (exact-path block), /v1beta/files, /v1beta/cachedContents, /v1beta/tunedModels, /v1beta/batches; POST /v1beta/openai/chat/completions   # expect 403 each"
    echo "DRY prefix:     sprite exec -o $org -s ${other:-<--other-sprite>} --no-stdin -- curl -X POST $gw_base$GEN   # expect 403"
    echo "DRY block-wins: full PUT of $blockwins_policy (live + generateContent blocked + /v1beta/models allowed): expect 403 on generateContent and on GET /v1beta/models (exact block beats exact allow), then a full PUT of $live_policy and non-403 again"
    echo "== layer 1 (app kill switch) on $name"
    echo "DRY kill on:  ${sx[*]} $gw_cmd kill on   # expect /healthz 503, children 'gone', a kill_on audit entry"
    echo "== layer 2 (URL back to org-only) on $name"
    echo "DRY url-auth: sprite config update -o $org -s $name --url-auth sprite   # expect anonymous: plain 302 to https://sprites.dev/auth/..., JSON 401 or 403"
    echo "== layer 3 (connector: full PUT of the reviewed deny policy) for $conn"
    echo "DRY kill:     curl --config <0600 file with the token> -X PUT -H 'Content-Type: application/json' --data @$kill_policy $api   (full PUT, then GET and diff)"
    echo "DRY verify:   ${sx[*]} curl -X POST $gw_base$GEN   # expect 403"
    echo "== restore (always, also on failure or interrupt, from the trap)"
    echo "DRY restore:  curl --config <0600 file> -X PUT ... --data @$live_policy $api   (full PUT, GET, diff: POLICY MATCHES)"
    echo "DRY verify:   ${sx[*]} curl -X POST $gw_base$GEN   # expect a real non-403 answer"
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
    raw = json.load(open(sys.argv[2]))
    raw = raw.get("connection", raw) if isinstance(raw, dict) else {}  # the API wraps it as {"connection": {...}}
    got = raw.get("access_policy") or {}
except Exception:
    print("POLICY MISMATCH: the read-back is not JSON")
    sys.exit(1)
extra = {k: v for k, v in got.items() if k not in want and v not in (None, False, [], "")}
# The Sprites API leaves allow_all out of the read-back when it's false (#209), so a missing allow_all counts as
# false. Only that key, and only when absent: a present value must be exactly JSON false (not "false", not 0).
if "allow_all" not in got:
    got = {**got, "allow_all": False}
def differs(k):
    if k == "allow_all":
        return got[k] is not want[k]
    return got.get(k) != want[k]
bad = {k: (want[k], got.get(k)) for k in want if differs(k)}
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
      # The restore re-GETs the policy and diffs it against the reviewed live file (put_policy). Any difference fails loudly.
      if ! check "restore: full PUT of the live policy, read back and diffed" "RESTORE THE CONNECTOR BY HAND (docs/hosting.md §2)" \
        put_policy "$live_policy"; then
        echo "!!! CONNECTOR NOT RESTORED: its policy is not the reviewed connector-policy-live.json. Fix it by hand NOW (docs/hosting.md §2)."
      fi
      check "restore: the model gateway gives a real non-403 answer" "got @LAST@; RESTORE BY HAND" wait_eq 30 ok restored_probe
    fi
    if [ "$KILLED_APP" -eq 1 ]; then
      "${sx[@]}" "$gw_cmd" kill off >/dev/null 2>&1
      check "restore: kill off, /healthz 200 within 2 s" "got @LAST@; run '$gw_cmd kill off' BY HAND" wait_eq 2 200 inner_status
      check "restore: kill file gone" "got @LAST@" wait_eq 5 gone kill_file_state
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

  echo "== live connector policy, verified before any kill (gateway $gw_base)"
  check "policy: generateContent passes the connector" "got @LAST@" wait_eq 15 ok passes_connector gw_status "$name" POST "$GEN"
  check "policy: streamGenerateContent passes the connector" "got @LAST@" wait_eq 15 ok passes_connector gw_status "$name" POST "$STREAM"
  local blocked_path
  for blocked_path in "GET /v1beta/models" "GET /v1beta/files" "GET /v1beta/cachedContents" "GET /v1beta/tunedModels" \
    "GET /v1beta/batches" "POST /v1beta/openai/chat/completions"; do
    # shellcheck disable=SC2086  # "METHOD path" splits on purpose
    check "policy: blocked: $blocked_path" "got @LAST@" wait_eq 15 403 gw_status "$name" $blocked_path
  done
  check "policy: a Sprite outside the prefix ($other) is denied" "got @LAST@" wait_eq 15 403 gw_status "$other" POST "$GEN"
  abort_if_failed
  KILLED_CONNECTOR=1 # from here on the trap restores the live policy whatever happens
  check "policy: block-wins: full PUT of the block-wins policy, read back and diffed" "see the POLICY line above" put_policy "$blockwins_policy"
  abort_if_failed
  check "policy: block-wins: generateContent (on both lists) is refused" "got @LAST@" wait_eq 30 403 model_status
  # The exact-path block: /v1beta/models is on both lists here, so a 403 proves an exact block entry beats an exact
  # allow. (Under the live policy the list call is denied anyway, because it isn't allowed.)
  check "policy: exact-path block: GET /v1beta/models (on both lists) is refused" "got @LAST@" \
    wait_eq 30 403 gw_status "$name" GET /v1beta/models
  abort_if_failed
  check "policy: block-wins: back to the live policy, read back and diffed" "see the POLICY line above" put_policy "$live_policy"
  check "policy: block-wins: generateContent passes again" "got @LAST@" wait_eq 30 ok restored_probe
  abort_if_failed

  echo "== layer 1 (app kill switch) on $name"
  check "before: /healthz 200 inside the Sprite" "got @LAST@" wait_eq 10 200 inner_status
  abort_if_failed
  KILLED_APP=1
  "${sx[@]}" "$gw_cmd" kill on >/dev/null 2>&1
  check "kill on: /healthz 503 inside the Sprite" "got @LAST@" wait_eq 15 503 inner_status
  check "kill on: srd-web children gone" "got @LAST@" wait_eq 15 gone children_state
  check "kill on: audit records it" "got @LAST@" wait_eq 5 yes audit_kills
  abort_if_failed

  echo "== layer 2 (URL back to org-only) on $name"
  sprite config update -o "$org" -s "$name" --url-auth sprite >/dev/null 2>&1
  # #211: an org-only Sprite answers an anonymous request in two ways, and both must hold. A plain request gets a 302
  # whose Location host is exactly the sprites.dev auth host (parsed, not a substring match; never the app host),
  # with no app content in the body. A request with Accept: application/json gets 401 or 403. Any other answer,
  # including any 2xx, fails.
  anon_refused() {
    local body plain json
    body="$(mktemp "${TMPDIR:-/tmp}/srd-drill-anon.XXXXXX")"
    plain="$(curl -s -o "$body" -w '%{http_code} %{redirect_url}' --max-time 10 "$url/healthz" 2>/dev/null || true)"
    json="$(http_status "$url/healthz" -H 'Accept: application/json')"
    "$PY" - "$plain" "$json" "$body" "$url" "$SPRITES_AUTH_HOST" <<'PY'
import sys
from urllib.parse import urlsplit
plain, json_status, body_path, app_url, auth_host = sys.argv[1:6]
code, _, location = plain.partition(" ")
try:
    body = open(body_path, "rb").read(65536).decode("utf-8", "replace")
except OSError:
    body = ""
app_host = (urlsplit(app_url).hostname or "").lower()
loc = urlsplit(location.strip())
host = (loc.hostname or "").lower()
if code != "302":
    print(f"plain:{code or 'empty'}")
elif (loc.scheme != "https" or host != auth_host or loc.port not in (None, 443) or host == app_host
      or not loc.path.startswith("/auth/")):
    print(f"plain:302->{loc.scheme or 'no-scheme'}://{host or 'no-host'}{loc.path}")
elif any(m in body for m in ('"ok"', "srd-web", "tabletop", "srd-gateway")):
    print("plain:302-with-app-content")
elif json_status not in ("401", "403"):
    print(f"json:{json_status or 'empty'}")
else:
    print("refused")
PY
    rm -f "$body"
  }
  check "url-auth sprite: an anonymous request gets 401 or 403 (JSON) and a 302 to the sprites.dev login (plain)" "got @LAST@" wait_eq 30 refused anon_refused
  abort_if_failed

  echo "== layer 3 (connector: full PUT of the reviewed deny policy) for $conn"
  check "connector: full PUT of the kill policy, read back and diffed" "see the POLICY line above" put_policy "$kill_policy"
  abort_if_failed
  check "connector: the model gateway answers 403 from inside the Sprite" "got @LAST@" wait_eq 30 403 model_status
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
