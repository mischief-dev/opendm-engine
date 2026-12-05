#!/usr/bin/env bash
# CoS 5227: build the demo child's runtime bundle, OFF the Sprite (the operator's machine has the network and the
# repos; the Sprite has neither). setup.sh installs it offline and refuses on any mismatch (demo_runtime.py).
#
#   build_demo_bundle.sh <opendm-repo> <engine-repo> <opendm-commit> <out-dir>
#
#   opendm-repo    a clone of mischief-dev/opendm holding <opendm-commit>
#   engine-repo    a clone of mischief-dev/opendm-engine holding the commit in that opendm commit's engine.lock
#   opendm-commit  the full 40-hex opendm commit to pin (record it in README "Demo mode")
#   out-dir        a new, empty directory: PIN, opendm.tar, engine.tar and the pinned CPython 3.11 build
#
# Only these paths of opendm go in: opendm/ modules/ LICENSE NOTICE pyproject.toml engine.lock (no eval/, tests/
# or web/). The interpreter is downloaded from its pinned release URL and must match the pinned sha256.
# CPYTHON_TARBALL=<path> uses an already-downloaded copy instead; it must match the same sha256.
set -euo pipefail
set +x
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
die() { echo "build_demo_bundle: STOP: $*" >&2; exit 1; }
[ "$#" -eq 4 ] || { echo "usage: $0 <opendm-repo> <engine-repo> <opendm-commit> <out-dir>" >&2; exit 2; }
ODM="$1"; ENG="$2"; SHA="$3"; OUT="$4"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || die "opendm commit must be the full 40-hex commit"
git -C "$ODM" cat-file -e "$SHA^{commit}" 2>/dev/null || die "$ODM has no commit $SHA"
ENGINE_SHA="$(git -C "$ODM" show "$SHA:engine.lock" | sed -n 's/^commit *= *"\([0-9a-f]\{40\}\)".*/\1/p')"
[[ "$ENGINE_SHA" =~ ^[0-9a-f]{40}$ ]] || die "no engine commit in $SHA:engine.lock"
git -C "$ENG" cat-file -e "$ENGINE_SHA^{commit}" 2>/dev/null || die "$ENG has no engine commit $ENGINE_SHA"
if [ -e "$OUT" ] && [ -n "$(ls -A "$OUT")" ]; then die "$OUT isn't empty"; fi
mkdir -p "$OUT"

read -r PY_RELEASE PY_ASSET PY_SHA256 PY_URL < <(python3 "$HERE/demo_runtime.py" python-pin)
if [ -n "${CPYTHON_TARBALL:-}" ]; then
  cp "$CPYTHON_TARBALL" "$OUT/$PY_ASSET"
else
  curl -fsSL --proto '=https' -o "$OUT/$PY_ASSET" "$PY_URL" || die "download of $PY_URL failed"
fi
have="$(sha256sum "$OUT/$PY_ASSET" | awk '{print $1}')"
[ "$have" = "$PY_SHA256" ] || { rm -f "$OUT/$PY_ASSET"; die "$PY_ASSET is $have, not the pinned $PY_SHA256"; }

git -C "$ODM" archive --format=tar -o "$OUT/opendm.tar" "$SHA" opendm modules LICENSE NOTICE pyproject.toml engine.lock
git -C "$ENG" archive --format=tar -o "$OUT/engine.tar" "$ENGINE_SHA"

python3 - "$OUT" "$SHA" "$ENGINE_SHA" "$PY_RELEASE" "$PY_ASSET" "$PY_SHA256" <<'PY'
import hashlib, json, sys
from pathlib import Path
out, sha, eng, rel, asset, digest = sys.argv[1:]
files = {n: hashlib.sha256((Path(out) / n).read_bytes()).hexdigest() for n in ("opendm.tar", "engine.tar", asset)}
pin = {"opendm_commit": sha, "engine_commit": eng,
       "python": {"release": rel, "asset": asset, "sha256": digest}, "files": files}
(Path(out) / "PIN").write_text(json.dumps(pin, indent=1, sort_keys=True) + "\n")
PY
python3 "$HERE/demo_runtime.py" verify "$OUT" "$SHA" >&2 || die "the bundle didn't verify"
echo "build_demo_bundle: $OUT: opendm $SHA, engine $ENGINE_SHA, $PY_ASSET"
