#!/usr/bin/env bash
# H1 (#189): one-time setup INSIDE a playtest Sprite (srd-playtest-live-01/-02/-03 or the canary srd-canary-01),
# run as root by Infra Ops, only after the
# CTO's sign-off and Patrick's approval. Create the connector (Gate 1) and apply the egress policy
# (deploy/sprite/network-policy.json) from outside FIRST, and record the policy's API read-back in the run log:
# setup proves egress closed before installing anything, and the final self-test needs it.
#
#   sudo bash setup.sh <app.tar> <gateway.json> <commit-sha> [<demo-bundle-dir> <opendm-commit>]
#
#   app.tar      `git archive --format=tar <commit-sha>` of the reviewed commit (pushed with `sprite file push`)
#   gateway.json the reviewed gateway config (provider.auth "none"; see docs/gateway.sprite.example.json)
#   demo-bundle-dir, opendm-commit  (CoS 5227) required when gateway.json has a `demo` block: the demo child's
#                runtime from build_demo_bundle.sh, and the opendm commit it must hold. demo_runtime.py installs
#                the pinned CPython 3.11 (/opt/hostedtoolcache/Python/3.11.18/x64), /opt/srd-playtest/venv and
#                /opt/srd-playtest/opendm offline, root-owned and read-only, then checks demo.child_argv as srdgw.
#
# It installs, root-owned and read-only:
#   /opt/srd-playtest/app                  the code (root:root, no group/other write)
#   /opt/srd-playtest/app.manifest.sha256  every file's SHA-256, checked by the launcher at each start
#   /opt/srd-playtest/gateway.json         root:srdgw 0640
#   /usr/local/sbin/srd-playtest-launch    the launcher, only if its SHA-256 matches LAUNCHER.sha256 (hash pin)
#   /usr/local/bin/srdgw                   the operator CLI wrapper (runs the launcher in --cli mode)
# and creates user srdgw (uid/gid 10001, no shell, no sudo) and /srv/srd-playtest/data (srdgw 0700). Then it runs
# `srd-playtest-launch --self-test`. It installs only: it never creates or starts the `srd-gateway` service. That is
# its own operator step, once --self-test passes and the deploy is ready to serve (#207 F4; docs/hosting.md 4.8).
#
# It refuses to continue on any mismatch. Set DRY_RUN=1 to print every command instead of running it (tests).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRY_RUN="${DRY_RUN:-0}"
UID_GW=10001
ROOT=/opt/srd-playtest
APP="$ROOT/app"
DATA=/srv/srd-playtest/data
LAUNCHER=/usr/local/sbin/srd-playtest-launch
WRAPPER=/usr/local/bin/srdgw

die() { echo "setup: REFUSED: $*" >&2; exit 1; }
run() { if [ "$DRY_RUN" = 1 ]; then printf 'RUN %s\n' "$*"; else "$@"; fi; }

[ "$#" -eq 3 ] || [ "$#" -eq 5 ] || {
  echo "usage: $0 <app.tar> <gateway.json> <commit-sha> [<demo-bundle-dir> <opendm-commit>]" >&2; exit 2; }
TAR="$1"; CFG="$2"; SHA="$3"; BUNDLE="${4:-}"; ODM_SHA="${5:-}"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || die "commit sha must be the full 40-hex reviewed commit"
[ -f "$TAR" ] || die "no app tarball at $TAR"
[ -f "$CFG" ] || die "no config at $CFG"
# CoS 5846: only these exact Sprites (the live pool and the canary), fail closed; a prefix match let
# any srd-playtest-live* name through. A new Sprite needs its own PR. Checked before the root check.
case "$(hostname)" in
  srd-playtest-live-01 | srd-playtest-live-02 | srd-playtest-live-03 | srd-canary-01) ;;
  *) [ "$DRY_RUN" = 1 ] || die "this isn't a playtest Sprite (hostname $(hostname)); allowed: srd-playtest-live-01/-02/-03, srd-canary-01" ;;
esac
if [ "$DRY_RUN" != 1 ] && [ "$(id -u)" != 0 ]; then die "run as root (sudo bash setup.sh ...)"; fi

# 1. The launcher must be byte-for-byte the reviewed one (hash pin).
want="$(awk '{print $1}' "$HERE/LAUNCHER.sha256")"
have="$(sha256sum "$HERE/srd_playtest_launch.py" | awk '{print $1}')"
[ "$want" = "$have" ] || die "launcher hash $have doesn't match the pinned $want"

# 2. Config sanity before anything is installed: connector mode, no key, client IP off.
python3 - "$CFG" <<'PY' || die "gateway.json must use provider.auth \"none\", hold no key settings, keep client_ip_header unset, and use data_dir /srv/srd-playtest/data"
import json, sys
c = json.load(open(sys.argv[1]))
p = c.get("provider") or {}
ok = (p.get("auth") == "none" and not p.get("api_key_env") and not p.get("api_key_file")
      and c.get("client_ip_header") is None and c.get("data_dir") == "/srv/srd-playtest/data"
      and p.get("api") == "gemini")
sys.exit(0 if ok else 1)
PY

