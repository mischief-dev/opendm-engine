# Public site security

The public host is **Cloudflare Pages at https://engine.opendm.dev/**. GitHub Pages is **retired**: Patrick deleted the repository's Pages site and cleared the homepage field on 2026-12-06, and `.github/workflows/pages.yml` was removed in the same change as this page, so nothing in this repository can publish to GitHub Pages again. Re-enabling GitHub Pages would be a new decision, not a rollback.

The Cloudflare Pages project, its deploys and its settings belong to Infra Ops. This repository supplies the tree to publish and the check it must pass.

## Threat model

The site is static. There is no application server, no account system, and no browser call to a third party.

- **Untrusted data is our own generated bundles.** `dist/` is produced by this repository's compiler. The browser still treats card Markdown and JSON fields as data that must not become HTML. The page renders Markdown with `html: false` and puts search hits in `textContent`. A bad card must not run a script.
- **Accidental publication.** The published tree is an allowlist (`scripts/site_files.py`), not a copy of the repository. The SQLite database, `src/`, tests, `web/tabletop/`, `bin/srd-web`, `.git`, design mocks, and `mock-fonts.css` are not on that list. `scripts/check_site.sh` refuses the tree if it contains anything else, a file over 5 MB, a `.env` / key / pem-like file, a manifest whose `dataset_id` or counts do not match the published index and graph, or a sitemap that does not list exactly the published cards.
- **Crawlers.** `robots.txt` allows search, AI input, and AI training crawlers (`Content-Signal: search=yes, ai-input=yes, ai-train=yes`, including `GPTBot`, `ClaudeBot`, `Google-Extended`, and `Cloudflare-AI-Search`) and points at `sitemap.xml`. `sitemap.xml` lists all 2,056 static HTML URLs (`/`, `/cards/`, 25 `/cards/<type>/`, and 2,029 `/cards/<type>/<slug>/`). `llms.txt` and `dist/cards/INDEX.md` route agents to the Markdown cards.
- **Response headers.** `_headers` (Cloudflare Pages format, on the allowlist, published at the root) sets `X-Content-Type-Options: nosniff`, `Content-Security-Policy: frame-ancestors 'none'` and `Referrer-Policy: strict-origin-when-cross-origin` on every path (`/*`), plus `X-Robots-Tag: noindex` on `https://:project.pages.dev/*`, `/dist/cards/*` (with `Content-Type: text/markdown; charset=utf-8`), `/dist/web/*`, `/dist/replays/*`, and `/bin/*`. The header CSP only forbids framing; the pages keep their own `<meta>` CSP, and a browser enforces both. `check_site.sh` refuses a tree whose `_headers` sets anything else.
- **Trademark and attribution.** The published footer and `dist/cards/INDEX.md` keep the official SRD 5.2 CC-BY-4.0 attribution and the "Independent project, not an official product" line. The site does not add a Wizards of the Coast disclaimer beyond that attribution.

## Building the tree to publish

```bash
./bin/srd-build                               # dist/, including sitemap.xml and robots.txt
python3 scripts/site_files.py assemble _site  # the allowlist only
scripts/check_site.sh _site                   # must exit 0 before any deploy
```

## Check that it is on, then that it is off

