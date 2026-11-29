"""Exec wrapper that applies per-child resource limits, then execs srd-web (#182).

    python -m srd2024.gateway.launch_child <mem_mb> <cpu_s> <nofile> <fsize_mb> -- <cmd...>

Used instead of `subprocess.Popen(preexec_fn=...)`, which is unsafe in a threaded server. Limits are hard
(soft == hard), so the child can't raise them again. Core dumps are off.
"""

from __future__ import annotations

import os
import resource
import sys


def apply_limits(mem_mb: int, cpu_s: int, nofile: int, fsize_mb: int) -> None:
    def lim(which: int, value: int) -> None:
        resource.setrlimit(which, (value, value))

    if mem_mb > 0:
        lim(resource.RLIMIT_AS, mem_mb * 1024 * 1024)
    if cpu_s > 0:
        lim(resource.RLIMIT_CPU, cpu_s)
    if nofile > 0:
        lim(resource.RLIMIT_NOFILE, nofile)
    if fsize_mb > 0:
        lim(resource.RLIMIT_FSIZE, fsize_mb * 1024 * 1024)
    lim(resource.RLIMIT_CORE, 0)


def main(argv: list[str]) -> int:
    if len(argv) < 6 or argv[4] != "--":
        print("usage: launch_child <mem_mb> <cpu_s> <nofile> <fsize_mb> -- <cmd...>", file=sys.stderr)
        return 2
    mem_mb, cpu_s, nofile, fsize_mb = (int(x) for x in argv[:4])
    cmd = argv[5:]
    apply_limits(mem_mb, cpu_s, nofile, fsize_mb)
    os.execvp(cmd[0], cmd)
    return 127  # pragma: no cover - execvp doesn't return


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
