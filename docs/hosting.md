# Hosting the playtest on a Sprite: runbook

Hosting plan rev 2 (CTO), #187. Decisions and accepted risks: [ADR 0003, hosting addendum](adr/0003-playtest-gateway-threat-model.md#addendum-hosting-on-a-sprite-cto-hosting-plan-rev-2-187). Kill drill: [`scripts/gateway_drill.sh`](../scripts/gateway_drill.sh) (#188). Reviewed connector policies: [`docs/hosting/`](hosting/).

> **Nothing in this runbook is done by an agent.** Patrick or Infra Ops runs every step by hand. **The URL stays org-only (`url-auth sprite`) until the CTO signs off and Patrick approves exposure** (#72 gates). Never paste the Gemini key anywhere except the connector form.

Names used below:

| | Value |
|---|---|
| Org | `admin-mischief-dev` |
| Live Sprite | `srd-playtest-live`, labelled `srd-key=gemini-live`. URL `https://srd-playtest-live-<org-id>.sprites.app`; `sprite info` prints the exact URL. |
| Throwaway Sprite (H1 test run) | `srdtest-dryrun`. It's outside the live name prefix, has **no** `srd-key` label, and uses its **own dummy connector**, never the real one. |
| Service | `srd-gateway`, run by `sprite-env services start\|stop\|restart\|get srd-gateway`. Logs: `/.sprite/logs/services/srd-gateway.log`. |
| Launcher | `/usr/local/sbin/srd-playtest-launch` (root-owned, hash-pinned). `--self-test` runs the checks on their own. |
| Code and config | `/opt/srd-playtest/app` (root-owned, read-only); `/opt/srd-playtest/gateway.json` (no secrets) |
| Gateway data | `/srv/srd-playtest/data` (0700, `srdgw` 10001): `gateway.sqlite3`, `audit.jsonl`, `KILL`, per-tester dirs |
| Operator CLI (in the Sprite) | `/usr/local/bin/srdgw invite <handle>`, `revoke <handle>`, `kill on\|off`, `status`, `calibrate`. It's a root-owned wrapper that runs as `srdgw` with the baked config. |
| Live connector | A Sprites **Custom API** connector for Gemini, `$CONN` (`conn_…`) below. Its policy file is [`connector-policy-live.json`](hosting/connector-policy-live.json). |
| Kill policy | [`connector-policy-kill.json`](hosting/connector-policy-kill.json) |

`SX` below stands for `sprite exec -o admin-mischief-dev -s srd-playtest-live --no-stdin --`.

The platform work (claude-code-neo, H1–H2) provides the launcher, the service definition, the `srdgw` wrapper, `provider.auth = "none"` and the install step. This runbook uses their names.

---

## 0. Before you start

- [ ] You can run `sprite` locally and have run `sprite login`. Check with `sprite org list` that `admin-mischief-dev` is configured.
- [ ] A Sprites org token for the connector API is in 1Password. Load it only into the operator shell you use for connector writes (`export SPRITES_TOKEN=…`), never into a Sprite.
- [ ] You have read the ADR 0003 hosting addendum, including accepted risks R1–R4. In particular, under R1 a root attacker in the Sprite bypasses the gateway caps.

## 1. Google project and key (Patrick)

Patrick creates the paid key himself.

1. Create a **dedicated** Google Cloud project for the playtest; don't reuse an existing project.
2. Enable only the **Generative Language API**.
3. Create an API key and **restrict it to the Generative Language API**. If the console offers application restrictions, leave them unset; the connector is the only client.
4. Set a **quota** on the project's Generative Language requests (per minute and per day) low enough that the per-day cost can't pass the budget.
5. Set a **budget with an alert** on the project, for example alerts at 50%, 90% and 100% of the monthly figure Patrick picks.
   - The gateway's own caps ($0.50 per run, $2 per tester per day, $25 per day overall) apply to normal play.
   - **If the Sprite is compromised, they don't apply:** root in the Sprite can call the connector directly (ADR 0003, R1). Then the quota, the budget alert and kill layer 3 are the only limits, so set the quota as the real ceiling.
6. Put the key in 1Password, with a note: playtest only, the connector is its only client.

## 2. Connector policy writes: always a full PUT from a reviewed file

The connector's access policy is the boundary that keeps the key away from everything except the live Sprite. Rules:

- **Every write is a full PUT of a reviewed JSON file** from [`docs/hosting/`](hosting/), then **read back and diffed**. A PUT replaces the whole access policy, so never PUT a partial policy. `allowed_endpoints` can only be set through the API; the dashboard can't edit endpoint lists.
- The live policy needs **both** `name_prefix: srd-playtest-live` **and** the label `srd-key=gemini-live`, and it allows only `/v1beta/openai/chat/completions`.
- **Never delete the connector** except at teardown (section 13): deleting it destroys the stored key.
- Changing a policy file means a reviewed PR. Don't edit one in place before a PUT.

The write, run from the operator shell with `$SPRITES_TOKEN`:

```sh
API="https://api.sprites.dev/v1/oauth/connections/$CONN"        # confirm the form on the throwaway run (section 3)
FILE=docs/hosting/connector-policy-live.json                    # or connector-policy-kill.json
curl -s --fail -X PUT -H "Authorization: Bearer $SPRITES_TOKEN" -H 'Content-Type: application/json' --data @"$FILE" "$API" >/dev/null
curl -s --fail -H "Authorization: Bearer $SPRITES_TOKEN" "$API" > /tmp/policy-readback.json
python3 - "$FILE" /tmp/policy-readback.json <<'PY'
import json, sys
want = json.load(open(sys.argv[1]))["access_policy"]
got = json.load(open(sys.argv[2])).get("access_policy") or {}
extra = {k: v for k, v in got.items() if k not in want and v not in (None, False, [], "")}
bad = {k: (want[k], got.get(k)) for k in want if got.get(k) != want[k]}
print("POLICY MATCHES" if not bad and not extra else f"POLICY MISMATCH: differs={bad} unexpected={extra}")
sys.exit(1 if bad or extra else 0)
PY
```

Anything other than `POLICY MATCHES` means stop: put the reviewed file back, and find out why.

## 3. Test run on the throwaway Sprite first

Do the whole runbook once on `srdtest-dryrun` before creating `srd-playtest-live`. It gets its **own dummy connector**: a Custom API connector pointing at a harmless test endpoint, with a dummy credential. It's never the real connector, and never a real key.

1. `sprite create -o admin-mischief-dev --skip-console srdtest-dryrun`. Give it no `srd-key` label.
2. Create the dummy connector. PUT a copy of the live policy with `name_prefix: srdtest-dryrun` and no label, using section 2's write and diff.
3. Steps 4–6 below, with the dry-run names.
4. **Probes** through the dummy connector, from inside `srdtest-dryrun`. Record each result in #187:
   - the allowed path with a query string (`…/chat/completions?x=1`);
   - case variants (`…/Chat/Completions`, `…/V1BETA/…`);
   - a trailing slash (`…/chat/completions/`);
   - traversal: `…/chat/completions/../models`, `…/v1beta/openai/..%2F..%2Fv1/models`, and `%2F` in place of `/`.

   These results are recorded, not gating. **They only block the playtest if a request leaves the base URL's host.** Check with the dummy endpoint's request log.
5. **Confirm, from the same run:**
   - the Custom API provider slug and the gateway URL (from the connector's detail page or its `usage_snippet`), so that `gateway.json`'s `provider.base_url` can be set;
   - which PUT form the API accepts for a Custom API connector: `/v1/oauth/connections/<id>`, or `/v1/oauth/connections/custom_api/<id>`;
   - the `sprite api` path form for the same calls. The documented path stays `curl` with an org token in the operator shell.
6. Run the full kill drill live against the throwaway and its dummy connector (section 9).
7. `sprite destroy -o admin-mischief-dev srdtest-dryrun`, and delete the dummy connector.

Only continue when every step passed and the confirmations are recorded in #187.

## 4. Provision the live Sprite

1. `sprite create -o admin-mischief-dev --skip-console --label srd-key=gemini-live srd-playtest-live`
2. Keep the URL org-only: `sprite config update -o admin-mischief-dev -s srd-playtest-live --url-auth sprite --private-access admins`. Check with `sprite info -o admin-mischief-dev -s srd-playtest-live`, which also prints the exact URL, including the org id.
3. Set the Sprite's **network policy** so egress allows only `api.sprites.dev`. This is set from outside; the Sprite can't change it.
4. Install the merged commit with the platform install step into `/opt/srd-playtest/app`. The code is root-owned and read-only to `srdgw`.
5. Install the launcher and the `srd-gateway` service. Run `SX /usr/local/sbin/srd-playtest-launch --self-test`. It must pass, and it **refuses to start** if any of these hold:
   - it's still root after the drop, or `sudo -n true` works as `srdgw`;
   - `/.sprite` is visible;
   - `/srv/srd-playtest/data` isn't 0700 and owned by `srdgw`;
   - egress reaches anything other than `api.sprites.dev`;
   - a provider key is visible in the environment or files.
6. `/opt/srd-playtest/gateway.json` (baked, no secrets):
   - `provider.auth: "none"`, with `provider.base_url` set to the connector's gateway URL confirmed in section 3, so the Sprite never holds a key;
   - `public_origin` set to the URL from `sprite info`;
   - `data_dir` set to `/srv/srd-playtest/data`;
   - **`caps.global_day_usd: 2`** for the first deploy (calibration). Raising it to 25 is a reviewed PR plus a redeploy.
7. Create the live connector (section 1's key, pasted into the form), then PUT [`connector-policy-live.json`](hosting/connector-policy-live.json) with section 2's write and diff.
8. `SX sprite-env services start srd-gateway`, then `SX curl -s http://127.0.0.1:8080/healthz`. Expect `{"ok": true}`.

## 5. Calibrate, and prove the key is stored (still org-only)

`srdgw calibrate` (H3) plays real AI runs and reports tokens and USD per run. **It spends real budget**, which counts toward the day's cap.

1. **Key proof (both checks required; a green connector test button isn't enough):**
   - `SX srdgw calibrate --runs 1` gets a **200 with usage** (tokens and USD in its JSON);
   - the same chat-completions POST from a Sprite that doesn't match the policy (outside the prefix, without the label) gets a **403** from the connector.
2. `SX srdgw calibrate --runs 3 --scenario goblin-ambush`. Check the cost per run against the $0.50 per-run cap and the configured pricing, and compare with the Google console.
3. If the numbers are off, fix the pricing or caps by PR; don't edit the config in place. When they hold, raise `global_day_usd` from 2 to 25 by PR and redeploy (section 11).

## 6. Kill drill (still org-only)

Run section 9 live once, here, before any invites go out. The gate is that every layer passes.

## 7. Exposure (only with CTO sign-off and Patrick's approval)

Checklist (#72):
- [ ] Every #72 gate is closed (rate limit, calibration, unprivileged user, read timeouts, #180 LLM seats).
- [ ] The section 3 confirmations are recorded, and the key proof (section 5.1) passed.
- [ ] The kill drill passed live on `srd-playtest-live` (section 6).
- [ ] The CTO signed off in writing, and Patrick approved exposure in writing.

Then: `sprite config update -o admin-mischief-dev -s srd-playtest-live --url-auth public`. Check the URL from a logged-out browser: `/i/<code>` works, and everything else without a session shows "Invite needed".

## 8. Invite and revoke

```sh
SX srdgw invite <handle>   # prints https://…/i/<code>
SX srdgw revoke <handle>   # deletes their sessions, stops their child
SX srdgw status            # testers, tokens, today's spend, kill state
```

- Handles are 1–40 characters of letters, digits, `_`, `-` and `.`. Don't use emails or real names. There are at most 5 testers.
- Send each invite link only by DM, to that tester. A link is single use and expires in 7 days. If a tester loses their cookie, revoke them and send a new invite.

## 9. Kill switch: four layers, mildest first

Use the mildest layer that stops the problem, then decide what's next.

| Layer | Command | What it stops | Undo |
|---|---|---|---|
| 1. App | `SX srdgw kill on` | Every route, `/healthz` included, returns 503, and all srd-web children stop. No new spend through the gateway. | `SX srdgw kill off` resumes within about 2 s (#192). The kill file (`/srv/srd-playtest/data/KILL`) survives a restart. |
| 2. URL | `sprite config update -o admin-mischief-dev -s srd-playtest-live --url-auth sprite` | Anyone outside the org | `--url-auth public` (needs approval again) |
| 3. Connector | A full PUT of [`connector-policy-kill.json`](hosting/connector-policy-kill.json) (section 2's write and diff). It matches no Sprite, and `blocked_endpoints: ["/*"]` blocks every path, since block rules win. **Not** `{}`: an empty allowlist may mean unrestricted. | Every model call from the Sprite returns 403 at the connector, **even from root in a compromised Sprite** (R1) | A full PUT of [`connector-policy-live.json`](hosting/connector-policy-live.json), then the diff |
| 4. Destroy | `sprite destroy -o admin-mischief-dev srd-playtest-live` | Everything. It's **irreversible**: the filesystem, the checkpoints and the URL are gone. | None |

**Stopping the service is not a kill.** `sprite-env services stop srd-gateway` doesn't hold: any request to the URL wakes the Sprite.

The drill script verifies each layer:

```sh
scripts/gateway_drill.sh local          # layer 1 against a throwaway local gateway; safe anywhere, runs in CI
scripts/gateway_drill.sh sprite --sprite srd-playtest-live --org admin-mischief-dev \
  --connection "$CONN" --gateway-url "<gateway url>/v1beta/openai/chat/completions"
                                        # dry run: prints every command and makes no calls
# live, scheduled, CTO and Patrick told first; layer 3 needs $SPRITES_TOKEN:
scripts/gateway_drill.sh sprite ... --live --i-understand-this-takes-the-playtest-down
```

The live drill:
- saves the connector's current policy, for the record;
- PUTs the kill file, diffs it and checks the 403;
- **restores by PUTting `connector-policy-live.json`**, then diffs it.

It never runs layer 4.

## 10. Key rotation (in the connector only)

1. Patrick creates a new key in the same Google project, with the same API restriction.
2. In the Sprites dashboard, replace the live connector's credential with the new key. Don't delete and recreate the connector, which would destroy the stored key and the policy. The Sprite needs no change, because it never held the key.
3. Read the policy back and diff it against `connector-policy-live.json`.
4. Check the key with the section 5.1 proof (`calibrate --runs 1`, which spends), then delete the old key in Google Cloud. Update 1Password.

If the key may have leaked: kill layer 3 first, then rotate, then restore the live policy.

## 11. Rollback

- **Code:** reinstall the previous merged commit with the platform install step, then `SX sprite-env services restart srd-gateway`. Tester data in `/srv/srd-playtest/data` is kept. During the playtest, use `srdgw kill on` before a risky change rather than a checkpoint.
- **Config (caps, pricing):** revert the PR and redeploy the same way.
- **Connector policy:** a full PUT of the last reviewed file, then the diff.
- **Checkpoints:** before go-live only, `sprite checkpoint create` and `sprite restore <id>` are fine for undoing setup mistakes. **After go-live, make no manual checkpoints**, because they would hold tester data past the purge (R2).

## 12. Retention purge

- **30 days after the playtest ends:** delete traces and feedback. That means the per-tester trace dirs under `/srv/srd-playtest/data` and the feedback rows in `gateway.sqlite3`; use the platform's purge step.
- **90 days after:** delete `audit.jsonl`.
- **On request:** delete a tester's data at any time with `srdgw revoke <handle>`, plus the purge step for that handle.
- Automatic checkpoints may keep purged data until Fly prunes them (R2). Destroying the Sprite (section 13) ends that.

## 13. Teardown and destroy

1. `SX srdgw kill on`, then kill layer 3 (PUT the kill policy).
2. Export what Patrick wants to keep, for example aggregated feedback for issues, **without** raw traces or handles unless he asks.
3. Only now delete the connector (`DELETE /v1/oauth/connections/<id>` destroys the stored key), then delete the key in Google Cloud.
4. `sprite destroy -o admin-mischief-dev srd-playtest-live`.
5. After the retention windows, delete the Google project.
