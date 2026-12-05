#!/usr/bin/env bash
# P1 (CoS 4994): collect finished demo sessions from the pool. Infra Ops runs it. It never
# destroys a Sprite or deletes anything on one: it only lists and pulls.
#
#   pool_collect.sh -o ORG -p PREFIX -d DEST [--outbox PATH]   (default /srv/srd-playtest/data/outbox)
#
# For every Sprite named PREFIX-*, every session the child finished (outbox/<id>.done, written
# last by opendm's flush, so the save and its sha are whole) is pulled:
#   outbox/<id>.sqlite and <id>.sqlite.sha256, and <id>.survey.json if one is there (it must
#   come with a matching <id>.survey.json.sha256, or the run stops: no unchecked survey)
# into a private temp dir under DEST, the sha256 checked, the save opened read-only and
# checked (sqlite quick_check), then moved into DEST/demo/<id>.sqlite with the sidecar
# DEST/demo/<id>.json {session_id, sprite, sha256, bytes, pulled_at, survey}.
# DEST and DEST/demo are 0700, files 0600. A session already collected with the same sha is
# skipped, so a second run changes nothing; a different sha for a known id stops the run.
# SPRITE (default: sprite) picks the CLI, for tests.
#
# CoS 5198: the outbox is under the gateway's data dir, srdgw 0700, so the platform user can't
# list or read it. Every read on a Sprite runs as srdgw (`sudo -n -u srdgw`, the platform user's
# own sudo) and every failure stops the run: nothing is skipped quietly. Files come back as
# base64 over `sprite exec` and are sha256-checked as before.
set -euo pipefail
set +x
umask 077

SPRITE="${SPRITE:-sprite}"
ORG="" PREFIX="" DEST="" OUTBOX=/srv/srd-playtest/data/outbox
usage() { echo "usage: $0 -o ORG -p PREFIX -d DEST [--outbox PATH]" >&2; exit 2; }
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) ORG="${2:?}"; shift 2 ;; -p) PREFIX="${2:?}"; shift 2 ;; -d) DEST="${2:?}"; shift 2 ;;
    --outbox) OUTBOX="${2:?}"; shift 2 ;; *) usage ;;
  esac
done
[ -n "$ORG" ] && [ -n "$PREFIX" ] && [ -n "$DEST" ] || usage
die() { echo "pool_collect: STOP: $*" >&2; exit 1; }
[[ "$PREFIX" =~ ^[a-z][a-z0-9-]{0,40}$ ]] || die "prefix must be lowercase letters, digits and dashes"
[[ "$OUTBOX" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "outbox must be an absolute plain path"

mkdir -p "$DEST/demo"
chmod 0700 "$DEST" "$DEST/demo"
work="$(mktemp -d "$DEST/.collect.XXXXXX")"
trap 'rm -rf "$work"' EXIT

listing="$("$SPRITE" list -o "$ORG" --prefix "$PREFIX" --json)" || die "sprite list failed"
names="$(python3 -c '
import json, re, sys
def walk(v):
    if isinstance(v, dict):
        if isinstance(v.get("name"), str): yield v["name"]
        for x in v.values(): yield from walk(x)
    elif isinstance(v, list):
        for x in v: yield from walk(x)
p = sys.argv[1]
print("\n".join(sorted(n for n in set(walk(json.loads(sys.stdin.read() or "[]"))) if re.fullmatch(re.escape(p) + r"-[0-9]{2}", n))))' "$PREFIX" <<<"$listing")" \
  || die "sprite list --json did not parse"

# as_gw NAME CMD...: run CMD on the Sprite as srdgw (the data dir's owner).
as_gw() { local n="$1"; shift; "$SPRITE" exec -o "$ORG" -s "$n" --no-stdin -- sudo -n -u srdgw "$@"; }
# pull NAME REMOTE LOCAL_DIR: copy one file out as srdgw; fails on any error.
pull() {
  local out="$3/$(basename "$2")"
  as_gw "$1" base64 -w0 -- "$2" >"$out.b64" || { rm -f "$out.b64"; return 1; }
  base64 -d <"$out.b64" >"$out" || { rm -f "$out.b64" "$out"; return 1; }
  rm -f "$out.b64"
}

new=0 same=0
for name in $names; do
  ids="$(as_gw "$name" ls -1 -- "$OUTBOX")" || die "$name: can't list $OUTBOX as srdgw"
  for f in $ids; do
    [[ "$f" =~ ^([A-Za-z0-9_-]{1,64})\.done$ ]] || continue
    id="${BASH_REMATCH[1]}"
    final="$DEST/demo/$id.sqlite" side="$DEST/demo/$id.json"
    tmp="$work/$name.$id"
    mkdir -p "$tmp"
    pull "$name" "$OUTBOX/$id.sqlite.sha256" "$tmp" || die "$name/$id: sha pull failed"
    want="$(awk 'NR==1{print $1}' "$tmp/$id.sqlite.sha256")"
    [[ "$want" =~ ^[0-9a-f]{64}$ ]] || die "$name/$id: bad sha256 file"
    if [ -f "$final" ]; then
      have="$(sha256sum "$final" | awk '{print $1}')"
      [ "$have" = "$want" ] || die "$name/$id: already collected with a different sha256 (kept both untouched)"
      [ -f "$side" ] || die "$name/$id: collected save has no sidecar"
      same=$((same + 1)); continue
    fi
    pull "$name" "$OUTBOX/$id.sqlite" "$tmp" || die "$name/$id: save pull failed"
    got="$(sha256sum "$tmp/$id.sqlite" | awk '{print $1}')"
    [ "$got" = "$want" ] || die "$name/$id: sha256 mismatch (got $got, want $want)"
    if grep -qxF "$id.survey.json" <<<"$ids"; then  # listed above: there, so a failed pull is an error
      pull "$name" "$OUTBOX/$id.survey.json" "$tmp" || die "$name/$id: survey pull failed"
      grep -qxF "$id.survey.json.sha256" <<<"$ids" || die "$name/$id: survey without its sha256"
      pull "$name" "$OUTBOX/$id.survey.json.sha256" "$tmp" || die "$name/$id: survey sha pull failed"
      sv_want="$(awk 'NR==1{print $1}' "$tmp/$id.survey.json.sha256")"
      [ "$(sha256sum "$tmp/$id.survey.json" | awk '{print $1}')" = "$sv_want" ] || die "$name/$id: survey sha256 mismatch"
    fi
    python3 - "$tmp/$id.sqlite" "$tmp/$id.survey.json" "$tmp/$id.json" "$id" "$name" "$want" <<'PY' \
      || die "$name/$id: the save didn't check out"
import json, os, sqlite3, sys, time
db, survey, side, sid, sprite, sha = sys.argv[1:]
con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
ok = con.execute("pragma quick_check").fetchone()[0]
tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
con.close()
if ok != "ok" or "events" not in tables:
    sys.exit(f"quick_check={ok}, events table present={'events' in tables}")
sv = None
if os.path.exists(survey):
    sv = json.load(open(survey, encoding="utf-8"))
json.dump({"session_id": sid, "sprite": sprite, "sha256": sha, "bytes": os.path.getsize(db),
           "pulled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "survey": sv},
          open(side, "w", encoding="utf-8"), indent=1, sort_keys=True)
PY
    chmod 0600 "$tmp/$id.sqlite" "$tmp/$id.json"
    mv -n "$tmp/$id.sqlite" "$final"
    mv -n "$tmp/$id.json" "$side"
    new=$((new + 1))
    echo "pool_collect: $name/$id collected"
  done
done
echo "pool_collect: $new new, $same already collected"
