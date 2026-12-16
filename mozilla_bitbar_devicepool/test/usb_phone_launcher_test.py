import errno
import json
import runpy
import stat
import subprocess
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

LAUNCHER = Path(__file__).resolve().parents[2] / "poc" / "usb-phone" / "launcher.py"


@pytest.fixture
def launcher(monkeypatch):
    main = runpy.run_path(str(LAUNCHER))["main"]
    for name in main.__globals__["WORKER_CREDENTIAL_ENV"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("MMD_DEVICE_SERIAL", raising=False)
    return main


@pytest.fixture
def device_request(launcher):
    handler = launcher.__globals__["Launcher"]
    request = object.__new__(handler)
    request.path = "/v1/devices"
    request.server = SimpleNamespace(server_port=28480)
    request.headers = {"Host": "127.0.0.1:28480"}
    request.respond = Mock()
    request.serial = "USB123"
    request.pool = "proj-autophone/gecko-t-self-hosted-test-1"
    request.host_adb = True
    request.usb_device = None
    request.recovery_directory = None
    request.reboot_after_task = False
    return request


def set_launch_body(request, payload):
    body = json.dumps(payload).encode()
    request.headers.update({"Content-Type": "application/json", "Content-Length": str(len(body))})
    request.rfile = BytesIO(body)


@pytest.mark.parametrize(
    ("docker_output", "adb_output", "android_state", "state"),
    [
        ("devicepool-usb-phone\n", None, None, "busy"),
        ("", "List of devices attached\nUSB123\tdevice\n", "1\nRUNNING_UNLOCKED\n", "ready"),
        ("", "List of devices attached\nUSB123\tdevice\n", "1\nRUNNING_LOCKED\n", "recovering"),
        ("", "List of devices attached\nUSB123\tdevice\n", "", "recovering"),
        ("", "List of devices attached\nUSB123\tunauthorized\nOTHER\tdevice\n", None, "offline"),
    ],
)
def test_devices_report_container_and_mac_adb_state(
    device_request, monkeypatch, docker_output, adb_output, android_state, state
):
    results = [SimpleNamespace(stdout=docker_output)]
    if adb_output is not None:
        results.append(SimpleNamespace(stdout=adb_output))
    if android_state is not None:
        results.append(SimpleNamespace(stdout=android_state))
    run = Mock(side_effect=results)
    monkeypatch.setattr(subprocess, "run", run)

    device_request.do_GET()

    device_request.respond.assert_called_once_with(
        200, devices=[{"serial": "USB123", "pool": "proj-autophone/gecko-t-self-hosted-test-1", "state": state}]
    )
    commands = [call.args[0] for call in run.call_args_list]
    assert commands[0][:2] == ["docker", "ps"]
    expected_adb = []
    if adb_output is not None:
        expected_adb.append(["adb", "devices"])
    if android_state is not None:
        expected_adb.append(
            [
                "adb",
                "-s",
                "USB123",
                "shell",
                'getprop sys.boot_completed; am get-started-user-state "$(am get-current-user)"',
            ]
        )
    assert commands[1:] == expected_adb


@pytest.mark.parametrize(("present", "state"), [(True, "ready"), (False, "offline")])
def test_devices_report_linux_usb_presence(device_request, launcher, monkeypatch, tmp_path, present, state):
    device_request.host_adb = False
    usb_node = tmp_path / "device-node"
    if present:
        usb_node.touch()
    monkeypatch.setitem(launcher.__globals__, "find_usb_device", lambda serial: str(usb_node))
    monkeypatch.setattr(subprocess, "run", Mock(return_value=SimpleNamespace(stdout="")))

    device_request.do_GET()

    assert device_request.respond.call_args.kwargs["devices"][0]["state"] == state


def test_devices_reports_unavailable_when_docker_cannot_be_checked(device_request, monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired(["docker"], 5)))

    device_request.do_GET()

    device_request.respond.assert_called_once_with(503, error="Could not determine device state")


