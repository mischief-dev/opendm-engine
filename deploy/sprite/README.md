# Hosting the playtest gateway on a Sprite (H1, #189)

This is the install for `srd-playtest-live`, following the CTO hosting plan rev 2. Patrick accepted residual risks R1–R4 (ADR 0003 addendum). **Nothing here runs until the CTO signs off and Patrick approves the deploy.** Infra Ops runs every step. The Gemini key lives only in the Sprites connector, and no step touches it.

| File | Role |
|---|---|
| `setup.sh` | One-time install inside the live Sprite, as root. It refuses any launcher that isn't the hash-pinned one, and any config that isn't connector mode. |
| `srd_playtest_launch.py` | The launcher, installed root-owned at `/usr/local/sbin/srd-playtest-launch`. Its SHA-256 is pinned in `LAUNCHER.sha256`; a test fails if they differ. |
| `pool_fill.sh` | P1: fills the demo pool. It creates `PREFIX-NN` with a label, then closes egress from outside and checks the read-back. Then it pushes, runs `setup.sh` and `--self-test`, and makes a `clean` checkpoint. It skips names that exist, stops at the first failure and never destroys a Sprite. |
| `pool_collect.sh` | P1: collects finished sessions (`outbox/<id>.done`) from `PREFIX-NN`. Each save's sha256 is checked, it's opened read-only, and it's written to `DEST/demo/<id>.sqlite` with the sidecar `<id>.json`, in 0700 directories. A second run is a no-op. It never destroys or deletes anything. Every read on a Sprite runs as `srdgw` (`sudo -n -u srdgw`), because the data dir is `srdgw 0700`, and any failure stops the run (CoS 5198). Default outbox: `/srv/srd-playtest/data/outbox` (`--outbox`). |
| `network-policy.json` | The Sprite egress policy: only `api.sprites.dev`. It's set from outside, because the Sprite can't change it from inside. |
| `probe_connector.py`, `probe_policy.py`, `public_window.sh`, `ip_probe_server.py` | The probe tooling, already run on the throwaway at `83e6210` (results on #189). Its script fixes are on #72. |

## Demo mode: the opendm.dev demo front (CoS 5198)

The demo front (`src/srd2024/gateway/demo_front.py`) runs **inside the gateway process**. One process owns the public port. With a `demo` block in `gateway.json`, that port serves only the signed demo API (`/v1/*`) and `/healthz`. Invites (`/i/...`), `/gw/...` and the playtest app all answer 404 (CoS 5214). Each demo session's process gets its broker access (`SRD_BROKER_URL`, `SRD_BROKER_CHILD_KEY`) from the gateway's ChildManager, the same way a playtest child does. The key is its own and works only while that process lives. The process gets nothing else from the gateway's environment. Its broker runs are charged to one fixed tester, `demo`, which the gateway creates on first start. There is no tester per visitor (CoS 5214 (a)).

The `gateway.json` keys demo mode needs (the config refuses to load without them):

| Key | Value | Why |
|---|---|---|
| `dm_enabled` | `true` | Demo sessions are AI DM games: broker runs of kind `dm`, one per session (`game_id` = the session id). |
| `dm_tools` | `true` | The Master's tool turns go through `/broker/v1/gemini/generate` (the `dm_tools.py` allowlist). |
| `narrator` | `"broker"` | Every model call goes through this gateway's broker on the run's pass, metered by `caps`. |
| `caps` | `per_run_usd <= per_tester_day_usd <= global_day_usd` (the config enforces this order) | `per_run_usd` caps one session. All demo sessions share the one `demo` tester, so `per_tester_day_usd` is the demo's daily cap inside the gateway. `global_day_usd` caps the gateway as a whole. The Worker's day budget (`web/worker/src/lifecycle.js` in opendm) stays the real cap, so set these at or above it. |
| `limits.max_runs_per_tester_day` | at least the demo's sessions per day | Every session is at least one run for the `demo` tester. The default is 20. |
| `opendm` | unset | It also serves `/v1/*`, so the config refuses both together. |
| `demo` | the object below | |

`demo` keys:

| Key | |
|---|---|
| `secret_file` | The Worker's signing secret (`DEMO_SIGNING_KEY` on the Worker side), at least 32 bytes. Owned by `srdgw`, mode 600, under `/srv/srd-playtest/data`. It's never in argv or the config. A secret key put in the config is refused. |
| `run_state`, `deadline_epoch`, `session_cap` | `demo_limits.RunState`: the run's deadline (unix seconds) and its session cap. After the deadline, every demo request gets 503, also after a restart. |
| `child_argv` | The session process: `["/opt/srd-playtest/venv/bin/python", "-m", "opendm.demo.child"]`. The interpreter path must be absolute, because the launcher's environment is minimal. The runtime comes from the demo bundle (below), and setup checks this argv. |
| `save_dir`, `outbox` | Absolute paths under `/srv/srd-playtest/data`. `outbox` is what `pool_collect.sh --outbox` reads, by default `/srv/srd-playtest/data/outbox`. |
| `module`, `character`, `tester_handle` | Optional. Defaults: `lamplighters-vault`, `kaelen`, `demo`. |

Each session process makes its own save in `save_dir` (opendm 5298 fix and later): the Lamplighter's Vault with the demo prefab, on a fresh random seed that the save records. The prefab is the child's `--character`, `kaelen` by default. If `character` is set to another prefab, append `"--character", "<id>"` to `child_argv` so the two agree. A session process that dies before it starts gets a 503, and its `session_cap` unit is given back. Its stderr goes to the gateway's log (the journal), one line at a time, with secrets redacted.

The kill switch (`srdgw kill on`, or the kill file) stops the demo session at once and makes every route 503, as it does for playtest children.

### The session process's runtime (CoS 5227)

The demo session process runs opendm, which needs Python 3.11. The Sprite's own `python3` is 3.14, and setup runs with egress closed, so the runtime arrives as a pinned bundle. The operator builds it off the Sprite, and setup installs it offline. The pins:

| What | Pin |
|---|---|
| Interpreter | CPython 3.11.18, the build the opendm CI runner uses: [actions/python-versions](https://github.com/actions/python-versions) release `3.11.18-40260280589`, asset `python-3.11.18-linux-26.04-x64.tar.gz`, sha256 `0a446ea4a20256d83f10c38f05707e6028a8ecd462abcf2e89ee48fc0c3e32e7` (the release's digest). These are constants in `demo_runtime.py`. |
| opendm | `7c9a602ce8139a09a6811c8d0abe22d9d8653253`. Update this line whenever a bundle is built from a newer commit. |
| Engine, for the child | `eb20396b6a1af9799bdebaba27ecf7f24aab6d2a`, read from that opendm commit's `engine.lock`. It's separate from the gateway's own app commit. |

**1. Build the bundle on the operator machine.** You need clones of both repos, plus git and curl.

    deploy/sprite/build_demo_bundle.sh <opendm-clone> <engine-clone> <opendm-commit> <empty-out-dir>

The script writes four files to the output directory:
- `PIN`, a JSON file with both commits, the interpreter pin and every file's sha256;
- `opendm.tar`, a `git archive` of `opendm/`, `modules/`, `LICENSE`, `NOTICE`, `pyproject.toml` and `engine.lock` only;
- `engine.tar`, a `git archive` of the engine commit;
- the interpreter tarball, downloaded and checked against its sha256.

**2. Fill the pool with the bundle.**

    pool_fill.sh ... <app.tar> <gateway.json> <commit-sha> <bundle-dir> <opendm-commit>

pool_fill.sh pushes the bundle with the rest and passes it to `setup.sh`. With a `demo` block in `gateway.json`, setup.sh and pool_fill.sh refuse to run without a bundle. They also refuse a bundle when there's no `demo` block.

**What setup installs** (`demo_runtime.py install`, then `chown -R root:root` and `chmod -R u=rwX,go=rX`)
- **The interpreter, at `/opt/hostedtoolcache/Python/3.11.18/x64`.**
  - That exact prefix is the binary's RUNPATH. libpython loads from there with no `LD_LIBRARY_PATH`, which matters because the session process gets a minimal environment.
  - Setup refuses unless the interpreter reports 3.11.18.
- **`/opt/srd-playtest/venv`, a venv built from that interpreter.**
  - The engine is pip-installed from `engine.tar` with `--no-index --no-deps`. The image has no git (CoS 5249), so setup then writes the PEP 610 `direct_url.json` that pip writes for a git install of `https://github.com/mischief-dev/opendm-engine@<engine commit>`, and updates its `RECORD` line.
  - opendm's `engine/pin.py` checks that commit at the start of every session.
- **`/opt/srd-playtest/opendm`, the opendm source tree.**
  - The venv finds it through `opendm-src.pth`.
  - It's a source tree, not a wheel, because opendm finds `modules/` and its prompts relative to the tree.
- **`/opt/srd-playtest/OPENDM_COMMIT`**, which holds the opendm commit.

**The check after setup** (`demo_runtime.py check-child`): setup runs `demo.child_argv`'s own interpreter as `srdgw`, in an environment as bare as the session process gets. It refuses unless all of these hold:
- the interpreter runs;
- `-m <module>` is found;
- `opendm.engine.pin.verify()` passes, which means the engine commit and the rules sha256 are the pinned ones.

The launcher doesn't re-check the venv at each start, because it's outside the app manifest. Root ownership and read-only modes protect it (CoS 5237).

## What the launcher guarantees

Every check fails closed with a named error and a hint, and nothing starts half-hardened. In order:

1. **Started as root** (`E_NOT_ROOT`). The service runs it through `sudo -n`.
2. **A private mount namespace** (`unshare --mount --propagation private`) (`E_NO_MOUNT_NS`).
3. **Root-side checks:**
   - the code matches the install manifest (`E_CODE_TAMPERED`), and is root-owned and not group/other writable (`E_CODE_PERMS`);
   - the config is `root:srdgw 0640`, with `provider.auth "none"`, no key fields, `client_ip_header` unset and the expected `data_dir` (`E_CONFIG`);
   - the data dir is `srdgw 0700` (`E_DATA_PERMS`);
   - `srdgw` is uid/gid 10001 and in no sudo-capable group (`E_USER`);
   - egress is proven closed (#207). If `/.sprite/policy/network.json` exists, it must be exactly `allow api.sprites.dev` with no `include: defaults` (`E_EGRESS_POLICY`; bad JSON too). If it's absent (ENOENT only), a behavioural probe is mandatory: `example.com` and `generativelanguage.googleapis.com` must answer REFUSED/NXDOMAIN, a raw-IP connect to `1.1.1.1:443` must fail, and `api.sprites.dev` must resolve (`E_EGRESS_OPEN` on an answer or connect, `E_EGRESS_UNPROVEN` on a timeout or SERVFAIL, `E_EGRESS_BLOCKED`). Any other read error, such as EACCES, refuses. The launcher prints which proof it used, and `--self-test` reports it as `egress_proof`.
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
| **The egress policy file inside the Sprite** | Sprites 0.0.5 doesn't expose `/.sprite/policy/network.json`, so the file isn't the primary proof (#207). If present, it must match exactly. If absent (ENOENT), the behavioural probe is mandatory and runs before setup installs anything. Exactness ("only `api.sprites.dev`") is proven from outside by the API read-back in step 3, recorded in the run log, because a probe can't prove "only". | Present but different, or bad JSON: `E_EGRESS_POLICY`. Absent and the probe gets an answer: `E_EGRESS_OPEN`; a timeout or SERVFAIL: `E_EGRESS_UNPROVEN`. Any other read error refuses. The inner DNS probe (`E_EGRESS_OPEN`) also catches a policy that's present but not enforced. |
| **The client IP behind the Sprite proxy** | Not proven, so `client_ip_header` stays **unset** (CTO). The persisted global `/i/` cap covers it (R4). The launcher refuses a config that sets it. | It's proven later on the live Sprite during the exposure drill. |

## Operator steps (Infra Ops, after sign-off and approval)

The order matters (#203 MF4, #207 F2). Egress and the connector (Gate 1) come **before** the `gateway.json` push and setup. Setup proves egress closed before it installs anything, the self-test that ends setup needs that proof, and `gateway.json` names the connector. Setup itself needs no network: everything is pushed with `sprite file push`. The full commands are in `docs/hosting.md` section 4.

1. **Create the Sprite** `srd-playtest-live` with the label `srd-key=gemini-live`. Keep `url-auth sprite`.
2. **Egress, then Gate 1, from outside.**
   - Egress: `sprite api -o <org> /v1/sprites/srd-playtest-live/policy/network -- -X POST -H 'Content-Type: application/json' --data-binary @deploy/sprite/network-policy.json`. Then GET it back (`sprite api -o <org> /v1/sprites/srd-playtest-live/policy/network`) and **record the read-back in the run log before setup**. It must be exactly `allow api.sprites.dev`. This read-back is the proof of exactness, because the file inside the Sprite may be absent (Sprites 0.0.5) and a probe can't prove "only".
   - Gate 1: create the live Gemini connector (`$CONN`), then a full PUT of the reviewed live policy (the native `generateContent` + `streamGenerateContent` allowlist), then read it back and diff.
3. **Push the code:** `git archive --format=tar <reviewed-sha> > app.tar`, then push `app.tar`, `deploy/sprite/` and the reviewed `gateway.json` with `sprite file push`. `gateway.json` comes from `docs/gateway.sprite.example.json`: the connector `base_url` with `$CONN`, and `api: gemini`.
4. **Install:** `sprite exec -s srd-playtest-live -- sudo bash deploy/sprite/setup.sh app.tar gateway.json <reviewed-sha>`. It proves egress closed first and prints which proof it used. It stops at the first refusal and ends with `--self-test`. It **installs only**: it doesn't create or start the service.
5. **Self-test:** `sprite exec -s srd-playtest-live -- sudo -n /usr/local/sbin/srd-playtest-launch --self-test` prints `{"ok": true, ..., "egress_proof": ...}`. Record it.
6. **Service, as its own step, only once the deploy is ready to serve:** `sprite-env services create srd-gateway --cmd /usr/bin/sudo --args "-n,/usr/local/sbin/srd-playtest-launch" --http-port 8080 --no-stream`, then `services start` and `/healthz` (`docs/hosting.md` 4.8).
7. **Live proof** (the deploy checklist): see below.
8. **First paid call:** `srdgw calibrate --runs 1` returns 200 with usage, and a non-matching Sprite gets 403 (CTO's final proof). That's real spend, so it needs Patrick's OK.

### Deploy checklist: live proof

- [ ] `sprite exec -s srd-playtest-live -- sudo -n /usr/local/sbin/srd-playtest-launch --self-test` prints `{"ok": true, ...}`. Attach the JSON to #189.

The CTO's live-proof list, quoted from its #203 verdict:

> Probe-unknowns ruling: every one either fails closed or is covered by the fixes above. All must be PROVEN LIVE during the Infra Ops deploy, before the real-client end-to-end test, by capturing the self-test JSON from the live service start plus these manual checks run as srdgw inside the service:
> - E_NOT_ROOT: the launcher really ran as root through sudo -n.
> - E_NO_MOUNT_NS / E_HIDE_FAILED: /.sprite exists before the hide, and is empty and unreadable after it.
> - E_API_SOCK: connect to api.sock fails, and the /proc walk finds no uid-10001 process outside the namespace (or there's a PID namespace).
> - E_SUDO_WORKS: `sudo -n true` fails.
> - E_EGRESS_POLICY: example.com is REFUSED, a raw-IP connect fails, and api.sprites.dev works.
> - Client IP: proven in the exposure drill (runbook section 6). The header stays unset, and a set header is refused.

How to run each one. Run the shell lines through `srdgw`'s environment: `sprite exec -s srd-playtest-live -- sudo -n /usr/local/sbin/srd-playtest-launch --cli -- status` gives you a hardened `srdgw` context, and the checks below use `--self-test`, which runs the same code as `srdgw` inside the service's namespaces.

- [ ] **E_NOT_ROOT:** the service log `/.sprite/logs/services/srd-gateway.log` (read from outside the gateway's namespace) shows no `E_NOT_ROOT`, and `sprite-env services get srd-gateway` shows the command `/usr/bin/sudo -n /usr/local/sbin/srd-playtest-launch`.
- [ ] **E_NO_MOUNT_NS / E_HIDE_FAILED:** before the hide, `sudo ls -la /.sprite` lists `api.sock`. After it, `--self-test` passes, which means `/.sprite` was listable first, then covered, then empty and unlistable as `srdgw`.
- [ ] **E_API_SOCK:** `--self-test` passes (api.sock unreachable, and no `E_FOREIGN_NS`). The service runs with `unshare --pid --fork --mount-proc`, so `ps` inside the gateway shows only the namespace's processes.
- [ ] **E_SUDO_WORKS:** `--self-test` passes; it runs `sudo -n true` as `srdgw` and requires it to fail.
- [ ] **E_EGRESS_POLICY:** the API read-back from step 2 is in the run log and shows exactly `allow api.sprites.dev`. Then `--self-test` passes and reports `egress_proof`. With the policy file present, that needs it to show exactly `allow api.sprites.dev`; with it absent, the probe also needs `generativelanguage.googleapis.com` REFUSED/NXDOMAIN. In both cases it needs `example.com` to answer REFUSED/NXDOMAIN (a timeout or SERVFAIL is `E_EGRESS_UNPROVEN`), a raw-IP connect to `1.1.1.1:443` to fail, and `api.sprites.dev` to resolve.
- [ ] **Client IP:** in the exposure drill (`docs/hosting.md` section 6). `gateway.json` has no `client_ip_header`; the launcher and setup refuse a config that sets one.
