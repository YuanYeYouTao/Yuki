set -eu
trees=$(mktemp -d)
trap 'rm -rf "$trees"' EXIT
git archive 34c62452 src | tar -xf - -C "$trees"
mkdir "$trees/candidate"
cp -R "$trees/src" "$trees/candidate/"
cp src/yuki/runtime/{protocol_store,work_journal}.py "$trees/candidate/src/yuki/runtime/"
ln -s "$PWD/src/yuki/_native" "$trees/candidate/src/yuki/_native"
PYTHONPATH="$trees/candidate/src:$PWD:$PWD/packages/yuki-agent-connector/src" \
.venv/bin/python -B docs/history/experiments/checkpoint-cost-2026-12-30/profile_journal.py "$trees"
