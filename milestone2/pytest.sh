#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$root/target"
# V2 modules mutate process globals. Run each family in a fresh archive.
for family in batch 'queue|sqlite|persistence|quarantine|scheduler'; do
  state="$(mktemp -d "$root/target/pytest.XXXXXXXX")"
  trap 'rm -rf -- "$state"' EXIT
  git -C "$root/.." archive 6d5b82a5c5aec21a7dee86d798ee24e3dda56111 | tar -x -C "$state"
  cd "$state"
  mapfile -t files < <(find tests -name 'test_*.py' | grep -E "$family" | sort)
  env -i PATH="$PATH" HOME="$state" python -m pytest -q "${files[@]}"
  cd "$root"
  rm -rf -- "$state"
done
