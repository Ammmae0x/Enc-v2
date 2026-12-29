# Offline qualification target, linux/amd64. No production entry point.
FROM fedora:42@sha256:99e203b80b1c3d8f7e161ec10a68fd02b081ef83a3963553e513c82846b97814 AS build
RUN dnf -y --setopt=install_weak_deps=False install gcc gcc-c++ make pkgconf-pkg-config xz tar ca-certificates curl-minimal
WORKDIR /src
RUN curl --proto '=https' --proto-redir '=https' -fsSL https://static.rust-lang.org/dist/2026-12-24/rust-1.101.0-x86_64-unknown-linux-gnu.tar.xz -o rust.tar.xz && \
    echo '1ca5a637c974ee38f38baf6d2bc697d87dc9c221579982d00b44a179f67a8858  rust.tar.xz' | sha256sum -c - && \
    tar -xf rust.tar.xz && ./rust-1.101.0-x86_64-unknown-linux-gnu/install.sh --without=rust-docs
ARG FFMPEG_RELEASE_TAG=autobuild-2026-11-30-12-45
ARG FFMPEG_BUILD_PREFIX=ffmpeg-n8.1.3-1018-g945159fc5b
ARG FFMPEG_VERSION=8.1
ARG FFMPEG_SHA256_64=3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da
ARG FFMPEG_SHA256_ARM64=ecc3b94e08441bbb1d1ed4e1d27c6000d8f8e7069a74661db639b8228fce6fdd
RUN arch=$(uname -m) && \
    case "${arch}" in \
        x86_64)  ff_arch="64";    expected_sha="${FFMPEG_SHA256_64}" ;; \
        aarch64) ff_arch="arm64"; expected_sha="${FFMPEG_SHA256_ARM64}" ;; \
        *) echo "Unsupported architecture: ${arch}" >&2; exit 1 ;; \
    esac && \
    pkg="${FFMPEG_BUILD_PREFIX}-linux${ff_arch}-gpl-${FFMPEG_VERSION}" && \
    curl --proto '=https' --proto-redir '=https' -fsSL -o /tmp/ffmpeg.tar.xz \
        "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/${FFMPEG_RELEASE_TAG}/${pkg}.tar.xz" && \
    printf '%s  /tmp/ffmpeg.tar.xz\n' "${expected_sha}" | sha256sum -c - && \
    tar -xf /tmp/ffmpeg.tar.xz -C /tmp && \
    install -m 0755 \
        "/tmp/${pkg}/bin/ffmpeg" \
        "/tmp/${pkg}/bin/ffprobe" \
        /usr/local/bin/ && \
    rm -rf /tmp/ffmpeg.tar.xz "/tmp/${pkg}"
COPY . .
RUN cargo build --manifest-path v3/Cargo.toml --locked --release -j2 --bins
FROM fedora:42@sha256:99e203b80b1c3d8f7e161ec10a68fd02b081ef83a3963553e513c82846b97814
RUN dnf -y --setopt=install_weak_deps=False install python3 python3-pip libseccomp ca-certificates libgcc && dnf clean all && \
    umask 022 && echo 'yt-dlp==2026.12.12 --hash=sha256:76b13e5485f34841bf10807be1103bb9d8e0551c0aef9aedbfd0e8eb69d9d974' | python3 -m pip install --prefix /usr --no-cache-dir --no-deps --only-binary=:all: --require-hashes -r /dev/stdin
COPY --from=build /usr/local/bin/ffmpeg /usr/local/bin/ffprobe /usr/local/bin/
COPY --from=build /src/v3/target/release/daemon /src/v3/target/release/media /usr/local/bin/
WORKDIR /opt/enc
COPY milestone4/worker.py milestone4/
COPY bot/utils/nsfw_visual_worker.py bot/utils/engine_adapters.py bot/utils/filehost_extractors.py bot/utils/pornhub_extractor.py bot/utils/
USER 65532:65532
RUN ffmpeg -version | grep -F 'n8.1.3' && python3 -I -c 'import yt_dlp'
ENTRYPOINT ["/usr/local/bin/daemon"]
