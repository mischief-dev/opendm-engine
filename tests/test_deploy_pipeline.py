"""CTO CI deploy pipeline spec 2.2 (CoS 5979): the engine site deploys from CI with no AI on the
normal path. These pin the build checks, the smoke test, the redactor and the workflow's shape."""

from __future__ import annotations

import http.server
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "deploy"))

import pages_smoke  # noqa: E402
import redact  # noqa: E402
import site_artifact_check as sac  # noqa: E402
from site_files import assemble  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "deploy-pages.yml"


class _Site:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "_site"
        assemble(ROOT, self.site)

    def close(self) -> None:
        self.tmp.cleanup()


class ArtifactCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.s = _Site()
        self.site = self.s.site

    def tearDown(self) -> None:
        self.s.close()

    def test_the_pinned_count_is_the_assembled_count(self) -> None:
        self.assertEqual(sac.pinned_count(), 2096)
        self.assertEqual(sac.problems(self.site), [])

    def test_an_extra_file_or_a_missing_one_fails(self) -> None:
        (self.site / "notes.txt").write_text("x\n", encoding="utf-8")
        self.assertIn("not on the allowlist: notes.txt", sac.problems(self.site))
        (self.site / "notes.txt").unlink()
        (self.site / "robots.txt").unlink()
        self.assertIn("allowlisted but missing: robots.txt", sac.problems(self.site))

    def test_an_internal_hostname_fails_without_printing_it(self) -> None:
        card = self.site / "dist" / "cards" / "conditions" / "blinded.md"
        card.write_text(card.read_text(encoding="utf-8") + "\nsee box.tail1234.ts.net\n", encoding="utf-8")
        errs = sac.problems(self.site)
        self.assertIn("internal detail in: dist/cards/conditions/blinded.md", errs)
        self.assertFalse(any("ts.net" in e for e in errs))

    def test_an_email_address_fails(self) -> None:
        card = self.site / "dist" / "cards" / "conditions" / "blinded.md"
        card.write_text(card.read_text(encoding="utf-8") + "\nmail someone@mischief.dev\n", encoding="utf-8")
        self.assertIn("e-mail address in: dist/cards/conditions/blinded.md", sac.problems(self.site))

    def test_the_manifest_catches_a_changed_artifact(self) -> None:
        run = [sys.executable, str(ROOT / "scripts" / "deploy" / "site_artifact_check.py"), str(self.site)]
        self.assertEqual(subprocess.run([*run, "--write-manifest"], capture_output=True).returncode, 0)
        self.assertEqual(subprocess.run([*run, "--verify-manifest"], capture_output=True).returncode, 0)
        idx = self.site / "dist" / "cards" / "INDEX.md"
        idx.write_text(idx.read_text(encoding="utf-8") + " ", encoding="utf-8")
        out = subprocess.run([*run, "--verify-manifest"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 1)
        self.assertIn("does not match site.sha256", out.stderr)


class _Handler(http.server.SimpleHTTPRequestHandler):
    headers_on = True

    def log_message(self, *a) -> None:
        pass

    def end_headers(self) -> None:
        if self.headers_on:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        super().end_headers()


class SmokeTests(unittest.TestCase):
    """The smoke test against a local server that serves the built tree like the host does."""

    def setUp(self) -> None:
        self.s = _Site()
        site = self.s.site
        handler = type("H", (_Handler,), {})
        self.handler = handler
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), lambda *a, **k: handler(*a, directory=str(site), **k))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.s.close()

    def test_the_deployed_build_passes(self) -> None:
        self.assertEqual(pages_smoke.problems(self.base, self.s.site, retries=0), [])

    def test_missing_headers_fail(self) -> None:
        self.handler.headers_on = False
        errs = pages_smoke.problems(self.base, self.s.site, retries=0)
        self.assertTrue(any("nosniff" in e for e in errs) and any("Referrer-Policy" in e for e in errs))

    def test_a_different_card_or_a_published_secret_path_fails(self) -> None:
        card = self.s.site / pages_smoke.CARD
        other = Path(self.s.tmp.name) / "deployed-card.md"
        shutil.copy(card, other)
        card.write_text("changed\n", encoding="utf-8")
        built = Path(self.s.tmp.name) / "built"
        (built / pages_smoke.CARD).parent.mkdir(parents=True)
        shutil.copy(other, built / pages_smoke.CARD)
        shutil.copy(self.s.site / "sitemap.xml", built / "sitemap.xml")
        (self.s.site / "tests").mkdir()
        (self.s.site / "tests" / "index.html").write_text("leak\n", encoding="utf-8")
        errs = pages_smoke.problems(self.base, built, retries=0)
        self.assertTrue(any(pages_smoke.CARD in e for e in errs), errs)
        self.assertIn("/tests/: 200, want 404", errs)

    def flaky(self, path: str, times: int) -> list[int]:
        """Answer 522 on PATH for its first TIMES requests, like an edge still propagating."""
        seen = [0]
        orig = self.handler.do_GET

        def do_get(h) -> None:
            if h.path == path and seen[0] < times:
                seen[0] += 1
                h.send_response(522)
                h.end_headers()
                return
            orig(h)

        self.handler.do_GET = do_get
        return seen

    def test_a_passing_5xx_on_a_path_is_checked_again_and_passes(self) -> None:
        """CoS 6118: run 47682690786 failed a good first deploy on one 522 for the cards index."""
        seen = self.flaky("/dist/cards/INDEX.md", 1)
        self.assertEqual(pages_smoke.problems(self.base, self.s.site, retries=0), ["/dist/cards/INDEX.md: 522, want 200"])
        seen[0] = 0
        self.assertEqual(pages_smoke.checked(self.base, self.s.site, retries=0, wait=0, rounds=3), [])
        self.assertEqual(seen[0], 1)

    def test_a_lasting_5xx_still_fails_and_rounds_are_bounded(self) -> None:
        seen = self.flaky("/dist/cards/INDEX.md", 99)
        errs = pages_smoke.checked(self.base, self.s.site, retries=0, wait=0, rounds=50)
        self.assertEqual(errs, ["/dist/cards/INDEX.md: 522, want 200"])
        self.assertEqual(seen[0], 5, "never more than 5 rounds")

    def test_a_real_failure_is_not_retried(self) -> None:
        (self.s.site / "tests").mkdir()
        (self.s.site / "tests" / "index.html").write_text("leak\n", encoding="utf-8")
        seen = self.flaky("/dist/cards/INDEX.md", 99)
        errs = pages_smoke.checked(self.base, self.s.site, retries=0, wait=0, rounds=3)
        self.assertIn("/tests/: 200, want 404", errs)
        self.assertEqual(seen[0], 1, "a published path fails at once, with no second round")
        self.assertFalse(pages_smoke.only_edge_errors(["/x: 200, or it differs from the deployed build"]))
        self.assertTrue(pages_smoke.only_edge_errors(["/x: 503, want 200", "/y: 522, or it differs from the deployed build"]))

    def test_the_deploy_smoke_uses_bounded_rounds(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "deploy-pages.yml").read_text(encoding="utf-8")
        for host in ("$SITE_URL", "$PAGES_DEV_URL"):
            self.assertIn(f'pages_smoke.py "{host}" _build/_site --retries 6 --wait 10 --rounds 3', wf)

    def test_an_unreachable_host_fails_after_its_retries(self) -> None:
        errs = pages_smoke.problems("http://127.0.0.1:9", self.s.site, retries=1, wait=0)
        self.assertEqual(len(errs), 1)
        self.assertIn("after 1 retries", errs[0])


