#!/usr/bin/env bash
# The Python wheels and runtime-only system packages are independent.
# Keep both install chains fail-closed, while overlapping their wall time.
set -uo pipefail
source scripts/ci_apt_install.sh
source scripts/ci_python_install.sh

refresh_system_indexes() {
    local work=${CI_APT_INDEX_DIR:-}
    if [[ -n "${RUNNER_TEMP:-}" && "$work" == "$RUNNER_TEMP"/enc-apt-index-* &&
          -d "$work" && ! -L "$work" ]]; then
        bash scripts/ci_apt_index_refresh.sh ensure "$work"
    else
        sudo apt-get -o Acquire::Languages=none update
    fi
}

install_system() {
    local start=$SECONDS
    # Translation files contain human-facing descriptions, not dependency
    # metadata. Keep the normal signed package indexes and authentication.
    refresh_system_indexes &&
        cached_apt_install
    local status=$?
    printf 'CI dependency timing: system %ss (exit %s)\n' "$((SECONDS - start))" "$status"
    return "$status"
}

install_python() {
    local start=$SECONDS
    ci_python_install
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