# 2a. Demo mode (CoS 5227): its session process needs the bundled runtime, and the bundle must match its pins.
DEMO="$(python3 -c 'import json,sys; print(1 if json.load(open(sys.argv[1])).get("demo") else 0)' "$CFG")"
if [ "$DEMO" = 1 ] && [ -z "$BUNDLE" ]; then
  die "gateway.json has a demo block: pass the demo bundle and its opendm commit (build_demo_bundle.sh)"
fi
if [ -n "$BUNDLE" ]; then
  [ "$DEMO" = 1 ] || die "a demo bundle was given but gateway.json has no demo block"
  [ -d "$BUNDLE" ] || die "no demo bundle at $BUNDLE"
  python3 "$HERE/demo_runtime.py" verify "$BUNDLE" "$ODM_SHA" || die "the demo bundle doesn't match its pins"
fi

# 2b. Egress must already be closed (policy applied from outside) BEFORE setup installs anything: the self-test at
#     the end checks it, and setup needs no network (everything was pushed with `sprite file push`). (#203 MF4)
#     The launcher uses /.sprite/policy/network.json if present, else a mandatory behavioural probe (#207).
if [ "$DRY_RUN" = 1 ]; then
  run python3 "$HERE/srd_playtest_launch.py" --check-egress-policy
else
  python3 "$HERE/srd_playtest_launch.py" --check-egress-policy \
    || die "apply deploy/sprite/network-policy.json from outside first (README step 3), then re-run setup"
fi

# 3. The service user: no shell, no sudo-capable group.
if ! id srdgw >/dev/null 2>&1; then
  run groupadd --system --gid "$UID_GW" srdgw
  run useradd --system --uid "$UID_GW" --gid "$UID_GW" --home-dir /srv/srd-playtest --no-create-home \
    --shell /usr/sbin/nologin srdgw
fi
if [ "$DRY_RUN" != 1 ]; then
  [ "$(id -u srdgw)" = "$UID_GW" ] && [ "$(id -g srdgw)" = "$UID_GW" ] || die "srdgw exists with the wrong uid/gid"
  for g in sudo admin wheel root; do
    if id -nG srdgw | tr ' ' '\n' | grep -qx "$g"; then die "srdgw is in group $g"; fi
  done
fi

# 4. Code: fresh, root-owned, read-only, with a manifest.
run rm -rf "$APP.new"
run mkdir -p "$APP.new"
run tar -xf "$TAR" -C "$APP.new" --no-same-owner --no-same-permissions
run chown -R root:root "$APP.new"
run chmod -R u=rwX,go=rX "$APP.new"
run find "$APP.new" -type l -delete
run rm -rf "$APP"
run mv "$APP.new" "$APP"
run python3 "$HERE/srd_playtest_launch.py" --write-manifest "$APP" "$ROOT/app.manifest.sha256"
run chmod 0444 "$ROOT/app.manifest.sha256"
run sh -c "printf '%s\n' '$SHA' > '$ROOT/COMMIT' && chmod 0444 '$ROOT/COMMIT'"

# 4b. The demo child's runtime (CoS 5227): offline from the verified bundle, then root-owned and read-only.
if [ -n "$BUNDLE" ]; then
  run python3 "$HERE/demo_runtime.py" install "$BUNDLE" "$ODM_SHA"
  for d in /opt/hostedtoolcache/Python/3.11.18/x64 "$ROOT/venv" "$ROOT/opendm"; do
    run chown -R root:root "$d"
    run chmod -R u=rwX,go=rX "$d"
  done
  run chmod 0444 "$ROOT/OPENDM_COMMIT"
fi

# 5. Config and data.
run install -o root -g srdgw -m 0640 "$CFG" "$ROOT/gateway.json"
run install -d -o srdgw -g srdgw -m 0700 /srv/srd-playtest "$DATA"

# 5b. demo.child_argv works as srdgw, in an environment as bare as the child's: its interpreter runs, its
#     module is found, and opendm's engine pin (engine commit, rules sha) verifies.
if [ -n "$BUNDLE" ]; then
  run python3 "$HERE/demo_runtime.py" check-child "$ROOT/gateway.json" --as srdgw
fi

# 6. Launcher (hash-pinned above) and the operator wrapper.
run install -o root -g root -m 0755 "$HERE/srd_playtest_launch.py" "$LAUNCHER"
run sh -c "printf '%s\n' '#!/bin/sh' '# Operator CLI for the playtest gateway (#189): runs as srdgw inside the hardened launcher.' 'exec /usr/bin/sudo -n $LAUNCHER --cli -- \"\$@\"' > '$WRAPPER' && chown root:root '$WRAPPER' && chmod 0755 '$WRAPPER'"

# 7. Self-test. setup installs only; the `srd-gateway` service is created and started as its own step (#207 F4).
run sudo -n "$LAUNCHER" --self-test
echo "setup: installed (commit $SHA${BUNDLE:+, demo runtime opendm $ODM_SHA}). No service was created: that's its own step (docs/hosting.md 4.8), after" \
  "--self-test passes and only once the deploy is ready to serve. The URL stays url-auth sprite." >&2
