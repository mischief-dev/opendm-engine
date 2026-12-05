"""A stand-in for opendm.demo.child that makes one real model call through the gateway's broker
(CoS 5198): its broker access comes only from its environment (SRD_BROKER_URL,
SRD_BROKER_CHILD_KEY, OPENDM_BROKER_GAME_ID), as the gateway's ChildManager sets it. It writes
to stdout only what the demo protocol needs, plus which env names it got (never values)."""
import argparse, json, os, sys, urllib.request

ap = argparse.ArgumentParser()
for a in ("--save", "--outbox", "--session-id", "--limit"):
    ap.add_argument(a, required=True)
args = ap.parse_args()
seq = 0


def say(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def ev(kind, **data):
    global seq
    seq += 1
    say({"event": kind, "id": seq, "data": data})


def post(path, bearer, body):
    req = urllib.request.Request(os.environ["SRD_BROKER_URL"] + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


key, game = os.environ["SRD_BROKER_CHILD_KEY"], os.environ["OPENDM_BROKER_GAME_ID"]
for line in sys.stdin:
    req = json.loads(line)
    if req["op"] == "create":
        run = post("/runs", key, {"kind": "dm", "game_id": game})
        post("/v1/chat/completions", run["run_bearer"],
             {"messages": [{"role": "user", "content": "Set the scene."}], "call_kind": "writer"})
        post(f"/runs/{run['run_id']}/end", key, {"outcome": "finished"})
        ev("session", session_id=args.session_id, module="lamplighters-vault", character="kaelen",
           limit=json.loads(args.limit), opening="The lamps are dark.",
           env=sorted(k for k in os.environ if k.startswith(("SRD_", "OPENDM_", "GEMINI", "PYTHON", "DEMO_"))))
    elif req["op"] == "end":
        ev("end", reason="ended_by_player")
        say({"done": True})
        break
    say({"done": True})
