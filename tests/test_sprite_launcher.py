"""#189 (H1): the Sprite launcher fails closed on every check, and setup.sh installs only the pinned launcher.

No root, no Sprite: every OS touchpoint goes through the launcher's Host seam, faked here.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from tests.helpers import REPO_ROOT

SPRITE_DIR = REPO_ROOT / "deploy" / "sprite"
GOOD_STATUS = "Name:\tpython3\nCapInh:\t0000000000000000\nCapPrm:\t0000000000000000\nCapEff:\t0000000000000000\n" \
              "CapBnd:\t0000000000000000\nCapAmb:\t0000000000000000\nNoNewPrivs:\t1\n"


def load():
    spec = importlib.util.spec_from_file_location("srd_playtest_launch", SPRITE_DIR / "srd_playtest_launch.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["srd_playtest_launch"] = mod  # @dataclass needs the module registered
    spec.loader.exec_module(mod)
    return mod


L = load()


class FakeHost(L.Host):
    """Real files under a temp dir for content; ownership, modes and the rest of the OS are faked."""

    def __init__(self, tmp: Path, **kw: Any) -> None:
        super().__init__()
        self.tmp = tmp
        self.euid, self.egid = kw.pop("euid", 0), kw.pop("egid", 0)
        self.geteuid, self.getegid = (lambda: self.euid), (lambda: self.egid)
        self.environ = kw.pop("environ", dict(L.MIN_ENV))
        self.which = lambda name: f"/usr/bin/{name}"
        self.owners: dict[str, tuple[int, int, int]] = {}  # path -> (uid, gid, mode incl. type)
        self.cmds: list[list[str]] = []
        self.cmd_results: dict[str, tuple[int, str]] = {"sudo -n true": (1, "sudo: a password is required"),
                                                          **kw.pop("cmd_results", {})}
        self.status = kw.pop("status", GOOD_STATUS)
        self.dns = kw.pop("dns", {L.ALLOWED_EGRESS: True, L.EGRESS_CANARY: False})
        self.sock_ok = kw.pop("sock_ok", False)
        self.writable = kw.pop("writable", set())
        self.users = kw.pop("users", {L.USER: SimpleNamespace(pw_uid=10001, pw_gid=10001)})
        self.groups = kw.pop("groups", {"srdgw": [], "sudo": ["sprite"]})
        self.sprite_listing = kw.pop("sprite_listing", [])
        self.sprite_exists = kw.pop("sprite_exists", True)
        self.sprite_unlistable = kw.pop("sprite_unlistable", False)
        self.rcode = kw.pop("rcode", getattr(L, "DNS_REFUSED", 5))
        self.raw_ip_ok = kw.pop("raw_ip_ok", False)
        self.rcodes: dict[str, int | None] = kw.pop("rcodes", {})
        self.dns_queries: list[str] = []
        self.procs = kw.pop("procs", [(1, 10001, "mnt:[42]"), (7, 10001, "mnt:[42]")])
        self.mntns = kw.pop("mntns", "mnt:[42]")

    def run(self, argv: list[str], timeout: float = 30) -> tuple[int, str]:
        self.cmds.append(argv)
        for prefix, result in self.cmd_results.items():
            if " ".join(argv).startswith(prefix):
                return result
        return 0, ""

    def stat(self, path: Path) -> Any:
        if str(path) in self.owners:
            uid, gid, mode = self.owners[str(path)]
            return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=mode)
        real = os.lstat(path)
        return SimpleNamespace(st_uid=0, st_gid=0, st_mode=(real.st_mode & ~0o022))

    def listdir(self, path: Path) -> list[str]:
        if path == L.SPRITE_DIR:
            if self.sprite_unlistable:
                raise PermissionError(13, "Permission denied")
            return list(self.sprite_listing)
        return os.listdir(path)

    def dns_rcode(self, name: str, timeout: float = 3.0) -> int | None:
        self.dns_queries.append(name)
        return self.rcodes.get(name, self.rcode)

    def tcp_connect(self, ip: str, port: int, timeout: float = 3.0) -> bool:
        return self.raw_ip_ok

    def processes(self) -> list[tuple[int, int, str | None]]:
        return list(self.procs)

    def own_mntns(self) -> str | None:
        return self.mntns

    def exists(self, path: Path) -> bool:
        if path == L.SPRITE_DIR:
            return self.sprite_exists
        if path == L.API_SOCK:
            return bool(self.sprite_listing) and "api.sock" in self.sprite_listing
        return os.path.lexists(path)

    def access_w(self, path: Path) -> bool:
        return str(path) in self.writable

    def resolves(self, host: str) -> bool:
        return self.dns.get(host, False)

    def unix_connect(self, path: Path) -> bool:
        return self.sock_ok

    def proc_status(self) -> str:
        return self.status

    def getpwnam(self, name: str) -> Any:
        if name not in self.users:
            raise KeyError(name)
        return self.users[name]

    def group_members(self) -> dict[str, list[str]]:
        return self.groups


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.app = self.tmp / "app"
        (self.app / "bin").mkdir(parents=True)
        (self.app / "bin" / "srd-gateway").write_text("#!/usr/bin/env python3\n")
        (self.app / "src.py").write_text("print('hi')\n")
        self.manifest = self.tmp / "app.manifest.sha256"

    def expect(self, code: str, fn, *a, **kw) -> L.LaunchError:
        with self.assertRaises(L.LaunchError) as cm:
            fn(*a, **kw)
        self.assertEqual(cm.exception.code, code, cm.exception.message)
        return cm.exception


class TestRootSide(Base):
    def test_not_root_is_refused_and_names_the_probe_unknown(self) -> None:
        err = self.expect("E_NOT_ROOT", L.check_root, FakeHost(self.tmp, euid=1000))
        self.assertIn("probe unknown", err.hint)

    def test_manifest_detects_changed_extra_and_missing_files(self) -> None:
        h = FakeHost(self.tmp)
        L.write_manifest(h, self.app, self.manifest)
        L.check_manifest(h, self.app, self.manifest)
        (self.app / "src.py").write_text("print('evil')\n")
        self.expect("E_CODE_TAMPERED", L.check_manifest, h, self.app, self.manifest)
        L.write_manifest(h, self.app, self.manifest)
        (self.app / "extra.py").write_text("")
        self.expect("E_CODE_TAMPERED", L.check_manifest, h, self.app, self.manifest)
        (self.app / "extra.py").unlink()
        (self.app / "src.py").unlink()
        self.expect("E_CODE_TAMPERED", L.check_manifest, h, self.app, self.manifest)
        os.chmod(self.manifest, 0o644)
        self.manifest.write_text("nothex  src.py\n")
        self.expect("E_CODE_TAMPERED", L.check_manifest, h, self.app, self.manifest)

    def test_code_must_be_root_owned_and_not_group_writable(self) -> None:
        h = FakeHost(self.tmp)
        b = [self.app / "bin" / "srd-gateway"]
        L.check_code_perms(h, self.app, binaries=b)
        h.owners[str(self.app / "src.py")] = (10001, 10001, stat.S_IFREG | 0o644)
        self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=b)
        h.owners[str(self.app / "src.py")] = (0, 0, stat.S_IFREG | 0o664)
        self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=b)
        h.owners.pop(str(self.app / "src.py"))
        self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=[self.tmp / "missing" / "python3"])

    def test_every_directory_under_app_and_up_the_exec_chain_is_checked(self) -> None:
        """#203 MF3: directories, not just files."""
        h = FakeHost(self.tmp)
        binary = self.app / "bin" / "srd-gateway"
        L.check_code_perms(h, self.app, binaries=[binary])
        h.owners[str(self.app / "bin")] = (0, 0, stat.S_IFDIR | 0o775)  # a group-writable dir under APP
        self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=[binary])
        h.owners.pop(str(self.app / "bin"))
        h.owners[str(self.tmp)] = (10001, 10001, stat.S_IFDIR | 0o755)  # an ancestor owned by srdgw
        self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=[binary])
        h.owners.pop(str(self.tmp))
        interp = self.tmp / "py" / "bin" / "python3"
        interp.parent.mkdir(parents=True)
        interp.write_text("")
        h.owners[str(self.tmp / "py")] = (0, 0, stat.S_IFDIR | 0o777)  # a writable dir above the interpreter
        self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=[interp])

    def test_a_symlink_under_app_is_refused_even_a_directory_one(self) -> None:
        """#203 r2 MF2(a): os.walk never descends a symlinked directory, so it must be refused, not skipped."""
        h = FakeHost(self.tmp)
        b = [self.app / "bin" / "srd-gateway"]
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        (self.app / "lib").symlink_to(outside, target_is_directory=True)
        err = self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=b)
        self.assertIn("symlink", err.message)
        (self.app / "lib").unlink()
        (self.app / "f.py").symlink_to(outside / "x.py")
        self.expect("E_CODE_PERMS", L.check_code_perms, h, self.app, binaries=b)

    def _config(self, **over: Any) -> Path:
        cfg = {"data_dir": str(L.DATA), "client_ip_header": None,
               "provider": {"auth": "none", "api": "gemini", "model": "gemini-4-neon"}}
        for k, v in over.items():
            if k == "provider":
                cfg["provider"].update(v)
            else:
                cfg[k] = v
        p = self.tmp / "gateway.json"
        p.write_text(json.dumps(cfg))
        return p

    def test_config_rules(self) -> None:
        h = FakeHost(self.tmp)
        p = self._config()
        h.owners[str(p)] = (0, 10001, stat.S_IFREG | 0o640)
        L.check_config(h, p)
        for label, over, own in (
            ("mode", {}, (0, 10001, stat.S_IFREG | 0o644)),
            ("owner", {}, (10001, 10001, stat.S_IFREG | 0o640)),
            ("bearer", {"provider": {"auth": "bearer"}}, None),
            ("key env", {"provider": {"api_key_env": "GEMINI_KEY"}}, None),
            ("client ip", {"client_ip_header": "X-Real-IP"}, None),
            ("data dir", {"data_dir": "/tmp/elsewhere"}, None),
        ):
            with self.subTest(label):
                p = self._config(**over)
                h.owners[str(p)] = own or (0, 10001, stat.S_IFREG | 0o640)
                self.expect("E_CONFIG", L.check_config, h, p)

    def test_data_dir_must_be_srdgw_0700(self) -> None:
        h = FakeHost(self.tmp)
        d = self.tmp / "data"
        d.mkdir()
        h.owners[str(d)] = (10001, 10001, stat.S_IFDIR | 0o700)
        L.check_data_dir(h, d)
        h.owners[str(d)] = (10001, 10001, stat.S_IFDIR | 0o750)
        self.expect("E_DATA_PERMS", L.check_data_dir, h, d)
        self.expect("E_DATA_PERMS", L.check_data_dir, h, self.tmp / "missing")

    def test_user_rules(self) -> None:
        L.check_user(FakeHost(self.tmp))
        self.expect("E_USER", L.check_user, FakeHost(self.tmp, users={}))
        self.expect("E_USER", L.check_user,
                    FakeHost(self.tmp, users={L.USER: SimpleNamespace(pw_uid=1001, pw_gid=1001)}))
        self.expect("E_USER", L.check_user, FakeHost(self.tmp, groups={"sudo": ["sprite", "srdgw"]}))

    def test_egress_policy_must_allow_exactly_api_sprites_dev(self) -> None:
        h = FakeHost(self.tmp)
        p = self.tmp / "network.json"
        p.write_text((SPRITE_DIR / "network-policy.json").read_text())
        L.check_egress_policy(h, p)
        for rules in ([], [{"include": "defaults"}, {"action": "allow", "domain": "api.sprites.dev"}],
                      [{"action": "allow", "domain": "*"}],
                      [{"action": "allow", "domain": "api.sprites.dev"}, {"action": "allow", "domain": "x.io"}]):
            with self.subTest(rules=rules):
                p.write_text(json.dumps({"rules": rules}))
                self.expect("E_EGRESS_POLICY", L.check_egress_policy, h, p)
        p.write_text("{not json")
        self.expect("E_EGRESS_POLICY", L.check_egress_policy, h, p)

    # #207 B1: Sprites 0.0.5 doesn't expose /.sprite/policy/network.json. Each test below fails on 56b4d9a.

    def test_present_policy_file_is_the_proof_and_a_mismatch_refuses_even_if_the_probe_would_pass(self) -> None:
        h = FakeHost(self.tmp)
        p = self.tmp / "network.json"
        p.write_text((SPRITE_DIR / "network-policy.json").read_text())
        self.assertEqual(L.check_egress_policy(h, p), "policy-file")
        p.write_text(json.dumps({"rules": [{"include": "defaults"}]}))
        self.expect("E_EGRESS_POLICY", L.check_egress_policy, h, p)
        self.assertEqual(h.dns_queries, [], "a present file never falls back to the probe")

    def test_absent_policy_file_with_a_passing_probe_passes(self) -> None:
        h = FakeHost(self.tmp, rcodes={L.EGRESS_CANARY: L.DNS_NXDOMAIN})
        self.assertEqual(L.check_egress_policy(h, self.tmp / "absent.json"), "probe")
        self.assertEqual(h.dns_queries, ["example.com", "generativelanguage.googleapis.com"])

    def test_absent_policy_file_with_a_resolving_domain_refuses(self) -> None:
        for name in ("example.com", "generativelanguage.googleapis.com"):
            with self.subTest(resolves=name):
                err = self.expect("E_EGRESS_OPEN", L.check_egress_policy, FakeHost(self.tmp, rcodes={name: 0}),
                                  self.tmp / "absent.json")
                self.assertIn("absent", err.message)
        self.expect("E_EGRESS_OPEN", L.check_egress_policy, FakeHost(self.tmp, raw_ip_ok=True), self.tmp / "absent.json")
        for rcode in (None, 2):  # timeout, SERVFAIL
            with self.subTest(rcode=rcode):
                self.expect("E_EGRESS_UNPROVEN", L.check_egress_policy,
                            FakeHost(self.tmp, rcodes={"generativelanguage.googleapis.com": rcode}),
                            self.tmp / "absent.json")
        self.expect("E_EGRESS_BLOCKED", L.check_egress_policy, FakeHost(self.tmp, dns={}), self.tmp / "absent.json")

    def test_policy_file_read_errors_other_than_enoent_refuse_without_probing(self) -> None:
        h = FakeHost(self.tmp)
        p = self.tmp / "network.json"
        p.write_text((SPRITE_DIR / "network-policy.json").read_text())
        with mock.patch.object(h, "read_bytes", side_effect=PermissionError(13, "Permission denied")):
            err = self.expect("E_EGRESS_POLICY", L.check_egress_policy, h, p)
        self.assertIn("EACCES", err.message)
        dangling = self.tmp / "dangling.json"
        dangling.symlink_to(self.tmp / "nowhere.json")  # ENOENT on open, but the path exists: not "absent"
        self.expect("E_EGRESS_POLICY", L.check_egress_policy, h, dangling)
        self.assertEqual(h.dns_queries, [])

    def test_check_egress_policy_cli_prints_the_proof_path(self) -> None:
        h = FakeHost(self.tmp)
        with mock.patch.object(L, "NETWORK_POLICY", self.tmp / "absent.json"), \
                mock.patch.object(L.check_egress_policy, "__defaults__", (self.tmp / "absent.json",)), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(L.main(["--check-egress-policy"], h), 0)
        self.assertIn("egress proof: behavioural probe", out.getvalue())
        bad = FakeHost(self.tmp, rcodes={"example.com": 0})
        with mock.patch.object(L.check_egress_policy, "__defaults__", (self.tmp / "absent.json",)), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(L.main(["--check-egress-policy"], bad), L.EX_CONFIG)
        self.assertIn("[E_EGRESS_OPEN]", err.getvalue())

    def test_hiding_sprite_dir(self) -> None:
        h = FakeHost(self.tmp)
        L.hide_sprite_dir(h)
        self.assertEqual(h.cmds[0][:3], ["mount", "-t", "tmpfs"])
        self.assertIn("ro,nosuid,nodev,noexec,size=4k,mode=000", h.cmds[0])
        err = self.expect("E_HIDE_FAILED", L.hide_sprite_dir,
                          FakeHost(self.tmp, cmd_results={"mount": (32, "permission denied")}))
        self.assertIn("probe unknown", err.hint)
        self.expect("E_HIDE_FAILED", L.hide_sprite_dir, FakeHost(self.tmp, sprite_listing=["api.sock"]))
        # #203 MF1: a missing or unlistable /.sprite is refused, never silently skipped.
        h2 = FakeHost(self.tmp, sprite_exists=False)
        self.expect("E_HIDE_FAILED", L.hide_sprite_dir, h2)
        self.assertEqual(h2.cmds, [], "nothing mounted")
        h3 = FakeHost(self.tmp, sprite_unlistable=True)
        self.expect("E_HIDE_FAILED", L.hide_sprite_dir, h3)
        self.assertEqual(h3.cmds, [])


