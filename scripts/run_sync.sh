#!/usr/bin/env bash
set -Eeuo pipefail

exec >> "${TMPDIR:-/tmp}/jjasnek-ghpages-sync.log" 2>&1
exec 9> "${TMPDIR:-/tmp}/jjasnek-ghpages-sync.lock"
flock -n -E 75 9
trap 'result=$?; printf "Sync exited %s at %s\n" "$result" "$(date -u +%FT%TZ)"' EXIT
printf 'Sync started at %s\n' "$(date -u +%FT%TZ)"
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

[[ "$(git branch --show-current)" == main ]] || { printf 'Expected main branch\n'; exit 1; }
case "$(git remote get-url origin)" in
  https://github.com/jjasnek-ops/jjasnek-ops.github.io|https://github.com/jjasnek-ops/jjasnek-ops.github.io.git) ;;
  *) printf 'Unexpected origin\n'; exit 1 ;;
esac
git diff --cached --quiet || { printf 'Refusing to include pre-staged changes\n'; exit 1; }

export GAME_CATALOG_SOURCE="${GAME_CATALOG_SOURCE:-$(git config --local --get catalog.games)}"
export RETENTION_REPORTS_DIR="${RETENTION_REPORTS_DIR:-$(git config --local --get catalog.reports)}"
export SITE_REGISTRY_SOURCE="${SITE_REGISTRY_SOURCE:-$(git config --local --get catalog.sites)}"
python3 -m unittest discover -s tests -v
python3 scripts/sync_catalog.py

files=(index.html catalog.json README.md sitemap.xml robots.txt)
git add -- "${files[@]}"
if ! git diff --cached --quiet -- "${files[@]}"; then
  git commit -m 'Update public game guide catalog' -- "${files[@]}"
fi

# Retry a previous failed push even when regeneration has no changes.
git fetch origin main
if [[ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]]; then
  git merge-base --is-ancestor origin/main HEAD || { printf 'Main has diverged; manual resolution required\n'; exit 1; }
  git push origin main
else
  printf 'Public catalog unchanged; no commit or push needed\n'
fi