@pytest.mark.parametrize(
    ("marker", "container", "state"),
    [
        ("reboot-pending", "devicepool-usb-phone\n", "recovering"),
        ("reboot-pending", "", "quarantined"),
        ("quarantined", "", "quarantined"),
    ],
)
def test_reboot_reservation_controls_device_state_and_blocks_launch(
    device_request, monkeypatch, tmp_path, marker, container, state
):
    device_request.recovery_directory = tmp_path
    (tmp_path / marker).touch()
    run = Mock(return_value=SimpleNamespace(stdout=container))
    monkeypatch.setattr(subprocess, "run", run)

    device_request.do_GET()
    device = device_request.respond.call_args.kwargs["devices"][0]
    assert device["state"] == state
    if state == "quarantined":
        assert device["reason"] == "Android reboot recovery has not been verified"

    device_request.path = "/start"
    device_request.respond.reset_mock()
    device_request.do_POST()
    device_request.respond.assert_called_once_with(409, error="The phone still has a reboot recovery reservation")
    run.assert_called_once()


@pytest.mark.parametrize(
    ("manual_default", "policy", "mount_recovery"),
    [
        (False, None, False),
        (True, None, True),
        (False, ["reboot"], True),
        (True, [], False),
    ],
)
def test_start_applies_requested_post_policy(
    device_request, monkeypatch, tmp_path, manual_default, policy, mount_recovery
):
    device_request.path = "/start"
    device_request.docker_command = ["docker", "run"]
    device_request.recovery_directory = tmp_path / "recovery"
    device_request.reboot_after_task = manual_default
    if policy is not None:
        set_launch_body(device_request, {"post": policy})
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="container"))
    monkeypatch.setattr(subprocess, "run", run)

    device_request.do_POST()

    device_request.respond.assert_called_once_with(202, container_id="container")
    command = run.call_args.args[0]
    assert any("target=/run/devicepool-recovery" in item for item in command) is mount_recovery
    assert device_request.recovery_directory.exists() is mount_recovery


@pytest.mark.parametrize("payload", [{"post": "reboot"}, {"post": ["adb reboot"]}, {"serial": "USB123"}])
def test_start_rejects_invalid_post_requests(device_request, monkeypatch, payload):
    device_request.path = "/start"
    set_launch_body(device_request, payload)
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)

    device_request.do_POST()

    assert device_request.respond.call_args.args == (400,)
    run.assert_not_called()


def test_start_rejects_post_reboot_on_direct_usb(device_request, monkeypatch):
    device_request.path = "/start"
    device_request.host_adb = False
    set_launch_body(device_request, {"post": ["reboot"]})
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)

    device_request.do_POST()

    device_request.respond.assert_called_once_with(422, error="Post-job reboot requires Mac host ADB and a worker pool")
    run.assert_not_called()


def test_launch_mounts_private_config_generated_from_environment(launcher, monkeypatch):
    monkeypatch.setenv("MMD_WORKER_CLIENT_ID", "fake-client")
    monkeypatch.setenv("MMD_WORKER_ACCESS_TOKEN", "fake-token")
    monkeypatch.setenv("MMD_DEVICE_SERIAL", "USB123")
    config_paths = []

    def run_docker(command, *, env, **kwargs):
        assert "GNIREHTET_RELAY_PORT=28481" in command
        assert "127.0.0.1:28481:31417" in command
        mount = command[command.index("--mount") + 1]
        source, target = mount.split(",target=")
        config_path = Path(source.removeprefix("type=bind,source="))
        config_paths.append(config_path)
        assert target == "/run/devicepool-input/generic-worker.config,readonly"
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
        config = json.loads(config_path.read_text(encoding="utf-8"))
        assert config["clientId"] == "fake-client"
        assert config["accessToken"] == "fake-token"
        assert config["workerGroup"] == "device-lab"
        assert config["workerId"] == "USB123"
        assert config["workerType"] == "gecko-t-self-hosted-test-2"
        assert config["numberOfTasksToRun"] == 1
        assert "fake-token" not in " ".join(command)
        assert "MMD_WORKER_ACCESS_TOKEN" not in env
        assert "MMD_WORKER_CLIENT_ID" not in env
        return SimpleNamespace(returncode=0, stdout="container")

    class StubServer:
        def __init__(self, address, handler):
            assert address == ("127.0.0.1", 28480)
            assert handler.keywords["pool"] == "proj-autophone/gecko-t-self-hosted-test-2"
            self.server_port = address[1]
            self.handler = handler

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def serve_forever(self):
            request = object.__new__(self.handler.func)
            request.__dict__.update(self.handler.keywords)
            request.path = "/start"
            request.headers = {"Host": f"127.0.0.1:{self.server_port}"}
            request.server = self
            request.respond = Mock()
            request.do_POST()
            request.respond.assert_called_once_with(202, container_id="container")

    monkeypatch.setitem(launcher.__globals__, "HTTPServer", StubServer)
    monkeypatch.setattr(launcher.__globals__["subprocess"], "run", run_docker)

    launcher(["--host-adb", "--pool", "proj-autophone/gecko-t-self-hosted-test-2"])

    assert len(config_paths) == 1
    assert not config_paths[0].exists()


