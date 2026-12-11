#!/usr/bin/env bash
set -euo pipefail

target="${RADAR_DATA_WORKTREE:?missing radar-data worktree}"
mkdir -p "$target/web/data"
rsync -a --checksum --delete web/data/ "$target/web/data/"
git -C "$target" add -- web/data/
if ! git -C "$target" diff --cached --quiet; then
  git -C "$target" commit -m "Update radar data for workflow ${GITHUB_RUN_ID}"
fi
git -C "$target" push origin HEAD:refs/heads/radar-data
