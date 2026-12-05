#!/usr/bin/env python3
"""CoS 5227: the demo session process's runtime on a pool Sprite, installed offline from a pinned bundle.

The demo child (`demo.child_argv` in gateway.json, e.g. `/opt/srd-playtest/venv/bin/python -m opendm.demo.child`)
needs Python 3.11 (opendm's requires-python), opendm and the engine commit opendm pins. The Sprite's own python3 is
3.14 and setup runs with egress closed, so everything comes in one bundle built off-Sprite by
build_demo_bundle.sh and pushed with the app:

    PIN                                     what the bundle holds (JSON), checked below
    python-3.11.18-linux-26.04-x64.tar.gz   the CPython build the opendm CI runner uses (actions/python-versions)
    engine.tar                              `git archive` of the engine commit in opendm's engine.lock
    opendm.tar                              `git archive` of the pinned opendm commit: opendm/, modules/, licenses

Installed, root-owned and read-only:
    /opt/hostedtoolcache/Python/3.11.18/x64   the interpreter. Its binary's RUNPATH is that prefix's lib/, so it
                                              loads libpython with no LD_LIBRARY_PATH (the child's env is minimal)
    /opt/srd-playtest/venv                    a venv from that interpreter, with the engine pip-installed from
                                              engine.tar. No git on the image (CoS 5249): setup then writes the
                                              PEP 610 direct_url.json pip writes for a git install of
                                              ENGINE_URL@<commit> (and its RECORD line), so
                                              opendm.engine.pin.verify() sees the pinned commit.
    /opt/srd-playtest/opendm                  the opendm source tree, on the venv's path through a .pth file.
                                              opendm finds modules/ and its prompts relative to it, so it can't
                                              be a wheel.
    /opt/srd-playtest/OPENDM_COMMIT           the pinned opendm commit

Commands (setup.sh runs them, as root; the check runs as srdgw):
    demo_runtime.py python-pin                         print the pinned release, asset and sha256 (for the build)
    demo_runtime.py verify  BUNDLE OPENDM_SHA          refuse unless BUNDLE matches its PIN and these pins
    demo_runtime.py install BUNDLE OPENDM_SHA          verify, then install (never the network)
    demo_runtime.py check-child GATEWAY_JSON           demo.child_argv's interpreter runs, its module is found
                                                       and opendm's engine pin verifies
Every refusal exits 1 with "demo_runtime: REFUSED: ...".
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

PY_RELEASE = "3.11.18-40260280589"  # github.com/actions/python-versions release
PY_ASSET = "python-3.11.18-linux-26.04-x64.tar.gz"
PY_SHA256 = "0a446ea4a20256d83f10c38f05707e6028a8ecd462abcf2e89ee48fc0c3e32e7"  # the release's own digest
PY_VERSION = (3, 11, 18)
PY_URL = f"https://github.com/actions/python-versions/releases/download/{PY_RELEASE}/{PY_ASSET}"
PY_PREFIX = Path("/opt/hostedtoolcache/Python/3.11.18/x64")  # the binary's RUNPATH is PY_PREFIX/lib

ROOT = Path("/opt/srd-playtest")
VENV = ROOT / "venv"
OPENDM = ROOT / "opendm"
ENGINE_DIST = "opendm-engine"
ENGINE_URL = "https://github.com/mischief-dev/opendm-engine"
BUNDLE_FILES = ("PIN", "engine.tar", "opendm.tar")
OPENDM_MEMBERS = ("opendm/", "modules/", "LICENSE", "NOTICE", "pyproject.toml", "engine.lock")
CHILD_PATH = "/usr/bin:/bin"


class Refused(Exception):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hex40(s: Any) -> bool:
    return isinstance(s, str) and len(s) == 40 and all(c in "0123456789abcdef" for c in s)


def verify(bundle: Path, opendm_sha: str, *, py_asset: str = PY_ASSET, py_sha256: str = PY_SHA256) -> dict[str, Any]:
    """The bundle's PIN, once every file in the bundle matches it and the pins above. (Tests pass their own
    interpreter pin; setup never does.)"""
    if not _hex40(opendm_sha):
        raise Refused("the opendm commit must be the full 40-hex commit")
    try:
        pin = json.loads((bundle / "PIN").read_text())
    except (OSError, ValueError) as exc:
        raise Refused(f"no readable PIN in {bundle}: {exc}") from None
    want = {*BUNDLE_FILES, py_asset}
    have = {p.name for p in bundle.iterdir()}
    if have != want:
        raise Refused(f"the bundle must hold exactly {sorted(want)}; it holds {sorted(have)}")
    if pin.get("opendm_commit") != opendm_sha:
        raise Refused(f"the bundle is opendm {pin.get('opendm_commit')}, not the pinned {opendm_sha}")
    if not _hex40(pin.get("engine_commit")):
        raise Refused("PIN has no full engine_commit")
    py = pin.get("python") or {}
    if py.get("asset") != py_asset or py.get("sha256") != py_sha256:
        raise Refused(f"the bundle's interpreter {py.get('asset')} {py.get('sha256')} isn't the pinned "
                      f"{py_asset} {py_sha256}")
    files = pin.get("files") or {}
    if set(files) != want - {"PIN"}:
        raise Refused(f"PIN lists {sorted(files)}, not {sorted(want - {'PIN'})}")
    for name, digest in files.items():
        got = _sha256(bundle / name)
        if got != digest:
            raise Refused(f"{name} is {got}, PIN says {digest}")
    if files[py_asset] != py_sha256:
        raise Refused("the interpreter's hash in PIN isn't the pinned one")
    return pin


def _run(argv: list[str], **kw: Any) -> str:
    r = subprocess.run(argv, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        raise Refused(f"{' '.join(argv[:4])} ... failed ({r.returncode}): {(r.stderr or r.stdout).strip()[-600:]}")
    return r.stdout


def _safe_extract(tar_path: Path, dest: Path, *, members: tuple[str, ...] | None = None) -> None:
    """Extract without owners or setuid bits, refusing absolute paths, `..` and links that leave `dest`."""
    with tarfile.open(tar_path) as tf:
        try:
            tf.extractall(dest, filter="data")
        except tarfile.FilterError as exc:
            raise Refused(f"{tar_path.name}: {exc}") from None
    if members is not None:
        extra = sorted(p.name for p in dest.iterdir() if not any(m.rstrip("/") == p.name for m in members))
        if extra:
            raise Refused(f"{tar_path.name} holds more than {members}: {extra}")


def _fresh(path: Path) -> None:
    if path.exists() or path.is_symlink():
        shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()


def install(bundle: Path, opendm_sha: str, *, py_prefix: Path = PY_PREFIX, venv: Path = VENV, opendm: Path = OPENDM,
            commit_file: Path = ROOT / "OPENDM_COMMIT", py_asset: str = PY_ASSET, py_sha256: str = PY_SHA256,
            py_version: tuple[int, int, int] = PY_VERSION) -> None:
    pin = verify(bundle, opendm_sha, py_asset=py_asset, py_sha256=py_sha256)
    engine_sha = pin["engine_commit"]
    env = {"PATH": os.environ.get("PATH", CHILD_PATH), "HOME": tempfile.gettempdir(), "LANG": "C.UTF-8",
           "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1"}

    # 1. The interpreter, at the prefix its RUNPATH names.
    _fresh(py_prefix)
    py_prefix.mkdir(parents=True)
    _safe_extract(bundle / py_asset, py_prefix)
    py = py_prefix / "bin" / "python3.11"
    got = _run([str(py), "-I", "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
               env={"PATH": CHILD_PATH}).strip()
    if got != ".".join(map(str, py_version)):
        raise Refused(f"the bundled interpreter says {got}, not {py_version}")

    # 2. The venv, and the engine at its pinned commit from the bundle (offline: --no-index, a local clone).
    _fresh(venv)
    _run([str(py), "-I", "-m", "venv", str(venv)], env=env)
    vpy = venv / "bin" / "python"
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "engine"
        src.mkdir()
        _safe_extract(bundle / "engine.tar", src)
        _run([str(vpy), "-I", "-m", "pip", "install", "--quiet", "--no-index", "--no-deps", "--no-build-isolation",
              str(src)], env=env)
    mark_vcs_install(venv, ENGINE_DIST, ENGINE_URL, engine_sha)

    # 3. opendm's source tree, on the venv's path.
    _fresh(opendm)
    opendm.mkdir(parents=True)
    _safe_extract(bundle / "opendm.tar", opendm, members=OPENDM_MEMBERS)
    site = Path(_run([str(vpy), "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                     env={"PATH": CHILD_PATH}).strip())
    (site / "opendm-src.pth").write_text(f"{opendm}\n")
    commit_file.unlink(missing_ok=True)
    commit_file.write_text(opendm_sha + "\n")


def _dist_info(venv: Path, dist: str) -> Path:
    norm = dist.replace("-", "_").lower()
    found = [p for p in venv.glob("lib/python*/site-packages/*.dist-info")
             if p.name[:-len(".dist-info")].lower().rsplit("-", 1)[0] == norm]
    if len(found) != 1:
        raise Refused(f"expected one {dist} install in {venv}, found {[p.name for p in found]}")
    return found[0]


def direct_url(url: str, commit: str) -> str:
    """Byte for byte what pip writes for `pip install "<dist> @ git+<url>@<commit>"` (PEP 610)."""
    return json.dumps({"url": url, "vcs_info": {"commit_id": commit, "requested_revision": commit, "vcs": "git"}},
                      sort_keys=True)


def mark_vcs_install(venv: Path, dist: str, url: str, commit: str) -> None:
    """Record `dist` as installed from git at `commit`, as pip does: direct_url.json and its RECORD line."""
    info = _dist_info(venv, dist)
    data = direct_url(url, commit).encode()
    (info / "direct_url.json").write_bytes(data)
    rel = f"{info.name}/direct_url.json"
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    rows = [r for r in (info / "RECORD").read_text().splitlines() if r and not r.startswith(rel + ",")]
    rows.append(f"{rel},sha256={digest},{len(data)}")
    (info / "RECORD").write_text("\n".join(rows) + "\n")


CHECK = r"""
import importlib.util, sys
mod = sys.argv[1]
if importlib.util.find_spec(mod) is None:
    sys.exit(f"module {mod} isn't importable")
