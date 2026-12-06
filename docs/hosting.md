# Hosting the playtest on a Sprite: runbook

Hosting plan rev 2 (CTO), #187. Decisions and accepted risks: [ADR 0003, hosting addendum](adr/0003-playtest-gateway-threat-model.md#addendum-hosting-on-a-sprite-cto-hosting-plan-rev-2-187). Kill drill: [`scripts/gateway_drill.sh`](../scripts/gateway_drill.sh) (#188). Reviewed connector policies: [`docs/hosting/`](hosting/).

> **Nothing in this runbook is done by an agent.** Patrick or Infra Ops runs every step by hand. **The URL stays org-only (`url-auth sprite`) until the CTO signs off and Patrick approves exposure** (#72 gates). Never paste the Gemini key anywhere except the connector form.

Names used below:

| | Value |
|---|---|
| Org | `opendm-demo` (this runbook first used `admin-mischief-dev`) |
| Live Sprites (the pool) | `srd-playtest-live-01`, `-02` and `-03` in org `opendm-demo` (Infra Ops, read-only check, Dec 5 2026), each labelled exactly `srd-key=gemini-live`, URL auth `sprite` while idle. The opendm Worker claims them by the name prefix `srd-playtest-live-` and that label, and makes a URL public only for the game it runs. URL `https://<sprite>-<org-id>.sprites.app`; `sprite info` prints the exact URL. `$SPRITE` below is one of them: repeat a per-Sprite step for each. |
| Throwaway Sprite (H1 test run) | `srdtest-dryrun`. It's outside the live name prefix, has **no** `srd-key` label, and uses its **own throwaway-scoped probe connector**, never the live one. |
| Service | `srd-gateway`, run by `sprite-env services start\|stop\|restart\|get srd-gateway`. Logs: `/.sprite/logs/services/srd-gateway.log`. |
| Launcher | `/usr/local/sbin/srd-playtest-launch` (root-owned, hash-pinned). `--self-test` runs the checks on their own. |
| Code and config | `/opt/srd-playtest/app` (root-owned, read-only); `/opt/srd-playtest/gateway.json` (no secrets) |
| Gateway data | `/srv/srd-playtest/data` (0700, `srdgw` 10001): `gateway.sqlite3`, `audit.jsonl`, `KILL`, per-tester dirs |
| Operator CLI (in the Sprite) | `/usr/local/bin/srdgw invite <handle>`, `revoke <handle>`, `kill on\|off`, `status`, `calibrate`. It's a root-owned wrapper that runs as `srdgw` with the baked config. |
| Live connector | The Sprites **Google Gemini provider connector** (provider `gemini`, type `api_key`), `$CONN` below. Its id is opaque (for example `DeaSns9CUT6lucCL8NRz1w`) or `conn_…`. Gateway: `https://api.sprites.dev/v1/gateway/gemini/$CONN`. Policy file: [`connector-policy-live.json`](hosting/connector-policy-live.json). A Custom API connector is the documented fallback **only** if the provider connector is unavailable in the org or fails the probe. |
| Kill policy | [`connector-policy-kill.json`](hosting/connector-policy-kill.json) |
| Block-wins policy (drill only) | [`connector-policy-blockwins.json`](hosting/connector-policy-blockwins.json): the live policy plus `generateContent` blocked and `/v1beta/models` allowed. Applied for seconds during the drill to prove block-beats-allow, then the live file is restored. |

`SX` below stands for `sprite exec -o opendm-demo -s $SPRITE --no-stdin --`.

The platform work (claude-code-neo, H1–H2) provides the launcher, the service definition, the `srdgw` wrapper, `provider.auth = "none"` and the install step. This runbook uses their names.

---

## 0. Before you start

- [ ] You can run `sprite` locally and have run `sprite login`. Check with `sprite org list` that `opendm-demo` is configured.
- [ ] A Sprites org token for the connector API is in 1Password. Load it only into the operator shell you use for connector writes (`export SPRITES_TOKEN=…`), never into a Sprite.
- [ ] You have read the ADR 0003 hosting addendum, including accepted risks R1–R4. In particular, under R1 a root attacker in the Sprite bypasses the gateway caps.

## 1. Google project and key (Patrick)

Patrick creates the paid key himself.

1. Create a **dedicated** Google Cloud project for the playtest; don't reuse an existing project.
2. Enable only the **Generative Language API**.
3. Create an API key and **restrict it to the Generative Language API**. If the console offers application restrictions, leave them unset; the connector is the only client.
4. Set a **quota** on the project's Generative Language requests (per minute and per day) low enough that the per-day cost can't pass the budget.
5. Set a **budget with an alert** on the project, for example alerts at 50%, 90% and 100% of the monthly figure Patrick picks.
   - The gateway's own caps ($1.00 per run, $2 per tester per day, $25 per day overall) apply to normal play.
   - **If the Sprite is compromised, they don't apply:** root in the Sprite can call the connector directly (ADR 0003, R1). Then the quota, the budget alert and kill layer 3 are the only limits, so set the quota as the real ceiling.
6. Put the key in 1Password, with a note: playtest only, the connector is its only client.

## 2. Connector policy writes: always a full PUT from a reviewed file

The connector's access policy is the boundary that keeps the key away from everything except the live Sprite. Rules:

- **Every write is a full PUT of a reviewed JSON file** from [`docs/hosting/`](hosting/), then **read back and diffed**. A PUT replaces the whole access policy, so never PUT a partial policy. `allowed_endpoints` can only be set through the API; the dashboard can't edit endpoint lists.
- The live policy needs **both** `name_prefix: srd-playtest-live` **and** the label `srd-key=gemini-live`, with `allow_all: false`.
- It **allows only** the two native calls the gateway makes, pinned to the shipped model: `/v1beta/models/gemini-4-neon:generateContent` and `:streamGenerateContent`. The OpenAI-compatible path is refused by this connector, so the gateway uses the native transport (#200).
- It **blocks**, as defense in depth: `/v1beta/files*`, `/upload/*`, `/v1beta/cachedContents*`, `/v1beta/tunedModels*`, `/v1beta/batches*`, `/v1beta/openai/*`, and the models list as the **exact** path `/v1beta/models`. A `/v1beta/models*` wildcard would block the playtest itself. Block rules beat allow rules.
- **Query strings:** the connector's path matching ignores the query string (H1 probe). That's accepted, because the gateway builds every provider URL itself from its config: `{base_url}/v1beta/models/{model}:generateContent`, or `:streamGenerateContent?alt=sse`, the only query it ever adds. It never forwards a client's path or query (#200).
- **Never delete the connector** except at teardown (section 13): deleting it destroys the stored key.
- Changing a policy file means a reviewed PR. Don't edit one in place before a PUT.

The write, run from the operator shell with `$SPRITES_TOKEN`:

```sh
API="https://api.sprites.dev/v1/oauth/connections/$CONN"        # the PUT and GET form the H1 probe confirmed
FILE=docs/hosting/connector-policy-live.json                    # or connector-policy-kill.json
curl -s --fail -X PUT -H "Authorization: Bearer $SPRITES_TOKEN" -H 'Content-Type: application/json' --data @"$FILE" "$API" >/dev/null
curl -s --fail -H "Authorization: Bearer $SPRITES_TOKEN" "$API" > /tmp/policy-readback.json
python3 - "$FILE" /tmp/policy-readback.json <<'PY'
import json, sys
want = json.load(open(sys.argv[1]))["access_policy"]
raw = json.load(open(sys.argv[2]))
raw = raw.get("connection", raw)            # the API answers {"connection": {...}}
got = raw.get("access_policy") or {}
extra = {k: v for k, v in got.items() if k not in want and v not in (None, False, [], "")}
bad = {k: (want[k], got.get(k)) for k in want if got.get(k) != want[k]}
print("POLICY MATCHES" if not bad and not extra else f"POLICY MISMATCH: differs={bad} unexpected={extra}")
sys.exit(1 if bad or extra else 0)
PY
```

Anything other than `POLICY MATCHES` means stop: put the reviewed file back, and find out why.

## 3. Test run on the throwaway Sprite first (done for H1, #189)

The H1 probe (`deploy/sprite/probe_policy.py`, #189) ran this against `srdtest-dryrun` with a **probe connector holding Patrick's real key**. That connector was scoped to the throwaway by a policy with `name_prefix: srdtest-dryrun` and no label, and the probe **deleted it at teardown**. It was never the live connector. What it established (run 2, 83e6210):

- **Connector:** the Gemini provider connector is provider `gemini`, type `api_key`, and it validates the key when it's created. Its gateway is `https://api.sprites.dev/v1/gateway/gemini/<connection_id>`. Ids are opaque.
- **Policy writes:** a full PUT of the whole `access_policy` to `/v1/oauth/connections/<id>`. A GET answers `{"connection": {...}}`.
- **Endpoint lists:** allow and block lists are enforced, and **block beats allow**. Exact paths match on the allow side; the drill re-proves exact paths on the block side (section 9).
- **Path matching:**
  - The query string is ignored.
  - Upper-case variants are never allowed.
  - Traversal (`..`, `%2F`) gets a 400 before any policy check.
- **Native calls:** `generateContent`, `streamGenerateContent?alt=sse` and `countTokens` work. The gateway uses only the first two, so only they are allowed.
- **OpenAI-compatible path:** `/v1beta/openai/chat/completions` is **refused** by this connector.

To repeat it, for example after a Sprites change, use the same probe the same way. Patrick OKs the spend, the probe connector is scoped to the throwaway and deleted at teardown, and the throwaway is destroyed afterwards. Record the results in the hosting issue.

## 4. Provision the live Sprites

Do each step for each Sprite of the pool (`$SPRITE` = `srd-playtest-live-01`, `-02`, `-03`).

1. `sprite create -o opendm-demo --skip-console --label srd-key=gemini-live $SPRITE`
2. Keep the URL org-only: `sprite config update -o opendm-demo -s $SPRITE --url-auth sprite --private-access admins`. Check with `sprite info -o opendm-demo -s $SPRITE`, which also prints the exact URL, including the org id.
3. **Egress, from outside.** Set the Sprite's network policy to allow only `api.sprites.dev`; the Sprite can't change it from inside. Then read it back through the API and record the read-back in the run log **before setup**. This read-back is the proof of exactness ("only `api.sprites.dev`"). It's required: Sprites 0.0.5 doesn't expose `/.sprite/policy/network.json` inside the Sprite, and a behavioural probe can't prove "only" (#207).
   ```sh
   sprite api -o opendm-demo /v1/sprites/$SPRITE/policy/network -- -X POST \
     -H 'Content-Type: application/json' --data-binary @deploy/sprite/network-policy.json
   sprite api -o opendm-demo /v1/sprites/$SPRITE/policy/network | tee -a run.log
   ```
   The read-back must show exactly `{"rules": [{"action": "allow", "domain": "api.sprites.dev"}]}`: one rule, no `include: defaults`, no wildcard. Anything else stops the deploy here.
4. **Gate 1: create the live connector.** Go to Dashboard > Sprites > Connectors > **Google Gemini** and paste section 1's key; it's validated at create. Note its id (`$CONN`). Then PUT [`connector-policy-live.json`](hosting/connector-policy-live.json) with section 2's write and diff it. `gateway.json` names `$CONN`, so this comes before step 5.
5. **Push the code and `gateway.json`.** Run `git archive --format=tar <reviewed-sha> > app.tar`, then `sprite file push` the `app.tar`, `deploy/sprite/` and the reviewed `gateway.json` (from `docs/gateway.sprite.example.json`). `gateway.json` is baked and holds no secrets:
   - `provider.api: "gemini"` (the native transport, #200) and `provider.auth: "none"`, with `provider.base_url` set to `https://api.sprites.dev/v1/gateway/gemini/$CONN` and `provider.model` set to `gemini-4-neon`. The Sprite never holds a key.
   - `public_origin` set to the URL from `sprite info`;
   - `data_dir` set to `/srv/srd-playtest/data`;
   - **`caps.global_day_usd: 2`** for the first deploy (calibration). Raising it to 25 is a reviewed PR plus a redeploy.
   - **`narrator`** (#217) is `"off"` by default, which means no narrator flag. `"offline"` gives the deterministic DM.
     - **`"broker"`** turns on the AI DM. Its model calls go through the gateway's broker on each run's pass, are metered by the same caps, and fall back to offline text on any refusal or failure.
     - **It's a spend change:** with `"broker"`, even an offline-seat run is a paid run. It uses a run token and can owe feedback.
     - **Turning it on** is a reviewed PR to `gateway.json` plus a redeploy (section 11), never an in-place edit.
     - **One place only:** set it with this key, not with `--narrator` in `srd_web_cmd`. The config refuses both.
6. **Install:** `SX sudo bash deploy/sprite/setup.sh app.tar gateway.json <reviewed-sha>`. setup **installs only**. It proves egress closed before installing anything and prints which proof it used:
   - `egress proof: policy file …` when `/.sprite/policy/network.json` exists, which must then match exactly;
   - `egress proof: behavioural probe …` when the file is absent (ENOENT). The probe is then mandatory: `example.com` and `generativelanguage.googleapis.com` must answer REFUSED/NXDOMAIN, a raw-IP connect to `1.1.1.1:443` must fail, and `api.sprites.dev` must resolve.

   Any other read error refuses. setup installs the code, config, data dir, user `srdgw`, the hash-pinned launcher and `srdgw`, then runs `--self-test`. It stops at the first refusal, and it **never creates or starts the service**.
7. **Self-test:** run `SX sudo -n /usr/local/sbin/srd-playtest-launch --self-test` (it needs root, so `sudo -n`). It must print `{"ok": true, ..., "egress_proof": "policy-file" | "probe"}`; attach that JSON to the run log. It **refuses to start** if any of these hold:
   - it's still root after the drop, or `sudo -n true` works as `srdgw`;
   - `/.sprite` is visible;
   - `/srv/srd-playtest/data` isn't 0700 and owned by `srdgw`;
   - egress isn't proven closed (`E_EGRESS_POLICY`, `E_EGRESS_OPEN`, `E_EGRESS_UNPROVEN`) or `api.sprites.dev` doesn't resolve (`E_EGRESS_BLOCKED`);
   - a provider key is visible in the environment or files.
8. **Service, as its own step, only once the deploy is ready to serve** (after step 7 passes):
   ```sh
   SX sprite-env services create srd-gateway --cmd /usr/bin/sudo \
     --args "-n,/usr/local/sbin/srd-playtest-launch" --http-port 8080 --no-stream
   SX sprite-env services start srd-gateway
   SX curl -s http://127.0.0.1:8080/healthz      # expect {"ok": true}
   ```
   The URL stays `url-auth sprite` until section 7.

## 5. Calibrate, and prove the key is stored (still org-only)

`srdgw calibrate` (H3) plays real AI runs and reports tokens and USD per run. **It spends real budget**, which counts toward the day's cap.

1. **Key proof (both checks required; a green connector test button isn't enough):**
   - `SX srdgw calibrate --runs 1` gets a **200 with usage** (tokens and USD in its JSON);
   - the same `generateContent` POST from a Sprite that doesn't match the policy (outside the prefix, without the label) gets a **403** from the connector. The drill's prefix-denial check (section 9) does exactly this.
2. `SX srdgw calibrate --runs 3 --scenario goblin-ambush`. Check the cost per run against the $1.00 per-run cap and the configured pricing, and compare with the Google console.
3. If the numbers are off, fix the pricing or caps by PR; don't edit the config in place. When they hold, raise `global_day_usd` from 2 to 25 by PR and redeploy (section 11).

## 6. Exposure drill (still org-only)

Run both before any invites go out. The gate is that every check passes.

1. **Kill drill, live** (section 9) on each `$SPRITE`. For the prefix-denial check, first create a throwaway `srdprobe-other` (`sprite create -o opendm-demo --skip-console srdprobe-other`: no label, outside the prefix), and destroy it after the drill. Pass it as `--other-sprite srdprobe-other`. Before any kill, the drill re-verifies the live connector policy:
   - the allowed calls pass;
   - the exact `/v1beta/models` block and the other blocks hold;
   - block beats allow;
   - a Sprite outside the prefix is denied.

   Then it runs and restores layers 1–3.
2. **Client-IP handling, behind auth** (CTO, #204). `client_ip_header` stays **off**, and there is no IP to compare.
   - **What the gateway does:** it logs no client IP at all. The audit log has no IP field, and `/i/` attempts store timestamps only.
   - **The `/i/` limiter:** it keys on the TCP peer, which behind Sprites is usually the Sprites proxy, so all testers may share one bucket. It never reads `X-Forwarded-For`. That's accepted.
   - **Authenticated limits:** they key on the session's tester id.
   - **Code tests:** `test_x_forwarded_for_is_never_read` and `TestPeerIpWhenUnconfigured` in `tests/test_gateway_h2.py` cover this.

   What the live check proves is that a spoofed header can't buy a fresh bucket. Do it **before any invites go out**, because it fills the `/i/` bucket for up to an hour:
   1. As an org member, send `GET /i/x` (an invalid code) to the playtest URL 10 times within a minute. The default is `invite_ip_per_hour: 10`. Then send it once more. It must get **429** "Too many attempts".
   2. Send 5 more, each with a different spoofed header (`X-Forwarded-For: 203.0.113.1` through `.5`). **Every one must still get 429.**
   3. If any spoofed request gets anything other than 429 (for example the usual 404), the spoofed header changed the bucketing. **Stop and report it to the CTO**, with the responses. Don't turn on `client_ip_header` without a ruling.
   4. Afterwards, wait out the hour (`Retry-After: 3600`) or restart the service, which resets the in-memory per-peer bucket. The global `/i/` cap (`invite_global_per_hour`) is persisted, so it also counts these attempts.

## 7. Exposure (only with CTO sign-off and Patrick's approval)

Checklist (#72):
- [ ] Every #72 gate is closed (rate limit, calibration, unprivileged user, read timeouts, #180 LLM seats).
- [ ] The key proof (section 5.1) passed.
- [ ] The exposure drill passed on each `$SPRITE` (section 6): the live policy verification, block-wins, every kill layer with its restore, and the spoofed-`X-Forwarded-For` check.
- [ ] The CTO signed off in writing, and Patrick approved exposure in writing.

Then: `sprite config update -o opendm-demo -s $SPRITE --url-auth public`. Check the URL from a logged-out browser: `/i/<code>` works, and everything else without a session shows "Invite needed".

## 8. Invite and revoke

```sh
SX srdgw invite <handle>   # prints https://…/i/<code>
SX srdgw revoke <handle>   # deletes their sessions, stops their child
SX srdgw status            # testers, tokens, today's spend, kill state
```

- Handles are 1–40 characters of letters, digits, `_`, `-` and `.`. Don't use emails or real names. There are at most 5 testers.
- Send each invite link only by DM, to that tester. A link is single use and expires in 7 days. If a tester loses their cookie, revoke them and send a new invite.
- **What the tester sees (#213):**
  - Opening the link shows a short "You're in" page that sets the session cookie and moves on to the game by itself.
  - If it doesn't move on, the tester taps **Continue**.
  - The link isn't a redirect, because a browser withholds the new `SameSite=Strict` cookie on a redirect that began with a link clicked in another site or app, and a reload doesn't fix that. That's the "Invite needed" after a good redeem.
- **If a tester still sees "Invite needed":**
  - Read the access lines with `SX tail -n 200 /.sprite/logs/services/srd-gateway.log | grep 'srd-gateway access'`. Each line has the route, the status, `session_cookie=y|n` and `valid=y|n`, and never a value.
  - `session_cookie=n` means the browser didn't send the cookie. Check for a private window, blocked cookies, or a different host.
  - `session_cookie=y valid=n` means the session is expired, revoked or malformed. Revoke the tester and send a new invite.
  - Other cookies on the origin, such as the Sprites login cookie, are ignored, as long as all of them together stay under 16 KiB.

## 9. Kill switch: four layers, mildest first

Use the mildest layer that stops the problem, then decide what's next.

| Layer | Command | What it stops | Undo |
|---|---|---|---|
| 1. App | `SX srdgw kill on` | Every route, `/healthz` included, returns 503, and all srd-web children stop. No new spend through the gateway. | `SX srdgw kill off` resumes within about 2 s (#192). The kill file (`/srv/srd-playtest/data/KILL`) survives a restart. |
| 2. URL | `sprite config update -o opendm-demo -s $SPRITE --url-auth sprite` | Anyone outside the org | `--url-auth public` (needs approval again) |
| 3. Connector | A full PUT of [`connector-policy-kill.json`](hosting/connector-policy-kill.json) (section 2's write and diff). Its selectors match no Sprite (prefix `srd-killed-nomatch`, no live label, `allow_all: false`), and `blocked_endpoints: ["/*"]` blocks every path too. **Not** `{}`: an empty allowlist may mean unrestricted. | Every model call from the Sprite returns 403 at the connector, **even from root in a compromised Sprite** (R1) | A full PUT of [`connector-policy-live.json`](hosting/connector-policy-live.json), then the diff |
| 4. Destroy | `sprite destroy -o opendm-demo $SPRITE` | Everything. It's **irreversible**: the filesystem, the checkpoints and the URL are gone. | None |

**Stopping the service is not a kill.** `sprite-env services stop srd-gateway` doesn't hold: any request to the URL wakes the Sprite.

The drill script verifies each layer:

> **Pending (Dec 5 2026):** `scripts/gateway_drill.sh` still accepts only `--sprite srd-playtest-live` or `srdtest-dryrun` and `--org admin-mischief-dev`, so it refuses the pool's names. Its allowlist is a safety gate and changes only with the CoS's OK; until then the command below is the old single-Sprite form.

```sh
scripts/gateway_drill.sh local          # layer 1 against a throwaway local gateway; safe anywhere, runs in CI
scripts/gateway_drill.sh sprite --sprite srd-playtest-live --org admin-mischief-dev \
  --connection "$CONN" --other-sprite srdprobe-other
                                        # dry run: prints every command and makes no calls
# live, scheduled, CTO and Patrick told first; layer 3 needs $SPRITES_TOKEN:
scripts/gateway_drill.sh sprite ... --live --i-understand-this-takes-the-playtest-down
```

The live drill:
- **verifies the live policy first**. Model probes send empty `contents`, so the provider answers 400 and nothing is billed.
  - `generateContent` and the stream pass the connector (not 403).
  - `GET /v1beta/models`, files, cachedContents, tunedModels and batches, and `POST /v1beta/openai/chat/completions`, each get 403.
  - `generateContent` from `--other-sprite` gets 403 (the prefix denial).
- **proves block-wins** with a full PUT of `connector-policy-blockwins.json`. `generateContent` (now on both lists) must get 403, and so must `GET /v1beta/models`, which is now allowed too, so the exact-path block beats an exact allow. Then it does a full PUT of the live file and diffs it, and `generateContent` must pass again.
- **kills** layers 1–3: PUTs the kill file, diffs it and checks the 403.
- **always restores**, from an EXIT/INT/TERM trap, even after a failure or an interrupt. It does a full PUT of `connector-policy-live.json`, then **re-GETs the policy and diffs it against the live file**. If they differ, it fails loudly with `!!! CONNECTOR NOT RESTORED`. It also checks that `generateContent` passes again, and turns `kill off`.

The connection id is `conn_…` or an opaque 16–80-character id; the drill derives the gateway URL from it.

It never runs layer 4.

## 10. Key rotation (in the connector only)

1. Patrick creates a new key in the same Google project, with the same API restriction.
2. In the Sprites dashboard, replace the live Gemini connector's key with the new one; it's validated on save. Don't delete and recreate the connector, which would lose the policy and change `$CONN`. The Sprite needs no change, because it never held the key.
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
4. `sprite destroy -o opendm-demo $SPRITE`.
5. After the retention windows, delete the Google project.
