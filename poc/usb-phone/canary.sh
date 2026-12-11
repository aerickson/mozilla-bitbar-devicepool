#!/usr/bin/env bash
set -euo pipefail

: "${DEVICE_SERIAL:?The worker must set DEVICE_SERIAL}"
android=(adb -s "$DEVICE_SERIAL")

print_property() {
    local value
    value=$("${android[@]}" shell getprop "$2")
    printf '%s: %s\n' "$1" "${value:-unavailable}"
}

mkdir -p out
{
    test "$("${android[@]}" get-state)" = device
    print_property "Manufacturer" ro.product.manufacturer
    print_property "Model" ro.product.model
    print_property "Device" ro.product.device
    print_property "Android version" ro.build.version.release
    print_property "SDK level" ro.build.version.sdk
    print_property "Security patch" ro.build.version.security_patch
    print_property "Build ID" ro.build.id
    print_property "CPU ABI" ro.product.cpu.abi
    boot_id=$("${android[@]}" shell cat /proc/sys/kernel/random/boot_id)
    test -n "$boot_id"
    printf 'Boot ID: %s\n' "$boot_id"

    airplane_mode=$("${android[@]}" shell settings get global airplane_mode_on)
    wifi_enabled=$("${android[@]}" shell settings get global wifi_on)
    printf 'Airplane mode setting: %s\nWi-Fi enabled setting: %s\n' "$airplane_mode" "$wifi_enabled"

    response=$(timeout 10 "${android[@]}" shell '
        (printf "GET /success.txt HTTP/1.0\r\nHost: detectportal.firefox.com\r\n\r\n"; sleep 2) |
            toybox nc -w 5 detectportal.firefox.com 80
    ')
    grep -Eq '^HTTP/1\.[01] 200 ' <<< "$response"
    grep -qx success <<< "${response//$'\r'/}"
    printf '%s\n' 'Android ADB and USB networking OK'
} | tee out/device-lab-canary.txt
