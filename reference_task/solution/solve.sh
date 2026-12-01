#!/bin/bash
# Reference solution for repoforge/sample_task_01.
# Applies the subcommand alias implementation on top of the base commit.
set -euo pipefail

cd /app

git apply --check /solution/subcommand_aliases.patch
git apply /solution/subcommand_aliases.patch

echo "applied solution patch:"
git status --porcelain
