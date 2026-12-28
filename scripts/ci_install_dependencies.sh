#!/usr/bin/env bash
# The Python wheels and runtime-only system packages are independent.
# Keep both install chains fail-closed, while overlapping their wall time.
set -uo pipefail
source scripts/ci_apt_install.sh

install_system() {
    local start=$SECONDS
    # Translation files contain human-facing descriptions, not dependency
    # metadata. Keep the normal signed package indexes and authentication.
    sudo apt-get -o Acquire::Languages=none update &&
        cached_apt_install
    local status=$?
    printf 'CI dependency timing: system %ss (exit %s)\n' "$((SECONDS - start))" "$status"
    return "$status"
}

install_python() {
    local start=$SECONDS
    # setup-python provides pip; setuptools is already constrained in
    # requirements.txt. Resolve once instead of doing a separate upgrade.
    python -m pip --disable-pip-version-check install -r requirements.txt pytest pytest-asyncio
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
