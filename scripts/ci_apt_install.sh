#!/usr/bin/env bash
# This script is sourced by ci_install_dependencies.sh. All packages remain
# installed through the normal authenticated APT transaction.
normal_apt_install() {
    sudo apt-get install -y --no-install-recommends ffmpeg mediainfo libmediainfo0v5
}

cached_apt_install() (
    local cache=${CI_APT_CACHE:-}
    local write_cache=${CI_APT_CACHE_WRITE:-false}
    if [[ -z "$cache" || ( ! -d "$cache" && "$write_cache" != true ) ]]; then
        normal_apt_install
        return
    fi
    local work
    work=$(mktemp -d) || { normal_apt_install; return; }
    trap 'sudo rm -rf -- "$work"' EXIT
    mkdir "$work/archives" || { normal_apt_install; return; }
    chmod 0755 "$work" "$work/archives" || { normal_apt_install; return; }
    local -a packages=(ffmpeg mediainfo libmediainfo0v5)
    local -a archive_option=(-o "Dir::Cache::archives=$work/archives")
    # Empty archive directory prevents APT from omitting cached entries.
    # SHA256 is only for the read-only plan, not a change to install defaults.
    if ! sudo apt-get --print-uris -o Acquire::ForceHash=SHA256 "${archive_option[@]}" \
        install -y --no-install-recommends "${packages[@]}" >"$work/plan"; then
        normal_apt_install
        return
    fi
    if ! python3 scripts/ci_apt_cache.py "$work/plan" "$cache" "$work/archives"; then
        normal_apt_install
        return
    fi
    # APT may accept existing files by size alone; only the verified staged
    # copies enter this archive directory. Protect them for the transaction.
    if ! sudo chown -R root:root "$work/archives"; then
        normal_apt_install
        return
    fi
    if [[ "$write_cache" == true ]]; then
        # Download with APT's own signature/hash checks before populating
        # the user-owned, archives-only cache; never cache its indexes.
        sudo apt-get "${archive_option[@]}" install -y --no-install-recommends \
            --download-only "${packages[@]}" || return $?
        if mkdir -p "$cache"; then
            if python3 scripts/ci_apt_cache.py "$work/plan" "$work/archives" "$cache" --require-hit; then
                if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
                    printf 'apt_cache_ready=true\n' >> "$GITHUB_OUTPUT"
                fi
            else
                printf 'APT cache population unavailable; installing normally\n'
            fi
        fi
    fi
    sudo apt-get "${archive_option[@]}" install -y --no-install-recommends "${packages[@]}"
)
