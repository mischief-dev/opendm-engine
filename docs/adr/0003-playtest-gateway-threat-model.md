# ADR 0003: Hosted playtest gateway, and its threat model

- Status: Proposed (needs CTO sign-off and Patrick's approval before anything is exposed)
- Date: 2026-11-29
- Tracking: #182 (gateway, claude-code-neo), #181 (`srd-web --gateway`, claude-code-omarchy)
- Design: CTO hosted playtest design v2, option (c): a gateway plus one srd-web process per tester

## Context

Five invited testers should be able to play agent-srd in a browser with nothing to install. They get AI seats played by a metered model (Google Gemini `gemini-4-neon`). Patrick allowed a metered key for this playtest only; "Claude Max login only" still applies everywhere else.

srd-web was built and reviewed as a single-user, 127.0.0.1-only app. Design v2 keeps it that way and puts all new internet-facing code into one small stdlib gateway.

## Decision

`src/srd2024/gateway/` (stdlib Python + SQLite; `bin/srd-gateway`):

| Piece | What it does |
|---|---|
| Invites | `bin/srd-gateway invite <handle>` prints `https://<host>/i/<code>`. The code is 128-bit, single use, expires in 7 days, and is stored only as a SHA-256 hash. Redeeming it creates the tester (5 at most) with 2 run tokens. |
| Session | The `__Host-srdpt` cookie holds a 256-bit secret with `HttpOnly; Secure; SameSite=Strict; Path=/` and no Domain, valid for 30 days. Only its hash is stored. Revoking deletes every session and stops the child. |
| Routing | By session only. Each tester's requests go to their own `srd-web --gateway` child on 127.0.0.1 at a random port. Only allowlisted request headers are forwarded. Cookie, Authorization, Forwarded/X-Forwarded-* and Proxy-* are never forwarded. The gateway injects the child's bearer. Server, Set-Cookie and hop-by-hop headers are stripped from responses, and HSTS, nosniff, no-referrer and XFO DENY are added. |
| Children | At most 5 live. Each has its own data dir (0700) and a minimal env (PATH, LANG, HOME, PYTHONPATH, SRD_*), never the gateway's env. Hard rlimits are set via an exec wrapper: address space, CPU seconds, open files, file size, no core dumps. Each runs in its own session/process group. Children are reaped after 30 min idle with SIGTERM (auto-save), then SIGKILL after the grace period. |
| Broker | Listens on 127.0.0.1 only, on a separate listener that is never public. `POST /broker/runs` (child key) issues a run with a 2-hour bearer. `POST /broker/v1/chat/completions` (run bearer) is OpenAI-compatible. The model is pinned, only `messages` and a clamped `max_tokens` survive, there are no tools or grounding, and `reasoning_effort` comes from config. The provider key is read once at startup, sent only to `provider.base_url`, and redirects are never followed. |
| Spend | Before each call the broker reserves the worst-case cost: prompt chars ÷ 2 at the input price, plus (max_tokens + thinking reserve for the level) at the output price. The reservation is checked against the per-run ($0.50), per-tester-day and global-day ($25) caps, counting calls in flight. Afterwards it settles from usage, with thinking billed as output and cached input at the cached price. If no usage comes back, the full reservation is charged. A mid-run cap returns 402, and the child ends the run cleanly. A provider-side key limit is the hard backstop. |
| Tokens | An AI-seat run spends 1 token; offline runs are free. Testers start with 2, the balance caps at 3, and tokens expire after 7 days. A run that made no model calls, or that the child ended with `reason: error`, is refunded. There is a daily run limit. If a child is respawned after an idle reap and asks for a pass while its run is still open, it gets the same run back with a fresh bearer (the old bearer stops working) and is not charged again (#72 P1). |
| Feedback | Whether a run owes feedback is decided from the gateway's own records. The child's `/end` body only names the reason. A run owes feedback when it made calls and either (a) the gateway read a trace that yields a decision question, or (b) there is no usable trace but **the broker itself refused a call on a cap** during that run. In case (b) the feedback is ratings and text only, stored with `aborted = 1` (CTO, #183 review). Errors, abandoned runs, a "finished" run without a trace, and a cap only the child claims all owe nothing. Owed feedback locks the next AI run. It's 3 ratings, 80+ characters of text and, with a trace, one question anchored to a real decision in it, from `srd2024.arena.playtest_feedback` (#181). The trace is read from the tester's own dir: no symlinks, at most 8 MiB, capped depth, a file name only from a validated run id. Near-duplicates of any stored feedback are refused; one submission per run. Accepted feedback earns a token. Everything is stored in private SQLite and never filed to the repo automatically. |
| Kill switch | `bin/srd-gateway kill on`, or the kill file existing, makes every route on both listeners return 503 and stops every child. It's checked on every request and every second. `kill off` removes the file and the running gateway resumes; children respawn on the next visit (#192). A kill engaged in-process (`set_kill(True)`) stays latched until `set_kill(False)`. After a restart, an existing kill file re-engages the kill at startup. |
| Audit | Append-only JSONL (0600, fsynced) of invite redeem/reject, child spawn/stop, run issue/end, every model call (status, token counts, cost), feedback accept/reject, revoke and kill. It never holds content or secrets (enforced by a key denylist). |

srd-web side (#181): `--gateway --public-origin` widens the Host/Origin allowlist to the public origin only. The token check stays. `SRD_WEB_TOKEN` is popped from the env at startup. Paths are fixed at launch, and LLM seats use the broker with the run bearer.

## Threat model

Assets: the provider key and budget; testers' sessions; each tester's game state, traces and feedback; the host.

| Threat | Where | Mitigation | Test |
|---|---|---|---|
| Unauthenticated access | public listener | Every route except `/i/` and `/healthz` needs a valid session. A child is spawned only for an authenticated tester. | `test_no_or_bad_cookie_is_refused`; live fuzz checks no child spawns |
| Invite guessing or reuse | `/i/` | 128-bit codes, single use, 7-day expiry, the same 404 for every failure. Two limits: 10 per client IP per hour, where the client IP is the TCP peer, or the one `client_ip_header` the H1 probe proved the platform's proxy sets (never X-Forwarded-For or another forgeable chain; missing, duplicated or malformed values share an "unknown" bucket); and a global limit across all clients (60/hour), persisted in SQLite so a restart doesn't reset it, storing timestamps only (#190). | `test_invite_is_single_use…`, `test_invite_expires`, `tests/test_gateway_h2.py` |
| Session theft or fixation | cookie | `__Host-` prefix, `HttpOnly`, `Secure`, `SameSite=Strict`; minted server-side at redeem, hashed at rest, revocable | `test_secrets_are_stored_only_as_hashes`, `test_session_expires…` |
| Cookie confusion (duplicates, injection) | parser | Strict parser: a duplicated session cookie, an oversize header or a non-url-safe value is refused | `test_cookie_parser…` (fuzz) |
| Cross-tester bleed | routing | One process per tester; routing keyed only by the server-side session; per-tester token and child key; per-tester dirs | `test_testers_get_separate_children…`, `test_one_child_cannot_end…` |
| CSRF / clickjacking | `/gw/feedback`, srd-web API | SameSite=Strict; an exact Origin plus Sec-Fetch-Site check on gateway POSTs; srd-web keeps its Origin check; XFO DENY | `test_feedback_needs_same_origin` |
| Request smuggling or path tricks | proxy | No chunked bodies; Content-Length capped; absolute-form and `//` targets refused; non-ASCII targets refused; only GET, HEAD and POST | `test_raw_garbage_requests…` (fuzz) |
| Identity spoofing to a child | proxy | Cookie, Authorization, Forwarded and X-Forwarded-* are never forwarded; the bearer is injected | `test_proxy_injects_the_child_token…` (mutation-checked) |
| Child sets cookies or headers on the public origin | proxy | Set-Cookie, Server and HSTS from children are stripped | same test (mutation-checked) |
| Provider key exfiltration | children | The key is never in a child's env, argv or files, or in broker responses; it's sent only to the configured base URL; no redirects. On a Sprite (rev 2), `provider.auth: "none"`: the gateway holds no key at all, and the Sprites Custom API Connector attaches it upstream for this Sprite only (name prefix + label + one allowed endpoint) (#190, #189). | `test_child_env_is_minimal…`, `test_run_flow_pins_the_model…` (mutation-checked), `test_no_key_and_no_authorization_header` |
| Budget abuse (huge prompts, tools, model swap) | broker | Model pinned; messages-only rebuild; `max_tokens` clamp; prompt-size cap; reserve-then-settle against 3 caps; provider-side limit | `test_run_flow…`, `test_per_run_cap…`, `test_daily_caps…`, `test_missing_usage…` |
| Prompt injection via NL commands | model | It can only affect that tester's own run (no tools, no other tester's data in the prompt) | none needed |
| Broker reached from outside | network | Separate listener on 127.0.0.1; Host must be the loopback address | `test_broker_is_not_reachable…` |
| Hostile trace from a compromised child | feedback | O_NOFOLLOW, size and depth caps, file name from a validated run id, a pure question picker with bounded walks | `test_question_picker…` (fuzz) |
| Feedback gaming | feedback | Bound to a broker-issued run that made calls; question-less feedback only on the broker's own cap record; one per run; near-duplicate check across all feedback; token balance cap; weekly human skim | `test_feedback_locks…`, `test_a_cap_the_broker_never_saw_owes_nothing` |
| Free runs by reporting errors | tokens | `reason: error` refunds the token (CTO). A tester who could force errors only replays their own runs, still inside every spend cap and the daily run limit. | `test_error_refunds…` |
| Double charge on resume | tokens | A respawned child re-attaches to its open run (fresh bearer, old one revoked, no new token) | `test_a_respawned_child_reattaches…` |
| DoS by a tester | host | Per-tester token bucket; at most 5 children; per-child rlimits; body and response caps; idle reap | `test_max_children`, `test_idle_reap…` |
| Slow-loris (anyone, before auth) | both listeners | A per-read socket timeout (`read_timeout_s`, 15 s) closes quiet connections. A whole-request read deadline (`request_read_deadline_s`, 30 s) shuts down a connection whose request line, headers and body haven't all arrived, which catches byte-dribbling. The deadline is lifted once the input is in, so slow responses aren't cut off (#185, #72 gate d). | `tests/test_gateway_timeouts.py` |
| Runaway spend or incident | ops | Kill switch (one command or file): everything returns 503 and children are stopped | `test_kill_switch…` (mutation-checked) |
| Secrets in logs | audit | Key denylist in the audit writer; request lines are never logged; children never print secrets (#181) | `test_audit_log_has_events_and_no_secrets` |
| Host compromise | host | Blast radius is one provider key with a provider-side cap. No other credentials on the host; the key comes from 1Password as a platform secret. | n/a (ops) |

Residual risks, accepted for 5 invited testers:
- **Isolation is per process, not per VM.** A child that escapes the Python sandbox runs as the same OS user as the gateway. Infra Ops should run the gateway as a dedicated unprivileged user. Running children under a second user (or option (a), a VM per tester) is the upgrade path.
- **The per-run cap is enforced at call granularity.** One call can't push spend past the remaining headroom by more than the gap between its reservation and its actual usage, and the reservation is deliberately pessimistic.
- **Client IPs are the TCP peer.** Behind the platform's proxy, the `/i/` per-IP limit sees the proxy's address. Infra Ops should either set the platform's own rate limit for `/i/`, or we add a trusted-proxy header option before exposure.

## Consequences

- Nothing here deploys or exposes anything. `serve` binds 127.0.0.1 by default, and exposure is an Infra Ops step after CTO sign-off and Patrick's approval.
- Children must speak contract v1 (#181). The tests use a fake child for the broker flow, plus the real `bin/srd-web --gateway` for proxying (`tests/test_gateway_real_child.py`).
- **Dependency:** hosted LLM play needs Track B (#180). Until then the builder offers only offline drivers, so testers can play but can't start AI-seat runs (#72 P2). The gateway doesn't work around this.
- **Data kept:** tester handle, hashed secrets, run counts and cost, feedback, and traces (including table talk and NL text; testers are told). No email. IPs exist only in memory for rate limits. **Retention (#190):** traces and feedback are purged 30 days after `retention.playtest_end`; audit lines after 90 days. The purge runs hourly and on demand with `srd-gateway purge [--dry-run]`. Run and call counts and costs stay, since they hold no content. Deletion on request remains a manual operator step.
