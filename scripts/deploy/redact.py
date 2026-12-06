"""Filter deploy tool output (stdin -> stdout) so no credential or internal detail reaches the log.

GitHub masks the secrets it knows; this also hides bearer tokens, long hex or base64 runs,
e-mail addresses and internal hostnames that a tool might print (port of Infra Ops' i2_redact).
"""

from __future__ import annotations

import re
import sys

PATTERNS = [
    (re.compile(r"(?i)\b(authorization:\s*)(bearer\s+|basic\s+)?\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(token|secret|password)(\s*[=:]\s*)\S+"), r"\1\2[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9_-]{40,}\b"), "[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
    (re.compile(r"[A-Za-z0-9.-]*(alpha\.opendm|\.ts\.net|workers\.dev|sprites\.app|fly\.dev)[A-Za-z0-9./-]*"), "[INTERNAL]"),
]


def redact(line: str) -> str:
    for pattern, repl in PATTERNS:
        line = pattern.sub(repl, line)
    return line


def main() -> int:
    for line in sys.stdin:
        sys.stdout.write(redact(line))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
