#!/usr/bin/env python3
"""A fake `sprite` CLI for the pool scripts' tests (P1). Each Sprite is a directory under
$FAKE_SPRITE_ROOT; every call is logged to $FAKE_SPRITE_ROOT/log.jsonl. $FAKE_SPRITE_FAIL names
a step that fails (setup, self-test, readback)."""
import json, os, shutil, sys
from pathlib import Path

root = Path(os.environ["FAKE_SPRITE_ROOT"])
fail = os.environ.get("FAKE_SPRITE_FAIL", "")
argv = sys.argv[1:]
with open(root / "log.jsonl", "a") as f:
    f.write(json.dumps(argv) + "\n")


def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None


def box(name):
    return root / "sprites" / name


cmd = argv[0]
if cmd == "list":
    d = root / "sprites"
    names = sorted(p.name for p in d.iterdir()) if d.exists() else []
    print(json.dumps({"sprites": [{"name": n} for n in names if n.startswith(opt("--prefix") or "")]}))
elif cmd == "create":
    box(argv[-1]).mkdir(parents=True)
elif cmd == "api":
    name = argv[3].split("/")[3]
    pol = box(name) / ".policy.json"
    if "--data-binary" in argv:
        shutil.copy(opt("--data-binary")[1:], pol)
    else:
        data = json.loads(pol.read_text())
        if fail == "readback":
            data = {"rules": [{"allow": "*"}]}
        print(json.dumps(data))
elif cmd == "file" and argv[1] == "push":
    pass
elif cmd == "file" and argv[1] == "pull":
    src, target = argv[-2], argv[-1]
    p = box(opt("-s")) / src.lstrip("/")
    if not p.exists():
        sys.exit(1)
    shutil.copy(p, Path(target) / p.name)
elif cmd == "exec":
    rest = argv[argv.index("--") + 1:]
    # CoS 5198: the data dir is srdgw 0700. With $FAKE_SPRITE_PRIVATE set, only commands run
    # as srdgw (sudo -n -u srdgw ...) can see it; $FAKE_SPRITE_FAIL=sudo makes that sudo fail.
    as_gw = rest[:4] == ["sudo", "-n", "-u", "srdgw"]
    if as_gw:
        if fail == "sudo":
            sys.exit("sudo: a password is required")
        rest = rest[4:]
    elif os.environ.get("FAKE_SPRITE_PRIVATE") and any("/srv/srd-playtest/data" in a for a in rest):
        sys.exit("ls: cannot open directory: Permission denied")
    if rest[0] == "base64":
        import base64
        p = box(opt("-s")) / rest[-1].lstrip("/")
        if not p.exists():
            sys.exit(1)
        sys.stdout.write(base64.b64encode(p.read_bytes()).decode())
    elif rest[0] == "ls":
        p = box(opt("-s")) / rest[-1].lstrip("/")
        if not p.exists():
            sys.exit(2)
        print("\n".join(sorted(x.name for x in p.iterdir())))
    elif "setup.sh" in " ".join(rest) and fail == "setup":
        sys.exit(1)
    elif "--self-test" in rest and fail == "self-test":
        sys.exit(1)
elif cmd == "checkpoint":
    pass
else:
    sys.exit(f"fake sprite: unknown {argv}")
