"""Run a one-phone PoC with Docker and an attached Android device."""

import argparse
import json
import re
import subprocess
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONTAINER = "devicepool-usb-phone"
IMAGE = "devicepool-usb-phone:poc"
WORKER_CONFIG_TARGET = "/run/devicepool-input/generic-worker.config"
WORKER_SIGNING_KEY = "/var/lib/devicepool-worker/ed25519.key"


def find_usb_device(serial, sysfs=Path("/sys/bus/usb/devices")):
    matches = [file.parent for file in sysfs.glob("*/serial") if file.read_text().strip() == serial]
    if len(matches) != 1:
        raise ValueError("Expected one USB device with the configured serial on the Linux Docker host")
    device = matches[0]
    bus = int((device / "busnum").read_text())
    number = int((device / "devnum").read_text())
    return f"/dev/bus/usb/{bus:03}/{number:03}"


class Launcher(BaseHTTPRequestHandler):
    def __init__(self, *args, docker_command, usb_device, serial, host_adb):
        self.docker_command = docker_command
        self.usb_device = usb_device
        self.serial = serial
        self.host_adb = host_adb
        super().__init__(*args)

    def respond(self, status, **data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if self.path != "/start":
            self.respond(HTTPStatus.NOT_FOUND, error="Use POST /start")
            return
        if self.headers.get("Origin") or self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.respond(HTTPStatus.FORBIDDEN, error="Use the local command-line endpoint")
            return
        if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
            self.respond(HTTPStatus.BAD_REQUEST, error="The request takes no body")
            return

        try:
            if self.host_adb:
                options = [
                    "--env",
                    "ADB_SERVER_SOCKET=tcp:host.docker.internal:5037",
                    "--publish",
                    "127.0.0.1:31416:31417",
                ]
            else:
                device = self.usb_device or find_usb_device(self.serial)
                options = ["--device", device, "--volume", "devicepool-usb-phone-adb:/root/.android"]
            command = [*self.docker_command, *options, IMAGE]
            launch = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, error=str(exc))
            return

        if launch.returncode == 0:
            self.respond(HTTPStatus.ACCEPTED, container_id=launch.stdout.strip())
        elif "container name" in launch.stderr and "already in use" in launch.stderr:
            self.respond(HTTPStatus.CONFLICT, error="A container already holds the phone")
        else:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, error=launch.stderr.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True, help="Android USB serial")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--usb-device", help="Override automatic USB node lookup on the Linux Docker host")
    transport.add_argument("--host-adb", action="store_true", help="Connect to macOS ADB through Docker Desktop")
    parser.add_argument("--worker-config", type=Path, help="Mount a standalone Generic Worker JSON config at runtime")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    if args.usb_device and not re.fullmatch(r"/dev/bus/usb/[0-9]{3}/[0-9]{3}", args.usb_device):
        parser.error("--usb-device must be a /dev/bus/usb/BBB/DDD node")

    docker_command = [
        "docker",
        "run",
        "--detach",
        "--rm",
        "--init",
        "--name",
        CONTAINER,
        "--pull=never",
        "--env",
        f"ANDROID_SERIAL={args.serial}",
    ]
    if args.worker_config is not None:
        try:
            config_path = args.worker_config.expanduser().resolve(strict=True)
            config = json.loads(config_path.read_text())
        except (OSError, ValueError) as exc:
            parser.error(f"--worker-config could not be read as JSON: {exc}")
        if not isinstance(config, dict) or not all(config.get(key) for key in ("clientId", "accessToken")):
            parser.error("--worker-config must contain the canary worker's clientId and accessToken")
        if type(config.get("numberOfTasksToRun")) is not int or config["numberOfTasksToRun"] != 1:
            parser.error("--worker-config must set numberOfTasksToRun to 1")
        if config.get("ed25519SigningKeyLocation") != WORKER_SIGNING_KEY:
            parser.error(f"--worker-config must set ed25519SigningKeyLocation to {WORKER_SIGNING_KEY}")
        docker_command.extend(
            [
                "--mount",
                f"type=bind,source={config_path},target={WORKER_CONFIG_TARGET},readonly",
                "--volume",
                "devicepool-usb-phone-worker:/var/lib/devicepool-worker",
            ]
        )

    handler = partial(
        Launcher, docker_command=docker_command, usb_device=args.usb_device, serial=args.serial, host_adb=args.host_adb
    )
    with HTTPServer(("127.0.0.1", args.port), handler) as server:
        print(f"Listening on http://127.0.0.1:{server.server_port}/start", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
