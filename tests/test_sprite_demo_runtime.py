"""CoS 5227: the demo child's runtime bundle (deploy/sprite/demo_runtime.py), setup.sh and pool_fill.sh with it.

The real install runs here with any local CPython 3.11 (CI's, or $SRD_TEST_PY311): a stand-in "interpreter tarball"
whose bin/python3.11 execs it, the engine from this repo, and a minimal opendm tree. With $OPENDM_REPO (a clone
of mischief-dev/opendm) it also runs opendm's own engine pin check against the installed result. With
$CPYTHON_TARBALL (the pinned asset itself) setup.sh and pool_fill.sh are run with a bundle that passes the real pins.
"""

from __future__ import annotations

import glob
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPRITE = REPO / "deploy/sprite"
spec = importlib.util.spec_from_file_location("demo_runtime", SPRITE / "demo_runtime.py")
DR = importlib.util.module_from_spec(spec)
spec.loader.exec_module(DR)

ODM = "b" * 40
ENGINE = "eb20396b6a1af9799bdebaba27ecf7f24aab6d2a"  # opendm's engine.lock pin
FAKE_ASSET = "python-test.tar.gz"


def _py311() -> str | None:
    if sys.version_info[:2] == (3, 11):
        return sys.executable
    for c in [os.environ.get("SRD_TEST_PY311", ""), shutil.which("python3.11") or "",
              *sorted(glob.glob(os.path.expanduser("~/.local/share/uv/python/cpython-3.11.*/bin/python3.11")))]:
        if c and os.access(c, os.X_OK):
            return c
    return None


def _tar(path: Path, files: dict[str, bytes], modes: dict[str, int] | None = None) -> None:
    with tarfile.open(path, "w:gz" if path.name.endswith(".gz") else "w") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = (modes or {}).get(name, 0o644)
            tf.addfile(ti, io.BytesIO(data))


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _pin(bundle: Path, asset: str, odm: str = ODM, engine: str = ENGINE) -> None:
    files = {n: _sha(bundle / n) for n in ("opendm.tar", "engine.tar", asset)}
    (bundle / "PIN").write_text(json.dumps({"opendm_commit": odm, "engine_commit": engine, "files": files,
                                            "python": {"asset": asset, "sha256": files[asset]}}))


MINI_OPENDM = {
    "opendm/__init__.py": b"",
    "opendm/demo/__init__.py": b"",
    "opendm/demo/child.py": b"print('child')\n",
    "opendm/engine/__init__.py": b"",
    # The same read opendm's engine/pin.py makes (installed_commit), against the same pinned commit.
    "opendm/engine/pin.py": (
        b"import json\nfrom importlib import metadata\n"
        b"ENGINE_COMMIT = '" + ENGINE.encode() + b"'\n"
        b"def verify():\n"
        b"    info = json.loads(metadata.distribution('opendm-engine').read_text('direct_url.json'))\n"
        b"    if info['vcs_info']['commit_id'] != ENGINE_COMMIT:\n"
        b"        raise RuntimeError('the engine must be installed from commit ' + ENGINE_COMMIT)\n"),
    "modules/lamplighters-vault/module.json": b"{}",
    "LICENSE": b"x",
}


def _bundle(tmp: Path, py: str, opendm_files: dict[str, bytes] = MINI_OPENDM) -> tuple[Path, str]:
    """A bundle that matches its PIN, whose interpreter execs `py`; returns it and the interpreter's sha256."""
    b = tmp / "bundle"
    b.mkdir()
    _tar(b / FAKE_ASSET, {"bin/python3.11": f'#!/bin/sh\nexec "{py}" "$@"\n'.encode()}, {"bin/python3.11": 0o755})
    _tar(b / "opendm.tar", opendm_files)
    eng = subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", "HEAD", "pyproject.toml", "README.md",
                          "src"], capture_output=True, check=True).stdout
    (b / "engine.tar").write_bytes(eng)
    _pin(b, FAKE_ASSET)
    return b, _sha(b / FAKE_ASSET)


