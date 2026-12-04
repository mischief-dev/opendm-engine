#!/usr/bin/env bash
# P1 (CoS 4994): fill the demo Sprite pool. Infra Ops runs it; nothing here runs on its own.
#
#   pool_fill.sh -o ORG -p PREFIX -n COUNT -l LABEL <app.tar> <gateway.json> <commit-sha>
#
# For each name PREFIX-01 .. PREFIX-COUNT that doesn't exist yet, in order, stopping at the first failure:
#   1. sprite create --skip-console --label LABEL NAME
#   2. egress policy from outside (network-policy.json), then read it back: it must match exactly
#      (setup.sh refuses to install until egress is closed)
#   3. push app.tar, gateway.json and deploy/sprite/ to /tmp/pool-install
#   4. sudo bash setup.sh app.tar gateway.json SHA (it ends with the launcher's --self-test)
#   5. the launcher's --self-test once more, as its own step, so the log shows it passed
#   6. a checkpoint with the comment "clean"
# A name that already exists is skipped and listed (check it has its "clean" checkpoint).
# It never destroys a Sprite. SPRITE (default: sprite) picks the CLI, for tests.
set -euo pipefail
set +x

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPRITE="${SPRITE:-sprite}"
ORG="" PREFIX="" COUNT="" LABEL=""
usage() { echo "usage: $0 -o ORG -p PREFIX -n COUNT -l LABEL <app.tar> <gateway.json> <commit-sha>" >&2; exit 2; }
while getopts "o:p:n:l:" opt; do
  case "$opt" in o) ORG="$OPTARG" ;; p) PREFIX="$OPTARG" ;; n) COUNT="$OPTARG" ;; l) LABEL="$OPTARG" ;; *) usage ;; esac
done
shift $((OPTIND - 1))
[ "$#" -eq 3 ] && [ -n "$ORG" ] && [ -n "$PREFIX" ] && [ -n "$COUNT" ] && [ -n "$LABEL" ] || usage
TAR="$1"; CFG="$2"; SHA="$3"
die() { echo "pool_fill: STOP: $*" >&2; exit 1; }
[[ "$PREFIX" =~ ^[a-z][a-z0-9-]{0,40}$ ]] || die "prefix must be lowercase letters, digits and dashes"
[[ "$COUNT" =~ ^[1-9][0-9]?$ ]] || die "count must be 1..99"
[[ "$LABEL" =~ ^[A-Za-z0-9._-]+=[A-Za-z0-9._-]+$ ]] || die "label must be key=value"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || die "commit sha must be the full 40-hex reviewed commit"
[ -f "$TAR" ] || die "no app tarball at $TAR"
[ -f "$CFG" ] || die "no gateway config at $CFG"
POLICY="$HERE/network-policy.json"
DEST=/tmp/pool-install

existing="$("$SPRITE" list -o "$ORG" --prefix "$PREFIX" --json)" || die "sprite list failed"
names_now() {
  python3 -c '
import json, sys
def walk(v):
    if isinstance(v, dict):
        if isinstance(v.get("name"), str): yield v["name"]
        for x in v.values(): yield from walk(x)
    elif isinstance(v, list):
        for x in v: yield from walk(x)
print("\n".join(sorted(set(walk(json.loads(sys.stdin.read() or "[]"))))))' <<<"$existing"
}
have="$(names_now)" || die "sprite list --json did not parse"

made=() skipped=()
for i in $(seq 1 "$COUNT"); do
  name="$(printf '%s-%02d' "$PREFIX" "$i")"
  if grep -qxF "$name" <<<"$have"; then skipped+=("$name"); echo "pool_fill: $name exists, skipped"; continue; fi
  echo "pool_fill: $name: create"
  "$SPRITE" create -o "$ORG" --skip-console --label "$LABEL" "$name" || die "$name: create failed"
  echo "pool_fill: $name: egress policy"
  "$SPRITE" api -o "$ORG" "/v1/sprites/$name/policy/network" -- -X POST -H 'Content-Type: application/json' \
    --data-binary "@$POLICY" >/dev/null || die "$name: policy POST failed"
  back="$("$SPRITE" api -o "$ORG" "/v1/sprites/$name/policy/network")" || die "$name: policy read-back failed"
  python3 -c 'import json,sys; a=json.load(open(sys.argv[1])); b=json.loads(sys.argv[2]); sys.exit(0 if a==b else 1)' \
    "$POLICY" "$back" || die "$name: policy read-back differs from network-policy.json: $back"
  echo "pool_fill: $name: policy read-back matches: $back"
  echo "pool_fill: $name: push"
  "$SPRITE" file push -o "$ORG" -s "$name" -p -r "$TAR" "$CFG" "$HERE" "$DEST/" || die "$name: push failed"
  echo "pool_fill: $name: setup"
  "$SPRITE" exec -o "$ORG" -s "$name" --no-stdin --dir "$DEST" -- \
    sudo bash "sprite/setup.sh" "$(basename "$TAR")" "$(basename "$CFG")" "$SHA" || die "$name: setup refused"
  echo "pool_fill: $name: self-test"
  "$SPRITE" exec -o "$ORG" -s "$name" --no-stdin -- sudo -n /usr/local/sbin/srd-playtest-launch --self-test \
    || die "$name: self-test failed"
  "$SPRITE" checkpoint create -o "$ORG" -s "$name" --comment clean || die "$name: checkpoint failed"
  made+=("$name")
  echo "pool_fill: $name: ready (checkpoint clean)"
done
echo "pool_fill: made ${#made[@]}: ${made[*]:-none}; skipped ${#skipped[@]} existing: ${skipped[*]:-none}"
