FROM debian:13-slim

# Generic browser-automation base: headful Chromium on a virtual display,
# controlled exclusively through the DevTools protocol on localhost.
RUN apt-get update && apt-get install -y --no-install-recommends \
      chromium xdotool xvfb openbox tigervnc-scraping-server \
      python3 python3-venv tzdata fonts-noto-cjk curl dbus-x11 procps socat \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir playwright pillow \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 -s /bin/bash op \
    && mkdir -p /home/op/.browser-profile /home/op/scripts /home/op/exports /home/op/local \
        /home/op/config /home/op/profiles /home/op/state /home/op/post_media \
    && chown -R op:op /home/op

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

USER op
WORKDIR /home/op
ENTRYPOINT ["/entrypoint.sh"]
