# Hosting the playtest gateway on a Sprite (H1, #189)

This is the install for `srd-playtest-live`, following the CTO hosting plan rev 2. Patrick accepted residual risks R1–R4 (ADR 0003 addendum). **Nothing here runs until the CTO signs off and Patrick approves the deploy.** Infra Ops runs every step. The Gemini key lives only in the Sprites connector, and no step touches it.

| File | Role |
|---|---|
| `setup.sh` | One-time install inside the live Sprite, as root. It refuses any launcher that isn't the hash-pinned one, and any config that isn't connector mode. |
| `srd_playtest_launch.py` | The launcher, installed root-owned at `/usr/local/sbin/srd-playtest-launch`. Its SHA-256 is pinned in `LAUNCHER.sha256`; a test fails if they differ. |
| `network-policy.json` | The Sprite egress policy: only `api.sprites.dev`. It's set from outside, because the Sprite can't change it from inside. |
| `probe_connector.py`, `probe_policy.py`, `public_window.sh`, `ip_probe_server.py` | The probe tooling, already run on the throwaway at `83e6210` (results on #189). Its script fixes are on #72. |

## What the launcher guarantees

Every check fails closed with a named error and a hint, and nothing starts half-hardened. In order:

1. **Started as root** (`E_NOT_ROOT`). The service runs it through `sudo -n`.
2. **A private mount namespace** (`unshare --mount --propagation private`) (`E_NO_MOUNT_NS`).
3. **Root-side checks:**
   - the code matches the install manifest (`E_CODE_TAMPERED`), and is root-owned and not group/other writable (`E_CODE_PERMS`);
   - the config is `root:srdgw 0640`, with `provider.auth "none"`, no key fields, `client_ip_header` unset and the expected `data_dir` (`E_CONFIG`);
   - the data dir is `srdgw 0700` (`E_DATA_PERMS`);
   - `srdgw` is uid/gid 10001 and in no sudo-capable group (`E_USER`);
   - the egress policy is exactly `allow api.sprites.dev`, with no `include: defaults` (`E_EGRESS_POLICY`).
4. **`/.sprite` hidden** under an empty read-only tmpfs, in the gateway's namespace only (`E_HIDE_FAILED`).
5. **Drop to `srdgw` and self-test as `srdgw`:** `setpriv` with no groups, `no_new_privs`, and empty inheritable and bounding sets (`E_DROP_FAILED`). The self-test checks:
   - uid/gid (`E_STILL_PRIVILEGED`);
   - every capability set is 0 and NoNewPrivs is 1 (`E_CAPS`);
   - `sudo -n true` fails (`E_SUDO_WORKS`);
   - `/.sprite` is empty and `api.sock` is unreachable (`E_API_SOCK`);
   - the code isn't writable (`E_CODE_WRITABLE`);
   - no key-like variable in the environment (`E_KEY_IN_ENV`);
   - no Google API key pattern in config, data or code (`E_KEY_IN_FILES`);
   - `example.com` doesn't resolve while `api.sprites.dev` does (`E_EGRESS_OPEN`, `E_EGRESS_BLOCKED`).
6. **exec the gateway** as `srdgw` with the same `setpriv` flags and a minimal environment, binding `0.0.0.0:8080`.

`srdgw` (at `/usr/local/bin/srdgw`) is the operator CLI. It runs the same launcher in `--cli` mode (the same checks, minus the egress DNS probe), so `invite`, `revoke`, `kill on|off`, `status`, `calibrate` and `purge` all run as `srdgw` with `/.sprite` hidden. The kill-drill command is `sprite exec -s srd-playtest-live -- srdgw kill on`.

## Probe unknowns, for the CTO to rule on

The Sprites docs don't cover these, and the throwaway probe couldn't establish them. Each one fails closed at startup, so a wrong guess stops the gateway instead of weakening it.

| Unknown | What the code assumes | If the assumption is wrong |
|---|---|---|
| **Which user a service runs as** | It's the platform user with passwordless sudo (as the docs' own `sudo apt` examples suggest), so the service command is `sudo -n /usr/local/sbin/srd-playtest-launch`. | sudo isn't there or prompts: `E_NOT_ROOT`, nothing starts. |
| **Root and mount namespaces inside a Sprite** | Root can `unshare --mount` and mount a tmpfs over `/.sprite`. | Either is refused: `E_NO_MOUNT_NS` or `E_HIDE_FAILED`. The CTO rules whether to run without the hiding (it would leave `api.sock` reachable to the gateway user). |
| **Who can reach `/.sprite/api.sock`** | Nobody in the gateway's namespace once the tmpfs covers `/.sprite`. | Still listed or connectable as `srdgw`: `E_API_SOCK`. |
| **sudo for the gateway user** | `srdgw` has no sudoers entry and no sudo-capable group, so `sudo -n true` fails. The platform user keeps its own sudo (that's R1). | `E_SUDO_WORKS`. |
| **The egress policy file inside the Sprite** | `/.sprite/policy/network.json` shows the applied policy (docs). | Missing or different: `E_EGRESS_POLICY`. The DNS probe (`E_EGRESS_OPEN`) catches a policy that's present but not enforced. |
| **The client IP behind the Sprite proxy** | Not proven, so `client_ip_header` stays **unset** (CTO). The persisted global `/i/` cap covers it (R4). The launcher refuses a config that sets it. | It's proven later on the live Sprite during the exposure drill. |

## Operator steps (Infra Ops, after sign-off and approval)

The order matters (#203 MF4). The egress policy goes on **before** setup, because setup checks it first and the self-test that ends setup needs it. Setup itself needs no network: everything is pushed with `sprite file push`.

1. **Create the Sprite** `srd-playtest-live` with the label `srd-key=gemini-live`. Keep `url-auth sprite`.
2. **Push the code:** `git archive --format=tar <reviewed-sha> > app.tar`, then push `app.tar`, `deploy/sprite/` and the reviewed `gateway.json` (from `docs/gateway.sprite.example.json`: the connector `base_url`, `api: gemini`) with `sprite file push`.
3. **Egress, from outside:** `sprite api -o <org> /v1/sprites/srd-playtest-live/policy/network -- -X POST -H 'Content-Type: application/json' --data-binary @deploy/sprite/network-policy.json`. Read it back, and check that `/.sprite/policy/network.json` inside the Sprite shows exactly `allow api.sprites.dev`.
4. **Install:** `sprite exec -s srd-playtest-live -- sudo bash deploy/sprite/setup.sh app.tar gateway.json <reviewed-sha>`. It checks the egress policy first and stops at the first refusal. Its last steps run `--self-test` and, only if that passes, register the `srd-gateway` service.
5. **Connector policy:** a full PUT of the reviewed live policy (the native `generateContent` + `streamGenerateContent` allowlist), then read it back and diff.
6. **Live proof** (the deploy checklist): see below.
7. **First paid call:** `srdgw calibrate --runs 1` returns 200 with usage, and a non-matching Sprite gets 403 (CTO's final proof). That's real spend, so it needs Patrick's OK.

### Deploy checklist: live proof

- [ ] `sprite exec -s srd-playtest-live -- sudo -n /usr/local/sbin/srd-playtest-launch --self-test` prints `{"ok": true, ...}`. Attach the JSON to #189.
- [ ] *CTO's manual `srdgw` checks: to be filled in verbatim from the CTO's gate file.*