def test_partial_worker_credentials_fail_before_listening(launcher, monkeypatch, capsys):
    server = Mock()
    monkeypatch.setitem(launcher.__globals__, "HTTPServer", server)
    monkeypatch.setenv("MMD_WORKER_CLIENT_ID", "fake-client")

    with pytest.raises(SystemExit) as error:
        launcher(["--serial", "USB123"])

    assert error.value.code == 2
    assert "Set both MMD_WORKER_CLIENT_ID and MMD_WORKER_ACCESS_TOKEN" in capsys.readouterr().err
    server.assert_not_called()


@pytest.mark.parametrize("worker_limit", [2, 8])
def test_shared_launcher_uses_distinct_resources_and_enforces_host_limit(launcher, monkeypatch, tmp_path, worker_limit):
    monkeypatch.setenv("MMD_WORKER_CLIENT_ID", "fake-client")
    monkeypatch.setenv("MMD_WORKER_ACCESS_TOKEN", "fake-token")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    pool = "proj-autophone/gecko-t-self-hosted-test-1"
    serials = [f"USB{number}" for number in range(worker_limit + 1)]
    containers = []
    launched = []

    def run(command, **kwargs):
        if command[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(command, 0, "\n".join(containers), "")
        if command == ["adb", "devices"]:
            return subprocess.CompletedProcess(command, 0, "\n".join(f"{serial}\tdevice" for serial in serials), "")
        if command[0] == "adb":
            return subprocess.CompletedProcess(command, 0, "1\nRUNNING_UNLOCKED\n", "")
        assert command[:2] == ["docker", "run"]
        containers.append(command[command.index("--name") + 1])
        launched.append(command)
        return subprocess.CompletedProcess(command, 0, containers[-1], "")

    class StubServer:
        def __init__(self, address, handler):
            self.server_port = address[1]
            self.handler = handler

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def request(self, path):
            request = object.__new__(self.handler.func)
            request.__dict__.update(self.handler.keywords)
            request.path = path
            request.headers = {"Host": f"127.0.0.1:{self.server_port}"}
            request.server = self
            request.respond = Mock()
            return request

        def serve_forever(self):
            inventory = self.request("/v1/devices")
            inventory.do_GET()
            assert inventory.respond.call_args.kwargs["available_worker_slots"] == worker_limit
            assert [device["serial"] for device in inventory.respond.call_args.kwargs["devices"]] == serials
            requests = [(serials[0], 202), (serials[0], 409)]
            requests.extend((serial, 202) for serial in serials[1:worker_limit])
            requests.append((serials[-1], 409))
            for serial, status in requests:
                request = self.request("/start")
                set_launch_body(request, {"post": [], "pool": pool, "device_serial": serial})
                request.do_POST()
                assert request.respond.call_args.args == (status,)

            for port, (command, serial) in enumerate(zip(launched, serials), start=28481):
                assert f"ANDROID_SERIAL={serial}" in command
                assert f"127.0.0.1:{port}:31417" in command
                assert f"devicepool-usb-phone-{serial}-worker:/var/lib/devicepool-worker" in command

    monkeypatch.setitem(launcher.__globals__, "HTTPServer", StubServer)
    monkeypatch.setattr(subprocess, "run", run)
    options = ["--host-adb", "--max-workers", str(worker_limit)]
    for serial in serials:
        options.extend(["--serial", serial])
    launcher(options)
    assert len(launched) == worker_limit


def test_port_in_use_suggests_override(launcher, monkeypatch, capsys):
    server = Mock(side_effect=OSError(errno.EADDRINUSE, "Address already in use"))
    monkeypatch.setitem(launcher.__globals__, "HTTPServer", server)

    with pytest.raises(SystemExit) as error:
        launcher(["--serial", "USB123"])

    assert error.value.code == 1
    assert "Launcher port 28480 on 127.0.0.1 is in use. Choose another port with --port." in capsys.readouterr().err
