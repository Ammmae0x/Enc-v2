# Isolated build stage for the optional quantized native STT backend.
# Compiler, source, and speech smoke fixture never enter the runtime image.
FROM fedora:42@sha256:99e203b80b1c3d8f7e161ec10a68fd02b081ef83a3963553e513c82846b97814 AS stt-native-build
ARG WHISPER_CPP_REV=96ec4d9823e9d0211944172da35f9f29134af990
ARG WHISPER_TINY_GGML_REV=fb5ed9369c26eaf08392504d8446da431e0fffb9
ARG WHISPER_VAD_REV=c5c26827b67dfd053856f92e824e14fdcc123daf
RUN dnf -qq -y install --setopt=install_weak_deps=False cmake gcc-c++ make curl-minimal tar gzip grep && \
    dnf clean all
RUN set -eu; \
    mkdir -p /tmp/src /opt/enc-stt-native; \
    curl -fsSL --retry 3 --connect-timeout 15 --max-time 300 \
        "https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/${WHISPER_CPP_REV}" -o /tmp/whisper-source.tar.gz; \
    printf '%s\n' '4d46e659151f31535b3947e322a58b0c604d3cbe93dfb284294e989a19d25ad7  /tmp/whisper-source.tar.gz' | sha256sum -c -; \
    tar -xzf /tmp/whisper-source.tar.gz --strip-components=1 -C /tmp/src; \
    cmake -S /tmp/src -B /tmp/build -DCMAKE_BUILD_TYPE=Release \
        -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_SERVER=OFF \
        -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF -DBUILD_SHARED_LIBS=OFF; \
    cmake --build /tmp/build --config Release --target whisper-cli --parallel 2; \
    install -m 0755 /tmp/build/bin/whisper-cli /opt/enc-stt-native/whisper-cli; \
    cd /opt/enc-stt-native; \
    curl -fsSL --retry 3 --connect-timeout 15 --max-time 300 \
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/${WHISPER_TINY_GGML_REV}/ggml-tiny.en-q5_1.bin" -o ggml-tiny.en-q5_1.bin; \
    curl -fsSL --retry 3 --connect-timeout 15 --max-time 300 \
        "https://huggingface.co/ggml-org/whisper-vad/resolve/${WHISPER_VAD_REV}/ggml-silero-v6.2.0.bin" -o ggml-silero-v6.2.0.bin; \
    printf '%s\n' \
        'c77c5766f1cef09b6b7d47f21b546cbddd4157886b3b5d6d4f709e91e66c7c2b  ggml-tiny.en-q5_1.bin' \
        '2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987  ggml-silero-v6.2.0.bin' | sha256sum -c -; \
    chmod 0755 /opt/enc-stt-native; chmod 0644 *.bin; \
    ./whisper-cli -m ggml-tiny.en-q5_1.bin -f /tmp/src/samples/jfk.wav -l en -t 2 -ng \
        --vad -vm ggml-silero-v6.2.0.bin -otxt -of /tmp/native-smoke >/dev/null 2>&1; \
    test -s /tmp/native-smoke.txt; grep -qi country /tmp/native-smoke.txt

FROM fedora:42@sha256:99e203b80b1c3d8f7e161ec10a68fd02b081ef83a3963553e513c82846b97814 AS build
RUN dnf -y --setopt=install_weak_deps=False install cmake perl-core gcc gcc-c++ make pkgconf-pkg-config xz tar ca-certificates curl-minimal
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
COPY v3/ v3/
COPY milestone2/ milestone2/
COPY milestone1/contracts.json milestone1/
COPY milestone3/ milestone3/
COPY milestone4/policies.json milestone4/
COPY bot/web/ bot/web/
RUN cargo build --manifest-path v3/Cargo.toml --locked --release -j2 --bin daemon
FROM fedora:42@sha256:99e203b80b1c3d8f7e161ec10a68fd02b081ef83a3963553e513c82846b97814
RUN dnf -y --setopt=install_weak_deps=False install python3 python3-pip libseccomp ca-certificates libgcc libstdc++ shadow-utils tzdata \
    dejavu-sans-fonts fontconfig google-noto-sans-arabic-fonts liberation-sans-fonts && \
    useradd --no-create-home --uid 65532 --shell /sbin/nologin appuser && dnf clean all && \
    umask 022 && echo 'yt-dlp==2026.12.12 --hash=sha256:76b13e5485f34841bf10807be1103bb9d8e0551c0aef9aedbfd0e8eb69d9d974' | python3 -m pip install --prefix /usr --no-cache-dir --no-deps --only-binary=:all: --require-hashes -r /dev/stdin
COPY --from=build /usr/local/bin/ffmpeg /usr/local/bin/ffprobe /usr/local/bin/
COPY --from=build /src/v3/target/release/daemon /usr/local/bin/
WORKDIR /opt/enc
COPY milestone4/worker.py milestone4/
COPY bot/utils/nsfw_visual_worker.py bot/utils/engine_adapters.py bot/utils/filehost_extractors.py bot/utils/pornhub_extractor.py bot/utils/
COPY bot/utils/media_registry.py bot/utils/media_naming.py bot/utils/
COPY milestone2/shadow.py milestone2/
COPY bot/web/ bot/web/
COPY filters/ filters/
COPY fonts/ fonts/
COPY version.txt ./
COPY --from=stt-native-build /opt/enc-stt-native/ /opt/enc-stt-native/
ENV MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=131072 MALLOC_MMAP_THRESHOLD_=131072 TZ=Africa/Cairo
RUN ln -s /opt/enc-stt-native/whisper-cli /usr/local/bin/whisper-cli && fc-cache -f
USER appuser
EXPOSE 8080
STOPSIGNAL SIGTERM
RUN ffmpeg -version | grep -F 'n8.1.3' && python3 -I -c 'import yt_dlp'
ENTRYPOINT ["/usr/local/bin/daemon"]
