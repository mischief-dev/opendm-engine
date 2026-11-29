#!/usr/bin/env python3
"""srd-playtest-launch: the hardened launcher for the hosted playtest on a Sprite (H1, #189).

Installed root-owned and hash-pinned at /usr/local/sbin/srd-playtest-launch by deploy/sprite/setup.sh. The
`srd-gateway` Sprite service runs it; operators reach the gateway CLI through /usr/local/bin/srdgw, which runs it
in --cli mode. Every step fails CLOSED: a check that fails, or a platform behaviour we couldn't confirm, stops the
launch with a named error (E_*) and a hint. Nothing starts half-hardened.

    srd-playtest-launch               # service mode: checks, then exec the gateway as srdgw
    srd-playtest-launch --self-test   # run every check, print the report, start nothing
    srd-playtest-launch --cli -- ARGS # checks (no egress probe), then exec `srd-gateway ARGS` as srdgw

Steps, in order:
1. Must start as root (E_NOT_ROOT). The Sprites docs don't say which user a service runs as, so the service runs
   the launcher through `sudo -n`; if that still doesn't give root, we stop.
2. Re-exec inside a private mount namespace AND a new PID namespace with its own /proc
   (`unshare --mount --propagation private --pid --fork --mount-proc`), so no process outside is visible (E_NO_MOUNT_NS).
3. Root-side checks: app code matches the install manifest; every app file and directory, every exec'd binary and
   every directory from / down to them is root-owned and not group/other writable (E_CODE_TAMPERED, E_CODE_PERMS); config is root:srdgw 0640, provider.auth "none", no key fields
   (E_CONFIG); data dir is srdgw 0700 (E_DATA_PERMS); user srdgw is uid/gid 10001 with no sudo-capable group
   (E_USER); egress proven closed before anything starts: /.sprite/policy/network.json, if present, allows exactly
   api.sprites.dev (E_EGRESS_POLICY); if it's absent (ENOENT only; Sprites 0.0.5 doesn't expose it), a mandatory
   behavioural probe (example.com and generativelanguage.googleapis.com REFUSED/NXDOMAIN, raw-IP connect fails,
   api.sprites.dev resolves). Any other read error refuses. The proof path used is printed (#207).
4. Hide /.sprite (the management socket, policies and logs) under an empty read-only tmpfs, in this namespace
   only; refuse if /.sprite is missing or can't be listed first (E_HIDE_FAILED).
5. Drop to srdgw with setpriv (no supplementary groups, no_new_privs, empty inheritable and bounding capability
   sets) and run the self-test AS srdgw (E_DROP_FAILED): uid/gid 10001 (E_STILL_PRIVILEGED); every capability
   set empty and NoNewPrivs 1 (E_CAPS); `sudo -n true` fails (E_SUDO_WORKS); /.sprite is empty and api.sock
   can't be reached (E_API_SOCK); no uid-10001 process lives in another mount namespace (E_FOREIGN_NS); the app
   code isn't writable (E_CODE_WRITABLE); no key-like variable in the
   environment (E_KEY_IN_ENV); no Google API key in config, data or code (E_KEY_IN_FILES); egress proven closed:
   the canary's DNS answer is REFUSED/NXDOMAIN and a raw-IP connect fails, while api.sprites.dev resolves
   (E_EGRESS_OPEN, E_EGRESS_UNPROVEN, E_EGRESS_BLOCKED).
6. Start the gateway as srdgw, with the same setpriv flags and a minimal environment. In serve mode the launcher
   stays PID 1 of the namespace as a tiny init (reaps orphans; SIGTERM becomes SIGINT, the gateway's clean
   shutdown); the CLI is exec'd directly.

Exit codes: 0 ok; 78 (EX_CONFIG) refused, with the error printed; 2 usage.
"""

from __future__ import annotations

import errno
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

