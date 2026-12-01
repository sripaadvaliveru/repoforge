#!/bin/bash
# Verifier for repoforge/sample_task_01.
#
# Reward contract (Harbor NOP/Oracle matrix):
#   1.0  every fail_to_pass feature test passes AND every pass_to_pass
#        regression test passes
#   0.0  otherwise (including any test error)
#
# The reward file is always rewritten so a stale value can never leak.
set -uo pipefail

REPO_DIR="/app"
LOG_DIR="/logs/verifier"
FEATURE_FILE="/tests/test_feature_aliases.py"

mkdir -p "$LOG_DIR"
printf '0\n' > "$LOG_DIR/reward.txt"

cd "$REPO_DIR"

if [ ! -f "$FEATURE_FILE" ]; then
  echo "missing feature test file: $FEATURE_FILE" >&2
  exit 0
fi

# Stage the feature tests into the repository's own test suite so they run
# with the project's pytest configuration. This happens after the agent
# phase and does not touch the implementation under test.
cp "$FEATURE_FILE" "$REPO_DIR/tests/test_feature_aliases.py"

mapfile -t F2P < <(python -c "import json; print('\n'.join(json.load(open('/tests/fail_to_pass.json'))))")
mapfile -t P2P < <(python -c "import json; print('\n'.join(json.load(open('/tests/pass_to_pass.json'))))")

if [ "${#F2P[@]}" -eq 0 ] || [ "${#P2P[@]}" -eq 0 ]; then
  echo "manifest load failed: f2p=${#F2P[@]} p2p=${#P2P[@]}" >&2
  exit 0
fi

# 1) Feature tests: must fail on the untouched repo, pass with the solution.
pytest "${F2P[@]}" --ctrf "$LOG_DIR/ctrf.json" > "$LOG_DIR/feature_tests.log" 2>&1
F2P_RC=$?

# 2) Regression tests: the pre-existing suite must always keep passing.
pytest "${P2P[@]}" > "$LOG_DIR/regression_tests.log" 2>&1
P2P_RC=$?

if [ "$F2P_RC" -eq 0 ] && [ "$P2P_RC" -eq 0 ]; then
  printf '1\n' > "$LOG_DIR/reward.txt"
fi

# Summaries land in the trial log for evidence review.
echo "feature_tests_exit=$F2P_RC regression_tests_exit=$P2P_RC reward=$(cat "$LOG_DIR/reward.txt")"
tail -n 3 "$LOG_DIR/feature_tests.log"
tail -n 3 "$LOG_DIR/regression_tests.log"

exit 0
