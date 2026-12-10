#!/bin/sh
set -eu

: "${ANDROID_SERIAL:?Set ANDROID_SERIAL to the spare phone serial}"

adb start-server
adb devices -l
echo "Waiting for USB ADB authorization for the configured phone"
timeout 90 adb -s "$ANDROID_SERIAL" wait-for-usb-device

export GNIREHTET_APK=/opt/gnirehtet/gnirehtet.apk
exec java -jar /opt/gnirehtet/gnirehtet.jar run "$ANDROID_SERIAL"
