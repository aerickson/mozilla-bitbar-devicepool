from unittest.mock import Mock

import pytest
import requests
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool import test_run_manager_local as mmd

LAUNCH_URL = "http://127.0.0.1:8080/start"
STATUS_URL = "http://127.0.0.1:8080/v1/devices"


def device(pool=mmd.DEFAULT_POOL, state="ready"):
    return {"serial": "USB123", "pool": pool, "state": state}


@pytest.fixture
def services(monkeypatch):
    client = Mock()
    client.get_pending_tasks.return_value = 1
    get = Mock()
    get.return_value.status_code = 200
    get.return_value.json.return_value = {"devices": [device()]}
    post = Mock()
    monkeypatch.setattr(mmd, "TaskclusterClient", lambda: client)
    monkeypatch.setattr(mmd.requests, "get", get)
    monkeypatch.setattr(mmd.requests, "post", post)
    return client, post


@pytest.mark.parametrize(("flag", "pending"), [("--debug", 0), ("--debug", 1), ("--dry-run", 1)])
def test_debug_checks_readiness_without_launching(services, caplog, flag, pending):
    client, post = services
    client.get_pending_tasks.return_value = pending
    with caplog.at_level("INFO"):
        assert mmd.main(["--once", flag]) == 0

    client.get_pending_tasks.assert_called_once_with("proj-autophone", "gecko-t-self-hosted-test-1")
    mmd.requests.get.assert_called_once_with(
        "http://127.0.0.1:28480/v1/devices", timeout=mmd.DEVICE_STATUS_TIMEOUT, allow_redirects=False
    )
    post.assert_not_called()
    assert ("would request a worker launch" if pending else "ready phone; no launch needed") in caplog.text


def test_debug_reports_an_unavailable_phone_without_launching(services, caplog):
    _, post = services
    mmd.requests.get.return_value.json.return_value = {"devices": [device(state="offline")]}

    assert mmd.main(["--once", "--debug"]) == 0
    post.assert_not_called()
    assert "no ready phones, waiting" in caplog.text


