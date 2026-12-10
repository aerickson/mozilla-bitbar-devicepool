FROM debian:bookworm-slim

ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       adb ca-certificates curl default-jre-headless ffmpeg git libgtk-3-0 \
       python3 python3-venv socat unzip util-linux xauth xvfb zstd \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/gnirehtet
RUN curl --fail --silent --show-error --location \
      https://github.com/Genymobile/gnirehtet/releases/download/v2.5.1/gnirehtet-java-v2.5.1.zip \
      --output gnirehtet.zip \
    && echo '816748078fa6a304600a294a13338a06ac778bcc0e57b62d88328c7968ad2d3a  gnirehtet.zip' | sha256sum --check \
    && unzip -j gnirehtet.zip '*/gnirehtet.jar' '*/gnirehtet.apk' \
    && rm gnirehtet.zip

COPY taskcluster-v115.0.1.sha256 /tmp/taskcluster.sha256
RUN cd /tmp \
    && for binary in generic-worker-insecure livelog taskcluster-proxy; do \
         asset="$binary-linux-$TARGETARCH"; \
         curl --fail --silent --show-error --location \
           "https://github.com/taskcluster/taskcluster/releases/download/v115.0.1/$asset" --output "$asset" \
         && grep "  $asset\$" taskcluster.sha256 | sha256sum --check \
         && install -m 0755 "$asset" "/usr/local/bin/${binary%-insecure}" \
         && rm "$asset" || exit 1; \
       done \
    && rm taskcluster.sha256 \
    && useradd --create-home --home-dir /builds/worker --shell /bin/bash worker \
    && python3 -m venv /opt/task-runtime \
    && /opt/task-runtime/bin/pip install --no-cache-dir mercurial==7.2.6

ENV PATH="/opt/task-runtime/bin:$PATH"
COPY run.sh run-worker.sh /usr/local/lib/devicepool/
ENTRYPOINT ["sh", "/usr/local/lib/devicepool/run.sh"]
