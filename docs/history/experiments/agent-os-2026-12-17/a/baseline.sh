#!/bin/sh
# Run this branch's E2E files against the e9220328 source in a throwaway copy.
#
#   sh docs/architecture/experiments/agent-os-2026-12-17/a/baseline.sh \
#     tests/integration/test_device_ci_watch_e2e.py [more test files or pytest args]
#
# The copy gets the base commit's tree, this checkout's built native extension and the
# named test files (their helper modules come from the base tree). Artifacts land in
# <copy>/test-results/ and are copied to test-results/baseline-e9220328/ here. Failing
# tests are expected where a test checks a fault the base has; the run never stops early.
set -eu
base=e9220328
root="$PWD"
tmp="$(mktemp -d)"
git archive "$base" | tar -xf - -C "$tmp"
mkdir -p "$tmp/src/yuki/_native"
cp -R "$root/src/yuki/_native/." "$tmp/src/yuki/_native/"
for item in "$@"; do
  case "$item" in
    tests/*) file="${item%%::*}"; cp "$root/$file" "$tmp/$file" ;;
  esac
done
cd "$tmp"
# The tests record ``git rev-parse HEAD``: a one-commit repository of the base tree, whose
# message names the base commit it was archived from.
git init -q && git add -A && git -c user.name=baseline -c user.email=baseline@invalid \
  commit -q -m "archive of $base"
export PATH="$root/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
python -B -m pytest -q -p no:cacheprovider "$@" || true
mkdir -p "$root/test-results/baseline-$base"
cp -R test-results/. "$root/test-results/baseline-$base/" 2>/dev/null || true
echo "copy kept at $tmp"
