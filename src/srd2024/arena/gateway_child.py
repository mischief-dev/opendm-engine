"""srd-web's side of the hosted-playtest gateway contract (v1, #181 with the #182 gateway).

In `--gateway` mode, srd-web runs as one tester's child process, and the gateway owns the money. Before each run
with an LLM seat, the child asks the gateway's model broker for a run-scoped pass (`POST $SRD_BROKER_URL/runs`). It
reports the run's end (`POST /runs/<run_id>/end`). Offline runs never call the broker. The child never sees a
provider key. The pass is an OpenAI-compatible `base_url` plus a bearer that stops working when the run ends.

Strictly Python 3.11+ stdlib. Redirects and environment proxies are refused, just as for LLM calls.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from .agents import _LLM_OPENER, _assert_safe_llm_url

BROKER_URL_ENV = "SRD_BROKER_URL"
BROKER_CHILD_KEY_ENV = "SRD_BROKER_CHILD_KEY"
RUN_BEARER_ENV = "SRD_RUN_BEARER"  # where a granted run bearer sits while its run plays (the LLM driver reads it)
RUN_ID_RE = re.compile(r"^r_[A-Za-z0-9_-]{22}$")
_SECRET_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{16,512}$")
_MAX_BROKER_BODY = 64 * 1024
# Driver spec prefixes that make paid model calls. In gateway mode only `openai-compat:` may be used, through the broker.
LLM_SPEC_PREFIXES = ("openai-compat:", "openai:", "xai:", "anthropic:", "gemini:", "claude-code:", "typesafe:")


def is_llm_spec(spec: Any) -> bool:
    return isinstance(spec, str) and spec.strip().lower().startswith(LLM_SPEC_PREFIXES)


def check_gateway_spec(spec: Any, label: str) -> None:
    """Refuse an LLM driver spec that would not go through the broker."""
    if is_llm_spec(spec) and not str(spec).strip().lower().startswith("openai-compat:"):
        raise ValueError(f"{label}: in --gateway mode an LLM seat must use 'openai-compat:<model>' (the gateway's broker).")


class BrokerRefused(Exception):
    """The broker would not issue a run: no tokens or feedback owed (402), rate limited (429), or paused (503)."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(f"broker refused the run ({status} {reason})")
        self.status = status
        self.reason = reason


class BrokerError(Exception):
    """The broker could not be reached, or answered with something outside the contract."""


def _read_bounded(resp: Any) -> bytes:
    data = resp.read(_MAX_BROKER_BODY + 1)
    if len(data) > _MAX_BROKER_BODY:
        raise BrokerError("Broker response too large.")
    return data


class BrokerClient:
    """A minimal client for the broker's run endpoints. Its failure messages never include the key or a bearer."""

    def __init__(self, url: str, child_key: str, *, timeout_s: float = 10.0, opener: Any = None) -> None:
        if not isinstance(url, str) or not url.strip():
            raise ValueError(f"--gateway needs ${BROKER_URL_ENV}.")
        url = url.strip().rstrip("/")
        try:
            _assert_safe_llm_url(url)
        except RuntimeError as exc:
            raise ValueError(f"${BROKER_URL_ENV}: {exc}") from None
        if not isinstance(child_key, str) or not _SECRET_RE.fullmatch(child_key):
            raise ValueError(f"--gateway needs ${BROKER_CHILD_KEY_ENV}: 16+ token characters, set by the gateway.")
        self.url = url
        self._key = child_key
        self.timeout_s = float(timeout_s)
        self._opener = opener or _LLM_OPENER

    def _post(self, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        req = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {self._key}",
            },
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                status, raw = int(resp.status), _read_bounded(resp)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw = exc.read(_MAX_BROKER_BODY) or b""
            except Exception:
                raw = b""
            finally:
                exc.close()
        except (urllib.error.URLError, TimeoutError, OSError):
            raise BrokerError("The playtest gateway's broker could not be reached.") from None
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            data = None
        return status, data

    def open_run(self, kind: str, seats: dict[str, str]) -> dict[str, Any]:
        """Ask for a run pass. Returns `{run_id, run_bearer, model, base_url, budget_usd, expires_at}`."""
        status, data = self._post("/runs", {"kind": kind, "seats": seats})
        if status in (402, 429, 503):
            reason = data.get("reason") if isinstance(data, dict) else None
            default = {402: "no_tokens", 429: "rate_limited", 503: "paused"}[status]
            reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,40}", reason) else default
            raise BrokerRefused(status, reason)
        if status != 200 or not isinstance(data, dict):
            raise BrokerError(f"The playtest gateway's broker answered HTTP {status}.")
        run_id, bearer, base_url = data.get("run_id"), data.get("run_bearer"), data.get("base_url")
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise BrokerError("The broker returned a malformed run_id.")
        if not isinstance(bearer, str) or not _SECRET_RE.fullmatch(bearer):
            raise BrokerError("The broker returned a malformed run bearer.")
        if not isinstance(base_url, str):
            raise BrokerError("The broker returned no base_url.")
        try:
            _assert_safe_llm_url(base_url)
        except RuntimeError:
            raise BrokerError("The broker's base_url is not an allowed LLM endpoint.") from None
        return {
            "run_id": run_id,
            "run_bearer": bearer,
            "base_url": base_url.rstrip("/"),
            "model": data.get("model") if isinstance(data.get("model"), str) else None,
            "budget_usd": data.get("budget_usd"),
            "expires_at": data.get("expires_at"),
        }

    def end_run(self, run_id: str, body: dict[str, Any]) -> None:
        """Report a run's end. Best effort: the gateway also ends runs on its own (expiry, reap)."""
        if not RUN_ID_RE.fullmatch(run_id):
            return
        try:
            self._post(f"/runs/{run_id}/end", body)
        except BrokerError:
            pass


__all__ = [
    "BROKER_CHILD_KEY_ENV",
    "BROKER_URL_ENV",
    "BrokerClient",
    "BrokerError",
    "BrokerRefused",
    "RUN_BEARER_ENV",
    "RUN_ID_RE",
    "check_gateway_spec",
    "is_llm_spec",
]
