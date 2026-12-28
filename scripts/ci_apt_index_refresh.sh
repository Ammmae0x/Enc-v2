#!/usr/bin/env bash
# Refresh normal signed APT indexes once per disposable hosted runner job.
# The optional early refresher and dependency step share a lock; a failed
# or interrupted refresh is never reused as success.
set -uo pipefail
mode=${1:-}
work=${2:-}
if [[ "$mode" != prewarm && "$mode" != ensure ]] || [[ ! -d "$work" || -L "$work" ]]; then
    exit 2
fi
exec 9>"$work/refresh.lock"
flock -w 150 9 || { printf 'CI APT index refresh lock timed out\n' >&2; exit 1; }

if [[ -f "$work/ready" ]]; then
    if [[ "$mode" == ensure ]]; then
        cat "$work/update.log"
        printf 'CI APT index refresh reused within this job\n'
    fi
    exit 0
fi

if [[ "$mode" == ensure && -f "$work/update.log" ]]; then
    cat "$work/update.log"
    printf 'CI APT early refresh did not succeed; retrying normally\n'
fi

start=$SECONDS
timeout --kill-after=5s 120s sudo apt-get -o Acquire::Languages=none update >"$work/update.log" 2>&1
status=$?
printf 'CI APT index refresh: %ss (exit %s)\n' "$((SECONDS - start))" "$status" >> "$work/update.log"
if (( status == 0 )); then
    # Publish only after the normal signed-index command completed.
    touch "$work/ready" || exit 1
fi
if [[ "$mode" == ensure ]]; then
    cat "$work/update.log"
fi
exit "$status"
