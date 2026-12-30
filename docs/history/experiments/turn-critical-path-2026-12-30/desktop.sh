#!/bin/bash
# Usage from the backend root: bash …/desktop.sh ../Yuki-Desktop test-results/... [revision]
set -eu
desk=$(cd "$1" && pwd)
mkdir -p "$2"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
spec=$(mktemp -d "$desk/tests/e2e/latency.XXXXXX")
trap 'rm -rf "$spec"' EXIT
export YUKI_BACKEND_TEST_ROOT="$PWD" PYTHON="$PWD/.venv/bin/python" SCENARIO="$here"
unset BEFORE
if [ -n "${3:-}" ]; then
  export BEFORE=1
  mkdir "$spec/backend"
  git archive "$3" src tests packages config pyproject.toml alembic.ini | tar -xf - -C "$spec/backend"
  ln -s "$PWD/src/yuki/_native" "$spec/backend/src/yuki/_native"
  export YUKI_BACKEND_TEST_ROOT="$spec/backend"
fi
export YUKI_E2E_OUTPUT="$out" YUKI_BACKEND_TEST_PYTHON="$spec/model"
cat > "$spec/model" <<'EOF'
#!/bin/bash
set -eu
test "$1" = '-m' && test "$2" = tests.support.desktop_reference_server || exit 1
shift 2
exec "$PYTHON" "$SCENARIO/desktop.py" "$@"
EOF
chmod +x "$spec/model"
cp "$here/display.spec.ts" "$spec/display.spec.ts"
cd "$desk"
node_modules/.bin/playwright test "$spec/display.spec.ts" --trace off
