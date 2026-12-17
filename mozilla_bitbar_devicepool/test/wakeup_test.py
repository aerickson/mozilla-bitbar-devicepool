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
    assert "runs no tests" in task["metadata"]["description"]
    assert "README.lt.md#idle-pool-wake-up-experimental" in task["metadata"]["description"]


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
    assert "would submit 2 concurrent sleep 60 tasks (no activity record)" in capsys.readouterr().out
    client.tc_queue.createTask.assert_not_called()


def test_pool_report_shows_human_readable_activity_ages(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yml"
    config.write_text(
        "projects:\n  defaults: {}\n  alpha:\n    TC_WORKER_TYPE: alpha\ndevice_groups:\n  alpha:\n    phone1: null\n"
    )
    recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10, seconds=10)).isoformat()
    client = client_with([{"workerId": "phone1", "lastDateActive": recent}], recent)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.TaskclusterClient", lambda **_: client)
    assert main(["--config", str(config)]) == 0
    assert "pool activity=10m ago, worker activity=10m ago" in capsys.readouterr().out


def test_due_pool_reports_how_far_past_cutoff(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yml"
    config.write_text(
        "projects:\n  defaults: {}\n  alpha:\n    TC_WORKER_TYPE: alpha\ndevice_groups:\n  alpha:\n    phone1: null\n"
    )
    last_seen = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=18, minutes=7, seconds=10)).isoformat()
    client = client_with([{"workerId": "phone1", "lastDateActive": last_seen}], last_seen)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.TaskclusterClient", lambda **_: client)
    assert main(["--config", str(config)]) == 0
    assert "would submit 1 concurrent sleep 60 tasks (7m past 18h cutoff)" in capsys.readouterr().out


def test_manual_wake_bypasses_recent_activity(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yml"
    config.write_text(
        "projects:\n  defaults: {}\n  alpha:\n    TC_WORKER_TYPE: alpha\n"
        "device_groups:\n  alpha:\n    phone1: null\n    phone2: null\n"
    )
    recent = dt.datetime.now(dt.timezone.utc).isoformat()
    client = client_with([{"lastDateActive": recent}], recent)
    client.tc_queue.createTask = Mock()
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.TaskclusterClient", lambda **_: client)
    args = ["--config", str(config), "--pool", "alpha", "--manual", "--execute", "--owner", "test@example.com"]
    assert main(args) == 0
    assert client.tc_queue.createTask.call_count == 2
    output = capsys.readouterr().out
    assert "submitted" in output
    assert "(manual wake)" in output


def test_partial_counts_only_configured_workers(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yml"
    config.write_text(
        "projects:\n  defaults: {}\n  alpha:\n    TC_WORKER_TYPE: alpha\n"
        "device_groups:\n  alpha:\n    phone1: null\n    phone2: null\n"
    )
    recent = dt.datetime.now(dt.timezone.utc).isoformat()
    workers = [{"workerId": "phone1", "lastDateActive": recent}, {"workerId": "old", "lastDateActive": recent}]
    monkeypatch.setattr(
        "mozilla_bitbar_devicepool.lambdatest.wakeup.TaskclusterClient", lambda **_: client_with(workers, recent)
    )
    assert main(["--config", str(config)]) == 0
    output = capsys.readouterr().out
    assert "alpha: 2 configured, 1 visible; [PARTIAL]" in output
    assert "skip: pool has recent worker activity (incomplete visibility)" in output


def test_manual_wake_does_not_bypass_existing_work(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yml"
    config.write_text(
        "projects:\n  defaults: {}\n  alpha:\n    TC_WORKER_TYPE: alpha\ndevice_groups:\n  alpha:\n    phone1: null\n"
    )
    task = {"taskId": "other", "task": {"metadata": {"name": "normal work"}}}
    client = client_with([], pending=[task])
    client.tc_queue.createTask = Mock()
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.TaskclusterClient", lambda **_: client)
    args = ["--config", str(config), "--pool", "alpha", "--manual", "--execute", "--owner", "test@example.com"]
    assert main(args) == 0
    assert "other tasks pending or claimed" in capsys.readouterr().out
    client.tc_queue.createTask.assert_not_called()


def test_refresh_reports_worker_for_tracked_task(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yml"
    config.write_text("projects:\n  defaults: {}\ndevice_groups: {}\n")
    client = client_with([])
    client.tc_queue.status = Mock(return_value={"status": {"state": "running", "runs": [{"workerId": "phone1"}]}})
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.TaskclusterClient", lambda **_: client)
    assert main(["--config", str(config), "--task-status", "alpha", "task1", "--task-status", "beta", "task2"]) == 0
    output = capsys.readouterr().out
    assert "Tracked wake-up tasks: alpha\n  task1: running worker=phone1" in output
    assert "Tracked wake-up tasks: beta\n  task2: running worker=phone1" in output


def test_terminal_interrupt_restores_terminal(monkeypatch):
    wrapper = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.wrapper", wrapper)
    run_tui([])
    wrapper.assert_called_once()


def test_tui_manual_wake_targets_selected_pool(monkeypatch):
    window = Mock()
    window.getmaxyx.return_value = (30, 100)
    window.getch.side_effect = [ord("w"), ord("y"), ord("r"), ord("q")]
    calls = []

    def fake_main(args, progress=None):
        calls.append(args)
        if progress:
            progress("alpha: checking workers...")
        print("alpha: 4 configured, 1 visible; pool activity=recent")
        if "--manual" in args:
            print("  submitted task1 mld-wakeup:alpha:batch:1")
        else:
            print("beta: 2 configured, 2 visible; pool activity=recent")
        return 0

    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup._main", fake_main)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.wrapper", lambda screen: screen(window))
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.curs_set", lambda _: None)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.has_colors", lambda: False)
    run_tui([])
    assert calls[1] == ["--no-tui", "--execute", "--pool", "alpha", "--manual"]
    assert calls[2] == ["--no-tui", "--task-status", "alpha", "task1"]
    drawn = [call.args[2] for call in window.addnstr.call_args_list if len(call.args) >= 3]
    assert sum("beta: 2 configured" in line for line in drawn) == 3
    assert any("1 task submitted for alpha; press r" in line for line in drawn)
    assert any("alpha: checking workers..." in line for line in drawn)


def test_noninteractive_interrupt_exits_cleanly(monkeypatch, capsys):
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup._main", Mock(side_effect=KeyboardInterrupt))
    assert main([]) == 130
    assert "Interrupted" in capsys.readouterr().err


def test_tui_refreshes_automatically_without_submitting(monkeypatch):
    window = Mock()
    window.getmaxyx.return_value = (30, 100)
    window.getch.side_effect = [-1, ord("q")]
    calls = []

    def fake_main(args, progress=None):
        calls.append(args)
        return 0

    ticks = iter(range(100))
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.time.monotonic", lambda: next(ticks))
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup._main", fake_main)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.wrapper", lambda screen: screen(window))
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.curs_set", lambda _: None)
    monkeypatch.setattr("mozilla_bitbar_devicepool.lambdatest.wakeup.curses.has_colors", lambda: False)
    run_tui([], refresh_seconds=1)
    assert calls == [["--no-tui"], ["--no-tui"]]