class PageWebhookTests(unittest.TestCase):
    """CTO spec 6a: X-Hub-Signature-256 over the exact raw body; fail closed on non-2xx or no config."""

    SCRIPT = ROOT / "scripts" / "deploy" / "page_webhook.sh"

    def serve(self, status: int):
        got: list[tuple[dict[str, str], bytes]] = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                got.append(({k.lower(): v for k, v in self.headers.items()}, raw))
                self.send_response(status)
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/hook", got

    def run_page(self, url: str, key: str, step: str = "pages-smoke") -> subprocess.CompletedProcess:
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PAGING_WEBHOOK_URL": url, "PAGING_WEBHOOK_HMAC": key}
        return subprocess.run(["bash", str(self.SCRIPT), "engine-pages",
                               "https://github.com/mischief-dev/opendm-engine/actions/runs/1", step,
                               "mischief-dev/opendm-engine", "a" * 40], env=env, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which("jq") and shutil.which("curl"), "needs jq and curl")
    def test_the_body_and_signature(self) -> None:
        import hashlib
        import hmac
        import json

        url, got = self.serve(204)
        out = self.run_page(url, "k3y", step='x"}, "evil": 1')  # a hostile value stays a string
        self.assertEqual(out.returncode, 0, out.stderr)
        headers, raw = got[0]
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["x-hub-signature-256"], "sha256=" + hmac.new(b"k3y", raw, hashlib.sha256).hexdigest())
        self.assertEqual(json.loads(raw), {"target": "engine-pages",
                                           "run_url": "https://github.com/mischief-dev/opendm-engine/actions/runs/1",
                                           "failed_step": 'x"}, "evil": 1', "repo": "mischief-dev/opendm-engine",
                                           "sha": "a" * 40})
        self.assertNotIn("k3y", out.stdout + out.stderr)
        self.assertNotIn(url, out.stdout + out.stderr)

    @unittest.skipUnless(shutil.which("jq") and shutil.which("curl"), "needs jq and curl")
    def test_fails_closed(self) -> None:
        for status in (500, 404, 302):
            url, _ = self.serve(status)
            self.assertEqual(self.run_page(url, "k").returncode, 1, status)
        url, got = self.serve(200)
        self.assertEqual(self.run_page("", "k").returncode, 1)
        self.assertEqual(self.run_page(url, "").returncode, 1)
        self.assertEqual(got, [], "nothing is sent without both secrets")
        self.assertEqual(self.run_page("http://127.0.0.1:9/hook", "k").returncode, 1)

    def test_signs_the_file_it_sends(self) -> None:
        text = self.SCRIPT.read_text(encoding="utf-8")
        self.assertIn("jq -cnj", text)
        for key in ("target", "run_url", "failed_step", "repo", "sha"):
            self.assertIn(f"--arg {key} ", text)
        self.assertLess(text.index('> "$dir/body.json"'), text.index('open(sys.argv[1], "rb")'))
        self.assertIn('--data-binary "@$dir/body.json"', text)
        self.assertIn('-H "Content-Type: application/json"', text)
        self.assertIn('-H "X-Hub-Signature-256: sha256=$sig"', text)
        self.assertNotIn("PAGING_WEBHOOK_HMAC\" ", text)  # the key never goes in argv


