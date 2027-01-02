# Disposable isolated Savvy desktop seat.
# A headless X + D-Bus + AT-SPI desktop with the repository copied in; the
# entry command runs the live acceptance gate inside the seat and writes
# report.json + receipts.jsonl to the mounted /out directory.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash dbus dbus-x11 xvfb at-spi2-core xdotool imagemagick \
      python3 python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/savvy
COPY src ./src
COPY scripts ./scripts
ENV PYTHONPATH=/opt/savvy/src

CMD ["bash", "scripts/linux_live_gate.sh", "/out"]
