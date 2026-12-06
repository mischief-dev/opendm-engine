"""Tests for MCP directory metadata files (glama.json, lhm.plugin.json, Dockerfile)."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from srd2024.runtime.mcp import ALL_TOOL_DEFINITIONS

ROOT = Path(__file__).resolve().parent.parent


class McpDirectoryFilesTests(unittest.TestCase):
    def test_glama_json_maintainers_and_schema(self) -> None:
        path = ROOT / "glama.json"
        self.assertTrue(path.is_file(), "glama.json missing")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("$schema"), "https://glama.ai/mcp/schemas/server.json")
        self.assertEqual(data.get("maintainers"), ["pshouse", "chief-mouse"])

    def test_lhm_plugin_json_matches_engine_tools_and_copy_rules(self) -> None:
        path = ROOT / "lhm.plugin.json"
        self.assertTrue(path.is_file(), "lhm.plugin.json missing")
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(data.get("identifier"), "mischief-dev-opendm-engine")
        self.assertNotIn("cloudEndpoint", data)
        tool_names = [t["name"] for t in data.get("tools", [])]
        expected_names = [t["name"] for t in ALL_TOOL_DEFINITIONS]
        self.assertEqual(tool_names, expected_names)
        for bad_tag in ("dnd", "dungeons-and-dragons", "5e"):
            self.assertNotIn(bad_tag, data.get("tags", []))
        self.assertIn("System Reference Document 5.2", data.get("description", ""))
        self.assertIn("Creative Commons Attribution 4.0", data.get("description", ""))
        self.assertNotRegex(raw, r"\b5e\s+2024\b|\bhonest(?:ly)?\b")

    def test_dockerfile_security_and_stdio_contract(self) -> None:
        path = ROOT / "Dockerfile"
        self.assertTrue(path.is_file(), "Dockerfile missing")
        text = path.read_text(encoding="utf-8")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        from_lines = [ln for ln in lines if ln.upper().startswith("FROM ")]
        self.assertEqual(len(from_lines), 1)
        self.assertRegex(from_lines[0], r"@sha256:[0-9a-f]{64}$", "FROM must pin image by sha256 digest")
        self.assertFalse(any(ln.upper().startswith("EXPOSE ") for ln in lines), "Dockerfile must not EXPOSE ports")
        self.assertTrue(any(ln.upper().startswith("USER ") and not ln.endswith(" root") for ln in lines), "Dockerfile must run as non-root USER")
        self.assertIn("./bin/srd-engine-mcp", text)
        self.assertIn("dist/srd2024.sqlite", text)
        self.assertIn("dist/rules.json", text)
        self.assertNotIn("COPY . ", text, "Dockerfile must use explicit COPY allowlist, not COPY .")
        self.assertNotIn("srd-with-gemini-key", "\n".join(lines))

    def test_no_server_json_shipped(self) -> None:
        self.assertFalse((ROOT / "server.json").exists())
