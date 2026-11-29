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
| Tokens | An AI-seat run spends 1 token; offline runs are free. Testers start with 2, the balance caps at 3, and tokens expire after 7 days. A run that made no model calls is refunded. There is a daily run limit. |
| Feedback | A run that made calls locks the next AI run until feedback is accepted. Feedback is 3 ratings, 80+ characters of text, and one question anchored to a real decision in the trace. The gateway reads that trace itself, from the tester's own dir: no symlinks, at most 8 MiB, capped depth, and a file name only from a validated run id. With no trace (an aborted run), the feedback is ratings and text only. Near-duplicates of any stored feedback are refused; there's one submission per run. Accepted feedback earns a token. Everything is stored in private SQLite and never filed to the repo automatically. |
| Kill switch | `bin/srd-gateway kill on`, or the kill file existing, makes every route on both listeners return 503 and stops every child. It's checked on every request and every second. |
| Audit | Append-only JSONL (0600, fsynced) of invite redeem/reject, child spawn/stop, run issue/end, every model call (status, token counts, cost), feedback accept/reject, revoke and kill. It never holds content or secrets (enforced by a key denylist). |

srd-web side (#181): `--gateway --public-origin` widens the Host/Origin allowlist to the public origin only. The token check stays. `SRD_WEB_TOKEN` is popped from the env at startup. Paths are fixed at launch, and LLM seats use the broker with the run bearer.

## Threat model

Assets: the provider key and budget; testers' sessions; each tester's game state, traces and feedback; the host.

| Threat | Where | Mitigation | Test |
|---|---|---|---|
| Unauthenticated access | public listener | Every route except `/i/` and `/healthz` needs a valid session. A child is spawned only for an authenticated tester. | `test_no_or_bad_cookie_is_refused`; live fuzz checks no child spawns |
| Invite guessing or reuse | `/i/` | 128-bit codes, single use, 7-day expiry, 10 per IP per hour, the same 404 for every failure | `test_invite_is_single_use…`, `test_invite_expires` |
| Session theft or fixation | cookie | `__Host-` prefix, `HttpOnly`, `Secure`, `SameSite=Strict`; minted server-side at redeem, hashed at rest, revocable | `test_secrets_are_stored_only_as_hashes`, `test_session_expires…` |
| Cookie confusion (duplicates, injection) | parser | Strict parser: a duplicated session cookie, an oversize header or a non-url-safe value is refused | `test_cookie_parser…` (fuzz) |
| Cross-tester bleed | routing | One process per tester; routing keyed only by the server-side session; per-tester token and child key; per-tester dirs | `test_testers_get_separate_children…`, `test_one_child_cannot_end…` |
| CSRF / clickjacking | `/gw/feedback`, srd-web API | SameSite=Strict; an exact Origin plus Sec-Fetch-Site check on gateway POSTs; srd-web keeps its Origin check; XFO DENY | `test_feedback_needs_same_origin` |
| Request smuggling or path tricks | proxy | No chunked bodies; Content-Length capped; absolute-form and `//` targets refused; non-ASCII targets refused; only GET, HEAD and POST | `test_raw_garbage_requests…` (fuzz) |
| Identity spoofing to a child | proxy | Cookie, Authorization, Forwarded and X-Forwarded-* are never forwarded; the bearer is injected | `test_proxy_injects_the_child_token…` (mutation-checked) |
| Child sets cookies or headers on the public origin | proxy | Set-Cookie, Server and HSTS from children are stripped | same test (mutation-checked) |
| Provider key exfiltration | children | The key is never in a child's env, argv or files, or in broker responses; it's sent only to the configured base URL; no redirects | `test_child_env_is_minimal…`, `test_run_flow_pins_the_model…` (mutation-checked) |
| Budget abuse (huge prompts, tools, model swap) | broker | Model pinned; messages-only rebuild; `max_tokens` clamp; prompt-size cap; reserve-then-settle against 3 caps; provider-side limit | `test_run_flow…`, `test_per_run_cap…`, `test_daily_caps…`, `test_missing_usage…` |
| Prompt injection via NL commands | model | It can only affect that tester's own run (no tools, no other tester's data in the prompt) | none needed |
| Broker reached from outside | network | Separate listener on 127.0.0.1; Host must be the loopback address | `test_broker_is_not_reachable…` |
| Hostile trace from a compromised child | feedback | O_NOFOLLOW, size and depth caps, file name from a validated run id, a pure question picker with bounded walks | `test_question_picker…` (fuzz) |
| Feedback gaming | feedback | Bound to a broker-issued run that made calls; one per run; near-duplicate check across all feedback; token balance cap; weekly human skim | `test_feedback_locks…` |
| DoS by a tester | host | Per-tester token bucket; at most 5 children; per-child rlimits; body and response caps; idle reap | `test_max_children`, `test_idle_reap…` |
| Runaway spend or incident | ops | Kill switch (one command or file): everything returns 503 and children are stopped | `test_kill_switch…` (mutation-checked) |
| Secrets in logs | audit | Key denylist in the audit writer; request lines are never logged; children never print secrets (#181) | `test_audit_log_has_events_and_no_secrets` |
| Host compromise | host | Blast radius is one provider key with a provider-side cap. No other credentials on the host; the key comes from 1Password as a platform secret. | n/a (ops) |

Residual risks, accepted for 5 invited testers:
- **Isolation is per process, not per VM.** A child that escapes the Python sandbox runs as the same OS user as the gateway. Infra Ops should run the gateway as a dedicated unprivileged user. Running children under a second user (or option (a), a VM per tester) is the upgrade path.
- **The per-run cap is enforced at call granularity.** One call can't push spend past the remaining headroom by more than the gap between its reservation and its actual usage, and the reservation is deliberately pessimistic.
- **Client IPs are the TCP peer.** Behind the platform's proxy, the `/i/` per-IP limit sees the proxy's address. Infra Ops should either set the platform's own rate limit for `/i/`, or we add a trusted-proxy header option before exposure.

## Consequences

- Nothing here deploys or exposes anything. `serve` binds 127.0.0.1 by default, and exposure is an Infra Ops step after CTO sign-off and Patrick's approval.
- Children must speak contract v1 (#181), and the tests use a fake child that does.
- **Data kept:** tester handle, hashed secrets, run counts and cost, feedback, and traces (including table talk and NL text; testers are told). No email. IPs exist only in memory for rate limits. The policy is 90-day retention and deletion on request.
