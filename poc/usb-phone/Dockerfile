FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends adb ca-certificates curl default-jre-headless socat unzip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/gnirehtet
RUN curl --fail --silent --show-error --location \
      https://github.com/Genymobile/gnirehtet/releases/download/v2.5.1/gnirehtet-java-v2.5.1.zip \
      --output gnirehtet.zip \
    && echo '816748078fa6a304600a294a13338a06ac778bcc0e57b62d88328c7968ad2d3a  gnirehtet.zip' | sha256sum --check \
    && unzip -j gnirehtet.zip '*/gnirehtet.jar' '*/gnirehtet.apk' \
    && rm gnirehtet.zip

COPY run.sh /usr/local/bin/usb-phone-run
ENTRYPOINT ["sh", "/usr/local/bin/usb-phone-run"]