def test_default_config_routes_each_pool_to_its_launcher(services, monkeypatch, tmp_path):
    client, post = services
    client.get_pending_tasks.side_effect = [TaskclusterFailure("unavailable"), 2, 1]
    mmd.requests.get.return_value.json.side_effect = [
        {"devices": [device("example/test-2")]},
        {"devices": [device("example/test-3")]},
    ]
    post.return_value.status_code = 202
    config = tmp_path / "mmd.yml"
    config.write_text(
        "poll_interval_seconds: 5\n"
        "pools:\n"
        "  example/test-1:\n"
        "    launch_url: http://127.0.0.1:8081/start\n"
        "  example/test-2:\n"
        "    launch_url: http://127.0.0.1:8082/start\n"
        "    post: [reboot]\n"
        "  example/test-3:\n"
        "    launch_url: http://127.0.0.1:8083/start\n"
        "    post: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mmd, "DEFAULT_CONFIG", config)
    wait = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(mmd.time, "sleep", wait)

    assert mmd.main([]) == 0
    assert [call.args for call in client.get_pending_tasks.call_args_list] == [
        ("example", "test-1"),
        ("example", "test-2"),
        ("example", "test-3"),
    ]
    assert [call.args[0] for call in post.call_args_list] == [
        "http://127.0.0.1:8082/start",
        "http://127.0.0.1:8083/start",
    ]
    assert [call.kwargs["json"] for call in post.call_args_list] == [{"post": ["reboot"]}, {"post": []}]
    assert [call.args[0] for call in mmd.requests.get.call_args_list] == [
        "http://127.0.0.1:8082/v1/devices",
        "http://127.0.0.1:8083/v1/devices",
    ]
    wait.assert_called_once_with(5)


def test_pool_override_does_not_launch_a_different_pool(services, tmp_path):
    client, post = services
    config = tmp_path / "mmd.yml"
    config.write_text(f"pools:\n  example/test-1:\n    launch_url: {LAUNCH_URL}\n", encoding="utf-8")

    assert mmd.main(["--config", str(config), "--pool", "example/test-2", "--once"]) == 0
    client.get_pending_tasks.assert_called_once_with("example", "test-2")
    post.assert_not_called()


@pytest.mark.parametrize(
    ("options", "launch_url"),
    [([], "http://127.0.0.1:28480/start"), (["--launch-url", LAUNCH_URL], LAUNCH_URL)],
)
def test_default_pool_launches_with_configured_post_policy(services, options, launch_url):
    _, post = services
    post.return_value.status_code = 202

    assert mmd.main(["--once", *options]) == 0

    post.assert_called_once_with(launch_url, timeout=mmd.LAUNCH_TIMEOUT, allow_redirects=False, json={"post": []})


@pytest.mark.parametrize(("worker_slots", "expected"), [(8, 8), (2, 2), (0, 0)])
def test_shared_launcher_uses_roster_and_host_capacity(services, tmp_path, worker_slots, expected):
    client, post = services
    client.get_pending_tasks.return_value = 8
    post.return_value.status_code = 202
    serials = [f"USB{number}" for number in range(8)]
    mmd.requests.get.return_value.json.return_value = {
        "available_worker_slots": worker_slots,
        "devices": [{"serial": serial, "state": "ready"} for serial in ["OUTSIDE_ROSTER", *serials]],
    }
    config = tmp_path / "mmd.yml"
    config.write_text(
        f"pools:\n  {mmd.DEFAULT_POOL}:\n    launch_url: {LAUNCH_URL}\n    post: []\n"
        f"    device_serials: [{', '.join(serials)}]\n",
        encoding="utf-8",
    )

    assert mmd.main(["--config", str(config), "--once"]) == 0
    assert [call.kwargs["json"] for call in post.call_args_list] == [
        {"post": [], "pool": mmd.DEFAULT_POOL, "device_serial": serial} for serial in serials[:expected]
    ]


@pytest.mark.parametrize("policy", ["reboot", "null", "[reboot, reboot]", "[adb shell reboot]"])
def test_invalid_post_policy_is_rejected(services, tmp_path, capsys, policy):
    client, post = services
    config = tmp_path / "mmd.yml"
    config.write_text(f"pools:\n  example/pilot:\n    post: {policy}\n", encoding="utf-8")

    with pytest.raises(SystemExit) as error:
        mmd.main(["--config", str(config), "--once"])

    assert error.value.code == 2
    assert "post must be [] or [reboot]" in capsys.readouterr().err
    client.get_pending_tasks.assert_not_called()
    post.assert_not_called()


def test_config_rejects_a_shared_launcher(services, tmp_path, capsys):
    client, post = services
    config = tmp_path / "mmd.yml"
    config.write_text(
        f"pools:\n  example/test-1:\n    launch_url: {LAUNCH_URL}\n  example/test-2:\n    launch_url: {LAUNCH_URL}\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as error:
        mmd.main(["--config", str(config), "--once"])

    assert error.value.code == 2
    assert "each active pool needs its own launcher URL" in capsys.readouterr().err
    client.get_pending_tasks.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize("pending", [0, -1, True, "1"])
def test_only_valid_pending_work_can_launch(services, pending):
    client, post = services
    client.get_pending_tasks.return_value = pending

    assert mmd.main(["--once", "--launch-url", LAUNCH_URL]) == (0 if pending == 0 else 1)
    mmd.requests.get.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize(
    ("status", "expected_exit", "message"),
    [
        (202, 0, "worker launch accepted"),
        (409, 0, "phone already occupied"),
        (302, 1, "launcher returned HTTP 302"),
        (503, 1, "launcher returned HTTP 503"),
    ],
)
def test_launch_result(services, caplog, status, expected_exit, message):
    client, post = services
    mmd.requests.get.return_value.json.return_value = {"devices": [device("example/pilot")]}
    post.return_value.status_code = status
    with caplog.at_level("INFO"):
        assert mmd.main(["--once", "--pool", "example/pilot", "--launch-url", LAUNCH_URL]) == expected_exit

    client.get_pending_tasks.assert_called_once_with("example", "pilot")
    mmd.requests.get.assert_called_once_with(STATUS_URL, timeout=mmd.DEVICE_STATUS_TIMEOUT, allow_redirects=False)
    post.assert_called_once_with(LAUNCH_URL, timeout=mmd.LAUNCH_TIMEOUT, allow_redirects=False)
    assert message in caplog.text


def test_polling_retries_queue_failures_before_launching(services, monkeypatch):
    client, post = services
    client.get_pending_tasks.side_effect = [TaskclusterFailure("unavailable"), 2]
    post.return_value.status_code = 202
    wait = Mock(side_effect=[None, KeyboardInterrupt])
    monkeypatch.setattr(mmd.time, "sleep", wait)

    assert mmd.main(["--interval", "5", "--launch-url", LAUNCH_URL]) == 0
    post.assert_called_once()
    assert wait.call_count == 2


def test_unreachable_launcher_exits_nonzero(services, caplog):
    _, post = services
    post.side_effect = requests.Timeout("launcher timed out")

    assert mmd.main(["--once", "--launch-url", LAUNCH_URL]) == 1
    assert "launcher request failed" in caplog.text


@pytest.mark.parametrize(
    "devices",
    [
        [],
        [device(state="busy")],
        [device(state="offline")],
        [device(state="recovering")],
        [device(state="quarantined"), device(pool="example/another-pool")],
        [device(pool=None)],
    ],
)
def test_poll_backs_off_when_no_matching_phone_is_ready(services, caplog, devices):
    _, post = services
    mmd.requests.get.return_value.json.return_value = {"devices": devices}

    assert mmd.main(["--once", "--launch-url", LAUNCH_URL]) == 0
    post.assert_not_called()
    assert "no ready phones, waiting" in caplog.text


@pytest.mark.parametrize(
    ("status", "payload"), [(404, {}), (503, {}), (200, {"devices": [{}]}), (200, {"devices": None})]
)
def test_device_state_failure_blocks_launch(services, caplog, status, payload):
    _, post = services
    mmd.requests.get.return_value.status_code = status
    mmd.requests.get.return_value.json.return_value = payload

    assert mmd.main(["--once", "--launch-url", LAUNCH_URL]) == 1
    post.assert_not_called()
    assert "device state check failed" in caplog.text


def test_poll_retries_device_state_before_launching(services, monkeypatch):
    _, post = services
    response = mmd.requests.get.return_value
    mmd.requests.get.side_effect = [requests.Timeout("status timed out"), response]
    post.return_value.status_code = 202
    monkeypatch.setattr(mmd.time, "sleep", Mock(side_effect=[None, KeyboardInterrupt]))

    assert mmd.main(["--interval", "5", "--launch-url", LAUNCH_URL]) == 0
    assert mmd.requests.get.call_count == 2
    post.assert_called_once()
