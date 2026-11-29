# Hosting the playtest on a Sprite: runbook

Hosting plan rev 2 (CTO), #187. Decisions and accepted risks: [ADR 0003, hosting addendum](adr/0003-playtest-gateway-threat-model.md#addendum-hosting-on-a-sprite-cto-hosting-plan-rev-2-187). Kill drill: [`scripts/gateway_drill.sh`](../scripts/gateway_drill.sh) (#188).

> **Nothing in this runbook is done by an agent.** Patrick or Infra Ops runs every step by hand. **The URL stays org-only (`url-auth sprite`) until the CTO signs off and Patrick approves exposure** (#72 gates). Never paste the Gemini key anywhere except the connector form.

Names used below:

| | Value |
|---|---|
| Org | `admin-mischief-dev` |
| Sprite | `srd-playtest` (a throwaway test run uses `srd-playtest-dryrun`) |
| URL | `https://srd-playtest-admin-mischief-dev.sprites.app` |
| Gateway user | `srdgw` (uid/gid 10001), no sudo |
| Gateway data | `/data` (0700, `srdgw`): `gateway.sqlite3`, `audit.jsonl`, `KILL`, per-tester dirs |
| Operator CLI (in the Sprite) | `srdgw invite <handle>`, `revoke <handle>`, `kill on\|off`, `status`, `calibrate` |
| Connector | A Sprites **Custom API** connector for Gemini. Its id is `conn_…`, written `$CONN` below. |

The launcher, its self-test, the `srdgw` wrapper and the baked gateway config come from the platform issue (claude-code-neo, tracked alongside #187). Their exact file names will be filled in here when that lands. The steps below say what each one must do, so you can check it.

---

## 0. Before you start

- [ ] You can run `sprite` locally and have run `sprite login`. Check with `sprite org list` that `admin-mischief-dev` is configured.
- [ ] A Sprites org token for the connector API is in 1Password. Load it only into the shell you use for layer 3 of the drill (`export SPRITES_TOKEN=…`); never into the Sprite.
- [ ] You have read the ADR 0003 hosting addendum, including accepted risks R1–R4.

## 1. Google project and key (Patrick)

Patrick creates the paid key himself.

1. Create a **dedicated** Google Cloud project for the playtest; don't reuse an existing project.
2. Enable only the **Generative Language API**.
3. Create an API key and **restrict it to the Generative Language API**. If the console offers application restrictions, leave them unset; the connector is the only client.
4. Set a **quota** on the project's Generative Language requests (per minute and per day) low enough that the per-day cost can't pass the budget.
5. Set a **budget with an alert** on the project, for example alerts at 50%, 90% and 100% of the monthly figure Patrick picks. The gateway's own caps ($0.50 per run, $2 per tester per day, $25 per day overall) apply to normal play. **If the Sprite is compromised, they don't apply:** root in the Sprite can call the connector directly (ADR 0003, R1). Then the quota, the budget alert and kill layer 3 are the only limits, so set the quota as the real ceiling.
6. Put the key in 1Password, with a note: playtest only, the connector is its only client.

## 2. The connector

In the Sprites dashboard, Connectors, create a **Custom API** connector:

- Base URL: `https://generativelanguage.googleapis.com` (the gateway calls `/v1beta/openai/chat/completions` under it).
- Credential: paste the key from 1Password. It's stored by Sprites, never shown back, and never enters the Sprite.
- **Access policy (deny-by-default):**
  - not "Allow all sprites";
  - restrict to the playtest Sprite, by the label the platform issue sets or by name prefix `srd-playtest`;
  - `allowed_endpoints: ["/v1beta/openai/chat/completions"]`. The dashboard can't edit endpoint lists yet, so set this with the API (below).
- Note the connector id (`$CONN`) and its `gateway_base_url` (from `GET https://api.sprites.dev/v1/gateway/list`, called from inside the Sprite).

Setting the endpoint allowlist with the API, run from your shell with `$SPRITES_TOKEN`:

```sh
curl -s -X PUT -H "Authorization: Bearer $SPRITES_TOKEN" -H 'Content-Type: application/json' \
  --data '{"access_policy": {"name_prefix": "srd-playtest", "allowed_endpoints": ["/v1beta/openai/chat/completions"]}}' \
  "https://api.sprites.dev/v1/oauth/connections/custom_api/$CONN"
curl -s -H "Authorization: Bearer $SPRITES_TOKEN" "https://api.sprites.dev/v1/oauth/connections/custom_api/$CONN"   # read back and check
```

Use whichever selector (`name_prefix` or `sprite_labels`) the platform issue settles on. Combined selectors must both match. Sprites' docs don't say whether a PUT replaces or merges the policy, so always read it back.

## 3. Test run on a throwaway Sprite first

Do the whole runbook once on `srd-playtest-dryrun` before touching `srd-playtest`. Use a connector policy that admits only the dry-run Sprite, or a second throwaway connector with a low-quota key.

1. `sprite create -o admin-mischief-dev --skip-console srd-playtest-dryrun`
2. Steps 4–6 below, with that name.
3. Run the full kill drill live against it (section 9). The connector-layer check is what proves an empty policy really refuses the Sprite.
4. `sprite destroy -o admin-mischief-dev srd-playtest-dryrun`. Put the connector policy back to admit only the real Sprite.

Only continue when every step passed on the throwaway Sprite.

## 4. Provision

1. `sprite create -o admin-mischief-dev --skip-console srd-playtest`
2. Confirm the URL is org-only: `sprite config update -o admin-mischief-dev -s srd-playtest --url-auth sprite --private-access admins`, then `sprite info -o admin-mischief-dev -s srd-playtest`.
3. Set the Sprite's **network policy** so egress allows only `api.sprites.dev`. This is set from outside; the Sprite can't change it.
4. Put the repo on the Sprite at the commit Patrick merged, using the platform issue's install step. Code is root-owned and read-only to `srdgw`.
5. Install the launcher and the service from the platform issue. The launcher must:
   - run as root, hide `/.sprite` in a private mount namespace, create `/data` (0700, `srdgw`), then drop to uid/gid 10001 with no supplementary groups and no sudo;
   - run the self-test, and **refuse to start** if any check fails: still root; `sudo -n true` works; `/.sprite` is visible; `/data` isn't 0700 and owned by `srdgw`; egress reaches anything other than `api.sprites.dev`; the provider key is visible in the environment or files.
6. The gateway config (baked, no secrets) points the provider's `base_url` at the connector's gateway URL, so the Sprite never holds a key. It sets `public_origin` to the URL above and the caps for the first deploy at **`global_day_usd: 2`** (calibration). Raising it to 25 is a reviewed PR plus a redeploy.
7. Start the service and check `sprite exec -o admin-mischief-dev -s srd-playtest --no-stdin -- curl -s http://127.0.0.1:8080/healthz`, which should return `{"ok": true}`.

## 5. Calibrate (still org-only)

`srdgw calibrate` (H3) plays a few real AI runs and reports tokens and USD per run. **It spends real budget**, which counts toward the day's cap.

```sh
sprite exec -o admin-mischief-dev -s srd-playtest --no-stdin -- srdgw calibrate --runs 3 --scenario goblin-ambush
```

- Check the cost per run against the $0.50 per-run cap and the pricing in the config. Compare with what the Google console shows for the project.
- If the numbers are off, fix the pricing or caps by PR. Don't edit the config in place.
- When they hold, raise `global_day_usd` from 2 to 25 by PR and redeploy (rollback, section 11, shows the redeploy path).

## 6. Kill drill (still org-only)

Run section 9 live once, here, before any invites go out. The gate is that every layer passes.

## 7. Exposure (only with CTO sign-off and Patrick's approval)

Checklist (#72):
- [ ] Every #72 gate is closed (rate limit, calibration, unprivileged user, read timeouts, #180 LLM seats).
- [ ] The kill drill passed live on this Sprite (section 6).
- [ ] The CTO signed off in writing, and Patrick approved exposure in writing.

Then: `sprite config update -o admin-mischief-dev -s srd-playtest --url-auth public`. Check the URL from a logged-out browser: `/i/<code>` works, and everything else without a session shows "Invite needed".

## 8. Invite and revoke

```sh
sprite exec -o admin-mischief-dev -s srd-playtest --no-stdin -- srdgw invite <handle>   # prints https://…/i/<code>
sprite exec -o admin-mischief-dev -s srd-playtest --no-stdin -- srdgw revoke <handle>   # deletes their sessions, stops their child
sprite exec -o admin-mischief-dev -s srd-playtest --no-stdin -- srdgw status            # testers, tokens, today's spend, kill state
```

- Handles are 1–40 characters of letters, digits, `_`, `-` and `.`. Don't use emails or real names. There are at most 5 testers.
- Send each invite link only by DM, to that tester. A link is single use and expires in 7 days. If a tester loses their cookie, revoke them and send a new invite.

## 9. Kill switch: four layers, mildest first

Use the mildest layer that stops the problem, then decide what's next.

| Layer | Command | What it stops | Undo |
|---|---|---|---|
| 1. App | `srdgw kill on` (in the Sprite) | Every route, `/healthz` included, returns 503, and all srd-web children stop. No new spend. | `srdgw kill off` resumes within about 2 s (#192). The kill file survives a restart. |
| 2. URL | `sprite config update -o admin-mischief-dev -s srd-playtest --url-auth sprite` | Anyone outside the org | `--url-auth public` (needs approval again) |
| 3. Connector | Set the connector's `access_policy` to `{}` (deny all). Save the old policy first. | Every model call from the Sprite: 403 at the connector, even if the Sprite is compromised | PUT the saved policy back |
| 4. Destroy | `sprite destroy -o admin-mischief-dev srd-playtest` | Everything. It's **irreversible**: the filesystem, the checkpoints and the URL are gone. | None |

**Stopping the service is not a kill.** Any request to the URL wakes the Sprite.

The drill script verifies each layer:

```sh
scripts/gateway_drill.sh local          # layer 1 against a throwaway local gateway; safe anywhere, runs in CI
scripts/gateway_drill.sh sprite --sprite srd-playtest --org admin-mischief-dev \
  --connection "$CONN" --gateway-url "<gateway_base_url>/v1beta/openai/chat/completions"
                                        # dry run: prints every command and makes no calls
# live, scheduled, CTO and Patrick told first; layer 3 needs $SPRITES_TOKEN:
scripts/gateway_drill.sh sprite ... --live --i-understand-this-takes-the-playtest-down
```

The live drill saves the connector's current policy to a 0600 temp file and prints its path. **PUT it back after the drill.** The drill never runs layer 4.

## 10. Key rotation (in the connector only)

1. Patrick creates a new key in the same Google project, with the same API restriction.
2. In the Sprites dashboard, update the connector's credential to the new key. The Sprite needs no change, because it never held the key.
3. Check it: one `srdgw calibrate --runs 1` (this spends), or watch the audit log for a successful model call.
4. Delete the old key in Google Cloud. Update 1Password.

If the key may have leaked: kill layer 3 first, then rotate, then restore the policy.

## 11. Rollback

- **Code:** reinstall the previous merged commit with the platform issue's install step, then restart the service. Tester data in `/data` is kept. Before a risky change during the playtest, use `srdgw kill on` rather than a checkpoint (no manual checkpoints after go-live; accepted risk R2).
- **Config (caps, pricing):** revert the PR and redeploy the same way.
- **Before go-live only:** `sprite checkpoint create` and `sprite restore <id>` are fine for undoing setup mistakes. After go-live, checkpoints would hold tester data past the purge, so don't create any.

## 12. Retention purge

- **30 days after the playtest ends:** delete traces and feedback. That means the per-tester trace dirs under `/data` and the feedback rows in `gateway.sqlite3`; use the purge step from the platform issue. Keep the weekly digest that chief-of-staff already sent.
- **90 days after:** delete `audit.jsonl`.
- **On request:** delete a tester's data at any time with `srdgw revoke <handle>`, plus the purge step for that handle.
- Automatic checkpoints may keep purged data until Fly prunes them (accepted risk R2). Destroying the Sprite (section 13) ends that.

## 13. Teardown and destroy

1. `srdgw kill on`.
2. Export what Patrick wants to keep, for example aggregated feedback for issues, **without** raw traces or handles unless he asks.
3. Remove the Sprite from the connector policy (layer 3). Then delete the connector (`DELETE /v1/oauth/connections/<id>` destroys the stored credential) and delete the key in Google Cloud.
4. `sprite destroy -o admin-mischief-dev srd-playtest`.
5. After the retention windows, delete the Google project.