class TheBundleIsChecked(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.b = self.tmp / "b"
        self.b.mkdir()
        _tar(self.b / FAKE_ASSET, {"bin/python3.11": b"#!/bin/sh\n"})
        _tar(self.b / "opendm.tar", MINI_OPENDM)
        _tar(self.b / "engine.tar", {"pyproject.toml": b""})
        _pin(self.b, FAKE_ASSET)
        self.kw = {"py_asset": FAKE_ASSET, "py_sha256": _sha(self.b / FAKE_ASSET)}

    def refused(self, msg: str, sha: str = ODM, **kw) -> None:
        with self.assertRaises(DR.Refused) as cm:
            DR.verify(self.b, sha, **{**self.kw, **kw})
        self.assertIn(msg, str(cm.exception))

    def test_a_matching_bundle_passes(self) -> None:
        self.assertEqual(DR.verify(self.b, ODM, **self.kw)["engine_commit"], ENGINE)

    def test_the_pinned_interpreter_is_the_ci_runners_build(self) -> None:
        self.assertEqual((DR.PY_RELEASE, DR.PY_ASSET, DR.PY_SHA256),
                         ("3.11.18-40260280589", "python-3.11.18-linux-26.04-x64.tar.gz",
                          "0a446ea4a20256d83f10c38f05707e6028a8ecd462abcf2e89ee48fc0c3e32e7"))
        self.assertEqual(DR.PY_PREFIX, Path("/opt/hostedtoolcache/Python/3.11.18/x64"))  # its RUNPATH's prefix
        self.refused("must hold exactly", py_asset=DR.PY_ASSET, py_sha256=DR.PY_SHA256)  # setup's own pins

    def test_another_opendm_commit_is_refused(self) -> None:
        self.refused("not the pinned", sha="c" * 40)
        self.refused("full 40-hex", sha="abc")

    def test_a_changed_or_extra_file_is_refused(self) -> None:
        with open(self.b / "engine.tar", "ab") as f:
            f.write(b"x")
        self.refused("engine.tar is")
        _pin(self.b, FAKE_ASSET)
        (self.b / "extra").write_text("x")
        self.refused("must hold exactly")

    def test_another_interpreter_is_refused(self) -> None:
        self.refused("isn't the pinned", py_sha256="0" * 64)

    def test_the_cli_says_refused(self) -> None:
        r = subprocess.run([sys.executable, str(SPRITE / "demo_runtime.py"), "verify", str(self.b), ODM],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("demo_runtime: REFUSED:", r.stderr)

    def test_an_archive_cant_write_outside_its_directory(self) -> None:
        bad = self.tmp / "bad.tar"
        _tar(bad, {"../escape": b"x"})
        with self.assertRaises(DR.Refused):
            DR._safe_extract(bad, self.tmp / "dest")
        self.assertFalse((self.tmp / "escape").exists())

    def test_child_argv_must_be_an_absolute_python_dash_m(self) -> None:
        cfg = self.tmp / "g.json"
        for argv in (None, ["python", "-m", "x"], ["/p", "x.py"], ["/p", "-m"]):
            cfg.write_text(json.dumps({"demo": {"child_argv": argv}}))
            with self.assertRaises(DR.Refused):
                DR.child_argv(cfg)


class DirectUrlIsWhatPipWrites(unittest.TestCase):
    # Captured from pip 26.3: pip install "opendm-engine @ git+file:///.../agent-srd-main@535280a..." (CoS 5249).
    PIP = (b'{"url": "file:///home/pshouse/Work/agent-srd-main", "vcs_info": {"commit_id": '
           b'"535280a31a0e5a76e8216d048cc677190a0b4866", "requested_revision": '
           b'"535280a31a0e5a76e8216d048cc677190a0b4866", "vcs": "git"}}')

    def test_same_bytes_as_pip(self) -> None:
        got = DR.direct_url("file:///home/pshouse/Work/agent-srd-main", "535280a31a0e5a76e8216d048cc677190a0b4866")
        self.assertEqual(got.encode(), self.PIP)

    def test_the_record_line_is_replaced_with_the_new_hash(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        info = tmp / "lib/python3.11/site-packages/opendm_engine-0.4.0.dist-info"
        info.mkdir(parents=True)
        (info / "direct_url.json").write_text('{"dir_info": {}, "url": "file:///tmp/x"}')
        (info / "RECORD").write_text("a.py,sha256=x,1\nopendm_engine-0.4.0.dist-info/direct_url.json,sha256=old,9\n")
        DR.mark_vcs_install(tmp, "opendm-engine", DR.ENGINE_URL, ENGINE)
        rows = (info / "RECORD").read_text().splitlines()
        self.assertEqual(len(rows), 2)
        data = (info / "direct_url.json").read_bytes()
        self.assertEqual(json.loads(data)["url"], "https://github.com/mischief-dev/opendm-engine")
        import base64
        want = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        self.assertEqual(rows[1], f"opendm_engine-0.4.0.dist-info/direct_url.json,sha256={want},{len(data)}")


@unittest.skipUnless(_py311(), "no CPython 3.11 here (set $SRD_TEST_PY311)")
class TheRealInstall(unittest.TestCase):
    """Offline, from the bundle, into temp prefixes; then the child check in a bare environment."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.py = _py311()
        cls.ver = tuple(int(x) for x in subprocess.run(
            [cls.py, "-c", "import sys; print(*sys.version_info[:3])"], capture_output=True, text=True,
            check=True).stdout.split())

    def install(self, opendm_files: dict[str, bytes] = MINI_OPENDM) -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        b, digest = _bundle(tmp, self.py, opendm_files)
        venv, odm = tmp / "opt/venv", tmp / "opt/opendm"
        DR.install(b, ODM, py_prefix=tmp / "toolcache/x64", venv=venv, opendm=odm, commit_file=tmp / "opt/COMMIT",
                   py_asset=FAKE_ASSET, py_sha256=digest, py_version=self.ver)
        self.assertEqual((tmp / "opt/COMMIT").read_text(), ODM + "\n")
        cfg = tmp / "gateway.json"
        cfg.write_text(json.dumps({"demo": {"child_argv": [str(venv / "bin/python"), "-m", "opendm.demo.child"]}}))
        return venv, cfg

    def test_the_engine_reads_as_a_git_install_of_the_pinned_commit_and_the_child_is_found(self) -> None:
        venv, cfg = self.install()
        info = DR._dist_info(venv, "opendm-engine")
        self.assertEqual(json.loads((info / "direct_url.json").read_text()),
                         {"url": "https://github.com/mischief-dev/opendm-engine",
                          "vcs_info": {"commit_id": ENGINE, "requested_revision": ENGINE, "vcs": "git"}})
        self.assertIn("ok: python", DR.check_child(cfg))
        r = subprocess.run([str(venv / "bin/python"), "-I", "-m", "pip", "check"], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_different_engine_commit_fails_the_pin_check(self) -> None:
        venv, cfg = self.install()
        DR.mark_vcs_install(venv, "opendm-engine", DR.ENGINE_URL, "d" * 40)
        with self.assertRaises(DR.Refused) as cm:
            DR.check_child(cfg)
        self.assertIn("the engine must be installed from commit", str(cm.exception))

    def test_a_missing_module_fails_the_child_check(self) -> None:
        venv, cfg = self.install()
        cfg.write_text(json.dumps({"demo": {"child_argv": [str(venv / "bin/python"), "-m", "opendm.demo.nope"]}}))
        with self.assertRaises(DR.Refused) as cm:
            DR.check_child(cfg)
        self.assertIn("isn't importable", str(cm.exception))

    @unittest.skipUnless(os.environ.get("OPENDM_REPO"), "set $OPENDM_REPO to a clone of mischief-dev/opendm")
    def test_opendms_own_pin_check_accepts_the_install_and_rejects_another_commit(self) -> None:
        repo = os.environ["OPENDM_REPO"]
        raw = subprocess.run(["git", "-C", repo, "archive", "--format=tar", "HEAD", *DR.OPENDM_MEMBERS],
                             capture_output=True, check=True).stdout
        files = {}
        with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
            for m in tf.getmembers():
                if m.isfile():
                    files[m.name] = tf.extractfile(m).read()
        venv, cfg = self.install(files)
        self.assertIn(f"engine {ENGINE[:12]} and rules pinned", DR.check_child(cfg))  # the real pin.verify()
        DR.mark_vcs_install(venv, "opendm-engine", DR.ENGINE_URL, "d" * 40)
        with self.assertRaises(DR.Refused) as cm:
            DR.check_child(cfg)
        self.assertIn("EnginePinError", str(cm.exception))


DEMO_CFG = {"data_dir": "/srv/srd-playtest/data", "provider": {"auth": "none", "api": "gemini"},
            "demo": {"child_argv": ["/opt/srd-playtest/venv/bin/python", "-m", "opendm.demo.child"]}}


class SetupAndPoolFill(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.d = self.tmp / "sprite"
        shutil.copytree(SPRITE, self.d)
        (self.tmp / "app.tar").write_bytes(b"")
        self.cfg = self.tmp / "gateway.json"
        self.cfg.write_text(json.dumps(DEMO_CFG))

    def setup_sh(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.d / "setup.sh"), str(self.tmp / "app.tar"), str(self.cfg), "a" * 40,
                               *extra], capture_output=True, text=True, env={**os.environ, "DRY_RUN": "1"},
                              timeout=60)

    def real_bundle(self) -> Path:
        src = os.environ.get("CPYTHON_TARBALL")
        if not src:
            self.skipTest("set $CPYTHON_TARBALL to the pinned python-3.11.18-linux-26.04-x64.tar.gz")
        b = self.tmp / "bundle"
        b.mkdir()
        os.link(src, b / DR.PY_ASSET) if os.stat(src).st_dev == os.stat(self.tmp).st_dev else \
            shutil.copy(src, b / DR.PY_ASSET)
        _tar(b / "opendm.tar", MINI_OPENDM)
        _tar(b / "engine.tar", {"pyproject.toml": b""})
        _pin(b, DR.PY_ASSET)
        return b

    def test_a_demo_config_without_a_bundle_is_refused(self) -> None:
        p = self.setup_sh()
        self.assertEqual(p.returncode, 1)
        self.assertIn("pass the demo bundle", p.stderr)

    def test_a_bundle_that_fails_its_pins_is_refused_before_anything_is_installed(self) -> None:
        b = self.tmp / "bundle"
        b.mkdir()
        p = self.setup_sh(str(b), ODM)
        self.assertEqual(p.returncode, 1)
        self.assertIn("doesn't match its pins", p.stderr)
        self.assertNotIn("useradd", p.stdout)

    def test_a_bundle_without_a_demo_block_is_refused(self) -> None:
        self.cfg.write_text(json.dumps({k: v for k, v in DEMO_CFG.items() if k != "demo"}))
        p = self.setup_sh(str(self.tmp), ODM)
        self.assertIn("no demo block", p.stderr)

    def test_dry_run_installs_the_runtime_read_only_then_checks_the_child_as_srdgw(self) -> None:
        b = self.real_bundle()
        p = self.setup_sh(str(b), ODM)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = p.stdout
        order = ["--write-manifest", "demo_runtime.py install", "chown -R root:root /opt/hostedtoolcache",
                 "chmod -R u=rwX,go=rX /opt/srd-playtest/venv", "chmod 0444 /opt/srd-playtest/OPENDM_COMMIT",
                 "install -o root -g srdgw -m 0640", "check-child /opt/srd-playtest/gateway.json --as srdgw",
                 "--self-test"]
        idx = [out.index(s) for s in order]
        self.assertEqual(idx, sorted(idx), out)

    def test_pool_fill_pushes_the_bundle_and_passes_it_to_setup(self) -> None:
        b = self.real_bundle()
        root = self.tmp / "fake"
        (root / "sprites").mkdir(parents=True)
        (root / "bin").mkdir()
        (root / "bin/sprite").symlink_to(REPO / "tests/fixtures/fake_sprite.py")
        env = {**os.environ, "FAKE_SPRITE_ROOT": str(root), "PATH": f"{root / 'bin'}:{os.environ['PATH']}"}
        argv = ["bash", str(SPRITE / "pool_fill.sh"), "-o", "org", "-p", "demo-pool", "-n", "1", "-l", "pool=demo",
                str(self.tmp / "app.tar"), str(self.cfg), "a" * 40]
        r = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("pass the demo bundle", r.stderr)
        r = subprocess.run([*argv, str(b), ODM], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        log = [json.loads(x) for x in (root / "log.jsonl").read_text().splitlines()]
        push = next(c for c in log if c[:2] == ["file", "push"])
        self.assertIn(str(b), push)
        setup = next(c for c in log if c[0] == "exec" and "sprite/setup.sh" in c)
        self.assertEqual(setup[-2:], ["bundle", ODM])


if __name__ == "__main__":
    unittest.main()
