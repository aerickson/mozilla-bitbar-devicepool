"""Serve Docker worker launches for Android phones attached to this host."""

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
WORKER_RECOVERY_TARGET = "/run/devicepool-recovery"
WORKER_SIGNING_KEY = "/var/lib/devicepool-worker/ed25519.key"
WORKER_CONFIG_TEMPLATE = Path(__file__).with_name("generic-worker.config.example.json")
WORKER_CREDENTIAL_ENV = ("MMD_WORKER_CLIENT_ID", "MMD_WORKER_ACCESS_TOKEN")


def configured_pool(config):
    provisioner = config.get("provisionerId")
    worker_type = config.get("workerType")
    return f"{provisioner}/{worker_type}" if provisioner and worker_type else None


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
        return config_path, configured_pool(config)

    client_id, access_token = (os.environ.get(name) for name in WORKER_CREDENTIAL_ENV)
    if not (client_id or access_token or args.pool is not None):
        return None, None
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
        return Path(worker_file.name).resolve(), configured_pool(config)


def find_usb_device(serial, sysfs=Path("/sys/bus/usb/devices")):
    matches = [file.parent for file in sysfs.glob("*/serial") if file.read_text().strip() == serial]
    if len(matches) != 1:
        raise ValueError("Expected one USB device with the configured serial on the Linux Docker host")
    device = matches[0]
    bus = int((device / "busnum").read_text())
    number = int((device / "devnum").read_text())
    return f"/dev/bus/usb/{bus:03}/{number:03}"


def run_host_command(command, timeout, *, check=False):
    env = {key: value for key, value in os.environ.items() if key not in WORKER_CREDENTIAL_ENV}
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=check, env=env)