class RedactTests(unittest.TestCase):
    def test_tokens_emails_and_internal_hosts_are_hidden(self) -> None:
        line = ("Authorization: Bearer abc123 token=zzz " + "a" * 48
                + " ops@mischief.dev box.tail1234.ts.net https://engine.opendm.dev/\n")
        out = redact.redact(line)
        for leak in ("abc123", "zzz", "a" * 48, "ops@mischief.dev", "ts.net"):
            self.assertNotIn(leak, out)
        self.assertIn("https://engine.opendm.dev/", out)


class WorkflowShapeTests(unittest.TestCase):
    """D2-D8 of the spec, read from the workflow text (no YAML library in the stdlib)."""

    text = WORKFLOW.read_text(encoding="utf-8")

    def jobs(self) -> dict[str, str]:
        body = self.text.split("\njobs:\n", 1)[1]
        parts = re.split(r"\n  ([a-z][a-z0-9-]*):\n", "\n" + body)
        return dict(zip(parts[1::2], parts[2::2]))

    def test_trigger_is_ci_green_on_main_and_never_a_pull_request(self) -> None:
        on = self.text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("workflow_run:", on)
        self.assertIn("workflows: [ci]", on)
        self.assertIn("branches: [main]", on)
        self.assertNotIn("pull_request", self.text)
        gate = self.jobs()["gate"]
        for cond in ("workflow_run.event == 'push'", "head_branch == 'main'", "conclusion == 'success'",
                     "head_repository.full_name == github.repository"):
            self.assertIn(cond, gate)

    def test_permissions_concurrency_runner_and_timeouts(self) -> None:
        self.assertIn("\npermissions:\n  contents: read\n\nconcurrency:\n  group: deploy-engine-pages\n"
                      "  cancel-in-progress: false\n", self.text)
        jobs = self.jobs()
        self.assertEqual(set(jobs), {"page-test", "gate", "build-site", "deploy", "page", "recovered"})
        for name, body in jobs.items():
            self.assertIn("runs-on: ubuntu-24.04", body, name)
            self.assertIn("timeout-minutes:", body, name)

    def test_actions_are_pinned_and_checkouts_drop_credentials(self) -> None:
        uses = re.findall(r"uses: ([^@\s]+)@(\S+)", self.text)
        self.assertTrue(uses)
        for action, ref in uses:
            self.assertRegex(ref, r"^[0-9a-f]{40}$", action)
        self.assertEqual(self.text.count("actions/checkout@"), self.text.count("persist-credentials: false"))

    def test_secrets_live_only_in_the_deploy_job_behind_its_environment(self) -> None:
        jobs = self.jobs()
        for name, body in jobs.items():
            if name == "page":
                self.assertEqual(set(re.findall(r"secrets\.(\w+)", body)), {"PAGING_WEBHOOK_URL", "PAGING_WEBHOOK_HMAC"})
            elif name != "deploy":
                self.assertNotIn("secrets.", body, name)
        self.assertIn("environment:\n      name: engine-pages", jobs["deploy"])
        self.assertIn("secrets.CF_API_TOKEN_ENGINE_PAGES", jobs["deploy"])
        self.assertNotIn("set -x", self.text)
        self.assertIn("redact.py", jobs["deploy"])

    def test_failure_rolls_back_then_pages_and_success_closes_the_issue(self) -> None:
        jobs = self.jobs()
        self.assertIn("/rollback", jobs["deploy"])
        self.assertIn("needs: [page-test, gate, build-site, deploy]", jobs["page"])
        self.assertIn("if: failure() || cancelled()", jobs["page"])
        self.assertIn("issues: write", jobs["page"])
        self.assertIn("deploy-failure: engine-pages", jobs["page"])
        page = jobs["page"]  # CTO spec 6a: the issue first (the record), then the signed webhook POST
        self.assertIn("environment: engine-pages", page)
        self.assertIn("PAGING_WEBHOOK_URL: ${{ secrets.PAGING_WEBHOOK_URL }}", page)
        self.assertIn("PAGING_WEBHOOK_HMAC: ${{ secrets.PAGING_WEBHOOK_HMAC }}", page)
        self.assertIn('::add-mask::$PAGING_WEBHOOK_URL', page)
        self.assertIn('::add-mask::$PAGING_WEBHOOK_HMAC', page)
        self.assertNotIn("CF_API_TOKEN", page)
        self.assertLess(page.index("gh issue create"), page.index("page_webhook.sh"))
        self.assertIn("if: always()", page[page.index("Page Infra Ops"):])
        self.assertNotIn("PAGING", jobs["recovered"])
        self.assertNotIn("echo \"$PAGING", self.text)
        self.assertIn("if: success()", jobs["recovered"])
        self.assertIn("gh issue close", jobs["recovered"])

    def test_a_forced_page_test_deploys_nothing_and_pages(self) -> None:
        """CTO spec 6a acceptance test (CoS 6028): a dispatch on main with page_test fails on purpose."""
        on = self.text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertIn("workflow_dispatch:", on)
        self.assertIn("page_test:", on)
        self.assertIn("default: false", on)
        jobs = self.jobs()
        test = jobs["page-test"]
        for cond in ("github.event_name == 'workflow_dispatch'", "github.ref == 'refs/heads/main'", "inputs.page_test"):
            self.assertIn(cond, test)
        self.assertIn("permissions: {}", test)
        self.assertIn("exit 1", test)
        self.assertNotIn("secrets.", test)
        self.assertNotIn("environment", test)
        # a dispatch never reaches the deploy: gate (and so build-site and deploy) is workflow_run only
        self.assertIn("github.event_name == 'workflow_run' &&", jobs["gate"])
        self.assertIn("needs: gate", jobs["build-site"])
        self.assertIn("needs: build-site", jobs["deploy"])
        self.assertIn("needs: deploy", jobs["recovered"])
        self.assertIn('if [ "$PAGE_TEST" = failure ]; then step=page-test', jobs["page"])

    def test_the_failed_step_reaches_the_page(self) -> None:
        deploy = self.jobs()["deploy"]
        self.assertIn("failed_step: ${{ steps.failed.outputs.name }}", deploy)
        for name in ("verify", "prev", "deploy", "pages-smoke"):
            self.assertIn(f'echo "FAILED_STEP={name}" >> "$GITHUB_ENV"', deploy)
        self.assertNotIn("failed_step=", deploy)
        last = deploy[deploy.index("- id: failed"):]
        self.assertIn("if: always()", last)
        self.assertIn('echo "name=${FAILED_STEP:-verify}" >> "$GITHUB_OUTPUT"', last)
        self.assertNotIn("- id:", last[5:])  # it is the job's last step

    def test_wrangler_deploys_the_checked_build_with_the_spec_flags(self) -> None:
        deploy = self.jobs()["deploy"]
        self.assertIn("wrangler@4.171.0 pages deploy _build/_site --project-name \"$PAGES_PROJECT\" --branch main", deploy)
        self.assertIn("--commit-dirty=false", deploy)
        self.assertLess(deploy.index("--verify-manifest"), deploy.index("pages deploy"))
        self.assertIn("pages_smoke.py \"$SITE_URL\"", deploy)
        self.assertIn("pages_smoke.py \"$PAGES_DEV_URL\"", deploy)


if __name__ == "__main__":
    unittest.main()
