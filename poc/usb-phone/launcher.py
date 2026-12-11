"""Run a one-phone PoC with Docker and an attached Android device."""

import argparse
import errno
import json
import os
import re
import subprocess
import tempfile
from contextlib import ExitStack
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONTAINER = "devicepool-usb-phone"
IMAGE = "devicepool-usb-phone:poc"
LAUNCH_PORT = 28480
MAC_RELAY_PORT = 28481
WORKER_CONFIG_TARGET = "/run/devicepool-input/generic-worker.config"
WORKER_SIGNING_KEY = "/var/lib/devicepool-worker/ed25519.key"
WORKER_CONFIG_TEMPLATE = Path(__file__).with_name("generic-worker.config.example.json")
WORKER_CREDENTIAL_ENV = ("MMD_WORKER_CLIENT_ID", "MMD_WORKER_ACCESS_TOKEN")


def prepare_worker_config(args, resources):
    if args.worker_config is not None:
        config_path = args.worker_config.expanduser().resolve(strict=True)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or not all(config.get(key) for key in ("clientId", "accessToken")):
            raise ValueError("--worker-config must contain the canary worker's clientId and accessToken")
        if type(config.get("numberOfTasksToRun")) is not int or config["numberOfTasksToRun"] != 1:
            raise ValueError("--worker-config must set numberOfTasksToRun to 1")
        if config.get("ed25519SigningKeyLocation") != WORKER_SIGNING_KEY:
            raise ValueError(f"--worker-config must set ed25519SigningKeyLocation to {WORKER_SIGNING_KEY}")
        return config_path

    client_id, access_token = (os.environ.get(name) for name in WORKER_CREDENTIAL_ENV)
    if not (client_id or access_token or args.pool is not None):
        return None
    if not all(value and value.strip() for value in (client_id, access_token)):
        raise ValueError("Set both MMD_WORKER_CLIENT_ID and MMD_WORKER_ACCESS_TOKEN to start Generic Worker")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.serial):
        raise ValueError("The USB serial must contain only letters, digits, hyphens, and underscores for workerId")

    config = json.loads(WORKER_CONFIG_TEMPLATE.read_text(encoding="utf-8"))
    config.update(clientId=client_id, accessToken=access_token, workerId=args.serial)
    if args.pool is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", args.pool):
            raise ValueError("--pool must be a provisioner/worker-type pair")
        config["provisionerId"], config["workerType"] = args.pool.split("/")

    directory = resources.enter_context(tempfile.TemporaryDirectory(prefix="devicepool-worker-", dir="/tmp"))
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as worker_file:
        json.dump(config, worker_file)
        return Path(worker_file.name).resolve()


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
                    "--env",
                    f"GNIREHTET_RELAY_PORT={MAC_RELAY_PORT}",
                    "--publish",
                    f"127.0.0.1:{MAC_RELAY_PORT}:31417",
                ]
            else:
                device = self.usb_device or find_usb_device(self.serial)
                options = ["--device", device, "--volume", "devicepool-usb-phone-adb:/root/.android"]
            command = [*self.docker_command, *options, IMAGE]
            docker_env = {key: value for key, value in os.environ.items() if key not in WORKER_CREDENTIAL_ENV}
            launch = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False, env=docker_env)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, error=str(exc))
            return

        if launch.returncode == 0:
            self.respond(HTTPStatus.ACCEPTED, container_id=launch.stdout.strip())
        elif "container name" in launch.stderr and "already in use" in launch.stderr:
            self.respond(HTTPStatus.CONFLICT, error="A container already holds the phone")
        else:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, error=launch.stderr.strip())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default=os.getenv("MMD_DEVICE_SERIAL"), help="Override MMD_DEVICE_SERIAL")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--usb-device", help="Override automatic USB node lookup on the Linux Docker host")
    transport.add_argument("--host-adb", action="store_true", help="Connect to macOS ADB through Docker Desktop")
    worker = parser.add_mutually_exclusive_group()
    worker.add_argument("--worker-config", type=Path, help="Mount a standalone Generic Worker JSON config at runtime")
    worker.add_argument("--pool", help="Pool for env credentials (default: proj-autophone/gecko-t-self-hosted-test-1)")
    parser.add_argument("--port", type=int, default=LAUNCH_PORT, help=f"Launcher HTTP port (default: {LAUNCH_PORT})")
    args = parser.parse_args(argv)
    if not args.serial:
        parser.error("Set MMD_DEVICE_SERIAL or pass --serial with the Android USB serial")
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
    with ExitStack() as resources:
        try:
            config_path = prepare_worker_config(args, resources)
        except (OSError, ValueError) as exc:
            parser.error(f"Could not prepare the worker config: {exc}")
        if config_path is not None:
            docker_command.extend(
                [
                    "--mount",
                    f"type=bind,source={config_path},target={WORKER_CONFIG_TARGET},readonly",
                    "--volume",
                    "devicepool-usb-phone-worker:/var/lib/devicepool-worker",
                ]
            )
        handler = partial(
            Launcher,
            docker_command=docker_command,
            usb_device=args.usb_device,
            serial=args.serial,
            host_adb=args.host_adb,
        )
        try:
            server = resources.enter_context(HTTPServer(("127.0.0.1", args.port), handler))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            parser.exit(1, f"Launcher port {args.port} on 127.0.0.1 is in use. Choose another port with --port.\n")
        print(f"Listening on http://127.0.0.1:{server.server_port}/start", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
