"""Invite-only hosted playtest gateway (CTO design v2, #182). Stdlib Python + SQLite.

The only internet-facing component of the hosted playtest. It owns invites, session cookies, one `srd-web --gateway`
child per tester (127.0.0.1 only, injected bearer), the internal model broker (the provider key never leaves this
process), layered spend caps, the kill switch, the feedback-for-token loop and the audit log.

Nothing here deploys or exposes anything by itself: `bin/srd-gateway serve` binds the address it is given, and the
default is 127.0.0.1. Exposure is an Infra Ops step after CTO sign-off and Patrick's approval
(docs/adr/0003-playtest-gateway-threat-model.md).
"""

from __future__ import annotations
