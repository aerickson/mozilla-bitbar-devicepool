#!/bin/sh
set -eu

: "${ANDROID_SERIAL:?Set ANDROID_SERIAL to the spare phone serial}"

adb start-server
adb devices -l
echo "Waiting for USB ADB authorization for the configured phone"
timeout 90 adb -s "$ANDROID_SERIAL" wait-for-usb-device

if [ -n "${ADB_SERVER_SOCKET:-}" ]; then
    # The Mac ADB server connects to the published port. Gnirehtet listens only on container loopback.
    socat TCP4-LISTEN:31417,reuseaddr,fork TCP4:127.0.0.1:31416 &
fi

export GNIREHTET_APK=/opt/gnirehtet/gnirehtet.apk
if [ -f /run/devicepool-input/generic-worker.config ]; then
    exec bash /usr/local/lib/devicepool/run-worker.sh
fi
exec java -jar /opt/gnirehtet/gnirehtet.jar run "$ANDROID_SERIAL"
