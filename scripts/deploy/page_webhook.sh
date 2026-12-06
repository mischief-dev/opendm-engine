#!/usr/bin/env bash
# Page Infra Ops: one signed POST to the paging webhook (CTO spec section 6a, CoS 6018/6020).
#   PAGING_WEBHOOK_URL=... PAGING_WEBHOOK_HMAC=... page_webhook.sh TARGET RUN_URL FAILED_STEP REPO SHA
# The body is built by jq from these arguments only, written to a file, the file is signed
# (X-Hub-Signature-256: sha256=<hex HMAC-SHA256 of its exact bytes>), and the same file is sent
# with --data-binary. Fails closed: no config, a network error or any non-2xx exits 1. Never
# prints the URL, the key or the body.
set +x -euo pipefail
[ $# -eq 5 ] || { echo "usage: page_webhook.sh TARGET RUN_URL FAILED_STEP REPO SHA" >&2; exit 2; }
if [ -z "${PAGING_WEBHOOK_URL:-}" ] || [ -z "${PAGING_WEBHOOK_HMAC:-}" ]; then
  echo "paging webhook not configured: failing closed" >&2
  exit 1
fi
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
jq -cnj --arg target "$1" --arg run_url "$2" --arg failed_step "$3" --arg repo "$4" --arg sha "$5" \
  '{target: $target, run_url: $run_url, failed_step: $failed_step, repo: $repo, sha: $sha}' > "$dir/body.json"
sig=$(python3 -c 'import hashlib, hmac, os, sys
print(hmac.new(os.environ["PAGING_WEBHOOK_HMAC"].encode(), open(sys.argv[1], "rb").read(), hashlib.sha256).hexdigest())' "$dir/body.json")
code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 -X POST \
  -H "Content-Type: application/json" -H "X-Hub-Signature-256: sha256=$sig" \
  --data-binary "@$dir/body.json" "$PAGING_WEBHOOK_URL" 2>/dev/null) || code=000
case "$code" in
  2??) echo "paged ($code)" ;;
  *) echo "paging webhook answered $code: failing closed" >&2; exit 1 ;;
esac