class TestInnerChecks(Base):
    def _ok(self, **kw: Any) -> FakeHost:
        return FakeHost(self.tmp, euid=10001, egid=10001, **kw)

    def test_all_good(self) -> None:
        self.assertEqual(L.inner_checks(self._ok(), scan_paths=(self.app,)), [])

    def test_each_failure_is_named(self) -> None:
        key = b"AIza" + b"A" * 35
        cases = {
            "E_STILL_PRIVILEGED": dict(euid=0),
            "E_CAPS": dict(status=GOOD_STATUS.replace("CapEff:\t0000000000000000", "CapEff:\t0000000000000400")),
            "E_CAPS ": dict(status=GOOD_STATUS.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0")),
            "E_SUDO_WORKS": dict(cmd_results={"sudo -n true": (0, "")}),
            "E_API_SOCK": dict(sprite_listing=["api.sock"]),
            "E_API_SOCK ": dict(sock_ok=True),
            "E_CODE_WRITABLE": dict(writable={str(L.APP)}),
            "E_KEY_IN_ENV": dict(environ={**L.MIN_ENV, "GEMINI_API_KEY": "x"}),
            "E_EGRESS_OPEN": dict(rcode=0),
            "E_EGRESS_OPEN ": dict(raw_ip_ok=True),
            "E_EGRESS_UNPROVEN": dict(rcode=None),
            "E_EGRESS_UNPROVEN ": dict(rcode=2),  # SERVFAIL proves nothing
            "E_EGRESS_BLOCKED": dict(dns={L.ALLOWED_EGRESS: False, L.EGRESS_CANARY: False}),
            "E_FOREIGN_NS": dict(procs=[(1, 10001, "mnt:[42]"), (99, 10001, "mnt:[1]")]),
            "E_FOREIGN_NS ": dict(mntns=None),
        }
        for code, kw in cases.items():
            with self.subTest(code):
                base = dict(euid=10001, egid=10001)
                base.update(kw)
                h = FakeHost(self.tmp, cmd_results=base.pop("cmd_results", {"sudo -n true": (1, "")}), **base)
                self.assertIn(code.strip(), L.inner_checks(h, scan_paths=(self.app,)))
        (self.app / "leak.txt").write_bytes(b"key=" + key)
        self.assertIn("E_KEY_IN_FILES", L.inner_checks(self._ok(), scan_paths=(self.app,)))

    def test_no_egress_mode_skips_the_dns_probe(self) -> None:
        h = self._ok(dns={}, rcode=None, raw_ip_ok=True)
        self.assertEqual(L.inner_checks(h, egress=False, scan_paths=(self.app,)), [])

    def test_egress_needs_positive_proof(self) -> None:
        """#203 MF2: only REFUSED/NXDOMAIN plus a failed raw-IP connect proves egress is closed."""
        for rcode in (L.DNS_REFUSED, L.DNS_NXDOMAIN):
            self.assertEqual(L.egress_checks(self._ok(rcode=rcode)), [], rcode)
        self.assertEqual(L.egress_checks(self._ok(rcode=None)), ["E_EGRESS_UNPROVEN"])
        self.assertEqual(L.egress_checks(self._ok(rcode=L.DNS_REFUSED, raw_ip_ok=True)), ["E_EGRESS_OPEN"])

    def test_a_same_uid_process_outside_the_namespace_is_refused(self) -> None:
        """#203 MF1: /proc/<pid>/root of a same-uid process in another mount namespace shows the real /.sprite."""
        h = self._ok(procs=[(1, 10001, "mnt:[42]"), (300, 10001, "mnt:[4026531841]"), (2, 0, "mnt:[1]")])
        self.assertIn("E_FOREIGN_NS", L.inner_checks(h, scan_paths=(self.app,)))
        h = self._ok(procs=[(1, 10001, "mnt:[42]"), (2, 0, "mnt:[1]")])  # other uids don't matter
        self.assertNotIn("E_FOREIGN_NS", L.inner_checks(h, scan_paths=(self.app,)))


TOOLS = {"python": Path("/usr/bin/python3.13"), "setpriv": Path("/usr/bin/setpriv")}


class TestOrchestration(Base):
    def _host_for_ns(self, inner_out: tuple[int, str]) -> FakeHost:
        h = FakeHost(self.tmp, cmd_results={"/usr/bin/setpriv": inner_out})
        return h

    def setUp(self) -> None:
        super().setUp()
        import signal

        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(k, v) for k, v in saved.items()])
        p = mock.patch.object(L, "resolve_tools", return_value=TOOLS)
        p.start()
        self.addCleanup(p.stop)

    def _patch_checks(self, **over: Any):
        kw = dict(check_manifest=lambda h: None, check_code_perms=lambda h, **k: None,
                  check_config=lambda h: None, check_data_dir=lambda h: None,
                  check_user=lambda h: None, check_egress_policy=lambda h: "probe")
        kw.update(over)
        return mock.patch.multiple(L, **kw)

    def test_self_test_mode_drops_with_setpriv_and_starts_nothing(self) -> None:
        h = self._host_for_ns((0, json.dumps({"failed": []})))
        with self._patch_checks(), mock.patch.object(L.os, "execve") as ex, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(L.in_namespace(h, "self-test", None), 0)
        ex.assert_not_called()
        drop = next(c for c in h.cmds if c[0] == "/usr/bin/setpriv")
        for flag in ("--reuid=10001", "--regid=10001", "--clear-groups", "--no-new-privs", "--inh-caps=-all",
                     "--bounding-set=-all"):
            self.assertIn(flag, drop)
        self.assertIn("--inner-check", drop)
        self.assertIn('"ok": true', out.getvalue())
        self.assertEqual(json.loads(out.getvalue().strip().splitlines()[-1])["egress_proof"], "probe")  # #207

    def test_serve_mode_runs_the_gateway_as_srdgw_under_a_pid1_init(self) -> None:
        h = self._host_for_ns((0, json.dumps({"failed": []})))
        with self._patch_checks(), mock.patch.object(L, "run_as_init", return_value=0) as init, \
                mock.patch.object(L.os, "execvpe") as ex:
            L.in_namespace(h, "serve", None)
        ex.assert_not_called()
        argv = init.call_args.args[0]
        self.assertEqual(argv[:len(L.drop_prefix(TOOLS))], L.drop_prefix(TOOLS))
        self.assertEqual(argv[0], "/usr/bin/setpriv", "the exact checked path, never a bare name")
        self.assertEqual(argv[len(L.drop_prefix(TOOLS))], "/usr/bin/python3.13")
        self.assertEqual(argv[-6:], ["--config", str(L.CONFIG), "serve", "--bind", "0.0.0.0", "--port", "8080"][-6:])

    def test_a_stop_during_the_checks_aborts_and_no_gateway_starts(self) -> None:
        """#203 r2 MF1: the handlers are in before the checks; a SIGTERM mid-checks means nothing starts."""
        import signal

        def config_check_with_a_stop(h: Any) -> None:
            os.kill(os.getpid(), signal.SIGTERM)  # the service is stopped while PID 1 is still checking

        h = self._host_for_ns((0, json.dumps({"failed": []})))
        with self._patch_checks(check_config=config_check_with_a_stop), \
                mock.patch.object(L, "run_as_init") as init, mock.patch.object(L.os, "execve") as ex:
            err = self.expect("E_STOPPED", L.in_namespace, h, "serve", None)
        init.assert_not_called()
        ex.assert_not_called()
        self.assertIn("not started", err.message)
        rc = None
        with self._patch_checks(check_config=config_check_with_a_stop), mock.patch.object(L, "run_as_init"), \
                redirect_stderr(io.StringIO()) as e:
            rc = L.main(["--in-ns"], h)
        self.assertNotEqual(rc, 0)
        self.assertIn("E_STOPPED", e.getvalue())

    def test_a_stop_racing_popen_is_forwarded_right_after_it(self) -> None:
        import signal

        sent: list[int] = []
        stop = L.StopState()
        child = SimpleNamespace(pid=50, send_signal=lambda sig: sent.append(sig))

        def popen(argv: list[str], env: dict[str, str]) -> Any:
            stop.handler(signal.SIGTERM, None)  # arrives while the child is being spawned
            return child

        rc = L.run_as_init(["/usr/bin/setpriv", "x"], stop, popen=popen, waitpid=lambda p, f: (50, 0))
        self.assertEqual(rc, 0)
        self.assertEqual(sent, [signal.SIGINT])

    def test_the_checked_paths_are_the_execd_paths(self) -> None:
        """#203 r2 MF2(b): setpriv and the interpreter are resolved once, checked, and exec'd by that exact path."""
        seen: dict[str, Any] = {}
        h = self._host_for_ns((0, json.dumps({"failed": []})))
        with self._patch_checks(check_code_perms=lambda h, **k: seen.update(k)), \
                mock.patch.object(L, "run_as_init") as init:
            L.in_namespace(h, "serve", None)
        self.assertEqual(set(map(str, seen["binaries"])) & {"/usr/bin/setpriv", "/usr/bin/python3.13"},
                         {"/usr/bin/setpriv", "/usr/bin/python3.13"})
        argv = init.call_args.args[0]
        self.assertEqual(argv[0], "/usr/bin/setpriv")
        self.assertIn("/usr/bin/python3.13", argv)
        self.assertTrue(all(c[0].startswith("/") for c in h.cmds if "setpriv" in c[0]))

    def test_resolve_tools_returns_absolute_real_paths(self) -> None:
        mock.patch.stopall()
        tools = L.resolve_tools()
        for k in ("python", "setpriv"):
            self.assertTrue(tools[k].is_absolute(), k)
            self.assertEqual(str(tools[k]), os.path.realpath(tools[k]))

    def test_the_namespace_is_mount_and_pid_with_its_own_proc(self) -> None:
        """#203 MF1: a new PID namespace (and /proc) so no outside process is visible or reachable."""
        argv = L.unshare_argv(["--self-test"])
        for flag in ("--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc", "--kill-child=SIGTERM"):
            self.assertIn(flag, argv)
        self.assertLess(argv.index("--mount-proc"), argv.index("--"))

    def test_init_reaps_orphans_and_turns_sigterm_into_the_gateways_clean_sigint(self) -> None:
        import signal

        sent: list[int] = []
        child = SimpleNamespace(pid=50, send_signal=lambda sig: sent.append(sig))
        events = iter([(77, 0), (50, 3 << 8)])  # an orphan, then the gateway exiting 3
        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(k, v) for k, v in saved.items()])
        env: dict[str, Any] = {}

        def popen(argv: list[str], env: dict[str, str]) -> Any:
            got.update(argv=argv, env=env)
            return child

        got: dict[str, Any] = {}

        def waitpid(pid: int, flags: int) -> tuple[int, int]:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # a service stop arrives
            return next(events)

        self.assertEqual(L.run_as_init(["setpriv", "x"], popen=popen, waitpid=waitpid), 3)
        self.assertIn(signal.SIGINT, sent)
        self.assertNotIn(signal.SIGTERM, sent, "SIGTERM is translated, not passed through")
        self.assertEqual(got["env"], L.MIN_ENV)

    def test_an_inner_failure_or_crash_refuses_to_start(self) -> None:
        for out, code in (((1, json.dumps({"failed": ["E_SUDO_WORKS", "E_API_SOCK"]})), "E_SUDO_WORKS"),
                          ((1, "Traceback ..."), "E_DROP_FAILED"),
                          ((127, ""), "E_DROP_FAILED"),
                          ((0, "null"), "E_DROP_FAILED")):
            with self.subTest(out=out), self._patch_checks(), mock.patch.object(L, "run_as_init") as init:
                self.expect(code, L.in_namespace, self._host_for_ns(out), "serve", None)
                init.assert_not_called()

    def test_cli_mode_passes_args_and_skips_egress(self) -> None:
        h = self._host_for_ns((0, json.dumps({"failed": []})))
        with self._patch_checks(), mock.patch.object(L, "check_egress_policy") as eg, \
                mock.patch.object(L.os, "execve") as ex:
            L.in_namespace(h, "cli", ["kill", "on"])
        eg.assert_not_called()
        self.assertIn("--no-egress", next(c for c in h.cmds if c[0] == "/usr/bin/setpriv"))
        self.assertEqual(ex.call_args.args[0], "/usr/bin/setpriv")
        self.assertEqual(ex.call_args.args[1][-2:], ["kill", "on"])

    def test_main_refuses_non_root_with_exit_78(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc = L.main([], FakeHost(self.tmp, euid=1000))
        self.assertEqual(rc, L.EX_CONFIG)
        self.assertIn("REFUSING TO START [E_NOT_ROOT]", err.getvalue())
        self.assertEqual(L.main(["--bogus"], FakeHost(self.tmp)), 2)


class TestPinsAndSetup(unittest.TestCase):
    def test_launcher_hash_pin_matches(self) -> None:
        want = (SPRITE_DIR / "LAUNCHER.sha256").read_text().split()[0]
        have = hashlib.sha256((SPRITE_DIR / "srd_playtest_launch.py").read_bytes()).hexdigest()
        self.assertEqual(want, have, "update deploy/sprite/LAUNCHER.sha256 in the same reviewed change")

    def _setup(self, cfg: dict[str, Any], sha: str = "a" * 40, tamper: bool = False) -> subprocess.CompletedProcess:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        d = tmp / "sprite"
        shutil.copytree(SPRITE_DIR, d)
        if tamper:
            with open(d / "srd_playtest_launch.py", "a") as fh:
                fh.write("# changed\n")
        (tmp / "app.tar").write_bytes(b"")
        (tmp / "gateway.json").write_text(json.dumps(cfg))
        return subprocess.run(["bash", str(d / "setup.sh"), str(tmp / "app.tar"), str(tmp / "gateway.json"), sha],
                              capture_output=True, text=True, env={**os.environ, "DRY_RUN": "1"}, timeout=60)

    GOOD = {"data_dir": "/srv/srd-playtest/data", "provider": {"auth": "none", "api": "gemini"}}

    def test_setup_runs_only_on_the_exact_playtest_sprites(self) -> None:
        """CoS 5846: setup's hostname guard is an exact allowlist, fail closed: the live pool and the
        canary. A prefix match let any srd-playtest-live* name through. Not a dry run: the guard is
        real, and a passing name stops at the next guard (not root), before anything is done."""
        good = ["srd-playtest-live-01", "srd-playtest-live-02", "srd-playtest-live-03", "srd-canary-01"]
        bad = ["srd-playtest-live", "srd-playtest-live-04", "srd-playtest-live-0", "srd-playtest-live-01x",
               "srd-playtest-live-01.internal", "srd-canary-02", "srd-canary-01x", "srd-canary", "srdtest-dryrun",
               "xsrd-playtest-live-01", "localhost", ""]
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "app.tar").write_bytes(b"")
        (tmp / "gateway.json").write_text(json.dumps(self.GOOD))
        fake = tmp / "bin"
        fake.mkdir()
        for host in good + bad:
            with self.subTest(hostname=host):
                (fake / "hostname").write_text(f"#!/bin/sh\nprintf '%s\\n' '{host}'\n")
                (fake / "hostname").chmod(0o755)
                p = subprocess.run(["bash", str(SPRITE_DIR / "setup.sh"), str(tmp / "app.tar"), str(tmp / "gateway.json"),
                                    "a" * 40], capture_output=True, text=True, timeout=60,
                                   env={**os.environ, "DRY_RUN": "0", "PATH": f"{fake}:{os.environ['PATH']}"})
                self.assertNotEqual(p.returncode, 0)
                refused = "isn't a playtest Sprite" in p.stderr
                self.assertEqual(refused, host in bad, p.stderr)
                if host in good and os.getuid() != 0:
                    self.assertIn("run as root", p.stderr)

    def test_dry_run_lists_the_hardened_install_then_self_test_then_service(self) -> None:
        p = self._setup(self.GOOD)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = p.stdout
        order = ["--check-egress-policy", "useradd --system --uid 10001", "chown -R root:root", "--write-manifest",
                 "install -o root -g srdgw -m 0640", "install -d -o srdgw -g srdgw -m 0700",
                 "install -o root -g root -m 0755", "--self-test"]
        idx = [out.index(s) for s in order]
        self.assertEqual(idx, sorted(idx), out)
        self.assertIn("--shell /usr/sbin/nologin", out)
        # #207 F4: setup installs only; the service is its own step after --self-test (docs/hosting.md 4.8).
        self.assertNotIn("sprite-env", out)
        self.assertNotIn("sprite-env services", (SPRITE_DIR / "setup.sh").read_text())

    def test_readme_applies_egress_before_setup(self) -> None:
        """#203 MF4: setup checks the egress policy and its final self-test needs it, so egress goes first."""
        text = (SPRITE_DIR / "README.md").read_text()
        steps = text[text.index("## Operator steps"):]
        self.assertLess(steps.index("network-policy.json"), steps.index("setup.sh app.tar"))
        # #207 F2: egress read-back, then Gate 1 (connector, $CONN), then the gateway.json push, then setup;
        # F4/F5: then the sudo -n self-test, then the service as its own step.
        order = ["network-policy.json", "record the read-back", "Gate 1: create", "`$CONN`", "gateway.json` with `sprite file push",
                 "setup.sh app.tar", "sudo -n /usr/local/sbin/srd-playtest-launch --self-test", "services create"]
        idx = [steps.index(s) for s in order]
        self.assertEqual(idx, sorted(idx), order)

    def test_hosting_runbook_orders_gate1_before_push_and_setup(self) -> None:
        """#207 F2/F4/F5 in docs/hosting.md section 4."""
        text = (REPO_ROOT / "docs" / "hosting.md").read_text()
        sec = text[text.index("## 4. Provision the live Sprite"):text.index("## 5. ")]
        order = ["network-policy.json", "run.log", "Gate 1", "$CONN", "Push the code and `gateway.json`",
                 "setup.sh app.tar", "SX sudo -n /usr/local/sbin/srd-playtest-launch --self-test",
                 "services create srd-gateway", "services start srd-gateway", "/healthz"]
        idx = [sec.index(s) for s in order]
        self.assertEqual(idx, sorted(idx), order)
        self.assertNotIn("SX /usr/local/sbin/srd-playtest-launch --self-test", sec, "the self-test needs sudo -n")

    def test_setup_refuses_tampered_launcher_bad_config_and_bad_sha(self) -> None:
        self.assertIn("doesn't match the pinned", self._setup(self.GOOD, tamper=True).stderr)
        for bad in ({**self.GOOD, "provider": {"auth": "bearer", "api": "gemini", "api_key_env": "K"}},
                    {**self.GOOD, "client_ip_header": "X-Real-IP"},
                    {**self.GOOD, "provider": {"auth": "none", "api": "openai"}}):
            with self.subTest(cfg=bad):
                p = self._setup(bad)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("REFUSED", p.stderr)
                self.assertNotIn("useradd", p.stdout, "nothing installed")
        self.assertIn("40-hex", self._setup(self.GOOD, sha="main").stderr)


if __name__ == "__main__":
    unittest.main()