UID = GID = 10001
USER = "srdgw"
ROOT = Path("/opt/srd-playtest")
APP = ROOT / "app"
CONFIG = ROOT / "gateway.json"
MANIFEST = ROOT / "app.manifest.sha256"
DATA = Path("/srv/srd-playtest/data")
HOME = Path("/srv/srd-playtest")
SPRITE_DIR = Path("/.sprite")
API_SOCK = SPRITE_DIR / "api.sock"
NETWORK_POLICY = SPRITE_DIR / "policy" / "network.json"
ALLOWED_EGRESS = "api.sprites.dev"
EGRESS_CANARY = "example.com"
# A raw-IP connect the egress policy must block ("Raw IP connections are blocked unless the IP was resolved from an
# allowed domain", Sprites docs). Public anycast resolver; any reachable answer means egress is open.
EGRESS_RAW_IP = ("1.1.1.1", 443)
# With no policy file to read (#207), the root-side probe also asks for the provider's own host: the key lives in the
# connector, so the gateway must never reach Google directly.
EGRESS_PROBE_CANARIES = (EGRESS_CANARY, "generativelanguage.googleapis.com")
DNS_REFUSED, DNS_NXDOMAIN = 5, 3
PORT = 8080
EX_CONFIG = 78
SUDO_GROUPS = frozenset({"sudo", "admin", "wheel", "root"})
KEY_ENV_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSW|CREDENTIAL|GEMINI|GOOGLE)", re.I)
GOOGLE_KEY_RE = re.compile(rb"AIza[0-9A-Za-z_-]{35}")
MAX_SCAN_BYTES = 64 * 1024 * 1024
SETPRIV_FLAGS = [f"--reuid={UID}", f"--regid={GID}", "--clear-groups", "--no-new-privs", "--inh-caps=-all",
                 "--bounding-set=-all", "--"]
MIN_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "HOME": str(HOME)}


class LaunchError(Exception):
    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.hint = code, message, hint


# ---------------------------------------------------------------------------------------------------------------
# The host, behind one seam so every check can be tested without root
# ---------------------------------------------------------------------------------------------------------------


