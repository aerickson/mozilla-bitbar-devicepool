#!/usr/bin/env bash
set -euo pipefail

relay=(java -jar /opt/gnirehtet/gnirehtet.jar)
worker_config=/run/devicepool/generic-worker.config
signing_key=/var/lib/devicepool-worker/ed25519.key
relay_pid=
worker_pid=

# shellcheck disable=SC2329 # Invoked by the EXIT trap.
cleanup() {
    if [[ -n "$worker_pid" ]]; then
        kill "$worker_pid" 2>/dev/null || true
    fi
    if [[ -n "$relay_pid" ]]; then
        kill "$relay_pid" 2>/dev/null || true
        timeout 5 "${relay[@]}" stop "$ANDROID_SERIAL" || true
    fi
}
trap 'cleanup' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

install -d -o worker -g worker -m 0700 /run/devicepool /var/lib/devicepool-worker
install -o worker -g worker -m 0600 /run/devicepool-input/generic-worker.config "$worker_config"

cd /builds/worker
export HOME=/builds/worker DEVICE_SERIAL="$ANDROID_SERIAL"
worker_user=(setpriv --reuid worker --regid worker --init-groups)
if [[ ! -f "$signing_key" ]]; then
    "${worker_user[@]}" generic-worker new-ed25519-keypair --file "$signing_key"
fi

"${relay[@]}" run "$ANDROID_SERIAL" -p "$GNIREHTET_RELAY_PORT" &
relay_pid=$!
deadline=$((SECONDS + 90))
while true; do
    if ! kill -0 "$relay_pid" 2>/dev/null; then
        echo 'Gnirehtet exited before Android networking was ready' >&2
        exit 1
    fi
    if response=$(timeout 8 adb -s "$ANDROID_SERIAL" shell '
        (printf "GET /success.txt HTTP/1.0\r\nHost: detectportal.firefox.com\r\n\r\n"; sleep 2) |
            toybox nc -w 5 detectportal.firefox.com 80
    ' 2>/dev/null) && grep -Eq '^HTTP/1\.[01] 200 ' <<< "$response" && \
        grep -qx 'success' <<< "${response//$'\r'/}"; then
        break
    fi
    if (( SECONDS >= deadline )); then
        echo 'Android did not pass the USB networking check' >&2
        exit 1
    fi
    sleep 2
done

echo 'Android networking is ready; starting Generic Worker'
"${worker_user[@]}" generic-worker run --config "$worker_config" &
worker_pid=$!
status=0
wait -n -p finished "$relay_pid" "$worker_pid" || status=$?
if [[ ${finished:-} == "$relay_pid" ]] ||
    { [[ -z ${finished:-} ]] && ! kill -0 "$relay_pid" 2>/dev/null; }; then
    echo 'Gnirehtet exited during the worker session' >&2
    exit 1
fi
if [[ -z ${finished:-} ]]; then
    wait "$worker_pid"
    exit $?
fi
exit "$status"
