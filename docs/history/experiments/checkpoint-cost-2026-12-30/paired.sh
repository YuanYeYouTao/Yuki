# From repo root. Hold all source except the checkpoint changes at the same revision.
set -eu
base=34c62452
suite=docs/history/experiments/checkpoint-2026-12-30
out="$PWD/test-results/checkpoint-cost/paired"
python="$PWD/.venv/bin/python"
trees=$(mktemp -d)
trap 'rm -rf "$trees"' EXIT
mkdir -p "$out" "$trees/old" "$trees/new"
git archive "$base" src | tar -xf - -C "$trees/old"
cp -R "$trees/old/src" "$trees/new/"
cp src/yuki/runtime/{protocol_store,work_journal}.py "$trees/new/src/yuki/runtime/"
for mode in old new; do
    ln -s "$PWD/src/yuki/_native" "$trees/$mode/src/yuki/_native"
done
for pair in 1 2 3 4; do
    modes=(old new)
    if (( pair % 2 == 0 )); then modes=(new old); fi
    for mode in "${modes[@]}"; do
        tree="$trees/$mode/src"
        SAMPLE="$out/$mode-$pair" REPLAY_SOURCE="$tree" "$python" -B -m pytest \
            -o "pythonpath=$tree packages/yuki-agent-connector/src" -q -x \
            "$suite/replay.py" --tb=short
    done
done
cd "$out"
"$python" "$OLDPWD/$suite/summarize.py" "$out"
