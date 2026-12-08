#!/usr/bin/env bash
# Fetch NousResearch/hermes-agent (read-only `upstream`) and merge `main`.
#
#   ./scripts/merge-upstream.sh           # fetch + report lag
#   ./scripts/merge-upstream.sh --merge   # merge upstream/main into HEAD
#
# After a merge lands on rch/devenv, this is the operating procedure:
#   1. git push origin HEAD
#   2. sudo systemctl restart hermes.service
#      (devenv down, then up; Engine/Status :50651 and dashboard :9119)
#      The dashboard stays on the devenv interpreter (signals extra).
#      The profile PM install does not include that extra, and Listen
#      then cannot import grpc.
#   3. HERMES_PYTHON=.devenv/state/venv/bin/python scripts/run_tests.sh
#   4. python scripts/agentrts_listen_check.py
#      Chromium drives the canonical Listen URL and requires a connected
#      AgentRTC peer plus a spoken turn in the engine log.
# Do not call the merge done until 2–4 have passed on this machine.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if ! git remote get-url upstream >/dev/null 2>&1; then
  git remote add upstream git@github.com:NousResearch/hermes-agent.git
fi
git remote set-url --push upstream DISABLE
git config remote.upstream.fetch '+refs/heads/main:refs/remotes/upstream/main'

git fetch upstream --prune

behind="$(git rev-list --count HEAD..upstream/main)"
ahead="$(git rev-list --count upstream/main..HEAD)"
echo "HEAD $(git rev-parse --abbrev-ref HEAD) @ $(git rev-parse --short HEAD)"
echo "upstream/main @ $(git rev-parse --short upstream/main)  behind=$behind  ahead=$ahead"

if [[ "${1:-}" != "--merge" ]]; then
  if [[ "$behind" -gt 0 ]]; then
    echo "Merge with: $0 --merge"
    git log --oneline --no-decorate HEAD..upstream/main | head -20
    [[ "$behind" -gt 20 ]] && echo "... ($behind commits)"
  fi
  exit 0
fi

if [[ "$behind" -eq 0 ]]; then
  echo "already up to date with upstream/main"
  exit 0
fi

git merge --no-edit upstream/main
echo "merged. Publish: git push origin HEAD"