from opendm.engine import pin
pin.verify()
print(f"ok: python {sys.version.split()[0]}, {mod} found, engine {pin.ENGINE_COMMIT[:12]} and rules pinned")
"""


def child_argv(gateway_json: Path) -> list[str]:
    try:
        cfg = json.loads(gateway_json.read_text())
    except (OSError, ValueError) as exc:
        raise Refused(f"can't read {gateway_json}: {exc}") from None
    argv = (cfg.get("demo") or {}).get("child_argv")
    if not (isinstance(argv, list) and len(argv) >= 3 and all(isinstance(a, str) for a in argv)
            and argv[1] == "-m" and os.path.isabs(argv[0])):
        raise Refused(f"demo.child_argv must be [<absolute python>, \"-m\", <module>, ...], not {argv!r}")
    return argv


def check_child(gateway_json: Path, *, as_user: str | None = None) -> str:
    """Run the check with child_argv's own interpreter, in an environment as bare as the child's."""
    argv = child_argv(gateway_json)
    if not os.access(argv[0], os.X_OK):
        raise Refused(f"demo.child_argv's interpreter {argv[0]} isn't executable")
    cmd = ["env", "-i", f"PATH={CHILD_PATH}", "LANG=C.UTF-8", "HOME=/nonexistent", argv[0], "-c", CHECK, argv[2]]
    if as_user:
        cmd = ["sudo", "-n", "-u", as_user, *cmd]
    with tempfile.TemporaryDirectory() as cwd:  # an empty cwd, so nothing but the install can be found
        os.chmod(cwd, 0o755)
        return _run(cmd, cwd=cwd).strip()


def main(argv: list[str]) -> int:
    try:
        if argv == ["python-pin"]:
            print(PY_RELEASE, PY_ASSET, PY_SHA256, PY_URL)
        elif len(argv) == 3 and argv[0] == "verify":
            pin = verify(Path(argv[1]), argv[2])
            print(f"demo_runtime: bundle ok: opendm {pin['opendm_commit']}, engine {pin['engine_commit']}")
        elif len(argv) == 3 and argv[0] == "install":
            install(Path(argv[1]), argv[2])
            print(f"demo_runtime: installed {PY_PREFIX}, {VENV} and {OPENDM} (opendm {argv[2]})")
        elif len(argv) in (2, 4) and argv[0] == "check-child":
            user = argv[3] if len(argv) == 4 and argv[2] == "--as" else None
            if len(argv) == 4 and not user:
                raise Refused("usage: check-child GATEWAY_JSON [--as USER]")
            print(f"demo_runtime: child: {check_child(Path(argv[1]), as_user=user)}")
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except Refused as exc:
        print(f"demo_runtime: REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