The site root is `index.html` (the static landing page), and the interactive explorer lives at `/explorer/` (`/web/` redirects to `/explorer/` with 301 via `_redirects`). While the site is published, each final status below is **200**. If Infra Ops takes the Cloudflare Pages project down, each is **404** (or the project's error page).

```bash
base=https://engine.opendm.dev
for path in / /explorer/ /web/ /dist/manifest.json /dist/cards/INDEX.md /sitemap.xml /robots.txt; do
  code=$(curl -sL -o /dev/null -w '%{http_code}' "$base$path")
  echo "$code $path"
done
```

The retired GitHub Pages URL, `https://mischief-dev.github.io/opendm-engine/`, should stay 404.

## Deploys (CI, no AI on the normal path)

`.github/workflows/deploy-pages.yml` (CTO CI deploy pipeline spec, section 2.2) deploys `main` to the Cloudflare Pages project `opendm-engine`. It never publishes to GitHub Pages.

1. **Trigger.** `workflow_run` of `ci`, only for a `push` to `main` that concluded `success`. Never on a pull request. Concurrency group `deploy-engine-pages`, never cancelled mid-run.
2. **`gate`** (no secrets, `checks: read`). The `test` and `gitleaks` check runs are `success` on that exact SHA, and the SHA is on `main`.
3. **`build-site`** (no secrets). Checks out the SHA, then runs `site_files.py assemble` and `check`. Then `scripts/deploy/site_artifact_check.py` confirms the tree is exactly the allowlist, with no symlinks, the file count equals `scripts/site_expected_count.txt`, and no internal hostname or e-mail address is published (hits print the file name only). It writes a `sha256sum` manifest and uploads a 1-day artifact.
4. **`deploy`** (environment `engine-pages`, secret `CF_API_TOKEN_ENGINE_PAGES`, variable `CF_ACCOUNT_ID`).
   - Re-verifies the artifact against the manifest and the same checks.
   - Records the live deployment id, then runs `wrangler pages deploy` with output passed through `scripts/deploy/redact.py`, and confirms the live deployment changed.
   - Smoke-tests `https://engine.opendm.dev` and `https://opendm-engine.pages.dev` with `scripts/deploy/pages_smoke.py`: the pages answer 200, one card and the sitemap are byte-identical to the build, the three headers are present, and the excluded paths answer 404 (the site ships a static `404.html`, so Pages never answers them with `index.html`).
   - If the deploy or the smoke test fails, it rolls back to the recorded deployment. On the first deploy there is none to roll back to, and Infra Ops uses the kill switch.
5. **`page`** (on any failure or cancel; `environment: engine-pages` for the two paging secrets only, `issues: write`). First it opens, or comments on, the single issue `deploy-failure: engine-pages` (label `deploy-failure`) with the SHA, the run link, the failed step and the rollback result; that issue is the record. Then `scripts/deploy/page_webhook.sh` pages Infra Ops with one POST to `PAGING_WEBHOOK_URL`: a jq-built body `{target, run_url, failed_step, repo, sha}` written to a file, `X-Hub-Signature-256: sha256=` the hex HMAC-SHA256 of that file keyed with `PAGING_WEBHOOK_HMAC`, sent with `--data-binary`. Both secrets are masked and never printed; a missing secret or a non-2xx answer fails the job. **`recovered`**: the next green deploy closes that issue (no page). A successful deploy is otherwise silent.

**Paging acceptance test** (spec 6a): once the paging secrets are in, run *deploy-engine-site* by hand on `main` with `page_test` ticked (`gh workflow run deploy-engine-site --ref main -f page_test=true`). The `page-test` job fails on purpose with no permissions and no secrets; gate, build and deploy never run on a dispatch, so nothing is deployed. `page` then records it on the `deploy-failure: engine-pages` issue with failed step `page-test` and sends one signed webhook POST. Infra Ops confirms the page arrived, then closes the issue.

The `engine-pages` environment exists (deployment branch `main` only, no reviewers, variable `CF_ACCOUNT_ID`; created 2026-12-06, CoS 6018). Patrick and Infra Ops add its secrets: the token `CF_API_TOKEN_ENGINE_PAGES` (Pages: Edit on the one account, 90-day expiry or less) and `PAGING_WEBHOOK_URL` / `PAGING_WEBHOOK_HMAC` (the same values in every deploy environment, from the one Infra Ops routine). No secret value is in this repository. Growing the published tree means bumping `scripts/site_expected_count.txt` in the same PR.

## Kill switch and rollback

Both are Cloudflare Pages operations on the project serving engine.opendm.dev, done by Infra Ops: take the deployment down, or roll back to an earlier deployment. Afterwards, run the check above.
