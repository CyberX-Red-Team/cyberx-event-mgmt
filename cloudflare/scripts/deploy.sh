#!/usr/bin/env bash
# Deploy Cloudflare Workers for one environment, always stamping GIT_COMMIT so
# the portal's /health reports which commit is live (a manual `wrangler deploy`
# without --var GIT_COMMIT reports "unknown").
#
#   scripts/deploy.sh <staging|production> <worker...|all> [-- <extra wrangler args>]
#   npm run deploy:staging -- portal
#   npm run deploy:staging -- edge -- --var MAINTENANCE_MODE:true
#
# "all" deploys the portal first: the cron, queue-consumer and edge Workers bind
# to it. Refuses uncommitted changes to tracked files (the commit would not match
# what was deployed); ALLOW_DIRTY=1 overrides on staging only.
set -euo pipefail

usage() { sed -n '2,12p' "$0" >&2; exit 2; }
[ $# -ge 2 ] || usage
env_name="$1"; shift
case "$env_name" in staging|production) ;; *) echo "error: environment must be staging or production" >&2; usage ;; esac

workers=()
while [ $# -gt 0 ] && [ "$1" != "--" ]; do workers+=("$1"); shift; done
[ "${1:-}" = "--" ] && shift
extra=("$@")
[ ${#workers[@]} -gt 0 ] || usage
[ "${workers[*]}" = "all" ] && workers=(portal queue-consumer webhooks cron edge)
for w in "${workers[@]}"; do
  case "$w" in portal|queue-consumer|webhooks|cron|edge) ;; *) echo "error: unknown worker '$w'" >&2; exit 2 ;; esac
done

here="$(cd "$(dirname "$0")/.." && pwd)"
if ! git -C "$here" diff --quiet HEAD -- 2>/dev/null; then
  if [ "$env_name" = "production" ] || [ "${ALLOW_DIRTY:-}" != "1" ]; then
    hint=""; [ "$env_name" = "staging" ] && hint=" (or ALLOW_DIRTY=1)"
    echo "error: uncommitted changes to tracked files; commit them first$hint" >&2
    exit 1
  fi
  echo "warning: deploying with uncommitted changes; /health will report the last commit" >&2
fi
commit="$(git -C "$here" rev-parse HEAD)"

for w in "${workers[@]}"; do
  echo "== deploy $w ($env_name, commit ${commit:0:7})"
  (cd "$here/workers/$w" && npx wrangler deploy --env "$env_name" --var "GIT_COMMIT:$commit" ${extra[@]+"${extra[@]}"})
done
