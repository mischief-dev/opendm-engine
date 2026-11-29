"""Tests for Live LLM Seats in `bin/srd-web` (#180).

Covers:
1. `#21` security boundary: profile flag parsing, loopback enforcement, URL validation,
   secret-free `public_dict()`, and fail-closed rejection of unregistered profiles,
   raw provider specs, arbitrary URLs, bad personas, and oversize persona notes.
2. Local loopback `/models` auto-discovery via an in-process HTTP server.
3. `LLMSeatDriver` persona + bounded party-safe cross-room `SeatMemory` injection,
   `make_llm_driver` gateway override seam (`base_url` / `api_key`), and graceful
   fallback to `HeuristicTacticalDriver` with secret scrubbing and `seat_activity` status.
4. End-to-end `TabletopServer` HTTP workflow with a real loopback OpenAI-compatible mock
   server driving a companion PC across a 3-room dungeon & Short Rest: catalog profiles,
   per-PC bindings, live thinking/fallback status, cross-room memory accumulation,
   `Edit & Rerun` round-trip hydration, and deterministic `replay_dungeon_trace` verification.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from srd2024.arena.agents import HeuristicTacticalDriver, ProviderUnavailable
from srd2024.arena.budget import MatchBudgetExceeded
from srd2024.arena.builder import (
    build_pc_preset,
    compile_launch_payload,
    get_builder_catalog,
    import_builder_json,
    normalize_builder_payload,
)
from srd2024.arena.dungeon import replay_dungeon
from srd2024.arena.llm_seats import (
    MAX_PERSONA_NOTE_CHARS,
    SeatMemory,
    assert_loopback_base_url,
    build_llm_profile_registry,
    discover_local_llm_profiles,
    make_llm_driver,
    parse_llm_profile_flag,
)
from srd2024.arena.web_server import (
    TabletopConfig,
    TabletopServer,
    TabletopSession,
    build_parser,
    config_from_args,
)
from srd2024.engine.store import RulesStore
from srd2024.runtime.rules_bridge import load_rules_store
from tests.helpers import REPO_ROOT


def _load_rules() -> RulesStore:
    return load_rules_store(str(REPO_ROOT / "dist" / "rules.json"))


class _MockOpenAICompatServer:
    """Real loopback OpenAI-compatible HTTP server for deterministic live-LLM tests."""

    def __init__(
        self,
        rules: RulesStore,
        *,
        models: list[str] | None = None,
        fail_mode: bool = False,
        fail_message: str = "upstream failure sk-secret-token-1234567890abcdef",
        table_talk: str = "Hold the choke point, I've got your flank!",
    ) -> None:
        self.rules = rules
        self.models = models or ["qwen2.5:7b"]
        self.fail_mode = fail_mode
        self.fail_message = fail_message
        self.table_talk = table_talk
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._heuristic = HeuristicTacticalDriver(rules=rules)
        self._heuristic.reset(seed=11)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
                return

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/v1/models":
                    payload = {"object": "list", "data": [{"id": m, "object": "model"} for m in parent.models]}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                req_json = json.loads(raw)
                auth_header = self.headers.get("Authorization", "")
                with parent._lock:
                    parent.calls.append({"path": self.path, "auth": auth_header, "body": req_json})
                if parent.fail_mode:
                    err = json.dumps({"error": {"message": parent.fail_message}}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                # Parse observation from user prompt and delegate tactical intent to HeuristicTacticalDriver
                # so the mock LLM always picks a valid legal action with real table_talk.
                messages = req_json.get("messages") or []
                user_text = str(messages[-1].get("content") or "") if messages else ""
                obs_start = user_text.find("{")
                obs = json.JSONDecoder().raw_decode(user_text[obs_start:])[0] if obs_start >= 0 else {}
                dec = parent._heuristic.decide(obs)
                content = json.dumps(
                    {
                        "intent": dec.intent,
                        "rationale": "Mock local LLM tactical move.",
                        "table_talk": parent.table_talk,
                    }
                )
                resp_body = json.dumps(
                    {
                        "id": "chatcmpl-mock",
                        "object": "chat.completion",
                        "model": req_json.get("model", parent.models[0]),
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 35, "total_tokens": 155},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _api_call(
    server: TabletopServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    url = f"http://127.0.0.1:{server.port}{path}"
    headers = {
        "Authorization": f"Bearer {server.token}",
        "Origin": f"http://127.0.0.1:{server.port}",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(data))
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestLLMSeatProfilesAndSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = _load_rules()

    def test_parse_profile_flag_and_public_dict_redacts_secrets(self) -> None:
        prof = parse_llm_profile_flag(
            "rtx3060=openai-compat:qwen2.5:7b;base=http://127.0.0.1:11434/v1;key_env=MY_SECRET_ENV;temp=0.3;label=RTX 3060 Qwen"
        )
        self.assertEqual(prof.id, "llm:rtx3060")
        self.assertEqual(prof.driver_spec, "openai-compat:qwen2.5:7b")
        self.assertEqual(prof.provider, "openai-compat")
        self.assertEqual(prof.model, "qwen2.5:7b")
        self.assertEqual(prof.locality, "local")
        self.assertEqual(prof.api_base, "http://127.0.0.1:11434/v1")
        self.assertEqual(prof.api_key_env, "MY_SECRET_ENV")
        self.assertAlmostEqual(prof.temperature, 0.3)

        pub = prof.public_dict()
        self.assertEqual(
            pub,
            {
                "id": "llm:rtx3060",
                "label": "RTX 3060 Qwen",
                "provider": "openai-compat",
                "model": "qwen2.5:7b",
                "locality": "local",
            },
        )
        self.assertNotIn("api_base", pub)
        self.assertNotIn("api_key_env", pub)
        self.assertNotIn("MY_SECRET_ENV", json.dumps(pub))

    def test_profile_parsing_and_loopback_enforcement_reject_bad_inputs(self) -> None:
        with self.assertRaises(ValueError):
            parse_llm_profile_flag("bad slug=openai:gpt-4o")
        with self.assertRaises(ValueError):
            parse_llm_profile_flag("x=evil-provider:model")
        with self.assertRaises(ValueError):
            parse_llm_profile_flag("x=openai-compat:m;base=http://example.com/v1")  # non-loopback HTTP refused
        with self.assertRaises(ValueError):
            parse_llm_profile_flag("x=openai-compat:m;base=https://user:pass@example.com/v1")
        with self.assertRaises(ValueError):
            parse_llm_profile_flag("x=openai-compat:m;key_env=BAD-ENV")
        with self.assertRaises(ValueError):
            assert_loopback_base_url("https://api.openai.com/v1")

    def test_local_llm_discovery_over_loopback(self) -> None:
        mock = _MockOpenAICompatServer(self.rules, models=["qwen2.5:7b", "llama3.1:8b"])
        try:
            profs = discover_local_llm_profiles(mock.base_url)
            self.assertEqual(len(profs), 2)
            self.assertEqual(profs[0].id, "llm:local-qwen2-5-7b")
            self.assertEqual(profs[0].locality, "local")
            self.assertEqual(profs[1].model, "llama3.1:8b")

            reg = build_llm_profile_registry(allow_local_llm=True, local_llm_base=mock.base_url)
            self.assertIn("llm:local-qwen2-5-7b", reg)
        finally:
            mock.close()

    def test_allow_local_llm_does_not_redirect_cloud_profiles_to_loopback(self) -> None:
        # #180 MF1: --allow-local-llm must NOT set default_api_base for explicit cloud profiles.
        reg = build_llm_profile_registry(
            profile_specs=[
                "claude=anthropic:claude-sonnet-4-6",
                "grok=xai:grok-4",
                "gpt=openai:gpt-4o",
            ],
            allow_local_llm=True,
            local_llm_base="http://127.0.0.1:11434/v1",
            local_llm_model="qwen2.5:7b",
            discover_local=False,
        )
        self.assertEqual(reg["llm:local"].api_base, "http://127.0.0.1:11434/v1")
        self.assertEqual(reg["llm:local"].locality, "local")
        for pid in ("llm:claude", "llm:grok", "llm:gpt"):
            self.assertIsNone(reg[pid].api_base, f"{pid} must not inherit local_llm_base")
            self.assertEqual(reg[pid].locality, "cloud")

    def test_builder_security_boundary_rejects_unregistered_llm_and_bad_persona(self) -> None:
        pc1 = build_pc_preset("fighter", 5, self.rules)
        pc2 = build_pc_preset("wizard-evoker", 5, self.rules)
        base_payload: dict[str, Any] = {
            "mode": "encounter",
            "name": "Security Check",
            "party": [{"id": "pc-1", "spec": pc1}, {"id": "pc-2", "spec": pc2}],
            "rooms": [{"id": "room-1", "name": "Room 1", "map_preset": "open-hall", "enemies": [{"monster": "goblin-warrior", "count": 1}]}],
            "play_as": "pc-1",
            "party_agent": "heuristic-tactical",
            "enemy_agent": "heuristic-tactical",
            "seed": 7,
        }
        # Without server LLM profiles, any llm:* or raw provider spec is refused (#21).
        for bad_agent in ("llm:rtx3060", "openai:gpt-4o", "openai-compat:qwen2.5:7b"):
            p = json.loads(json.dumps(base_payload))
            p["party_agent"] = bad_agent
            with self.assertRaises(ValueError):
                compile_launch_payload(p, self.rules)
            with self.assertRaises(ValueError):
                import_builder_json(p, self.rules)

        # With server profile registered, per-PC binding + persona work; unknown keys / bad persona / oversize note fail.
        reg = {"llm:rtx3060": parse_llm_profile_flag("rtx3060=openai-compat:qwen2.5:7b;base=http://127.0.0.1:11434/v1")}
        good = json.loads(json.dumps(base_payload))
        good["party"][1]["agent"] = "llm:rtx3060"
        good["party"][1]["persona"] = "arcane-scholar"
        good["party"][1]["persona_note"] = "Prefers clean Fireball geometry."
        compiled = compile_launch_payload(good, self.rules, llm_profiles=reg)
        self.assertEqual(compiled["seat_agents"], {"pc-2": "llm:rtx3060"})
        self.assertEqual(
            compiled["seat_personas"]["pc-2"],
            {"persona": "arcane-scholar", "persona_note": "Prefers clean Fireball geometry."},
        )

        # Unknown key on party[idx] (e.g. smuggling api_key) raises KeyError (400).
        smuggle = json.loads(json.dumps(good))
        smuggle["party"][1]["api_key"] = "sk-bad"
        with self.assertRaises(KeyError):
            compile_launch_payload(smuggle, self.rules, llm_profiles=reg)

        # Unknown persona raises ValueError (422).
        bad_persona = json.loads(json.dumps(good))
        bad_persona["party"][1]["persona"] = "chaotic-hacker"
        with self.assertRaises(ValueError):
            compile_launch_payload(bad_persona, self.rules, llm_profiles=reg)

        # Oversize persona_note raises ValueError (422).
        long_note = json.loads(json.dumps(good))
        long_note["party"][1]["persona_note"] = "x" * (MAX_PERSONA_NOTE_CHARS + 1)
        with self.assertRaises(ValueError):
            compile_launch_payload(long_note, self.rules, llm_profiles=reg)

        # normalize_builder_payload preserves per-PC agent, persona, persona_note.
        draft = normalize_builder_payload(good, self.rules, llm_profiles=reg)
        self.assertEqual(draft["party"][0]["agent"], "inherit")
        self.assertEqual(draft["party"][1]["agent"], "llm:rtx3060")
        self.assertEqual(draft["party"][1]["persona"], "arcane-scholar")
        self.assertEqual(draft["party"][1]["persona_note"], "Prefers clean Fireball geometry.")


class TestLLMSeatDriverMemoryAndGatewaySeam(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = _load_rules()

    def test_make_llm_driver_gateway_overrides_and_memory_prompt(self) -> None:
        mock = _MockOpenAICompatServer(self.rules, table_talk="Watch the corridor!")
        try:
            prof = parse_llm_profile_flag("rtx3060=openai-compat:qwen2.5:7b;base=http://127.0.0.1:9/v1;key_env=UNUSED_ENV")
            mem = SeatMemory()
            mem.record_room_summary(
                room_name="Gatehouse",
                winner="party",
                rounds=2,
                actor_id="pc-2",
                party_carryover={"pc-2": {"hp": 22, "hp_max": 32}},
                enemy_names=["Goblin Scout A"],
                hooks=["Goblin Scout A (HP 4/7, AC 15) retreated."],
            )
            mem.record_short_rest(
                after_room_name="Gatehouse",
                rest_record={"taken": True, "per_pc": {"pc-2": {"hit_dice_spent": 1, "hp_healed": 8, "hp_after": 30, "hp_max": 32}}},
                actor_id="pc-2",
            )
            # Partial observability: enemy exact HP/AC must be scrubbed from memory hooks.
            joined_mem = "\n".join(mem.entries)
            self.assertNotIn("4/7", joined_mem)
            self.assertNotIn("AC 15", joined_mem)
            self.assertIn("Short Rest after Gatehouse", joined_mem)

            events: list[dict[str, Any]] = []
            drv = make_llm_driver(
                prof,
                rules=self.rules,
                seed=5,
                actor_id="pc-2",
                persona="cautious-tactician",
                persona_note="Keeps a slot for Shield.",
                memory=mem,
                on_status=events.append,
                base_url=mock.base_url,
                api_key="gw-ephemeral-token-99",
            )
            obs = {
                "round": 1,
                "self": {"id": "pc-2", "name": "Lyra", "side": "party", "position": {"x": 0, "y": 0}, "turn_resources": {"action": True, "bonus_action": True}, "conditions": [], "weapons": []},
                "allies": [],
                "enemies": [{"id": "g1", "name": "Goblin", "position": {"x": 20, "y": 0}, "alive": True, "hp_band": "unharmed"}],
                "legal_actions": {"actions": ["dodge", "dash", "disengage"], "weapons": [], "spells": [], "can_end_turn": True},
            }
            dec = drv.decide(obs)
            self.assertEqual(dec.table_talk, "Watch the corridor!")
            self.assertEqual(len(mock.calls), 1)
            self.assertEqual(mock.calls[0]["auth"], "Bearer gw-ephemeral-token-99")
            sys_msg = mock.calls[0]["body"]["messages"][0]["content"]
            self.assertIn("Cautious Tactician", sys_msg)
            self.assertIn("Keeps a slot for Shield.", sys_msg)
            self.assertIn("Short Rest after Gatehouse", sys_msg)
            self.assertEqual([e["phase"] for e in events], ["thinking", "idle"])
        finally:
            mock.close()

    def test_graceful_fallback_on_provider_error_scrubs_secrets(self) -> None:
        mock = _MockOpenAICompatServer(self.rules, fail_mode=True)
        try:
            prof = parse_llm_profile_flag(f"broken=openai-compat:qwen2.5:7b;base={mock.base_url}")
            events: list[dict[str, Any]] = []
            logs: list[str] = []
            drv = make_llm_driver(
                prof,
                rules=self.rules,
                seed=5,
                actor_id="pc-2",
                on_status=events.append,
                output_fn=logs.append,
            )
            obs = {
                "round": 1,
                "self": {"id": "pc-2", "name": "Lyra", "side": "party", "position": {"x": 0, "y": 0}, "turn_resources": {"action": True, "bonus_action": True}, "conditions": [], "weapons": []},
                "allies": [],
                "enemies": [{"id": "g1", "name": "Goblin", "position": {"x": 20, "y": 0}, "alive": True, "hp_band": "unharmed"}],
                "legal_actions": {"actions": ["dodge", "dash", "disengage"], "weapons": [], "spells": [], "can_end_turn": True},
            }
            dec = drv.decide(obs)
            self.assertIsInstance(dec.intent, dict)
            self.assertEqual(drv.fallback_count, 1)
            self.assertEqual([e["phase"] for e in events], ["thinking", "fallback", "idle"])
            fb = events[1]
            self.assertEqual(fb["reason"], "LLM provider unavailable or not configured")
            self.assertNotIn("sk-secret-token", fb["reason"])
            self.assertTrue(any("[LLM fallback: Lyra" in line for line in logs))
            self.assertFalse(any("sk-secret-token" in line for line in logs))
        finally:
            mock.close()

    def test_loopback_profile_without_key_env_does_not_leak_openai_api_key(self) -> None:
        # #180 MF2: a loopback profile with no api_key/key_env must pass api_key="" and NEVER send OPENAI_API_KEY.
        mock = _MockOpenAICompatServer(self.rules, table_talk="Loopback clean!")
        try:
            prof = parse_llm_profile_flag(f"local=openai-compat:qwen2.5:7b;base={mock.base_url}")
            with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-real-cloud-key-9999999999999999"}):
                drv = make_llm_driver(prof, rules=self.rules, seed=5, actor_id="pc-2")
                obs = {
                    "round": 1,
                    "self": {"id": "pc-2", "name": "Lyra", "side": "party", "position": {"x": 0, "y": 0}, "turn_resources": {"action": True, "bonus_action": True}, "conditions": [], "weapons": []},
                    "allies": [],
                    "enemies": [{"id": "g1", "name": "Goblin", "position": {"x": 20, "y": 0}, "alive": True, "hp_band": "unharmed"}],
                    "legal_actions": {"actions": ["dodge", "dash", "disengage"], "weapons": [], "spells": [], "can_end_turn": True},
                }
                dec = drv.decide(obs)
            self.assertEqual(dec.table_talk, "Loopback clean!")
            self.assertEqual(len(mock.calls), 1)
            self.assertEqual(mock.calls[0]["auth"], "")
            self.assertNotIn("sk-real-cloud-key", mock.calls[0]["auth"])
        finally:
            mock.close()

    def test_missing_key_fallback_uses_fixed_phrase_and_hides_env_var_name(self) -> None:
        # #180 MF3: missing API key fallback must use a fixed phrase and never leak key_env name into status/logs.
        secret_env = "SUPER_SECRET_CUSTOM_KEY_ENV"
        prof = parse_llm_profile_flag(
            f"cloud=openai:gpt-4o;key_env={secret_env}"
        )
        events: list[dict[str, Any]] = []
        logs: list[str] = []
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(secret_env, None)
            drv = make_llm_driver(
                prof,
                rules=self.rules,
                seed=5,
                actor_id="pc-2",
                on_status=events.append,
                output_fn=logs.append,
            )
            obs = {
                "round": 1,
                "self": {"id": "pc-2", "name": "Lyra", "side": "party", "position": {"x": 0, "y": 0}, "turn_resources": {"action": True, "bonus_action": True}, "conditions": [], "weapons": []},
                "allies": [],
                "enemies": [{"id": "g1", "name": "Goblin", "position": {"x": 20, "y": 0}, "alive": True, "hp_band": "unharmed"}],
                "legal_actions": {"actions": ["dodge", "dash", "disengage"], "weapons": [], "spells": [], "can_end_turn": True},
            }
            drv.decide(obs)
        fb = next(e for e in events if e["phase"] == "fallback")
        self.assertEqual(fb["reason"], "LLM provider unavailable or not configured")
        self.assertNotIn(secret_env, fb["reason"])
        self.assertNotIn(secret_env, "\n".join(logs))

    def test_gateway_mode_reraises_provider_unavailable_and_budget_exceeded(self) -> None:
        # #180/#181 seam: in gateway mode, MatchBudgetExceeded and all ProviderUnavailable re-raise (no silent fallback).
        prof = parse_llm_profile_flag("gw=openai-compat:qwen2.5:7b")

        class _BudgetFailDriver:
            name = "openai-compat:qwen2.5:7b"
            extra_system_prompt = None

            def decide(self, _obs: dict[str, Any]) -> Any:
                raise MatchBudgetExceeded("cap")

        from srd2024.arena.llm_seats import LLMSeatDriver

        fb = HeuristicTacticalDriver(rules=self.rules)
        drv = LLMSeatDriver(
            profile=prof,
            wrapped=_BudgetFailDriver(),
            fallback_driver=fb,
            actor_id="pc-2",
            reraise_provider_errors=True,
        )
        with self.assertRaises(MatchBudgetExceeded):
            drv.decide({"self": {"id": "pc-2", "name": "Lyra"}})
        self.assertEqual(drv.fallback_count, 0)


class TestWebServerLiveLLMEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = _load_rules()

    def test_cli_flags_register_profiles_and_run_3room_dungeon_with_replay_verification(self) -> None:
        mock = _MockOpenAICompatServer(self.rules, models=["qwen2.5:7b"], table_talk="Focus fire on the nearest foe!")
        server: TabletopServer | None = None
        try:
            args = build_parser().parse_args(
                [
                    "--builder",
                    "--llm-profile",
                    f"rtx3060=openai-compat:qwen2.5:7b;base={mock.base_url};label=Local RTX 3060",
                ]
            )
            cfg = config_from_args(args)
            self.assertIn("llm:rtx3060", cfg.llm_profiles)
            tmp_dir = tempfile.TemporaryDirectory()
            self.addCleanup(tmp_dir.cleanup)
            cfg.auto_trace_dir = Path(tmp_dir.name)

            session = TabletopSession(cfg, rules=self.rules)
            server = TabletopServer(session, port=0)
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()

            # 1. GET /api/builder/catalog exposes safe llm_profiles + personas (no api_base!).
            code, cat = _api_call(server, "GET", "/api/builder/catalog")
            self.assertEqual(code, 200)
            profs = cat["character_options"]["llm_profiles"]
            self.assertEqual(len(profs), 1)
            self.assertEqual(profs[0]["id"], "llm:rtx3060")
            self.assertEqual(profs[0]["locality"], "local")
            self.assertNotIn("api_base", profs[0])
            self.assertTrue(any(p["id"] == "stoic-vanguard" for p in cat["character_options"]["personas"]))

            # 2. Launch a 3-room dungeon with human on pc-1 and live LLM companion on pc-2 (with persona).
            pc1 = build_pc_preset("fighter", 5, self.rules)
            pc2 = build_pc_preset("wizard-evoker", 5, self.rules)
            launch_payload = {
                "mode": "dungeon",
                "name": "RTX 3060 Smoke Dungeon",
                "party": [
                    {"id": "pc-1", "spec": pc1},
                    {
                        "id": "pc-2",
                        "spec": pc2,
                        "agent": "llm:rtx3060",
                        "persona": "arcane-scholar",
                        "persona_note": "Keep track of each room we clear.",
                    },
                ],
                "rooms": [
                    {"id": "room-1", "name": "Gatehouse", "map_preset": "open-hall", "max_rounds": 10, "enemies": [{"monster": "goblin-warrior", "count": 2}]},
                    {"id": "room-2", "name": "Guardroom", "map_preset": "open-hall", "max_rounds": 10, "enemies": [{"monster": "goblin-warrior", "count": 2}]},
                    {"id": "room-3", "name": "Sanctum", "map_preset": "open-hall", "max_rounds": 10, "enemies": [{"monster": "goblin-warrior", "count": 2}]},
                ],
                "play_as": "pc-1",
                "party_agent": "heuristic-tactical",
                "enemy_agent": "heuristic-tactical",
                "seed": 42,
                "allow_short_rest": True,
                "human_reactions": "manual",
            }
            code, res = _api_call(server, "POST", "/api/builder/launch", launch_payload)
            self.assertEqual(code, 200, res)
            st = res["state"]
            self.assertIn("seat_activity", st)

            # Play pc-1 turns greedily (attack/move/end_turn) and take Short Rests until dungeon finishes.
            steps = 0
            while st["status"] in ("awaiting_input", "short_rest", "running") and steps < 120:
                steps += 1
                if st["status"] == "running":
                    _, st = _api_call(server, "GET", f"/api/state?since={st['log_next']}")
                    continue
                if st["status"] == "short_rest":
                    code, rres = _api_call(server, "POST", "/api/short-rest", {"take_rest": True, "plan": None})
                    self.assertEqual(code, 200, rres)
                    st = rres["state"]
                    continue
                menu = st["menu"]
                pick = next((m for m in menu if m["category"] == "attack"), None)
                if pick is None:
                    pick = next((m for m in menu if m["category"] == "move"), None)
                if pick is None:
                    pick = menu[-1]
                code, ares = _api_call(
                    server,
                    "POST",
                    "/api/action",
                    {"kind": "menu", "index": pick["index"], "decision": st["decision"]},
                )
                self.assertIn(code, (200, 422), ares)
                st = ares["state"]

            self.assertEqual(st["status"], "finished")
            self.assertEqual(st["result"]["winner"], "party")
            self.assertEqual(st["result"]["rooms_cleared"], 3)
            self.assertEqual(st["seat_activity"]["thinking"], None)
            self.assertEqual(st["seat_activity"]["fallbacks"], [])

            # Verify the local OpenAI-compat mock server actually drove pc-2 across rooms AND received cross-room memory!
            self.assertGreater(len(mock.calls), 0)
            sys_prompts = [c["body"]["messages"][0]["content"] for c in mock.calls]
            self.assertTrue(any("Arcane Scholar" in s for s in sys_prompts))
            self.assertTrue(
                any("Room 'Gatehouse' cleared" in s or "Short Rest after Gatehouse" in s for s in sys_prompts),
                "Expected cross-room memory from Gatehouse/Short Rest in later room LLM system prompts",
            )

            # Verify exported dungeon trace passes deterministic replay digest verification!
            code, trace = _api_call(server, "GET", "/api/trace")
            self.assertEqual(code, 200)
            rep = replay_dungeon(trace, self.rules)
            self.assertTrue(rep["deterministic_match"], rep)

            # Verify Edit & Rerun preserves per-PC LLM profile + persona + note!
            code, edit_res = _api_call(server, "POST", "/api/builder/edit", {})
            self.assertEqual(code, 200, edit_res)
            draft = edit_res["builder_state"]
            self.assertEqual(draft["party"][1]["agent"], "llm:rtx3060")
            self.assertEqual(draft["party"][1]["persona"], "arcane-scholar")
            self.assertEqual(draft["party"][1]["persona_note"], "Keep track of each room we clear.")
        finally:
            if server is not None:
                server.session.shutdown()
                server.shutdown()
                server.server_close()
            mock.close()

    def test_live_llm_fallback_in_web_server_keeps_match_playable(self) -> None:
        mock = _MockOpenAICompatServer(self.rules, fail_mode=True)
        server: TabletopServer | None = None
        try:
            args = build_parser().parse_args(
                [
                    "--builder",
                    "--llm-profile",
                    f"flaky=openai-compat:qwen2.5:7b;base={mock.base_url};label=Flaky Local",
                ]
            )
            cfg = config_from_args(args)
            session = TabletopSession(cfg, rules=self.rules)
            server = TabletopServer(session, port=0)
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()

            pc1 = build_pc_preset("fighter", 5, self.rules)
            pc2 = build_pc_preset("wizard-evoker", 5, self.rules)
            payload = {
                "mode": "encounter",
                "name": "Fallback Match",
                "party": [
                    {"id": "pc-1", "spec": pc1},
                    {"id": "pc-2", "spec": pc2, "agent": "llm:flaky"},
                ],
                "rooms": [{"id": "room-1", "name": "Room 1", "map_preset": "open-hall", "max_rounds": 8, "enemies": [{"monster": "goblin-warrior", "count": 1}]}],
                "play_as": "pc-1",
                "party_agent": "heuristic-tactical",
                "enemy_agent": "heuristic-tactical",
                "seed": 42,
            }
            code, res = _api_call(server, "POST", "/api/builder/launch", payload)
            self.assertEqual(code, 200, res)
            st = res["state"]

            steps = 0
            while st["status"] in ("awaiting_input", "running") and steps < 40:
                steps += 1
                if st["status"] == "running":
                    _, st = _api_call(server, "GET", f"/api/state?since={st['log_next']}")
                    continue
                menu = st["menu"]
                pick = next((m for m in menu if m["category"] == "attack"), menu[-1])
                _, ares = _api_call(server, "POST", "/api/action", {"kind": "menu", "index": pick["index"], "decision": st["decision"]})
                st = ares["state"]

            self.assertEqual(st["status"], "finished")
            fallbacks = st["seat_activity"]["fallbacks"]
            self.assertGreaterEqual(len(fallbacks), 1)
            self.assertEqual(fallbacks[0]["profile_id"], "llm:flaky")
            self.assertNotIn("sk-secret-token", fallbacks[0]["reason"])
        finally:
            if server is not None:
                server.session.shutdown()
                server.shutdown()
                server.server_close()
            mock.close()

    def test_gateway_mode_profile_seam_triggers_broker_grant_and_refuses_endpoints(self) -> None:
        mock = _MockOpenAICompatServer(self.rules, table_talk="Gateway broker seat reporting!")
        server: TabletopServer | None = None
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        save_path = Path(tmp_dir.name) / "gw-save.json"
        trace_dir = Path(tmp_dir.name) / "traces"
        base_gw_argv = [
            "--builder",
            "--gateway",
            "--public-origin",
            "https://play.example",
            "--trace-dir",
            str(trace_dir),
            "--save",
            str(save_path),
        ]
        # 1. Gateway mode refuses local-llm flags and profile endpoints/keys/non-openai-compat providers.
        for bad_extra in (
            ["--allow-local-llm"],
            ["--local-llm-base", "http://127.0.0.1:11434/v1"],
            ["--local-llm-model", "qwen2.5:7b"],
            ["--llm-profile", "gw=openai-compat:qwen2.5:7b;base=http://127.0.0.1:11434/v1"],
            ["--llm-profile", "gw=openai-compat:qwen2.5:7b;key_env=OPENAI_API_KEY"],
            ["--llm-profile", "gw=anthropic:claude-sonnet-4-6"],
        ):
            with self.assertRaises(ValueError, msg=str(bad_extra)):
                config_from_args(build_parser().parse_args(base_gw_argv + bad_extra))

        # 2. Clean openai-compat profile triggers broker.open_run and sends grant base_url + run_bearer.
        class _FakeBroker:
            def __init__(self) -> None:
                self.opened: list[tuple[str, dict[str, str]]] = []
                self.ended: list[tuple[str, dict[str, Any]]] = []

            def open_run(self, kind: str, seats: dict[str, str]) -> dict[str, Any]:
                self.opened.append((kind, dict(seats)))
                return {
                    "run_id": "run-gw-180",
                    "run_bearer": "gw-run-bearer-secret-42",
                    "base_url": mock.base_url,
                }

            def end_run(self, run_id: str, body: dict[str, Any]) -> None:
                self.ended.append((run_id, dict(body)))

        broker = _FakeBroker()
        try:
            args = build_parser().parse_args(
                base_gw_argv + ["--llm-profile", "gw=openai-compat:qwen2.5:7b;label=Hosted Model"]
            )
            cfg = config_from_args(args)
            session = TabletopSession(cfg, rules=self.rules, broker=broker)
            server = TabletopServer(
                session,
                port=0,
                token="A" * 40,
                public_origin=cfg.public_origin,
            )
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()

            pc1 = build_pc_preset("fighter", 5, self.rules)
            pc2 = build_pc_preset("wizard-evoker", 5, self.rules)
            payload = {
                "mode": "encounter",
                "name": "Gateway Profile Encounter",
                "party": [
                    {"id": "pc-1", "spec": pc1},
                    {"id": "pc-2", "spec": pc2, "agent": "llm:gw", "persona": "stoic-vanguard"},
                ],
                "rooms": [
                    {"id": "room-1", "name": "Gatehouse", "map_preset": "open-hall", "max_rounds": 8, "enemies": [{"monster": "goblin-warrior", "count": 2}]}
                ],
                "play_as": "pc-1",
                "party_agent": "heuristic-tactical",
                "enemy_agent": "heuristic-tactical",
                "seed": 42,
            }
            code, res = _api_call(server, "POST", "/api/builder/launch", payload)
            self.assertEqual(code, 200, res)
            st = res["state"]
            steps = 0
            while st["status"] in ("awaiting_input", "running") and steps < 50:
                steps += 1
                if st["status"] == "running":
                    _, st = _api_call(server, "GET", f"/api/state?since={st['log_next']}")
                    continue
                menu = st["menu"]
                pick = next((m for m in menu if m["category"] == "attack"), menu[-1])
                _, ares = _api_call(server, "POST", "/api/action", {"kind": "menu", "index": pick["index"], "decision": st["decision"]})
                st = ares["state"]

            self.assertEqual(st["status"], "finished")
            self.assertEqual(len(broker.opened), 1)
            self.assertEqual(broker.opened[0][0], "encounter")
            self.assertEqual(broker.opened[0][1], {"pc-2": "openai-compat:qwen2.5:7b"})
            self.assertGreater(len(mock.calls), 0)
            self.assertTrue(all(c["auth"] == "Bearer gw-run-bearer-secret-42" for c in mock.calls))
            self.assertEqual(len(broker.ended), 1)
            self.assertEqual(broker.ended[0][0], "run-gw-180")
        finally:
            if server is not None:
                server.session.shutdown()
                server.shutdown()
                server.server_close()
            mock.close()

    def test_gateway_mode_aborts_run_on_401_without_silent_fallback(self) -> None:
        # #180/#181 seam: revoked bearer (401) in gateway mode must abort the run cleanly, never fall back silently.
        mock = _MockOpenAICompatServer(self.rules, fail_mode=True)
        server: TabletopServer | None = None
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        save_path = Path(tmp_dir.name) / "gw-401-save.json"
        trace_dir = Path(tmp_dir.name) / "traces"

        class _FakeBroker:
            def __init__(self) -> None:
                self.opened: list[tuple[str, dict[str, str]]] = []
                self.ended: list[tuple[str, dict[str, Any]]] = []

            def open_run(self, kind: str, seats: dict[str, str]) -> dict[str, Any]:
                self.opened.append((kind, dict(seats)))
                return {
                    "run_id": "run-gw-401",
                    "run_bearer": "revoked-bearer-token-99",
                    "base_url": mock.base_url,
                }

            def end_run(self, run_id: str, body: dict[str, Any]) -> None:
                self.ended.append((run_id, dict(body)))

        broker = _FakeBroker()
        try:
            args = build_parser().parse_args(
                [
                    "--builder",
                    "--gateway",
                    "--public-origin",
                    "https://play.example",
                    "--trace-dir",
                    str(trace_dir),
                    "--save",
                    str(save_path),
                    "--llm-profile",
                    "gw=openai-compat:qwen2.5:7b;label=Hosted Model",
                ]
            )
            cfg = config_from_args(args)
            session = TabletopSession(cfg, rules=self.rules, broker=broker)
            server = TabletopServer(
                session,
                port=0,
                token="B" * 40,
                public_origin=cfg.public_origin,
            )
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()

            pc1 = build_pc_preset("fighter", 5, self.rules)
            pc2 = build_pc_preset("wizard-evoker", 5, self.rules)
            payload = {
                "mode": "encounter",
                "name": "Gateway 401 Abort Test",
                "party": [
                    {"id": "pc-1", "spec": pc1},
                    {"id": "pc-2", "spec": pc2, "agent": "llm:gw"},
                ],
                "rooms": [
                    {"id": "room-1", "name": "Gatehouse", "map_preset": "open-hall", "max_rounds": 8, "enemies": [{"monster": "goblin-warrior", "count": 2}]}
                ],
                "play_as": "pc-1",
                "party_agent": "heuristic-tactical",
                "enemy_agent": "heuristic-tactical",
                "seed": 42,
            }
            code, res = _api_call(server, "POST", "/api/builder/launch", payload)
            self.assertEqual(code, 200, res)
            st = res["state"]
            steps = 0
            while st["status"] in ("awaiting_input", "running") and steps < 20:
                steps += 1
                if st["status"] == "running":
                    _, st = _api_call(server, "GET", f"/api/state?since={st['log_next']}")
                    continue
                menu = st["menu"]
                pick = menu[-1]  # end_turn so pc-2 acts right away
                _, ares = _api_call(server, "POST", "/api/action", {"kind": "menu", "index": pick["index"], "decision": st["decision"]})
                st = ares["state"]

            self.assertEqual(st["status"], "error")
            self.assertEqual(st["error"], "This run stopped: the AI model service is unavailable.")
            self.assertNotIn("401", st["error"])
            self.assertNotIn("upstream failure", st["error"])
            self.assertEqual(st["seat_activity"]["fallbacks"], [])
            self.assertEqual(broker.ended, [("run-gw-401", {"outcome": "aborted", "reason": "error"})])
        finally:
            if server is not None:
                server.session.shutdown()
                server.shutdown()
                server.server_close()
            mock.close()

    def test_gateway_provider_error_sets_fixed_state_error_before_first_notify(self) -> None:
        # #180 r3 MF2: in gateway mode, _run_body/_run_dungeon must set a fixed phrase on self.error
        # BEFORE the first _cv.notify_all() so /api/state and the HUD never flash raw exception text.
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        save_path = Path(tmp_dir.name) / "gw-err-save.json"
        trace_dir = Path(tmp_dir.name) / "traces"

        class _FakeBroker:
            def __init__(self) -> None:
                self.ended: list[tuple[str, dict[str, Any]]] = []

            def open_run(self, kind: str, seats: dict[str, str]) -> dict[str, Any]:
                return {
                    "run_id": "run-gw-err",
                    "run_bearer": "gw-bearer-test",
                    "base_url": "http://127.0.0.1:9/v1",
                }

            def end_run(self, run_id: str, body: dict[str, Any]) -> None:
                self.ended.append((run_id, dict(body)))

        cases = [
            (
                ProviderUnavailable("out_of_credits", "raw HTTP 402 upstream body detail"),
                "This run stopped: the AI budget for it ran out.",
                "cap_reached",
            ),
            (
                ProviderUnavailable("auth", "raw HTTP 401 unauthorized provider detail"),
                "This run stopped: the AI model service is unavailable.",
                "error",
            ),
            (
                MatchBudgetExceeded("raw local token cap detail"),
                "This run stopped: the AI budget for it ran out.",
                "error",
            ),
        ]

        for exc, expected_error, expected_reason in cases:
            with self.subTest(exc=type(exc).__name__, reason=getattr(exc, "reason", None)):
                broker = _FakeBroker()
                cfg = TabletopConfig(
                    scenario="goblin-ambush",
                    play_as="party",
                    enemy_agent="openai-compat:qwen2.5:7b",
                    gateway=True,
                    public_origin="https://play.example",
                    trace_dir=trace_dir,
                    save_path=save_path,
                )
                session = TabletopSession(cfg, rules=self.rules, broker=broker)
                seen_on_notify: list[tuple[str, str | None]] = []
                orig_notify = session._cv.notify_all

                def _spy_notify() -> None:
                    if session.status == "error":
                        seen_on_notify.append((session.status, session.error))
                    orig_notify()

                with (
                    patch.object(session._cv, "notify_all", side_effect=_spy_notify),
                    patch("srd2024.arena.web_server.run_interactive_session", side_effect=exc),
                ):
                    session._run()

                self.assertGreaterEqual(len(seen_on_notify), 1)
                for status, err_text in seen_on_notify:
                    self.assertEqual(status, "error")
                    self.assertEqual(err_text, expected_error)
                    self.assertNotIn("raw ", err_text or "")
                self.assertEqual(session.snapshot()["error"], expected_error)
                self.assertEqual(
                    broker.ended,
                    [("run-gw-err", {"outcome": "aborted", "reason": expected_reason})],
                )


if __name__ == "__main__":
    unittest.main()
