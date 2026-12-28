#!/usr/bin/env bash
# The Python wheels and runtime-only system packages are independent.
# Keep both install chains fail-closed, while overlapping their wall time.
set -uo pipefail

install_system() {
    local start=$SECONDS
    sudo apt-get update &&
        sudo apt-get install -y --no-install-recommends ffmpeg mediainfo libmediainfo0v5
    local status=$?
    printf 'CI dependency timing: system %ss (exit %s)\n' "$((SECONDS - start))" "$status"
    return "$status"
}

install_python() {
    local start=$SECONDS
    python -m pip install --upgrade pip setuptools &&
        pip install -r requirements.txt pytest pytest-asyncio
    local status=$?
    printf 'CI dependency timing: python %ss (exit %s)\n' "$((SECONDS - start))" "$status"
    return "$status"
}

start=$SECONDS
install_system &
system_pid=$!
install_python &
python_pid=$!

# A failure in either branch must fail this step. Reap both children even
# when one exits first, so no install work survives into the test step.
system_status=0
python_status=0
wait "$system_pid" || system_status=$?
wait "$python_pid" || python_status=$?
printf 'CI dependency timing: total %ss\n' "$((SECONDS - start))"

if (( system_status != 0 || python_status != 0 )); then
    printf 'Dependency setup failed: system=%s python=%s\n' "$system_status" "$python_status" >&2
    exit 1
fi