class Launcher(BaseHTTPRequestHandler):
    timeout = 8
    devices = None
    container_name = CONTAINER
    relay_port = MAC_RELAY_PORT

    def __init__(
        self,
        *args,
        docker_command,
        usb_device,
        serial,
        host_adb,
        pool,
        recovery_directory,
        reboot_after_task,
        devices=None,
        max_workers=None,
        relay_port=MAC_RELAY_PORT,
    ):
        self.docker_command = docker_command
        self.usb_device = usb_device
        self.serial = serial
        self.host_adb = host_adb
        self.pool = pool
        self.recovery_directory = recovery_directory
        self.reboot_after_task = reboot_after_task
        self.devices = devices
        self.max_workers = max_workers
        self.relay_port = relay_port
        super().__init__(*args)

    def select_device(self, serial):
        self.serial = serial
        self.docker_command, self.pool, self.recovery_directory, self.relay_port = self.devices[serial]
        self.container_name = f"{CONTAINER}-{serial}"

    def active_containers(self):
        name_filter = f"name=^/{CONTAINER}" + ("-" if self.devices is not None else "$")
        result = run_host_command(
            ["docker", "ps", "--all", "--filter", name_filter, "--format", "{{.Names}}"],
            timeout=5,
            check=True,
        )
        return set(result.stdout.splitlines())

    def respond(self, status, **data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def is_local_request(self):
        return not self.headers.get("Origin") and self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def authorized_adb_serials(self):
        result = run_host_command(["adb", "devices"], timeout=5, check=True)
        return {parts[0] for line in result.stdout.splitlines() if (parts := line.split())[1:2] == ["device"]}

    def unreserved_device_state(self, authorized_serials=None):
        if self.host_adb:
            if authorized_serials is None:
                authorized_serials = self.authorized_adb_serials()
            if self.serial not in authorized_serials:
                return "offline"
            boot = run_host_command(
                [
                    "adb",
                    "-s",
                    self.serial,
                    "shell",
                    'getprop sys.boot_completed; am get-started-user-state "$(am get-current-user)"',
                ],
                timeout=5,
                check=True,
            )
            return "ready" if boot.stdout.splitlines() == ["1", "RUNNING_UNLOCKED"] else "recovering"

        try:
            device = self.usb_device or find_usb_device(self.serial)
        except (OSError, ValueError):
            return "offline"
        return "ready" if Path(device).exists() else "offline"

    def recovery_state(self):
        if self.recovery_directory is not None:
            if (self.recovery_directory / "quarantined").exists():
                return "quarantined"
            if (self.recovery_directory / "reboot-pending").exists():
                return "recovering"
        return None

    def do_GET(self):
        if self.path != "/v1/devices":
            self.respond(HTTPStatus.NOT_FOUND, error="Use GET /v1/devices")
            return
        if not self.is_local_request():
            self.respond(HTTPStatus.FORBIDDEN, error="Use the local command-line endpoint")
            return

        try:
            containers = self.active_containers()
            if self.devices is None:
                self.respond(HTTPStatus.OK, devices=[self.device_status(containers)])
                return
            authorized_serials = self.authorized_adb_serials() if self.host_adb else None
            devices = []
            for serial in self.devices:
                self.select_device(serial)
                devices.append(self.device_status(containers, authorized_serials))
            available = max(0, self.max_workers - len(containers))
            self.respond(HTTPStatus.OK, devices=devices, available_worker_slots=available)
        except (OSError, subprocess.SubprocessError):
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, error="Could not determine device state")

    def device_status(self, containers, authorized_serials=None):
        reserved = self.container_name in containers
        state = self.recovery_state()
        if state == "recovering" and not reserved:
            state = "quarantined"
        if state is None:
            state = "busy" if reserved else self.unreserved_device_state(authorized_serials)
        device = {"serial": self.serial, "pool": self.pool, "state": state}
        if state == "quarantined":
            device["reason"] = "Android reboot recovery has not been verified"
        return device

    def launch_request(self):
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Use Content-Length for the launch request")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 1024:
            raise ValueError("Launch request body must be at most 1024 bytes")
        if not length:
            if self.devices is not None:
                raise ValueError("Shared launcher requests must specify a device_serial and pool")
            return self.reboot_after_task, None, None
        if self.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
            raise ValueError("Launch request body must be application/json")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("Incomplete launch request body")
        launch_request = json.loads(body)
        expected_fields = {"post"} if self.devices is None else {"post", "pool", "device_serial"}
        if not isinstance(launch_request, dict) or launch_request.keys() != expected_fields:
            raise ValueError(f"Launch request must contain: {', '.join(sorted(expected_fields))}")
        if launch_request["post"] not in ([], ["reboot"]):
            raise ValueError("post must be [] or [reboot]")
        return launch_request["post"] == ["reboot"], launch_request.get("device_serial"), launch_request.get("pool")

    def do_POST(self):
        if self.path != "/start":
            self.respond(HTTPStatus.NOT_FOUND, error="Use POST /start")
            return
        if not self.is_local_request():
            self.respond(HTTPStatus.FORBIDDEN, error="Use the local command-line endpoint")
            return
        try:
            reboot, serial, pool = self.launch_request()
        except ValueError as exc:
            self.respond(HTTPStatus.BAD_REQUEST, error=str(exc))
            return
        except OSError:
            self.respond(HTTPStatus.REQUEST_TIMEOUT, error="Could not read the launch request")
            return
        if self.devices is not None:
            if not isinstance(serial, str) or serial not in self.devices:
                self.respond(HTTPStatus.BAD_REQUEST, error="Unknown device_serial")
                return
            self.select_device(serial)
            if not isinstance(pool, str) or pool != self.pool:
                self.respond(HTTPStatus.UNPROCESSABLE_ENTITY, error="Pool does not match the worker configuration")
                return
        if reboot and (not self.host_adb or self.pool is None or self.recovery_directory is None):
            self.respond(
                HTTPStatus.UNPROCESSABLE_ENTITY, error="Post-job reboot requires Mac host ADB and a worker pool"
            )
            return
        if self.recovery_state() is not None:
            self.respond(HTTPStatus.CONFLICT, error="The phone still has a reboot recovery reservation")
            return

        try:
            if self.devices is not None:
                # HTTPServer handles one request at a time. Keep the capacity check
                # and Docker reservation in the same request, including on restart.
                containers = self.active_containers()
                if len(containers) >= self.max_workers or self.device_status(containers)["state"] != "ready":
                    self.respond(HTTPStatus.CONFLICT, error="No host slot or phone is unavailable")
                    return
            if self.host_adb:
                options = [
                    "--env",
                    "ADB_SERVER_SOCKET=tcp:host.docker.internal:5037",
                    "--env",
                    f"GNIREHTET_RELAY_PORT={self.relay_port}",
                    "--publish",
                    f"127.0.0.1:{self.relay_port}:31417",
                ]
            else:
                device = self.usb_device or find_usb_device(self.serial)
                options = ["--device", device, "--volume", f"{self.container_name}-adb:/root/.android"]
            if reboot:
                self.recovery_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                options.extend(
                    ["--mount", f"type=bind,source={self.recovery_directory},target={WORKER_RECOVERY_TARGET}"]
                )
            command = [*self.docker_command, *options, IMAGE]
            launch = run_host_command(command, timeout=20)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, error=str(exc))
            return

        if launch.returncode == 0:
            self.respond(HTTPStatus.ACCEPTED, container_id=launch.stdout.strip())
        elif "container name" in launch.stderr and "already in use" in launch.stderr:
            self.respond(HTTPStatus.CONFLICT, error="A container already holds the phone")
        else:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, error=launch.stderr.strip())


