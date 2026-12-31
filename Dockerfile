# Isolated build stage for the optional quantized native STT backend.
# Compiler, source, and speech smoke fixture never enter the runtime image.
FROM fedora:42 AS stt-native-build
ARG WHISPER_CPP_REV=96ec4d9823e9d0211944172da35f9f29134af990
ARG WHISPER_TINY_GGML_REV=fb5ed9369c26eaf08392504d8446da431e0fffb9
ARG WHISPER_VAD_REV=c5c26827b67dfd053856f92e824e14fdcc123daf
RUN dnf -qq -y install --setopt=install_weak_deps=False cmake gcc-c++ make curl tar gzip grep && \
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

# Base Image
FROM fedora:42

# 1. Runtime workspace & clean non-TTY environment
ENV TZ=Africa/Cairo \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=131072 \
    MALLOC_MMAP_THRESHOLD_=131072

RUN mkdir -p /bot && chmod 0755 /bot
WORKDIR /bot

# 2. Install minimal deterministic runtime dependencies
RUN dnf -qq -y update && \
    dnf -qq -y install --setopt=install_weak_deps=False \
        bash \
        curl \
        dejavu-sans-fonts \
        fontconfig \
        google-noto-sans-arabic-fonts \
        liberation-sans-fonts \
        libstdc++ \
        mediainfo \
        procps-ng \
        python3 \
        python3-pip \
        shadow-utils \
        tar \
        tini \
        util-linux \
        wget \
        xz && \
    fc-cache -f && \
    dnf clean all && \
    rm -rf /var/cache/dnf /var/cache/libdnf5 /var/log/dnf* /tmp/*

# 3. Install pinned FFmpeg stable release with explicit SHA-256 verification (no floating latest)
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
    curl -fsSL -o /tmp/ffmpeg.tar.xz \
        "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/${FFMPEG_RELEASE_TAG}/${pkg}.tar.xz" && \
    printf '%s  /tmp/ffmpeg.tar.xz\n' "${expected_sha}" | sha256sum -c - && \
    tar -xf /tmp/ffmpeg.tar.xz -C /tmp && \
    install -m 0755 \
        "/tmp/${pkg}/bin/ffmpeg" \
        "/tmp/${pkg}/bin/ffprobe" \
        /usr/local/bin/ && \
    rm -rf /tmp/ffmpeg.tar.xz "/tmp/${pkg}"

# 4. Install Python dependencies (layer-cached cleanly before copying app code; strip build toolchain in-layer)
COPY requirements.txt .
RUN dnf -qq -y install --setopt=install_weak_deps=False gcc python3-devel && \
    python3 -m pip install --no-cache-dir --upgrade pip setuptools && \
    python3 -m pip install --no-cache-dir -r requirements.txt \
        'faster-whisper==1.2.1' 'ctranslate2==4.6.0' && \
    dnf -qq -y remove gcc python3-devel && \
    dnf -qq -y autoremove && \
    dnf clean all && \
    rm -rf /var/cache/dnf /var/cache/libdnf5 /var/log/dnf* /root/.cache /tmp/*

# 4b. Pre-provision the local English-only STT model at build time.
# Auto-Sub remains opt-in in runtime settings; no model transfer at runtime.
ARG AUTOSUB_MODEL_REV=b9aa26eecb911386885c475d79736c5e76dd09bd
RUN set -eu; \
    mkdir -p /opt/enc-stt/base.en; \
    cd /opt/enc-stt/base.en; \
    for f in config.json tokenizer.json vocabulary.txt model.bin; do \
        curl -fsSL --retry 3 --connect-timeout 15 --max-time 300 \
            "https://huggingface.co/Systran/faster-whisper-base.en/resolve/${AUTOSUB_MODEL_REV}/${f}" -o "${f}"; \
    done; \
    printf '%s\n' \
        'f3bc3821e9fc76a27bae538e11ae5b677dcdd352b4600429ce7951d398569aeb  config.json' \
        '929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df  tokenizer.json' \
        'ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf  vocabulary.txt' \
        '2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef  model.bin' \
        | sha256sum -c -; \
    chmod 0755 /opt/enc-stt /opt/enc-stt/base.en; \
    chmod 0644 config.json tokenizer.json vocabulary.txt model.bin; \
    python3 -c "import faster_whisper, ctranslate2"

# Separate opt-in English Tiny model for small containers (no runtime downloads).
ARG AUTOSUB_TINY_MODEL_REV=0d3d19a32d3338f10357c0889762bd8d64bbdeba
RUN set -eu; \
    mkdir -p /opt/enc-stt/tiny.en; \
    cd /opt/enc-stt/tiny.en; \
    for f in config.json tokenizer.json vocabulary.txt model.bin; do \
        curl -fsSL --retry 3 --connect-timeout 15 --max-time 300 \
            "https://huggingface.co/Systran/faster-whisper-tiny.en/resolve/${AUTOSUB_TINY_MODEL_REV}/${f}" -o "${f}"; \
    done; \
    printf '%s\n' \
        '14b1b421a90349bc551b881461426b561a874049cb9e4c4864f2ca384f6a7cc5  config.json' \
        '929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df  tokenizer.json' \
        'ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf  vocabulary.txt' \
        '1a5afae06a4db91c975c9a9d78be5cc110ee4ea022ad57d55492e4550e936b2a  model.bin' \
        | sha256sum -c -; \
    chmod 0755 /opt/enc-stt/tiny.en; \
    chmod 0644 config.json tokenizer.json vocabulary.txt model.bin

COPY --from=stt-native-build /opt/enc-stt-native/ /opt/enc-stt-native/

ENV AUTOSUB_BACKEND=faster-whisper \
    AUTOSUB_MODEL=/opt/enc-stt/base.en \
    AUTOSUB_LOW_RAM_MODEL=/opt/enc-stt/tiny.en \
    AUTOSUB_ULTRA_MODEL=/opt/enc-stt-native/ggml-tiny.en-q5_1.bin \
    AUTOSUB_ULTRA_WHISPER_CLI=/opt/enc-stt-native/whisper-cli \
    AUTOSUB_ULTRA_VAD_MODEL=/opt/enc-stt-native/ggml-silero-v6.2.0.bin \
    AUTOSUB_MEMORY_MIB=512

# 5. Copy application source & switch to non-root runtime user with writable workspace dirs
COPY . .
RUN useradd --system --uid 1000 --create-home --home-dir /home/appuser --shell /bin/bash appuser && \
    sed -i 's/\r$//' /bot/run.sh && chmod 0755 /bot/run.sh && \
    mkdir -p /bot/downloads /bot/dump /bot/encode /bot/minfo /bot/mux /bot/temp /bot/logs && \
    chown -R appuser:appuser /bot /home/appuser

USER appuser

# Catch a missing or unreadable STT entry point in the final image at build time.
RUN python3 /bot/scripts/transcribe_video.py --help > /dev/null && \
    /opt/enc-stt-native/whisper-cli --help >/dev/null 2>&1 && \
    test -r /opt/enc-stt-native/ggml-tiny.en-q5_1.bin && \
    test -r /opt/enc-stt-native/ggml-silero-v6.2.0.bin

# 6. Start bot cleanly (exec preserves PID 1 signal handling)
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash", "run.sh"]
