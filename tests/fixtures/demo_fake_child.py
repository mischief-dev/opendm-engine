"""A stand-in for opendm's demo session process (opendm.demo.child): the same stdio protocol,
no game. "slow" turns hang until a signal. SIGTERM writes the outbox files, then limit + end."""
import argparse, json, os, signal, sqlite3, sys, time

ap = argparse.ArgumentParser()
for a in ("--save", "--outbox", "--session-id", "--limit"):
    ap.add_argument(a, required=True)
ap.add_argument("--die", action="store_true")
ap.add_argument("--linger", choices=("no", "stdin", "term"), default="no")  # CoS 5673: after its end:
# "stdin" stays until its stdin closes (the real child before the fix: a play thread kept it up);
# "term" ignores the closed stdin too and stays until SIGTERM
args = ap.parse_args()
if args.die:  # CoS 5298: what a missing save looked like: a traceback on stderr, exit before reading stdin
    print("Traceback (most recent call last):", file=sys.stderr)
    print(f"FileNotFoundError: campaign file not found {args.save}", file=sys.stderr)
    print(f"child key {os.environ.get('SRD_BROKER_CHILD_KEY', '')} api_key=AIzaFAKEFAKEFAKEFAKEFAKE123", file=sys.stderr)
    sys.exit(1)
limit = json.loads(args.limit)
seq = 0


def say(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def ev(kind, **data):
    global seq
    seq += 1
    say({"event": kind, "id": seq, "data": data})


def on_term(*_):
    os.makedirs(args.outbox, exist_ok=True)
    db = os.path.join(args.outbox, f"{args.session_id}.sqlite")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE events (turn_id INTEGER PRIMARY KEY, player_input TEXT)")
    con.commit()
    con.close()
    open(os.path.join(args.outbox, f"{args.session_id}.done"), "w").close()
    ev("limit", **limit, used=limit["limit_value"])
    ev("end", reason="deadline")
    os._exit(0)


signal.signal(signal.SIGTERM, on_term)
for line in sys.stdin:
    req = json.loads(line)
    if req["op"] == "create":
        time.sleep(0.3)  # the opening takes a moment
        ev("session", session_id=args.session_id, module="lamplighters-vault", character="kaelen",
           limit=limit, opening="The lamps are dark.")
    elif req["op"] == "turn":
        if str(req.get("input") or "").startswith("/"):
            say({"error": {"code": "command_not_available", "message": "no commands"}})
        else:
            ev("status", stage="thinking")
            if "slow" in req["input"]:
                time.sleep(3600)
            if "pause" in req["input"]:
                time.sleep(1.5)  # the first event is already out
            ev("text", chunk="You look around.")
    elif req["op"] == "state":
        say({"state": {"status": "active", "game_id": os.environ.get("OPENDM_BROKER_GAME_ID")}})
    elif req["op"] == "end":
        ev("end", reason="ended_by_player", **({"why": req["reason"]} if "reason" in req else {}))
        say({"done": True})
        if args.linger == "term":
            while True:
                time.sleep(3600)  # SIGTERM's on_term ends it
        if args.linger == "stdin":
            continue  # keep reading: exit when stdin closes
        break
    say({"done": True})
