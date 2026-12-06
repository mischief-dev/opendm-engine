"""The published site tree is an allowlist, and the local check enforces it."""

from __future__ import annotations

import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.site_files import assemble, check, expand_allowlist

ROOT = Path(__file__).resolve().parent.parent


class CheckSiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "_site"
        assemble(ROOT, self.site)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_assembled_tree_passes_and_omits_private_files(self) -> None:
        self.assertEqual(check(ROOT, self.site), [])
        names = {p.relative_to(self.site).as_posix() for p in self.site.rglob("*") if p.is_file()}
        self.assertIn("index.html", names)
        self.assertIn("landing.css", names)
        self.assertIn("og-engine.png", names)
        self.assertIn("_redirects", names)
        self.assertIn("explorer/index.html", names)
        self.assertNotIn("web/index.html", names)
        root_html = (self.site / "index.html").read_text(encoding="utf-8")
        self.assertNotIn('http-equiv="refresh"', root_html)
        self.assertIn('href="/explorer/"', root_html)
        self.assertIn("<h1>The OpenDM Rules Engine</h1>", root_html)
        self.assertIn("2,029", root_html)
        self.assertIn("Content-Security-Policy", root_html)
        self.assertIn('application/ld+json', root_html)
        self.assertIn("dist/manifest.json", names)
        self.assertIn("dist/web/graph.json", names)
        self.assertIn("bin/srd", names)
        self.assertIn("skills/srd-2024/SKILL.md", names)
        self.assertNotIn("dist/srd2024.sqlite", names)
        self.assertFalse(any(name.startswith("src/") for name in names))
        self.assertFalse(any(name.startswith("tests/") for name in names))
        self.assertFalse(any(name.startswith(".git/") for name in names))
        self.assertFalse(any(name.endswith("mock-fonts.css") for name in names))
        # engine.opendm.dev (CoS 5958): the cards index, sitemap and robots.txt are published.
        self.assertIn("dist/cards/INDEX.md", names)
        self.assertIn("sitemap.xml", names)
        self.assertIn("robots.txt", names)
        self.assertFalse(any(name.startswith("dist/") and name.endswith((".xml", ".txt")) for name in names))
        self.assertFalse(any(name.startswith(("web/tabletop/", "explorer/tabletop/", "srd-web")) or name == "bin/srd-web" for name in names))
        self.assertFalse(any(name.endswith(".sqlite") for name in names))
        script = subprocess.run(
            ["bash", str(ROOT / "scripts" / "check_site.sh"), str(self.site)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(script.returncode, 0, script.stderr)

    def test_file_outside_the_allowlist_fails(self) -> None:
        extra = self.site / "src" / "secret.py"
        extra.parent.mkdir()
        extra.write_text("nope\n", encoding="utf-8")
        errors = check(ROOT, self.site)
        self.assertTrue(any("outside allowlist: src/secret.py" in item for item in errors))

    def test_env_and_pem_files_fail(self) -> None:
        env = self.site / ".env"
        env.write_text("TOKEN=x\n", encoding="utf-8")
        pem = self.site / "explorer" / "id_rsa.pem"
        pem.write_text("-----BEGIN-----\n", encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("sensitive file: .env", errors)
        self.assertIn("sensitive file: explorer/id_rsa.pem", errors)

    def test_over_5mb_fails(self) -> None:
        blob = self.site / "explorer" / "huge.js"
        blob.write_bytes(b"x" * (5 * 1024 * 1024 + 1))
        errors = check(ROOT, self.site)
        self.assertTrue(any(item.startswith("over 5 MB:") for item in errors))

    def test_manifest_dataset_mismatch_fails(self) -> None:
        path = self.site / "dist" / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["dataset_id"] = "not-the-dataset"
        manifest["counts"]["entities"] = 1
        path.write_text(json.dumps(manifest), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("dataset_id", errors)
        self.assertIn("counts.entities", errors)
        self.assertIn("does not match manifest", errors)

    def test_schema_version_mismatch_fails(self) -> None:
        path = self.site / "dist" / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["schema_version"] = "9"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("schema_version", errors)

    def test_edges_count_mismatch_fails(self) -> None:
        path = self.site / "dist" / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["counts"]["edges"] = 1
        path.write_text(json.dumps(manifest), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("counts.edges", errors)
        self.assertIn("graph edge count", errors)

    def test_graph_and_index_cross_check_fails(self) -> None:
        index_path = self.site / "dist" / "web" / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["entities"] = index["entities"][:2]
        index_path.write_text(json.dumps(index), encoding="utf-8")
        graph_path = self.site / "dist" / "web" / "graph.json"
        graph = json.loads(graph_path.read_text(encoding="utf-8"))
        graph["nodes"] = {"spells:fireball": graph["nodes"]["spells:fireball"]}
        graph["edges"] = graph["edges"][:4]
        graph_path.write_text(json.dumps(graph), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("index entity count", errors)
        self.assertIn("graph edge count", errors)
        self.assertIn("graph node count", errors)

    def test_missing_required_file_fails(self) -> None:
        (self.site / "explorer" / "app.js").unlink()
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("missing required file: explorer/app.js", errors)

    def test_site_symlink_fails(self) -> None:
        styles = self.site / "explorer" / "styles.css"
        styles.unlink()
        styles.symlink_to(self.site / "explorer" / "index.html")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("symlink: explorer/styles.css", errors)

    def test_allowlisted_source_symlink_fails(self) -> None:
        fake_repo = Path(self.tmp.name) / "fake_repo"
        fake_repo.mkdir()
        (fake_repo / "web" / "lib").mkdir(parents=True)
        (fake_repo / "web" / "index.html").write_text("x", encoding="utf-8")
        (fake_repo / "web" / "styles.css").write_text("x", encoding="utf-8")
        (fake_repo / "web" / "app.js").write_text("x", encoding="utf-8")
        (fake_repo / "_headers").write_text("/*\n", encoding="utf-8")
        (fake_repo / "404.html").write_text("x", encoding="utf-8")
        (fake_repo / "web" / "lib" / "boot.js").write_text("x", encoding="utf-8")
        link = fake_repo / "web" / "lib" / "zz-symlink-test.js"
        link.symlink_to(fake_repo / "web" / "lib" / "boot.js")
        with self.assertRaises(SystemExit) as caught:
            expand_allowlist(fake_repo)
        self.assertIn("symlink", str(caught.exception))

    def test_shell_script_is_executable(self) -> None:
        mode = (ROOT / "scripts" / "check_site.sh").stat().st_mode
        self.assertTrue(mode & stat.S_IXUSR)


class PublicHostTests(unittest.TestCase):
    """CoS 5958: engine.opendm.dev on Cloudflare Pages, with a sitemap and robots.txt for
    Cloudflare Search for Agents, all generated by the build; GitHub Pages is retired."""

    HOST = "https://engine.opendm.dev/"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "_site"
        assemble(ROOT, self.site)
        self.cards = sorted(p.relative_to(self.site).as_posix()
                            for p in (self.site / "dist" / "cards").glob("*/*.md"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_cards_index_links_every_card(self) -> None:
        import re

        index = (self.site / "dist" / "cards" / "INDEX.md").read_text(encoding="utf-8")
        linked = sorted("dist/cards/" + m for m in re.findall(r"\]\(([a-z0-9-]+/[^)]+\.md)\)", index))
        self.assertEqual(len(self.cards), 2029)
        self.assertEqual(linked, self.cards)
        self.assertIn("Creative Commons Attribution 4.0", index)

    def test_the_sitemap_lists_2056_html_urls_on_the_new_host(self) -> None:
        import xml.etree.ElementTree as ET

        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        locs = [el.text for el in ET.parse(self.site / "sitemap.xml").getroot().iter(f"{ns}loc")]
        self.assertEqual(len(locs), 2056)
        self.assertEqual(locs[:2], [self.HOST, self.HOST + "cards/"])
        self.assertTrue(all(u.startswith(self.HOST) for u in locs))
        self.assertFalse(any("/dist/" in u or u.endswith(".md") or u.rstrip("/") == self.HOST + "explorer" for u in locs))
        expected_cards = [self.HOST + "cards/" + c[len("dist/cards/"):-len(".md")] + "/" for c in self.cards]
        self.assertEqual(sorted(locs[27:]), sorted(expected_cards))

    def test_robots_allows_search_and_ai_training_and_names_the_sitemap(self) -> None:
        robots = (self.site / "robots.txt").read_text(encoding="utf-8")
        self.assertIn("Content-Signal: search=yes, ai-input=yes, ai-train=yes", robots)
        for bot in ("GPTBot", "ClaudeBot", "Google-Extended", "Applebot-Extended", "CCBot", "Cloudflare-AI-Search"):
            self.assertIn(f"User-agent: {bot}\nAllow: /", robots)
        self.assertIn(f"Sitemap: {self.HOST}sitemap.xml", robots)
        self.assertNotIn("Disallow: /", robots)

    def test_a_sitemap_missing_a_card_fails_the_check(self) -> None:
        path = self.site / "sitemap.xml"
        card_slug = self.cards[0][len("dist/cards/"):-len(".md")]
        card_url = f"{self.HOST}cards/{card_slug}/"
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if card_url not in ln]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        errors = check(ROOT, self.site)
        self.assertTrue(any("sitemap.xml is missing" in e and card_url in e for e in errors), errors)

    def test_the_committed_sitemap_robots_and_llms_match_the_build(self) -> None:
        from srd2024.compiler.build import SRD_ATTRIBUTION
        from srd2024.compiler.cards import render_llms_txt, render_robots, render_sitemap

        manifest = json.loads((ROOT / "dist" / "manifest.json").read_text(encoding="utf-8"))
        ids = [c[len("dist/cards/"):-len(".md")] for c in self.cards]
        types = [rt["type"] for rt in manifest["resource_types"]]
        self.assertEqual((ROOT / "dist" / "sitemap.xml").read_text(encoding="utf-8"), render_sitemap(ids, types))
        self.assertEqual((ROOT / "dist" / "robots.txt").read_text(encoding="utf-8"), render_robots())
        self.assertEqual(
            (ROOT / "dist" / "llms.txt").read_text(encoding="utf-8"),
            render_llms_txt(manifest["resource_types"], manifest["counts"]["entities"], SRD_ATTRIBUTION),
        )

    def test_worked_example_card_pages_match_spec_4(self) -> None:
        import re

        fireball = (self.site / "cards" / "spells" / "fireball" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>Fireball: SRD 5.2 Spell | OpenDM Rules Engine</title>", fireball)
        self.assertIn(
            'content="Fireball: Level 3 Evocation; Action; 150 feet; Instantaneous; Sorcerer, Wizard. Spell from the SRD 5.2, with cross-references and a Markdown version."',
            fireball,
        )
        self.assertIn('<link rel="canonical" href="https://engine.opendm.dev/cards/spells/fireball/">', fireball)
        self.assertIn('<link rel="alternate" type="text/markdown" href="https://engine.opendm.dev/dist/cards/spells/fireball.md">', fireball)

        goblin = (self.site / "cards" / "monsters" / "goblin-warrior" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>Goblin Warrior: SRD 5.2 Monster | OpenDM Rules Engine</title>", goblin)
        self.assertIn(
            'content="Goblin Warrior: CR 1/4 Small fey (chaotic neutral); AC 15, HP 10, XP 50. Monster stat block from the SRD 5.2, with cross-references and a Markdown version."',
            goblin,
        )

        wizard = (self.site / "cards" / "classes" / "wizard" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>Wizard: SRD 5.2 Class | OpenDM Rules Engine</title>", wizard)
        self.assertIsNotNone(re.search(r"<h1>Wizard</h1>", wizard))

    def test_no_workflow_can_publish_to_github_pages(self) -> None:
        workflows = ROOT / ".github" / "workflows"
        self.assertFalse((workflows / "pages.yml").exists())
        for wf in workflows.glob("*.y*ml"):
            text = wf.read_text(encoding="utf-8")
            for marker in ("deploy-pages", "upload-pages-artifact", "configure-pages", "pages: write"):
                self.assertNotIn(marker, text, f"{wf.name} can publish to GitHub Pages")

    def test_no_link_to_the_retired_github_pages_host(self) -> None:
        for rel in ("README.md", "pyproject.toml", "skills/srd-2024/SKILL.md", "web/index.html", "index.html"):
            path = ROOT / rel
            if path.is_file():
                self.assertNotIn("mischief-dev.github.io", path.read_text(encoding="utf-8"), rel)


class HeadersFileTests(unittest.TestCase):
    """CoS 5976: _headers ships at the site root with three security headers on /*."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "_site"
        assemble(ROOT, self.site)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_headers_ships_at_the_root_with_the_three_headers_on_every_path(self) -> None:
        self.assertEqual(check(ROOT, self.site), [])
        text = (self.site / "_headers").read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[0], "/*")
        self.assertIn("  X-Content-Type-Options: nosniff", text)
        self.assertIn("  Content-Security-Policy: frame-ancestors 'none'", text)
        self.assertIn("  Referrer-Policy: strict-origin-when-cross-origin", text)

    def test_a_changed_or_missing_header_fails_the_check(self) -> None:
        path = self.site / "_headers"
        path.write_text(path.read_text(encoding="utf-8").replace("nosniff", "sniff"), encoding="utf-8")
        self.assertTrue(any("_headers must set" in e for e in check(ROOT, self.site)))
        path.unlink()
        self.assertIn("missing _headers", check(ROOT, self.site))

    def test_the_published_count_is_the_expected_tree(self) -> None:
        names = {p.relative_to(self.site).as_posix() for p in self.site.rglob("*") if p.is_file()}
        self.assertEqual(len(names), 4153)  # 2,096 (SEO item 3 incl. 404.html) + llms.txt + cards/cards.css + 2,055 static HTML pages (1 hub + 25 types + 2,029 cards)
        self.assertIn("404.html", names)

    def test_redirects_and_landing_checks_catch_regressions(self) -> None:
        redirects = self.site / "_redirects"
        redirects.write_text("/web /other 302\n", encoding="utf-8")
        self.assertTrue(any("_redirects must match" in e for e in check(ROOT, self.site)))

        landing = self.site / "index.html"
        landing.write_text(landing.read_text(encoding="utf-8").replace("2,029", "{N}"), encoding="utf-8")
        self.assertTrue(any("unrendered placeholder" in e for e in check(ROOT, self.site)))

    def test_headers_includes_noindex_rules_for_duplicates(self) -> None:
        text = (self.site / "_headers").read_text(encoding="utf-8")
        for block in (
            "https://:project.pages.dev/*",
            "/dist/cards/*",
            "Content-Type: text/markdown; charset=utf-8",
            "/dist/web/*",
            "/dist/replays/*",
            "/bin/*",
            "X-Robots-Tag: noindex",
        ):
            self.assertIn(block, text)