def device_launch_settings(args, resources, serial, container):
    worker_args = argparse.Namespace(**vars(args))
    worker_args.serial = serial
    config_path, pool = prepare_worker_config(worker_args, resources)
    command = [
        "docker",
        "run",
        "--detach",
        "--rm",
        "--init",
        "--name",
        container,
        "--pull=never",
        "--env",
        f"ANDROID_SERIAL={serial}",
    ]
    if config_path is not None:
        command.extend(
            [
                "--mount",
                f"type=bind,source={config_path},target={WORKER_CONFIG_TARGET},readonly",
                "--volume",
                f"{container}-worker:/var/lib/devicepool-worker",
            ]
        )
    recovery_directory = None
    if re.fullmatch(r"[A-Za-z0-9_-]+", serial):
        recovery_directory = Path.home() / ".local/state/device-lab/recovery" / serial
    return command, pool, recovery_directory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", action="append", help="Attached phone serial. Repeat for a shared launcher.")
    parser.add_argument("--max-workers", type=int, help="Host worker limit for the shared launcher")
    parser.add_argument("--relay-port", type=int, default=MAC_RELAY_PORT, help="First Mac relay port")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--usb-device", help="Override automatic USB node lookup on the Linux Docker host")
    transport.add_argument("--host-adb", action="store_true", help="Connect to macOS ADB through Docker Desktop")
    worker = parser.add_mutually_exclusive_group()
    worker.add_argument("--worker-config", type=Path, help="Mount a standalone Generic Worker JSON config at runtime")
    worker.add_argument("--pool", help="Pool for env credentials (default: proj-autophone/gecko-t-self-hosted-test-1)")
    parser.add_argument(
        "--reboot-after-task", action="store_true", help="Reboot and recover the phone after each task (Mac host ADB)"
    )
    parser.add_argument("--port", type=int, default=LAUNCH_PORT, help=f"Launcher HTTP port (default: {LAUNCH_PORT})")
    args = parser.parse_args(argv)
    serials = args.serial or [os.getenv("MMD_DEVICE_SERIAL")]
    if not serials[0]:
        parser.error("Set MMD_DEVICE_SERIAL or pass --serial with the Android USB serial")
    if args.usb_device and not re.fullmatch(r"/dev/bus/usb/[0-9]{3}/[0-9]{3}", args.usb_device):
        parser.error("--usb-device must be a /dev/bus/usb/BBB/DDD node")
    shared = len(serials) > 1 or args.max_workers is not None
    if shared:
        if args.max_workers is None or args.max_workers < 1:
            parser.error("The shared launcher requires a positive --max-workers limit")
        if len(set(serials)) != len(serials) or any(not re.fullmatch(r"[A-Za-z0-9_-]+", serial) for serial in serials):
            parser.error("Shared launcher serials must be distinct and use letters, digits, hyphens, or underscores")
        if args.worker_config or args.usb_device or args.reboot_after_task:
            parser.error(
                "A shared launcher uses environment credentials, per-phone USB lookup, and request reboot policy"
            )
    if not 1 <= args.relay_port <= 65536 - len(serials):
        parser.error("Mac relay ports are out of range")
    if args.host_adb and args.relay_port <= args.port < args.relay_port + len(serials):
        parser.error("The launcher port overlaps the Mac relay ports")
    safe_serial = re.fullmatch(r"[A-Za-z0-9_-]+", serials[0])
    if args.reboot_after_task and not (args.host_adb and safe_serial):
        parser.error("--reboot-after-task requires --host-adb and an Android serial suitable for a worker ID")
    with ExitStack() as resources:
        try:
            if shared:
                devices = {
                    serial: (*device_launch_settings(args, resources, serial, f"{CONTAINER}-{serial}"), port)
                    for port, serial in enumerate(serials, args.relay_port)
                }
                if any(pool is None for _, pool, _, _ in devices.values()):
                    parser.error("The shared launcher requires worker credentials and a configured pool")
                docker_command, pool, recovery_directory, _ = devices[serials[0]]
            else:
                devices = None
                docker_command, pool, recovery_directory = device_launch_settings(
                    args, resources, serials[0], CONTAINER
                )
        except (OSError, ValueError) as exc:
            parser.error(f"Could not prepare the worker config: {exc}")
        if args.reboot_after_task and pool is None:
            parser.error("--reboot-after-task requires a Generic Worker configuration with a worker pool")
        handler = partial(
            Launcher,
            docker_command=docker_command,
            usb_device=args.usb_device,
            serial=serials[0],
            host_adb=args.host_adb,
            pool=pool,
            recovery_directory=recovery_directory,
            reboot_after_task=args.reboot_after_task,
            devices=devices,
            max_workers=args.max_workers,
            relay_port=args.relay_port,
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
