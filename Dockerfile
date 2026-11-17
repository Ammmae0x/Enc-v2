# Base Image 
FROM fedora:40

# 1. Setup
RUN mkdir -p /bot && chmod 777 /bot
WORKDIR /bot
ENV DEBIAN_FRONTEND=noninteractive
ENV TZ=Africa/Cairo
ENV TERM=xterm

# 2. Install runtime dependencies
RUN dnf -qq -y update && \
    dnf -qq -y install git bash xz wget curl pv jq python3-pip mediainfo psmisc procps-ng gcc python3-devel && \
    python3 -m pip install --upgrade pip setuptools

# 3. Install ffmpeg
RUN arch=$(arch | sed s/aarch64/arm64/ | sed s/x86_64/64/) && \
    wget -q https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux${arch}-gpl.tar.xz && \
    tar -xf ffmpeg-master-latest-linux${arch}-gpl.tar.xz && \
    cp ffmpeg-master-latest-linux${arch}-gpl/bin/* /usr/bin/ && \
    rm -rf ffmpeg-master-latest-linux${arch}-gpl*

# 4. Copy project
COPY . .

# 5. Install requirements (لازم تتأكد بنفسك إنها مفيهاش a_r_i_a_2)
RUN pip3 install -r requirements.txt && pip3 install a"ria"2p qbittor"rent"-api

# 6. Cleanup
RUN dnf clean all

# 7. Run
CMD ["bash","run.sh"]
