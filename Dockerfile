# Base Image
FROM fedora:42

# 1. Runtime workspace & clean non-TTY environment
ENV TZ=Africa/Cairo \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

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
        mediainfo \
        procps-ng \
        python3 \
        python3-pip \
        shadow-utils \
        tar \
        util-linux \
        wget \
        xz && \
    fc-cache -f && \
    dnf clean all && \
    rm -rf /var/cache/dnf /var/cache/libdnf5 /var/log/dnf* /tmp/*

# 3. Install pinned FFmpeg stable release branch matching container architecture (no rolling master-latest)
ARG FFMPEG_VERSION=8.1
RUN arch=$(arch | sed s/aarch64/arm64/ | sed s/x86_64/64/) && \
    pkg="ffmpeg-n${FFMPEG_VERSION}-latest-linux${arch}-gpl-${FFMPEG_VERSION}" && \
    curl -fsSL -o /tmp/ffmpeg.tar.xz \
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/${pkg}.tar.xz" && \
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
    python3 -m pip install --no-cache-dir -r requirements.txt && \
    dnf -qq -y remove gcc python3-devel && \
    dnf -qq -y autoremove && \
    dnf clean all && \
    rm -rf /var/cache/dnf /var/cache/libdnf5 /var/log/dnf* /root/.cache /tmp/*

# 5. Copy application source & switch to non-root runtime user with writable workspace dirs
COPY . .
RUN useradd --system --uid 1000 --create-home --home-dir /home/appuser --shell /bin/bash appuser && \
    sed -i 's/\r$//' /bot/run.sh && chmod 0755 /bot/run.sh && \
    mkdir -p /bot/downloads /bot/dump /bot/encode /bot/minfo /bot/mux /bot/temp /bot/logs && \
    chown -R appuser:appuser /bot /home/appuser

USER appuser

# 6. Start bot cleanly (exec preserves PID 1 signal handling)
CMD ["bash", "run.sh"]
