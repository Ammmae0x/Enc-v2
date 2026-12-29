#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export CARGO_TARGET_DIR="$PWD/milestone2/target"
(cd "${1:-v3}" && cargo fmt --check && cargo clippy --all-targets --all-features -- -D warnings && cargo test --workspace --locked)
shift
ruff check .
find bot/web -name '*.js' -print0 | xargs -0 -n1 node --check
for f in tests/dashboard*regression.cjs; do arg=bot/web/app.js; if [[ $f == *numeric_formatters* ]]; then arg=bot/web/js/ui.js; fi; node "$f" "$arg"; done
state=$(mktemp -d)
trap 'rm -rf -- "$state"' EXIT
git archive 6d5b82a5c5aec21a7dee86d798ee24e3dda56111 | tar -x -C "$state"
cd "$state"
mkdir -p temp
env -i PATH="$PATH" HOME="$state" python -m pytest -q "$@"