@dataclass
class Host:
    geteuid: Callable[[], int] = os.geteuid
    getegid: Callable[[], int] = os.getegid
    environ: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    which: Callable[[str], str | None] = shutil.which

    def run(self, argv: list[str], timeout: float = 30) -> tuple[int, str]:
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=MIN_ENV)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 127, str(exc)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    def stat(self, path: Path) -> os.stat_result:
        return os.lstat(path)

    def read_bytes(self, path: Path, limit: int = MAX_SCAN_BYTES) -> bytes:
        with open(path, "rb") as fh:
            return fh.read(limit)

    def sha256(self, path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def listdir(self, path: Path) -> list[str]:
        return os.listdir(path)

    def walk(self, path: Path):  # yields file paths, never following symlinks
        for dirpath, _dirs, files in os.walk(path, followlinks=False):
            for f in files:
                yield Path(dirpath) / f

    def exists(self, path: Path) -> bool:
        return os.path.lexists(path)

    def access_w(self, path: Path) -> bool:
        return os.access(path, os.W_OK)

    def resolves(self, host: str) -> bool:
        try:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            return True
        except OSError:
            return False

    def dns_rcode(self, name: str, timeout: float = 3.0) -> int | None:
        """The DNS rcode for an A query to the first nameserver in /etc/resolv.conf, or None (no answer)."""
        try:
            ns = next(line.split()[1] for line in Path("/etc/resolv.conf").read_text().splitlines()
                      if line.startswith("nameserver") and len(line.split()) > 1)
        except (OSError, StopIteration):
            return None
        qid = os.urandom(2)
        q = qid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + b"".join(
            bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00\x00\x01\x00\x01"
        family = socket.AF_INET6 if ":" in ns else socket.AF_INET
        s = socket.socket(family, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            s.sendto(q, (ns, 53))
            data, _ = s.recvfrom(4096)
        except OSError:
            return None
        finally:
            s.close()
        if len(data) < 4 or data[:2] != qid:
            return None
        return data[3] & 0x0F

    def tcp_connect(self, ip: str, port: int, timeout: float = 3.0) -> bool:
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return True
        except OSError:
            return False

    def walk_all(self, path: Path):  # every entry under `path`, files AND directories, symlinks included, not followed
        for dirpath, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                yield Path(dirpath) / name

    def walk_dirs(self, path: Path):  # every directory under `path` (not following symlinks)
        for dirpath, _dirs, _files in os.walk(path, followlinks=False):
            yield Path(dirpath)

    def processes(self) -> list[tuple[int, int, str | None]]:
        """(pid, real uid, mount-namespace link) for every visible process."""
        out = []
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                uid = int(next(line.split()[1] for line in Path(f"/proc/{d}/status").read_text().splitlines()
                               if line.startswith("Uid:")))
            except (OSError, StopIteration, ValueError):
                continue
            try:
                ns = os.readlink(f"/proc/{d}/ns/mnt")
            except OSError:
                ns = None
            out.append((int(d), uid, ns))
        return out

    def own_mntns(self) -> str | None:
        try:
            return os.readlink("/proc/self/ns/mnt")
        except OSError:
            return None

    def unix_connect(self, path: Path) -> bool:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(str(path))
            return True
        except OSError:
            return False
        finally:
            s.close()

    def proc_status(self) -> str:
        return Path("/proc/self/status").read_text()

    def getpwnam(self, name: str) -> Any:
        return pwd.getpwnam(name)

    def group_members(self) -> dict[str, list[str]]:
        return {g.gr_name: list(g.gr_mem) for g in grp.getgrall()}


# ---------------------------------------------------------------------------------------------------------------
# Root-side checks (inside the private namespace, before /.sprite is hidden)
# ---------------------------------------------------------------------------------------------------------------


def check_root(h: Host) -> None:
    if h.geteuid() != 0:
        raise LaunchError("E_NOT_ROOT", f"the launcher must start as root (euid is {h.geteuid()})",
                          "The Sprites docs don't say which user a service runs as. The service must run "
                          "`sudo -n /usr/local/sbin/srd-playtest-launch`; if sudo isn't available there, the CTO "
                          "has to rule on how to start (probe unknown: default user / sudo).")


def file_sha256(h: Host, path: Path) -> str:
    return h.sha256(path)


def write_manifest(h: Host, app: Path, out: Path) -> int:
    """`sha256  relpath` for every file under `app`, sorted (setup.sh writes it once at install)."""
    lines = [f"{file_sha256(h, p)}  {p.relative_to(app)}" for p in sorted(h.walk(app))]
    out.unlink(missing_ok=True)  # an earlier manifest is read-only (0444): replace it, don't write into it
    out.write_text("\n".join(lines) + "\n")
    os.chmod(out, 0o444)
    return len(lines)


def check_manifest(h: Host, app: Path = APP, manifest: Path = MANIFEST) -> None:
    try:
        lines = h.read_bytes(manifest).decode("utf-8").splitlines()
    except OSError as exc:
        raise LaunchError("E_CODE_TAMPERED", f"can't read the install manifest {manifest}: {exc}",
                          "Re-run deploy/sprite/setup.sh from the reviewed commit.") from exc
    want: dict[str, str] = {}
    for line in lines:
        digest, _, rel = line.partition("  ")
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not rel or rel.startswith("/") or ".." in rel.split("/"):
            raise LaunchError("E_CODE_TAMPERED", f"malformed manifest line: {line[:80]!r}")
        want[rel] = digest
    have = {str(p.relative_to(app)) for p in h.walk(app)}
    extra, missing = sorted(have - set(want)), sorted(set(want) - have)
    if extra or missing:
        raise LaunchError("E_CODE_TAMPERED", f"app tree differs from the manifest (extra {extra[:3]}, "
                                             f"missing {missing[:3]})", "Re-run setup.sh from the reviewed commit.")
    for rel, digest in sorted(want.items()):
        if file_sha256(h, app / rel) != digest:
            raise LaunchError("E_CODE_TAMPERED", f"{rel} doesn't match its pinned hash")


def resolve_tools() -> dict[str, Path]:
    """#203 r2 MF2(b): the EXACT absolute paths the launcher execs: resolved once, checked by check_code_perms, and
    exec'd as-is (never a bare name through PATH)."""
    sp = shutil.which("setpriv", path=MIN_ENV["PATH"])
    if not sp:
        raise LaunchError("E_DROP_FAILED", "setpriv (util-linux) isn't installed")
    return {"python": Path(os.path.realpath(sys.executable)), "setpriv": Path(os.path.realpath(sp))}


def drop_prefix(tools: dict[str, Path]) -> list[str]:
    return [str(tools["setpriv"]), *SETPRIV_FLAGS]


def exec_binaries(tools: dict[str, Path]) -> list[Path]:
    """Everything the launcher execs as srdgw: the interpreter, setpriv and the gateway entry point."""
    return [tools["python"], tools["setpriv"], APP / "bin" / "srd-gateway"]


def ancestors(path: Path) -> list[Path]:
    return list(reversed(path.parents))  # "/", ..., the parent directory


def check_code_perms(h: Host, app: Path = APP, binaries: list[Path] | None = None) -> None:  # noqa: C901
    """#203 MF3: every directory under APP, every file in it, every exec'd binary and EVERY directory from / down to
    each of them must be root-owned and not group/other writable (a writable ancestor could swap the code)."""
    paths: list[Path] = []
    for b in (binaries if binaries is not None else exec_binaries(resolve_tools())):
        paths += ancestors(b) + [b]
    # walk_all sees symlinked directories too (os.walk lists them under dirnames and never descends): any symlink
    # under APP is refused below (#203 r2 MF2(a)).
    paths += ancestors(app) + [app] + list(h.walk_all(app))
    seen: set[str] = set()
    for p in paths:
        if str(p) in seen:
            continue
        seen.add(str(p))
        try:
            st = h.stat(p)
        except OSError as exc:
            raise LaunchError("E_CODE_PERMS", f"{p} is missing: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) and str(p).startswith(str(app)):
            raise LaunchError("E_CODE_PERMS", f"symlink in the app tree: {p}")
        if st.st_uid != 0 or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise LaunchError("E_CODE_PERMS", f"{p} must be root-owned and not group/other writable "
                                              f"(uid {st.st_uid}, mode {oct(st.st_mode & 0o7777)})")


def check_config(h: Host, config: Path = CONFIG) -> None:
    try:
        st = h.stat(config)
        raw = json.loads(h.read_bytes(config, limit=1 << 20))
    except (OSError, ValueError) as exc:
        raise LaunchError("E_CONFIG", f"can't read {config}: {exc}") from exc
    if st.st_uid != 0 or st.st_gid != GID or stat.S_IMODE(st.st_mode) != 0o640:
        raise LaunchError("E_CONFIG", f"{config} must be root:{USER} 0640 (uid {st.st_uid}, gid {st.st_gid}, "
                                      f"mode {oct(stat.S_IMODE(st.st_mode))})")
    p = raw.get("provider") if isinstance(raw, dict) else None
    if not isinstance(p, dict) or p.get("auth") != "none" or p.get("api_key_env") or p.get("api_key_file"):
        raise LaunchError("E_CONFIG", "provider.auth must be \"none\" with no api_key_env/api_key_file: the key "
                                      "lives only in the Sprites connector")
    if raw.get("client_ip_header") is not None:
        raise LaunchError("E_CONFIG", "client_ip_header must stay unset until it's proven on the live Sprite (CTO)")
    if str(raw.get("data_dir")) != str(DATA):
        raise LaunchError("E_CONFIG", f"data_dir must be {DATA}")


def check_data_dir(h: Host, data: Path = DATA) -> None:
    try:
        st = h.stat(data)
    except OSError as exc:
        raise LaunchError("E_DATA_PERMS", f"{data} is missing: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != UID or st.st_gid != GID or stat.S_IMODE(st.st_mode) != 0o700:
        raise LaunchError("E_DATA_PERMS", f"{data} must be a {USER}:{USER} 0700 directory "
                                          f"(uid {st.st_uid}, mode {oct(stat.S_IMODE(st.st_mode))})")


def check_user(h: Host) -> None:
    try:
        pw = h.getpwnam(USER)
    except KeyError as exc:
        raise LaunchError("E_USER", f"user {USER} doesn't exist", "Run deploy/sprite/setup.sh.") from exc
    if pw.pw_uid != UID or pw.pw_gid != GID:
        raise LaunchError("E_USER", f"{USER} must be uid/gid {UID} (is {pw.pw_uid}/{pw.pw_gid})")
    groups = [g for g, members in h.group_members().items() if USER in members]
    if set(groups) & SUDO_GROUPS:
        raise LaunchError("E_USER", f"{USER} must not be in {sorted(set(groups) & SUDO_GROUPS)}")


def check_egress_policy(h: Host, path: Path = NETWORK_POLICY) -> str:
    """Prove the Sprite's egress is closed to all but api.sprites.dev, before anything is installed or started.

    Returns the proof path used, "policy-file" or "probe", so the caller can print it.

    - The policy file is present: it must allow exactly api.sprites.dev. That means no `include: defaults`, no
      wildcard and nothing else; a mismatch or bad JSON is E_EGRESS_POLICY. The file is read-only inside the Sprite
      and set from outside (docs).
    - The file is absent (ENOENT only: Sprites 0.0.5 doesn't expose it, #207): the behavioural probe is mandatory.
      Every canary must answer REFUSED/NXDOMAIN, a raw-IP connect must fail, and api.sprites.dev must resolve
      (E_EGRESS_OPEN, E_EGRESS_UNPROVEN, E_EGRESS_BLOCKED). A probe can't prove "only api.sprites.dev": that
      exactness comes from the operator's API read-back of the policy, recorded in the run log before setup.
    - Any other read error (EACCES, a dangling symlink, ...) refuses: we don't know what we couldn't read.
    """
    try:
        raw = h.read_bytes(path, limit=1 << 20)
    except OSError as exc:
        if exc.errno == errno.ENOENT and not h.exists(path):
            failed = egress_probe(h, EGRESS_PROBE_CANARIES)
            if failed:
                raise LaunchError(failed[0], f"{path} is absent and the egress probe failed: {', '.join(failed)}. "
                                  + INNER_HINTS.get(failed[0], ""),
                                  "Apply deploy/sprite/network-policy.json from outside and read it back (README).")
            return "probe"
        name = errno.errorcode.get(exc.errno or 0, "unknown error")
        raise LaunchError("E_EGRESS_POLICY", f"can't read the Sprite network policy {path} ({name}): {exc}",
                          "Only a missing file (ENOENT) falls back to the egress probe; anything else refuses.") from exc
    try:
        pol = json.loads(raw)
    except ValueError as exc:
        raise LaunchError("E_EGRESS_POLICY", f"the Sprite network policy {path} isn't valid JSON: {exc}",
                          "Apply deploy/sprite/network-policy.json from outside (see README).") from exc
    rules = pol.get("rules") if isinstance(pol, dict) else None
    want = [{"action": "allow", "domain": ALLOWED_EGRESS}]
    if not isinstance(rules, list) or [dict(sorted(r.items())) for r in rules if isinstance(r, dict)] != [
            dict(sorted(w.items())) for w in want] or len(rules) != 1:
        raise LaunchError("E_EGRESS_POLICY", f"the network policy must allow only {ALLOWED_EGRESS}; got {rules!r}"[:300],
                          "An empty rule list means unrestricted (docs). Apply deploy/sprite/network-policy.json.")
    return "policy-file"


EGRESS_PROOF_TEXT = {
    "policy-file": f"egress proof: policy file {NETWORK_POLICY} allows exactly {ALLOWED_EGRESS}",
    "probe": f"egress proof: behavioural probe ({NETWORK_POLICY} absent); exactness rests on the operator's API "
             "read-back in the run log",
}


def hide_sprite_dir(h: Host, sprite_dir: Path = SPRITE_DIR) -> None:
    """#203 MF1: /.sprite must exist and be listable (as root) before we cover it; anything else means we don't
    know what we're hiding, so refuse."""
    if not h.exists(sprite_dir):
        raise LaunchError("E_HIDE_FAILED", f"{sprite_dir} is missing: this doesn't look like a Sprite, or the layout "
                                           "changed", "Refusing rather than guess what to hide.")
    try:
        h.listdir(sprite_dir)
    except OSError as exc:
        raise LaunchError("E_HIDE_FAILED", f"{sprite_dir} can't be listed as root before the hide: {exc}") from exc
    rc, out = h.run(["mount", "-t", "tmpfs", "-o", "ro,nosuid,nodev,noexec,size=4k,mode=000", "tmpfs",
                     str(sprite_dir)])
    if rc != 0:
        raise LaunchError("E_HIDE_FAILED", f"couldn't mount over {sprite_dir}: {out.strip()[:200]}",
                          "Mount namespaces may not be allowed on this Sprite (probe unknown). The CTO has to "
                          "rule before starting without /.sprite hidden.")
    try:
        left = h.listdir(sprite_dir)
    except OSError:
        left = []
    if left:
        raise LaunchError("E_HIDE_FAILED", f"{sprite_dir} still lists {left[:5]} after the mount")


# ---------------------------------------------------------------------------------------------------------------
# Checks run AS srdgw, after the drop
# ---------------------------------------------------------------------------------------------------------------


def _status_field(status: str, name: str) -> str | None:
    m = re.search(rf"^{name}:\s*(\S+)", status, re.M)
    return m.group(1) if m else None


def inner_checks(h: Host, *, egress: bool = True, scan_paths: tuple[Path, ...] = (CONFIG, DATA, APP)) -> list[str]:
    """Returns the codes of failed checks (empty = all good). Runs as srdgw."""
    failed: list[str] = []
    if h.geteuid() != UID or h.getegid() != GID:
        failed.append("E_STILL_PRIVILEGED")
    st = h.proc_status()
    caps = {k: _status_field(st, k) for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")}
    if any(v is None or int(v, 16) != 0 for v in caps.values()) or _status_field(st, "NoNewPrivs") != "1":
        failed.append("E_CAPS")
    if h.which("sudo"):
        rc, _ = h.run(["sudo", "-n", "true"], timeout=10)
        if rc == 0:
            failed.append("E_SUDO_WORKS")
    try:
        listed = h.listdir(SPRITE_DIR) if h.exists(SPRITE_DIR) else []
    except OSError:
        listed = []
    if listed or h.exists(API_SOCK) or h.unix_connect(API_SOCK):
        failed.append("E_API_SOCK")
    own = h.own_mntns()
    if own is None or any(uid == UID and ns != own for _pid, uid, ns in h.processes()):
        # #203 MF1: a same-uid process in another mount namespace exposes the real /.sprite via /proc/<pid>/root.
        failed.append("E_FOREIGN_NS")
    if h.access_w(APP):
        failed.append("E_CODE_WRITABLE")
    if [k for k in h.environ if KEY_ENV_RE.search(k)]:
        failed.append("E_KEY_IN_ENV")
    if _key_in_files(h, scan_paths):
        failed.append("E_KEY_IN_FILES")
    if egress:
        failed += egress_checks(h)
    return failed


def egress_checks(h: Host) -> list[str]:
    """#203 MF2: egress is closed only on POSITIVE proof: the canary's DNS answer is REFUSED or NXDOMAIN (a timeout or
    SERVFAIL proves nothing) AND a raw-IP connect fails. The allowed domain must still resolve."""
    return egress_probe(h, (EGRESS_CANARY,))


def egress_probe(h: Host, canaries: tuple[str, ...]) -> list[str]:
    """The failed codes, in order: an answer for a canary or a raw-IP connect is E_EGRESS_OPEN; no definite
    REFUSED/NXDOMAIN (timeout, SERVFAIL) is E_EGRESS_UNPROVEN; api.sprites.dev not resolving is E_EGRESS_BLOCKED."""
    out: list[str] = []
    for name in canaries:
        rcode = h.dns_rcode(name)
        if rcode == 0:
            out.append("E_EGRESS_OPEN")
        elif rcode not in (DNS_REFUSED, DNS_NXDOMAIN):
            out.append("E_EGRESS_UNPROVEN")
    if h.tcp_connect(*EGRESS_RAW_IP):
        out.append("E_EGRESS_OPEN")
    if not h.resolves(ALLOWED_EGRESS):
        out.append("E_EGRESS_BLOCKED")
    return sorted(set(out), key=out.index)


def _key_in_files(h: Host, paths: tuple[Path, ...]) -> bool:
    budget = MAX_SCAN_BYTES
    for root in paths:
        files = [root] if not h.exists(root) or not stat.S_ISDIR(h.stat(root).st_mode) else list(h.walk(root))
        for f in files:
            try:
                data = h.read_bytes(f, limit=min(budget, 8 * 1024 * 1024))
            except OSError:
                continue
            budget -= len(data)
            if GOOGLE_KEY_RE.search(data):
                return True
            if budget <= 0:
                return False
    return False


INNER_HINTS = {
    "E_STILL_PRIVILEGED": "setpriv didn't drop to srdgw.",
    "E_CAPS": "a capability set isn't empty or NoNewPrivs isn't 1 after the drop.",
    "E_SUDO_WORKS": "srdgw can still sudo: remove it from sudoers/sudo groups (the platform user's sudo is R1).",
    "E_API_SOCK": "the management socket is visible or reachable after hiding /.sprite (probe unknown: who can "
                  "reach api.sock). The CTO has to rule.",
    "E_CODE_WRITABLE": "srdgw can write the app code.",
    "E_KEY_IN_ENV": "a key-like variable is in the gateway's environment; the key must live only in the connector.",
    "E_KEY_IN_FILES": "a Google API key pattern was found in config, data or code.",
    "E_EGRESS_OPEN": f"{EGRESS_CANARY} resolves or a raw-IP connect to {EGRESS_RAW_IP[0]} succeeds: the egress policy "
                     "isn't enforced.",
    "E_EGRESS_UNPROVEN": f"the DNS answer for {EGRESS_CANARY} wasn't a definite REFUSED/NXDOMAIN (timeout or "
                         "SERVFAIL): egress can't be proven closed.",
    "E_FOREIGN_NS": f"a uid-{UID} process is in another mount namespace (its /proc/<pid>/root would show the real "
                    "/.sprite).",
    "E_EGRESS_BLOCKED": f"{ALLOWED_EGRESS} doesn't resolve: the connector gateway is unreachable.",
}


# ---------------------------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------------------------


def gateway_argv(cli_args: list[str] | None, tools: dict[str, Path]) -> list[str]:
    base = [str(tools["python"]), "-I", str(APP / "bin" / "srd-gateway"), "--config", str(CONFIG)]
    if cli_args is None:
        return base + ["serve", "--bind", "0.0.0.0", "--port", str(PORT)]
    return base + cli_args


class StopState:
    """#203 r2 MF1: signal handlers go in FIRST, before any check, because PID 1 drops signals it has no handler for.
    A stop before the gateway starts aborts the launch; one after is forwarded to it as SIGINT."""

    def __init__(self) -> None:
        self.pending: int | None = None
        self.child: Any = None

    def handler(self, signum: int, _frame: Any) -> None:
        if self.child is None:
            self.pending = signum
            return
        self.forward(signum)

    def forward(self, signum: int) -> None:
        try:
            self.child.send_signal(signal.SIGINT if signum == signal.SIGTERM else signum)
        except OSError:
            pass

    def install(self) -> StopState:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self.handler)
        return self

    def abort_if_stopped(self) -> None:
        if self.pending is not None:
            raise LaunchError("E_STOPPED", f"a stop (signal {self.pending}) arrived during the checks; the gateway "
                                           "was not started")


def in_namespace(h: Host, mode: str, cli_args: list[str] | None, stop: StopState | None = None) -> int:
    stop = stop or StopState().install()
    check_root(h)
    tools = resolve_tools()
    check_manifest(h)
    check_code_perms(h, binaries=exec_binaries(tools))
    check_config(h)
    check_data_dir(h)
    check_user(h)
    egress_proof = None
    if mode != "cli":
        egress_proof = check_egress_policy(h)
        print(f"srd-playtest-launch: {EGRESS_PROOF_TEXT[egress_proof]}", file=sys.stderr)
    hide_sprite_dir(h)
    inner = drop_prefix(tools) + [str(tools["python"]), "-I", str(Path(__file__).resolve()), "--inner-check"]
    if mode == "cli":
        inner.append("--no-egress")
    rc, out = h.run(inner, timeout=60)
    try:
        failed = json.loads(out.strip().splitlines()[-1])["failed"] if out.strip() else None
    except (ValueError, KeyError, IndexError, TypeError):
        failed = None
    if failed is None or rc not in (0, 1):
        raise LaunchError("E_DROP_FAILED", f"the self-test as {USER} didn't run (rc {rc}): {out.strip()[:200]}",
                          "setpriv may be missing or refused; nothing was started.")
    if failed:
        raise LaunchError(failed[0], INNER_HINTS.get(failed[0], "self-test failed"),
                          "All failed checks: " + ", ".join(failed))
    stop.abort_if_stopped()
    if mode == "self-test":
        print(json.dumps({"ok": True, "checks": "all passed", "egress_proof": egress_proof}))
        return 0
    if mode == "cli":
        os.execve(str(tools["setpriv"]), drop_prefix(tools) + gateway_argv(cli_args, tools), MIN_ENV)
    return run_as_init(drop_prefix(tools) + gateway_argv(None, tools), stop)


def run_as_init(argv: list[str], stop: StopState | None = None, popen: Callable[..., Any] = subprocess.Popen,
                waitpid: Callable[[int, int], tuple[int, int]] = os.waitpid) -> int:
    """We're PID 1 of the new PID namespace (#203 MF1). PID 1 ignores signals it has no handler for, so the gateway
    can't be PID 1: it runs as our child. We reap orphans, and turn SIGTERM (a service stop, passed on by
    `unshare --kill-child=SIGTERM`) into SIGINT, which the gateway handles by stopping every child (auto-save)."""
    stop = stop or StopState().install()
    stop.abort_if_stopped()
    child = popen(argv, env=MIN_ENV)
    stop.child = child
    if stop.pending is not None:  # a stop that landed between the last check and Popen: forward it now
        stop.forward(stop.pending)
    while True:
        try:
            pid, status = waitpid(-1, 0)
        except ChildProcessError:
            return 1
        except InterruptedError:
            continue
        if pid == child.pid:
            return os.waitstatus_to_exitcode(status)


def unshare_argv(rest: list[str]) -> list[str]:
    """#203 MF1: a private mount namespace AND a new PID namespace with its own /proc, so nothing in here can see
    (or reach via /proc/<pid>/root) a process outside it."""
    return ["unshare", "--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc",
            "--kill-child=SIGTERM", "--",
            os.path.realpath(sys.executable), "-I", str(Path(__file__).resolve()), "--in-ns", *rest]


def main(argv: list[str], h: Host | None = None) -> int:
    h = h or Host()
    if argv[:1] == ["--write-manifest"] and len(argv) == 3:
        print(f"manifest: {write_manifest(h, Path(argv[1]), Path(argv[2]))} files", file=sys.stderr)
        return 0
    if argv[:1] == ["--check-egress-policy"]:  # setup.sh's precondition (#203 MF4)
        try:
            proof = check_egress_policy(h)
        except LaunchError as exc:
            print(f"srd-playtest-launch: [{exc.code}]: {exc.message}\n  {exc.hint}", file=sys.stderr)
            return EX_CONFIG
        print(f"srd-playtest-launch: {EGRESS_PROOF_TEXT[proof]}")
        return 0
    if argv[:1] == ["--inner-check"]:
        failed = inner_checks(h, egress="--no-egress" not in argv)
        print(json.dumps({"failed": failed}))
        return 1 if failed else 0
    in_ns = argv[:1] == ["--in-ns"]
    rest = argv[1:] if in_ns else argv
    if rest[:1] == ["--self-test"]:
        mode, cli_args = "self-test", None
    elif rest[:1] == ["--cli"]:
        mode, cli_args = "cli", rest[2:] if rest[1:2] == ["--"] else rest[1:]
    elif not rest:
        mode, cli_args = "serve", None
    else:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if in_ns:
            return in_namespace(h, mode, cli_args)
        check_root(h)
        if not h.which("unshare") or not h.which("setpriv") or not h.which("mount"):
            raise LaunchError("E_NO_MOUNT_NS", "unshare, setpriv and mount (util-linux) are required")
        os.execvpe("unshare", unshare_argv(rest), MIN_ENV)
    except LaunchError as exc:
        print(f"srd-playtest-launch: REFUSING TO START [{exc.code}]: {exc.message}"
              + (f"\n  {exc.hint}" if exc.hint else ""), file=sys.stderr)
        return EX_CONFIG
    except OSError as exc:
        code = "E_NO_MOUNT_NS" if exc.errno in (errno.ENOENT, errno.EPERM) else "E_DROP_FAILED"
        print(f"srd-playtest-launch: REFUSING TO START [{code}]: {exc}", file=sys.stderr)
        return EX_CONFIG
    return 0  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
