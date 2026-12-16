import datetime as dt
from types import SimpleNamespace
from unittest.mock import Mock

from mozilla_bitbar_devicepool.lambdatest.wakeup import infer_owner, inspect_pool, main, make_task, run_tui

NOW = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc)


def client_with(workers, pool_activity=None, pending=(), claimed=()):
    def listing(items):
        def call(_queue, paginationHandler):
            paginationHandler({"tasks": list(items)})

        return call

    queue = SimpleNamespace(
        getTaskQueue=Mock(return_value={"lastDateActive": pool_activity}),
        listPendingTasks=listing(pending),
        listClaimedTasks=listing(claimed),
    )
    return SimpleNamespace(tc_queue=queue, get_workers=Mock(return_value=workers), tc_client_id="test")


def inspect(client):
    return inspect_pool(client, "test", NOW, dt.timedelta(days=4), dt.timedelta(hours=18))


def test_fully_idle_pool_is_due():
    result = inspect(client_with([{"lastDateActive": "2026-12-14T00:00:00Z"}]))
    assert result["due"]
    assert result["phone_due"]
    assert not result["pool_due"]


def test_recent_pool_activity_prevents_wakeup():
    assert not inspect(client_with([], "2026-12-15T23:00:00Z"))["due"]


def test_unknown_worker_timestamp_fails_closed():
    result = inspect(client_with([{"workerId": "phone"}]))
    assert result["unknown"]
    assert not result["due"]


def test_finds_pending_and_claimed_wakeups():
    task = {"taskId": "a", "task": {"metadata": {"name": "mld-wakeup:test:batch:1"}}}
    other = {"taskId": "b", "task": {"metadata": {"name": "other"}}}
    assert inspect(client_with([], pending=[task, other]))["outstanding"] == ["a"]
    assert inspect(client_with([], claimed=[task]))["outstanding"] == ["a"]


def test_wakeup_task_has_bounded_work():
    task = make_task("proj-autophone/test", "wake", "test@example.com", NOW, 2)
    assert task["payload"]["command"] == [["sleep", "60"]]
    assert task["retries"] == 0
    assert task["deadline"] == "2026-12-16T02:00:00Z"


def test_infer_owner_only_for_mozilla_ldap():
    assert infer_owner("mozilla-auth0/ad|Mozilla-LDAP|aerickson/cli-tools") == "aerickson@mozilla.com"
    assert infer_owner("project/autophone/aerickson") is None


def test_dry_run_reports_batch_without_submitting(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yml"
    config.write_text(
        "projects:\n  defaults: {}\n  alpha:\n    TC_WORKER_TYPE: alpha\n"
        "device_groups:\n  alpha:\n    phone1: null\n    phone2: null\n"
    )
    client = client_with([])
    client.tc_queue.createTask = Mock()
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.TaskclusterClient", lambda **_: client)
    assert main(["--config", str(config)]) == 0
    assert "would submit 2 concurrent sleep 60 tasks" in capsys.readouterr().out
    client.tc_queue.createTask.assert_not_called()


def test_terminal_interrupt_restores_terminal(monkeypatch):
    wrapper = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.wrapper", wrapper)
    run_tui([])
    wrapper.assert_called_once()


def test_noninteractive_interrupt_exits_cleanly(monkeypatch, capsys):
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup._main", Mock(side_effect=KeyboardInterrupt))
    assert main([]) == 130
    assert "Interrupted" in capsys.readouterr().err
