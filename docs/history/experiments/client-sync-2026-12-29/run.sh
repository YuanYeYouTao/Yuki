#!/bin/sh
set -eu
base=docs/history/experiments/client-sync-2026-12-29
export PYTHONPATH="$PWD/src:$PWD/packages/yuki-agent-connector/src:$PWD"
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1 PYTHONDONTWRITEBYTECODE=1
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
REPLAY_REVISION=$(git rev-parse HEAD)
export REPLAY_REVISION
export REPLAY_OUT="${REPLAY_OUT:-$PWD/test-results/sync-replay}"
mkdir -p "$REPLAY_OUT"
tmp=$(mktemp -d "$REPLAY_OUT/db-XXXXXX")
trap '"${PYTHON:-python}" -c "import sys,shutil;shutil.rmtree(sys.argv[1])" "$tmp"' EXIT
"${PYTHON:-python}" -m pytest -p tests.conftest -p no:cacheprovider --basetemp="$tmp" --tb=short -q -s --junitxml="$REPLAY_OUT/results.xml" "$base/replay.py" "$@"
