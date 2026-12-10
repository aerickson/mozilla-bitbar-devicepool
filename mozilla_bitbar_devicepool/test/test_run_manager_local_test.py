from unittest.mock import Mock

import pytest
import requests
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool import test_run_manager_local as mmd

LAUNCH_URL = "http://127.0.0.1:8080/start"


@pytest.fixture
def services(monkeypatch):
    client = Mock()
    client.get_pending_tasks.return_value = 1
    post = Mock()
    monkeypatch.setattr(mmd, "TaskclusterClient", lambda: client)
    monkeypatch.setattr(mmd.requests, "post", post)
    return client, post


def test_monitor_defaults_to_dry_run(services, caplog):
    client, post = services
    with caplog.at_level("INFO"):
        assert mmd.main(["--once"]) == 0

    client.get_pending_tasks.assert_called_once_with("proj-autophone", "gecko-t-self-hosted-test-1")
    post.assert_not_called()
    assert "would request a worker launch" in caplog.text


@pytest.mark.parametrize("pending", [0, -1, True, "1"])
def test_only_valid_pending_work_can_launch(services, pending):
    client, post = services
    client.get_pending_tasks.return_value = pending

    assert mmd.main(["--once", "--launch-url", LAUNCH_URL]) == (0 if pending == 0 else 1)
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
    post.return_value.status_code = status
    with caplog.at_level("INFO"):
        assert mmd.main(["--once", "--pool", "example/pilot", "--launch-url", LAUNCH_URL]) == expected_exit

    client.get_pending_tasks.assert_called_once_with("example", "pilot")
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
