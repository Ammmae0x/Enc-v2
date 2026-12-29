#!/usr/bin/env bash
# Disposable V2 source and state, independent of the active worktree.
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$root/target"
state="$(mktemp -d "$root/target/oracle.XXXXXXXX")"
trap 'rm -rf -- "$state"' EXIT
git -C "$root/.." archive 6d5b82a5c5aec21a7dee86d798ee24e3dda56111 | tar -x -C "$state"
cd "$state"
env -i PATH="$PATH" HOME="$state" PYTHONPATH="$state" APP_ID=123456 \
  API_HASH=0123456789abcdef0123456789abcdef BOT_TOKEN=123456:fixture OWNER=123456789 \
  PROFILE="${PROFILE:-release}" python "$root/${1:-oracle.py}" "${@:2}"
