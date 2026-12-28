#!/usr/bin/env bash
# Sourced by the concurrent dependency installer.
normal_python_install() {
    python -m pip --disable-pip-version-check install -r requirements.txt pytest pytest-asyncio
}

activate_ci_python_env() {
    printf '%s/bin\n' "$CI_PY_VENV" >> "$GITHUB_PATH"
    printf 'VIRTUAL_ENV=%s\n' "$CI_PY_VENV" >> "$GITHUB_ENV"
}

ci_python_install() {
    # The cache directory is a dedicated runner-temp location, never a
    # project or user's existing virtualenv.
    if [[ -z "${RUNNER_TEMP:-}" || "${CI_PY_VENV:-}" != "$RUNNER_TEMP/enc-ci-venv" ||
          -z "${CI_PY_KEY:-}" || -z "${CI_PY_BASE_PYTHON:-}" ||
          -z "${GITHUB_PATH:-}" || -z "${GITHUB_ENV:-}" ]]; then
        normal_python_install
        return
    fi
    if [[ "${CI_PY_CACHE_HIT:-}" == true ]] &&
        "$CI_PY_BASE_PYTHON" -I scripts/ci_python_env.py verify "$CI_PY_VENV" "$CI_PY_BASE_PYTHON" "$CI_PY_KEY" &&
        "$CI_PY_VENV/bin/python" -I -m pip --disable-pip-version-check check &&
        "$CI_PY_VENV/bin/python" -I -m pip --disable-pip-version-check install --dry-run --no-index -r requirements.txt pytest pytest-asyncio; then
        printf 'CI Python environment cache reused\n'
        activate_ci_python_env
        return
    fi
    if [[ "${CI_PY_CACHE_WRITE:-}" != true ]]; then
        printf 'CI Python environment cache unavailable; installing normally\n'
        normal_python_install
        return
    fi
    # Main-only cold cache creation. The fixed path is within RUNNER_TEMP.
    if [[ -L "$CI_PY_VENV" ]]; then
        printf 'CI Python environment cache path rejected; installing normally\n'
        normal_python_install
        return
    fi
    "$CI_PY_BASE_PYTHON" -m venv --clear "$CI_PY_VENV" &&
        "$CI_PY_VENV/bin/python" -I -m pip --disable-pip-version-check install -r requirements.txt pytest pytest-asyncio &&
        "$CI_PY_VENV/bin/python" -I -m pip --disable-pip-version-check check || return $?
    activate_ci_python_env || return $?
    printf 'python_cache_ready=true\n' >> "$GITHUB_OUTPUT"
}
