import errno
import json
import runpy
import stat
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


def test_port_in_use_suggests_override(launcher, monkeypatch, capsys):
    server = Mock(side_effect=OSError(errno.EADDRINUSE, "Address already in use"))
    monkeypatch.setitem(launcher.__globals__, "HTTPServer", server)

    with pytest.raises(SystemExit) as error:
        launcher(["--serial", "USB123"])

    assert error.value.code == 1
    assert "Launcher port 28480 on 127.0.0.1 is in use. Choose another port with --port." in capsys.readouterr().err
