#!/usr/bin/env bash
# From the repository root after uv sync. All endpoints are on loopback.
set -eu
experiment=docs/history/experiments/checkpoint-2026-12-30
out="$PWD/test-results/checkpoint-growth"
python="$PWD/.venv/bin/python"
mkdir -p "$out"
trees=$(mktemp -d)
trap 'rm -rf "$trees"' EXIT
mkdir "$trees/old" "$trees/new"
git archive 51a4196c src | tar -xf - -C "$trees/old"
cp -R src "$trees/new/"
ln -s "$PWD/src/yuki/_native" "$trees/old/src/yuki/_native"
for pair in 1 2 3 4; do
    modes=(old new)
    if (( pair % 2 == 0 )); then modes=(new old); fi
    for mode in "${modes[@]}"; do
        tree="$trees/$mode/src"
        SAMPLE="$mode-$pair" REPLAY_SOURCE="$tree" "$python" -m pytest \
            -o "pythonpath=$tree packages/yuki-agent-connector/src" -q -x \
            "$experiment/replay.py" --tb=short
    done
done
cd "$out"
"$python" "$OLDPWD/$experiment/summarize.py" "$out"
