#!/bin/sh
set -eu
repo_root=$(git rev-parse --show-toplevel)
git -C "$repo_root" config core.hooksPath .githooks
printf 'Configured core.hooksPath=.githooks for this repository and its worktrees.\n'
