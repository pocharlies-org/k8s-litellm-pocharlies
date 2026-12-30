#!/usr/bin/env bash
# Publica en la rama gate/canary lo que dejo gate/render_canary.py.
#   GH_TOKEN=... gate/push_canary.sh <dir del render> <ref base si la rama no existe> <mensaje>
set -euo pipefail
render=$1 base=$2 message=$3
remote="https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
if git ls-remote --exit-code --heads "$remote" gate/canary >/dev/null; then
  git fetch --quiet "$remote" gate/canary && git worktree add --quiet "$RUNNER_TEMP/branch" FETCH_HEAD
else
  git worktree add --quiet "$RUNNER_TEMP/branch" "$base"
fi
rm -rf "$RUNNER_TEMP/branch/k8s-canary" && cp -r "$render/k8s-canary" "$RUNNER_TEMP/branch/"
cd "$RUNNER_TEMP/branch"
git add -A k8s-canary
if ! git diff --cached --quiet; then
  git -c user.name="gate-imagen" -c user.email="gate-imagen@users.noreply.github.com" commit --quiet -m "$message"
  git push --quiet "$remote" HEAD:refs/heads/gate/canary
fi
