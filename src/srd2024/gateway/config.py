"""Gateway configuration: one JSON file plus the provider key, read at runtime (#182).

The key is never in the config file. With `provider.auth: "bearer"` (default), `provider.api_key_env` names an
environment variable, or `provider.api_key_file` names a file (mode 0600 recommended) holding only the key. Neither is
passed to a child. With `provider.auth: "none"` (the Sprites Custom API Connector, #190) the gateway holds no key at
all: the platform attaches it upstream, so no key setting is allowed and no Authorization header is sent.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_ORIGIN_RE = re.compile(r"^https://[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?(?::[0-9]{1,5})?$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Pricing:
    """USD per million tokens. Thinking/reasoning tokens are billed as output."""

    input_per_mtok: float
    output_per_mtok: float
    cached_input_per_mtok: float | None = None

    def cost(self, prompt_tokens: int, output_tokens: int, cached_tokens: int = 0) -> float:
        cached = min(max(0, cached_tokens), max(0, prompt_tokens))
        cached_rate = self.input_per_mtok if self.cached_input_per_mtok is None else self.cached_input_per_mtok
        return (
            (max(0, prompt_tokens) - cached) * self.input_per_mtok
            + cached * cached_rate
            + max(0, output_tokens) * self.output_per_mtok
        ) / 1e6


# Output tokens reserved for thinking per call, on top of max_tokens, before the provider reports usage (#182):
# the per-run and daily caps are checked against this worst case, so one call can't blow through them.
NARRATOR_MODES = ("off", "offline", "broker")
THINKING_RESERVE_TOKENS: dict[str, int] = {"none": 0, "minimal": 512, "low": 2048, "medium": 8192, "high": 16384,
                                           "xhigh": 32768}
#: Lowest to highest: a request may ask for less thinking than its model's ceiling, never more.
THINKING_ORDER: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh")


@dataclass(frozen=True)
class ModelRoute:
    """One allowlisted model (opendm CoS 5614): its price, its thinking ceiling and its max_tokens clamp, all fixed
    here. A request may name the model and ask for thinking at or below the ceiling; nothing else."""

    model: str
    pricing: Pricing
    thinking_level: str
    max_tokens: int


@dataclass(frozen=True)
class ProviderConfig:
    base_url: str  # OpenAI-compatible, e.g. https://api.example.com/v1
    model: str  # the primary model: every call that names no other allowlisted model runs on it
    pricing: Pricing
    api_key_env: str | None = None
    api_key_file: str | None = None
    # "bearer" (gateway holds the key; sent as x-goog-api-key when api == "gemini", else Authorization: Bearer)
    # or "none" (the platform's connector attaches it).
    auth: str = "bearer"
    # Upstream wire format (#190). "openai": POST {base_url}/chat/completions. "gemini": native
    # POST {base_url}/v1beta/models/{model}:generateContent (or :streamGenerateContent?alt=sse with gemini_stream).
    # Children always speak the OpenAI-compatible broker contract either way.
    api: str = "openai"
    gemini_stream: bool = False
    max_tokens: int = 1024  # clamp on every call
    thinking_level: str = "low"  # sent as reasoning_effort; "none" sends nothing
    max_prompt_chars: int = 200_000
    timeout_s: float = 60.0
    # Extra JSON fields the provider wants (e.g. {"temperature": 0}); never tools.
    extra_body: dict[str, Any] = field(default_factory=dict)
    # opendm CoS 5614: more allowlisted models (e.g. a flash-lite for the intent parser and scene summary), each
    # with its own price, thinking ceiling and clamp. Same provider, key and caps.
    models: tuple[ModelRoute, ...] = ()

    @property
    def primary(self) -> ModelRoute:
        return ModelRoute(self.model, self.pricing, self.thinking_level, self.max_tokens)

    def route(self, model: Any) -> ModelRoute:
        """The allowlisted model a request named, else the primary (an unlisted or missing name never picks)."""
        for r in self.models:
            if r.model == model:
                return r
        return self.primary

    def read_key(self) -> str | None:
        if self.auth == "none":
            return None
        key = ""
        if self.api_key_env:
            key = os.environ.get(self.api_key_env, "")
        elif self.api_key_file:
            key = Path(self.api_key_file).read_text(encoding="utf-8")
        key = key.strip()
        if not key:
            raise ConfigError("Provider API key is not set (provider.api_key_env or provider.api_key_file).")
        return key


@dataclass(frozen=True)
class Caps:
    per_run_usd: float = 1.00  # Patrick, Nov 29 (#215); was 0.50
    per_tester_day_usd: float = 2.00
    global_day_usd: float = 25.00  # Patrick, Nov 28
    # opendm CoS 6172/6175 (B1): the paid lane's own day cap. Its testers' spend counts here, and
    # never toward global_day_usd; theirs never toward this. Patrick names the amount (config);
    # the default is no more than $10.
    paid_global_day_usd: float = 10.00


@dataclass(frozen=True)
class Limits:
    max_testers: int = 5
    max_children: int = 5
    idle_reap_s: int = 30 * 60
    child_mem_mb: int = 768
    child_cpu_s: int = 3600
    child_nofile: int = 256
    child_start_timeout_s: float = 15.0
    child_term_grace_s: float = 10.0
    max_request_body: int = 256 * 1024
    tester_rps: float = 20.0  # sustained per tester (token bucket)
    tester_burst: int = 60
    invite_ip_per_hour: int = 10
    invite_global_per_hour: int = 60  # all clients together, persisted in SQLite (survives restarts, #190)
    run_ttl_s: int = 2 * 3600
    max_trace_bytes: int = 8 * 1024 * 1024
    max_runs_per_tester_day: int = 20
    # #185 (#72 gate d): a quiet connection is closed after read_timeout_s; the request line, headers and body must
    # all arrive within request_read_deadline_s (stops byte-dribbling slow-loris that a per-read timeout alone misses).
    read_timeout_s: float = 15.0
    request_read_deadline_s: float = 30.0


@dataclass(frozen=True)
class Tokens:
    start: int = 2
    cap: int = 3
    expiry_days: int = 7


@dataclass(frozen=True)
class Retention:
    """#190: traces and feedback are purged `after_playtest_days` after `playtest_end` (YYYY-MM-DD, UTC); audit lines
    older than `audit_days` are purged on a rolling basis."""

    playtest_end: str | None = None
    after_playtest_days: int = 30
    audit_days: int = 90

    def playtest_purge_after(self) -> int | None:
        if not self.playtest_end:
            return None
        import datetime as _dt

        end = _dt.datetime.strptime(self.playtest_end, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc)
        return int(end.timestamp()) + 86400 + self.after_playtest_days * 86400  # end of that day, plus the window


@dataclass(frozen=True)
class OpenDMConfig:
    """Optional loopback reverse-proxy config for OpenDM public routes (OpenDM C2 / S12)."""

    upstream_url: str
    platform_secret_file: str


@dataclass(frozen=True)
class DemoConfig:
    """CoS 5198: the opendm.dev demo front (gateway/demo_front.py) served by this gateway process.

    With it set, the public listener serves the signed demo API (``/v1/*``) and ``/healthz``,
    nothing else. Each session's process gets its broker access (``SRD_BROKER_URL``,
    ``SRD_BROKER_CHILD_KEY``) from the gateway's ChildManager, like a playtest child, and its
    broker runs are charged to the one tester ``tester_handle``. The signing secret is read from
    ``secret_file`` (mode 600), never argv or this config."""

    secret_file: str
    run_state: str
    deadline_epoch: float
    session_cap: int
    child_argv: tuple[str, ...]
    save_dir: str
    outbox: str
    module: str = "lamplighters-vault"
    character: str = "kaelen"
    tester_handle: str = "demo"
    # opendm CoS 6172 (B1): the tester the paid lane's sessions are charged to (caps.paid_global_day_usd)
    paid_tester_handle: str = "paid"


DEMO_REQUIRED = ("secret_file", "run_state", "deadline_epoch", "session_cap", "child_argv", "save_dir", "outbox")


def _demo(raw: Any, *, dm_enabled: bool, dm_tools: bool, narrator: str, opendm: Any) -> DemoConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("demo must be an object.")
    unknown = set(raw) - set(DemoConfig.__dataclass_fields__)
    if unknown:
        raise ConfigError(f"demo: unknown keys {sorted(unknown)}.")
    missing = [k for k in DEMO_REQUIRED if k not in raw]
    if missing:
        raise ConfigError(f"demo is missing {', '.join(missing)}.")
    # The demo is the AI DM through this gateway's broker: the Master's model calls and its tools.
    if not (dm_enabled and dm_tools and narrator == "broker"):
        raise ConfigError("demo needs dm_enabled: true, dm_tools: true and narrator: \"broker\".")
    if opendm is not None:
        raise ConfigError("demo and opendm both serve /v1/*: set only one.")
    argv = raw["child_argv"]
    if not (isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv)):
        raise ConfigError("demo.child_argv must be a non-empty list of strings.")
    for k in ("secret_file", "run_state", "save_dir", "outbox"):
        if not (isinstance(raw[k], str) and raw[k].startswith("/")):
            raise ConfigError(f"demo.{k} must be an absolute path.")
    for k in ("module", "character", "tester_handle", "paid_tester_handle"):
        if k in raw and not (isinstance(raw[k], str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", raw[k])):
            raise ConfigError(f"demo.{k} must be a lowercase slug.")
    return DemoConfig(
        secret_file=raw["secret_file"], run_state=raw["run_state"],
        deadline_epoch=_num(raw, "deadline_epoch", 0, lo=1, hi=10**11),
        session_cap=int(_num(raw, "session_cap", 0, lo=1, hi=100_000)),
        child_argv=tuple(argv), save_dir=raw["save_dir"], outbox=raw["outbox"],
        **{k: raw[k] for k in ("module", "character", "tester_handle", "paid_tester_handle") if k in raw})


# Headers that carry a client-supplied, forgeable chain: never accepted as client_ip_header.
FORBIDDEN_CLIENT_IP_HEADERS = frozenset({"x-forwarded-for", "forwarded", "x-forwarded", "x-client-ip",
                                         "x-cluster-client-ip", "true-client-ip"})
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


@dataclass(frozen=True)
class GatewayConfig:
    public_origin: str
    data_dir: Path
    provider: ProviderConfig
    srd_web_cmd: tuple[str, ...]
    rules_path: str | None = None
    caps: Caps = Caps()
    limits: Limits = Limits()
    tokens: Tokens = Tokens()
    invite_ttl_days: int = 7
    session_ttl_days: int = 30
    kill_file: Path | None = None
    builder: bool = True
    # #190: the one request header the H1 probe proved the platform's proxy sets (overwriting any client value).
    # None (default) means the TCP peer is used, and behind a proxy all clients share the per-IP /i/ bucket.
    client_ip_header: str | None = None
    retention: Retention = Retention()
    # #217: the narrator each child runs. "off" passes no --narrator; "offline" is the deterministic narrator;
    # "broker" is the AI DM, whose model calls go through this gateway's broker on the run's pass (metered by caps).
    narrator: str = "off"
    # OpenDM Freeze F8: opt-in for kind="dm" broker runs. Off by default so arena configs stay byte-unchanged.
    dm_enabled: bool = False
    # CoS 4983 (Patrick): dm runs may call the Master's tools (gateway/dm_tools.py, an exact-name allowlist) on
    # /broker/v1/gemini/generate. Off by default: everything else still drops tools (#182). Needs dm_enabled.
    dm_tools: bool = False
    # OpenDM S12: optional loopback reverse-proxy for /v1/*, /play/*, /j/*, /v/*. Off (None) on arena configs.
    opendm: OpenDMConfig | None = None
    # CoS 5198: the opendm.dev demo front, served by this process. Off (None) by default.
    demo: DemoConfig | None = None

    @property
    def public_host(self) -> str:
        return self.public_origin.removeprefix("https://")

    @property
    def effective_kill_file(self) -> Path:
        return self.kill_file or (self.data_dir / "KILL")


def _num(raw: dict[str, Any], key: str, default: float, *, lo: float, hi: float) -> float:
    v = raw.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= float(v) <= hi):
        raise ConfigError(f"{key} must be a number in [{lo}, {hi}], got {v!r}.")
    return float(v)


def reserve_output_tokens(p: ProviderConfig | ModelRoute) -> int:
    return p.max_tokens + THINKING_RESERVE_TOKENS[p.thinking_level]


def _pricing(pr: Any, where: str) -> Pricing:
    if not isinstance(pr, dict):
        raise ConfigError(f"{where} must be an object.")
    return Pricing(
        input_per_mtok=_num(pr, "input_per_mtok", -1, lo=0, hi=1000),
        output_per_mtok=_num(pr, "output_per_mtok", -1, lo=0, hi=1000),
        cached_input_per_mtok=(
            _num(pr, "cached_input_per_mtok", 0, lo=0, hi=1000) if "cached_input_per_mtok" in pr else None
        ),
    )


def load_config(path: str | Path) -> GatewayConfig:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return config_from_dict(raw, base_dir=Path(path).resolve().parent)


def config_from_dict(raw: dict[str, Any], *, base_dir: Path | None = None) -> GatewayConfig:
    if not isinstance(raw, dict):
        raise ConfigError("Config must be a JSON object.")
    origin = str(raw.get("public_origin") or "")
    if not _ORIGIN_RE.match(origin):
        raise ConfigError(f"public_origin must be https://<host>[:port], got {origin!r}.")
    base = base_dir or Path.cwd()
    data_dir = Path(str(raw.get("data_dir") or "")).expanduser()
    if not str(data_dir):
        raise ConfigError("data_dir is required.")
    if not data_dir.is_absolute():
        data_dir = base / data_dir

    p = raw.get("provider") or {}
    if not isinstance(p, dict):
        raise ConfigError("provider must be an object.")
    model = str(p.get("model") or "")
    if not _MODEL_RE.match(model):
        raise ConfigError("provider.model must be a single model id.")
    base_url = str(p.get("base_url") or "").rstrip("/")
    if not (base_url.startswith("https://") or base_url.startswith("http://127.0.0.1:")):
        raise ConfigError("provider.base_url must be https:// (or http://127.0.0.1:<port> for a local fake).")
    pricing = _pricing(p.get("pricing"), "provider.pricing")
    level = str(p.get("thinking_level") or "low")
    if level not in THINKING_RESERVE_TOKENS:
        raise ConfigError(f"provider.thinking_level must be one of {sorted(THINKING_RESERVE_TOKENS)}.")
    raw_models = p.get("models") or []
    if not isinstance(raw_models, list) or len(raw_models) > 8:
        raise ConfigError("provider.models must be a list of at most 8 objects.")
    routes: list[ModelRoute] = []
    for i, m in enumerate(raw_models):
        where = f"provider.models[{i}]"
        if not isinstance(m, dict) or set(m) - {"model", "pricing", "thinking_level", "max_tokens"}:
            raise ConfigError(f"{where} must be an object with model, pricing, thinking_level and max_tokens.")
        name = str(m.get("model") or "")
        if not _MODEL_RE.match(name) or name == model or any(r.model == name for r in routes):
            raise ConfigError(f"{where}.model must be a single model id, not provider.model or a repeat.")
        m_level = str(m.get("thinking_level") or "")
        if m_level not in THINKING_RESERVE_TOKENS:
            raise ConfigError(f"{where}.thinking_level must be one of {sorted(THINKING_RESERVE_TOKENS)}.")
        routes.append(ModelRoute(name, _pricing(m.get("pricing"), f"{where}.pricing"), m_level,
                                 int(_num(m, "max_tokens", 1024, lo=16, hi=8192))))
    api = str(p.get("api") or "openai")
    if api not in ("openai", "gemini"):
        raise ConfigError("provider.api must be 'openai' or 'gemini'.")
    if not isinstance(p.get("gemini_stream", False), bool) or (p.get("gemini_stream") and api != "gemini"):
        raise ConfigError("provider.gemini_stream is a boolean, only for provider.api 'gemini'.")
    auth = str(p.get("auth") or "bearer")
    if auth not in ("bearer", "none"):
        raise ConfigError("provider.auth must be 'bearer' or 'none'.")
    if auth == "none" and (p.get("api_key_env") or p.get("api_key_file")):
        raise ConfigError("provider.auth 'none' holds no key: remove provider.api_key_env / api_key_file.")
    if auth == "bearer" and bool(p.get("api_key_env")) == bool(p.get("api_key_file")):
        raise ConfigError("Set exactly one of provider.api_key_env or provider.api_key_file.")
    extra = p.get("extra_body") or {}
    if not isinstance(extra, dict) or any(
        k in extra for k in ("tools", "functions", "tool_choice", "model", "messages", "reasoning_effort")
    ):
        raise ConfigError("provider.extra_body must be an object without tools/functions/model/messages.")
    provider = ProviderConfig(
        base_url=base_url,
        model=model,
        pricing=pricing,
        api_key_env=p.get("api_key_env") or None,
        api_key_file=p.get("api_key_file") or None,
        auth=auth,
        api=api,
        gemini_stream=bool(p.get("gemini_stream", False)),
        max_tokens=int(_num(p, "max_tokens", 1024, lo=16, hi=8192)),
        thinking_level=level,
        max_prompt_chars=int(_num(p, "max_prompt_chars", 200_000, lo=1000, hi=2_000_000)),
        timeout_s=_num(p, "timeout_s", 60.0, lo=1, hi=600),
        extra_body=dict(extra),
        models=tuple(routes),
    )

    c = raw.get("caps") or {}
    if not isinstance(c, dict):
        raise ConfigError("caps must be an object.")
    if "per_run_usd" in c and "run_usd" in c:
        raise ConfigError("caps: set only one of per_run_usd or run_usd.")
    if "per_tester_day_usd" in c and "host_day_usd" in c:
        raise ConfigError("caps: set only one of per_tester_day_usd or host_day_usd.")
    run_key = "run_usd" if "run_usd" in c else "per_run_usd"
    day_key = "host_day_usd" if "host_day_usd" in c else "per_tester_day_usd"
    caps = Caps(
        per_run_usd=_num(c, run_key, 1.00, lo=0.01, hi=10),
        per_tester_day_usd=_num(c, day_key, 2.00, lo=0.01, hi=100),
        global_day_usd=_num(c, "global_day_usd", 25.00, lo=0.01, hi=1000),
        paid_global_day_usd=_num(c, "paid_global_day_usd", 10.00, lo=0.01, hi=1000),
    )
    if not (caps.per_run_usd <= caps.per_tester_day_usd <= caps.global_day_usd):
        raise ConfigError("caps must satisfy per_run_usd <= per_tester_day_usd <= global_day_usd.")
    if not caps.per_run_usd <= caps.per_tester_day_usd <= caps.paid_global_day_usd:
        raise ConfigError("caps must satisfy per_run_usd <= per_tester_day_usd <= paid_global_day_usd.")

    lraw = raw.get("limits") or {}
    d = Limits()
    limits = Limits(**{
        k: type(getattr(d, k))(_num(lraw, k, getattr(d, k), lo=0, hi=10**9)) for k in d.__dataclass_fields__
    })
    if not (1 <= limits.max_testers <= 50 and 1 <= limits.max_children <= limits.max_testers):
        raise ConfigError("limits: need 1 <= max_children <= max_testers <= 50.")

    t = raw.get("tokens") or {}
    tokens = Tokens(
        start=int(_num(t, "start", 2, lo=0, hi=10)),
        cap=int(_num(t, "cap", 3, lo=1, hi=10)),
        expiry_days=int(_num(t, "expiry_days", 7, lo=1, hi=90)),
    )

    cmd = raw.get("srd_web_cmd")
    if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd)):
        raise ConfigError("srd_web_cmd must be a non-empty list of strings (e.g. [\"python3\", \"bin/srd-web\"]).")
    narrator = raw.get("narrator", "off")
    if narrator not in NARRATOR_MODES:
        raise ConfigError(f"narrator must be one of {list(NARRATOR_MODES)}, got {narrator!r}.")
    if narrator != "off" and any(x == "--narrator" or x.startswith("--narrator=") for x in cmd):
        raise ConfigError("Set the narrator in one place: drop --narrator from srd_web_cmd when the narrator key is set.")
    kill = raw.get("kill_file")
    cih = raw.get("client_ip_header")
    if cih is not None:
        if not isinstance(cih, str) or not _HEADER_NAME_RE.match(cih):
            raise ConfigError("client_ip_header must be a single header name.")
        if cih.lower() in FORBIDDEN_CLIENT_IP_HEADERS or cih.lower().startswith("x-forwarded"):
            raise ConfigError(f"client_ip_header {cih!r} is a client-forgeable chain and is never trusted.")
    rr = raw.get("retention") or {}
    if not isinstance(rr, dict):
        raise ConfigError("retention must be an object.")
    end = rr.get("playtest_end")
    if end is not None:
        import datetime as _dt

        try:
            _dt.datetime.strptime(str(end), "%Y-%m-%d")
        except ValueError as exc:
            raise ConfigError("retention.playtest_end must be YYYY-MM-DD.") from exc
    retention = Retention(
        playtest_end=str(end) if end is not None else None,
        after_playtest_days=int(_num(rr, "after_playtest_days", 30, lo=0, hi=365)),
        audit_days=int(_num(rr, "audit_days", 90, lo=1, hi=3650)),
    )
    dm_enabled = raw.get("dm_enabled", False)
    if not isinstance(dm_enabled, bool):
        raise ConfigError("dm_enabled must be a boolean.")
    dm_tools = raw.get("dm_tools", False)
    if not isinstance(dm_tools, bool):
        raise ConfigError("dm_tools must be a boolean.")
    if dm_tools and not dm_enabled:
        raise ConfigError("dm_tools needs dm_enabled.")
    opendm_raw = raw.get("opendm")
    opendm: OpenDMConfig | None = None
    if opendm_raw is not None:
        if not isinstance(opendm_raw, dict):
            raise ConfigError("opendm must be an object.")
        upstream_url = opendm_raw.get("upstream_url")
        if not isinstance(upstream_url, str) or not upstream_url:
            raise ConfigError("opendm.upstream_url must be http://127.0.0.1:<port>.")
        from .opendm_proxy import parse_loopback_upstream

        try:
            parse_loopback_upstream(upstream_url)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        secret_file = opendm_raw.get("platform_secret_file")
        if not isinstance(secret_file, str) or not secret_file.strip():
            raise ConfigError("opendm.platform_secret_file must be a non-empty file path.")
        opendm = OpenDMConfig(upstream_url=upstream_url, platform_secret_file=secret_file.strip())
    return GatewayConfig(
        public_origin=origin,
        data_dir=data_dir,
        provider=provider,
        srd_web_cmd=tuple(cmd),
        rules_path=str(raw["rules_path"]) if raw.get("rules_path") else None,
        caps=caps,
        limits=limits,
        tokens=tokens,
        invite_ttl_days=int(_num(raw, "invite_ttl_days", 7, lo=1, hi=30)),
        session_ttl_days=int(_num(raw, "session_ttl_days", 30, lo=1, hi=90)),
        kill_file=Path(str(kill)) if kill else None,
        builder=bool(raw.get("builder", True)),
        client_ip_header=cih,
        retention=retention,
        narrator=narrator,
        dm_enabled=dm_enabled,
        dm_tools=dm_tools,
        opendm=opendm,
        demo=_demo(raw.get("demo"), dm_enabled=dm_enabled, dm_tools=dm_tools, narrator=narrator, opendm=opendm),
    )
