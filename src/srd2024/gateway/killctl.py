"""Granular file-backed kill switches for the hosted playtest gateway (OpenDM C2 / S12).

Switches:
- `all`: `config.effective_kill_file` (`data_dir / "KILL"`, shared with `srd-gateway kill on|off`)
- `ai`: `data_dir / "KILL_AI"`
- `say2`: `data_dir / "KILL_SAY2"`

Touching a kill file turns that capability OFF (`state == "off"`); unlinking it turns it ON
(`state == "on"`). Gateway workers check the files directly for <= 1s propagation.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .config import GatewayConfig, load_config
from .store import AuditLog

KILL_SCOPES = ("ai", "say2", "all")
_KILL_STATES = ("off", "on")


def _kill_file_is_off(path: Path) -> bool:
    """Fail-safe kill-file probe (#263).

    Only a missing file (FileNotFoundError / ENOENT) means the capability is ON (False).
    An existing file or any other OSError (e.g. PermissionError, NotADirectoryError,
    ELOOP, EIO) fails safe by treating the capability as OFF (True).
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


class KillSwitches:
    """File-backed kill switch state derived from GatewayConfig."""

    def __init__(self, config: GatewayConfig) -> None:
        self._config = config

    @property
    def all_file(self) -> Path:
        return self._config.effective_kill_file

    @property
    def ai_file(self) -> Path:
        return self._config.data_dir / "KILL_AI"

    @property
    def say2_file(self) -> Path:
        return self._config.data_dir / "KILL_SAY2"

    def _file_for_scope(self, scope: str) -> Path:
        if scope == "all":
            return self.all_file
        if scope == "ai":
            return self.ai_file
        if scope == "say2":
            return self.say2_file
        raise ValueError(f"Unknown kill scope {scope!r}; expected one of {KILL_SCOPES}.")

    def is_all_off(self) -> bool:
        return _kill_file_is_off(self.all_file)

    def is_ai_off(self) -> bool:
        return _kill_file_is_off(self.ai_file)

    def is_say2_off(self) -> bool:
        return _kill_file_is_off(self.say2_file)

    def active_flags(self) -> tuple[str, ...]:
        """Return sorted tuple of active non-all kill flags from ('ai', 'say2')."""
        flags: list[str] = []
        if self.is_ai_off():
            flags.append("ai")
        if self.is_say2_off():
            flags.append("say2")
        return tuple(flags)

    def status(self) -> dict[str, bool]:
        return {
            "all_off": self.is_all_off(),
            "ai_off": self.is_ai_off(),
            "say2_off": self.is_say2_off(),
        }

    def set_switch(self, scope: str, state: str, *, audit: AuditLog | None = None) -> dict[str, bool]:
        if scope not in KILL_SCOPES:
            raise ValueError(f"Unknown kill scope {scope!r}; expected one of {KILL_SCOPES}.")
        if state not in _KILL_STATES:
            raise ValueError(f"Unknown kill state {state!r}; expected one of {_KILL_STATES}.")

        ensure_private_data_dir(self._config.data_dir)
        target = self._file_for_scope(scope)
        target.parent.mkdir(parents=True, exist_ok=True)

        if state == "off":
            target.touch(mode=0o600, exist_ok=True)
        else:
            target.unlink(missing_ok=True)

        if audit is not None:
            audit.write("killctl", scope=scope, state=state)

        return self.status()


def ensure_private_data_dir(data_dir: Path) -> None:
    """Create `data_dir` and force mode 0700. mkdir's mode is masked by umask."""
    data_dir.mkdir(parents=True, exist_ok=True)
    data_dir.chmod(0o700)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="killctl",
        description="Granular file-backed kill switches for the hosted playtest gateway.",
    )
    parser.add_argument("--config", required=True, help="Gateway config JSON path.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for scope in KILL_SCOPES:
        sc = sub.add_parser(scope, help=f"Toggle the '{scope}' kill switch ('off' disables, 'on' re-enables).")
        sc.add_argument("state", choices=list(_KILL_STATES))
    sub.add_parser("status", help="Print JSON status of all kill switches.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config(args.config)
    switches = KillSwitches(config)
    ensure_private_data_dir(config.data_dir)
    if args.cmd == "status":
        status = switches.status()
    else:
        audit = AuditLog(config.data_dir / "audit.jsonl", clock=time.time)
        status = switches.set_switch(args.cmd, args.state, audit=audit)
    print(json.dumps(status, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
