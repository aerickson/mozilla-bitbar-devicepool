import datetime as dt
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from taskcluster.exceptions import TaskclusterRestFailure

from mozilla_bitbar_devicepool.lambdatest import wakeup_scheduler as ws
from mozilla_bitbar_devicepool.test_run_manager_lt import TestRunManagerLT

NOW = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc)
CONFIG = {
    "projects": {"alpha": {"TC_WORKER_TYPE": "alpha"}, "beta": {"TC_WORKER_TYPE": "beta"}},
    "device_groups": {"alpha": ["a", "b"], "beta": ["c"]},
}


class FakeShutdown:
    def __init__(self):
        self.elapsed = 0
        self.stopped = False
        self.waits = []

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        self.waits.append(seconds)
        self.elapsed += seconds
        return self.stopped


def scheduler(mode="submit"):
    queue = SimpleNamespace(createTask=Mock(), status=Mock())
    shutdown = FakeShutdown()
    return ws.WakeupScheduler(
        CONFIG,
        mode,
        shutdown,
        SimpleNamespace(tc_queue=queue),
        NOW,
        now_fn=lambda: NOW + dt.timedelta(hours=1, seconds=shutdown.elapsed),
        monotonic_fn=lambda: shutdown.elapsed,
    )


def observation(**kwargs):
    return {
        "outstanding": [],
        "queued_work": 0,
        "due": True,
        "pool_due": True,
        "phone_due": True,
        "latest_pool": None,
        "latest_worker": None,
        **kwargs,
    }


def test_startup_grace_and_staggered_pools(monkeypatch):
    service = scheduler()
    inspect = Mock(return_value=observation())
    monkeypatch.setattr(ws, "inspect_pool", inspect)
    service.check(NOW + dt.timedelta(minutes=30))
    assert inspect.call_count == 2
    service.client.tc_queue.createTask.assert_not_called()
    service.check(NOW + dt.timedelta(hours=1))
    assert service.client.tc_queue.createTask.call_count == 3
    assert set(service.batches) == {"alpha", "beta"}
    assert service.shutdown_event.waits == [300]
    service.client.tc_queue.status.return_value = {"status": {"state": "pending", "runs": []}}
    service.check(NOW + dt.timedelta(hours=2))
    assert service.client.tc_queue.createTask.call_count == 3


def test_log_only_reports_plan_without_waiting_or_submitting(monkeypatch, caplog):
    service = scheduler("log-only")
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(minutes=10))
    service.client.tc_queue.createTask.assert_not_called()
    assert not service.shutdown_event.waits
    assert "2 pools, 3 tasks due; would start alpha (2) in 50m (startup grace)" in caplog.text
    assert "then every 5m; last ~5m later" in caplog.text


def test_rechecks_pool_after_wait_and_skips_new_work(monkeypatch):
    service = scheduler()
    inspect = Mock(side_effect=[observation(), observation(), observation(), observation(queued_work=1)])
    monkeypatch.setattr(ws, "inspect_pool", inspect)
    service.check(NOW + dt.timedelta(hours=1))
    assert service.client.tc_queue.createTask.call_count == 2
    assert service.shutdown_event.waits == [300]
    assert set(service.batches) == {"alpha"}


def test_shutdown_interrupts_staggered_wait(monkeypatch):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))

    def stop_during_wait(_seconds):
        service.shutdown_event.stopped = True
        return True

    service.shutdown_event.wait = stop_during_wait
    service.check(NOW + dt.timedelta(hours=1))
    assert service.client.tc_queue.createTask.call_count == 2
    assert set(service.batches) == {"alpha"}


def test_scan_interval_accounts_for_staggered_work():
    service = scheduler()

    def check(_now):
        service.shutdown_event.elapsed += 900

    def wait_and_stop(seconds):
        service.shutdown_event.waits.append(seconds)
        service.shutdown_event.stopped = True
        return True

    service.check = check
    service.shutdown_event.wait = wait_and_stop
    service.run()
    assert service.shutdown_event.waits == [900]


def test_submission_failure_does_not_hold_up_another_pool(monkeypatch):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    service.client.tc_queue.createTask.side_effect = [requests.ConnectionError("offline"), None]
    service.check(NOW + dt.timedelta(hours=1))
    assert service.client.tc_queue.createTask.call_count == 2
    assert service.shutdown_event.waits == [300]
    assert set(service.batches) == {"alpha", "beta"}


def test_batch_status_failure_does_not_block_other_pool(monkeypatch):
    service = scheduler()
    service.batches["alpha"] = {"existing"}
    service.client.tc_queue.status.side_effect = requests.ConnectionError("offline")
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    service.check(NOW + dt.timedelta(hours=1))
    assert service.client.tc_queue.createTask.call_count == 1
    assert set(service.batches) == {"alpha", "beta"}


def test_incomplete_batch_emits_coverage_warning(monkeypatch, caplog):
    service = scheduler("log-only")
    service.batches["alpha"] = {"done"}
    service.client.tc_queue.status.return_value = {"status": {"state": "completed", "runs": [{"workerId": "a"}]}}
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation(due=False)))
    with caplog.at_level(logging.WARNING, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=1))
    assert "alpha: incomplete wake-up: 1/2 configured workers reached; not reached: b" in caplog.text


def test_scheduler_messages_use_mld_header(monkeypatch, caplog):
    service = scheduler("log-only")
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=4))
    assert caplog.records
    assert all(record.getMessage().startswith("[ Wake-up      ] ") for record in caplog.records)


def test_activity_ages_use_at_most_two_units():
    assert ws.format_activity(None, NOW) == "unknown"
    assert ws.format_activity(NOW - dt.timedelta(hours=10, minutes=5), NOW) == "10h 5m ago"
    assert ws.format_activity(NOW - dt.timedelta(days=2, hours=4, minutes=3), NOW) == "2d 4h ago"
    assert ws.format_activity(NOW - dt.timedelta(days=367, hours=4), NOW) == "1y 2d ago"
    assert ws.format_activity(NOW + dt.timedelta(minutes=2), NOW) == "in 2m"
    assert ws.format_remaining(NOW + dt.timedelta(seconds=1), NOW) == "1m left"
    assert ws.format_remaining(NOW + dt.timedelta(hours=1, minutes=5), NOW) == "1h 5m left"


def test_submit_mode_logs_humanized_grace_and_cooldown(monkeypatch, caplog):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    service.cooldown_until["beta"] = NOW + dt.timedelta(hours=2)
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(minutes=10))
    assert "alpha    : skip: startup grace (50m left)" in caplog.text
    assert "beta     : skip: cooldown (1h 50m left)" in caplog.text
    service.client.tc_queue.createTask.assert_not_called()


def test_scheduler_logs_specific_skip_reasons(monkeypatch, caplog):
    service = scheduler("log-only")
    monkeypatch.setattr(
        ws,
        "inspect_pool",
        Mock(side_effect=[observation(queued_work=3), observation(due=False)]),
    )
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=4))
    assert "alpha    : skip: 3 pending/claimed" in caplog.text
    assert "beta     : skip: recent activity" in caplog.text
    pool_logs = [r.getMessage() for r in caplog.records if ": skip:" in r.getMessage()]
    assert len(pool_logs) == 2
    assert all("activity={p=w: unknown}" in line and "pool_due=" in line for line in pool_logs)
    assert pool_logs[0].index("activity=") == pool_logs[1].index("activity=")
    assert pool_logs[0].index("pool_due=") == pool_logs[1].index("pool_due=")


def test_long_wakeup_decision_is_not_truncated(caplog):
    decision = "skipped: worker activity is unknown"
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        ws.log_pool_decision("alpha", observation(), decision, NOW)
    assert decision in caplog.text


def test_recovered_batch_does_not_block_other_pools(monkeypatch, caplog):
    service = scheduler()
    monkeypatch.setattr(
        ws,
        "inspect_pool",
        Mock(side_effect=[observation(outstanding=["existing"]), observation(), observation()]),
    )
    service.client.tc_queue.status.return_value = {"status": {"state": "running", "runs": []}}
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=4))
    assert service.client.tc_queue.createTask.call_count == 1
    assert service.batches["alpha"] == {"existing"}
    assert "beta     : plan: 1 tasks (no activity record)," in caplog.text


def test_due_log_explains_cutoff_and_aligns_with_recent_pool(monkeypatch, caplog):
    service = scheduler("log-only")
    now = NOW + dt.timedelta(hours=24)
    due = observation(latest_pool=now - dt.timedelta(hours=23, minutes=41))
    recent = observation(due=False, phone_due=False, latest_pool=now - dt.timedelta(minutes=6))
    monkeypatch.setattr(ws, "inspect_pool", Mock(side_effect=[due, recent]))
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(now)
    lines = [record.getMessage() for record in caplog.records if "pool_due=" in record.getMessage()]
    assert "would submit 2 tasks (5h 41m past 18h cutoff)" in lines[0]
    assert "skip: recent activity" in lines[1]
    assert lines[0].index("activity=") == lines[1].index("activity=")
    assert lines[0].index("pool_due=") == lines[1].index("pool_due=")


def test_activity_field_collapses_only_equal_timestamps():
    same = observation(latest_pool=NOW, latest_worker=NOW)
    assert ws.format_activity_field(same, NOW) == "{p=w: 0m ago}"
    different = observation(latest_pool=NOW, latest_worker=NOW - dt.timedelta(seconds=10))
    assert ws.format_activity_field(different, NOW) == "{p: 0m ago, w: 0m ago}"


def test_failed_batch_cools_down_but_allows_another_pool(monkeypatch):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    service.batches["alpha"] = {"failed"}
    service.client.tc_queue.status.return_value = {"status": {"state": "exception", "runs": []}}
    now = NOW + dt.timedelta(hours=4)
    service.check(now)
    assert service.cooldown_until["alpha"] == now + ws.FAILURE_COOLDOWN
    assert service.client.tc_queue.createTask.call_count == 1
    assert set(service.batches) == {"beta"}


def test_scan_failure_does_not_block_other_pools(monkeypatch, caplog):
    service = scheduler()
    monkeypatch.setattr(
        ws, "inspect_pool", Mock(side_effect=[requests.ConnectionError("offline"), observation(), observation()])
    )
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=4))
    assert service.client.tc_queue.createTask.call_count == 1
    assert "alpha: cannot inspect pool" in caplog.text


def test_missing_credentials_do_not_fall_back(monkeypatch):
    monkeypatch.delenv("WAKEUP_TC_CLIENT_ID", raising=False)
    monkeypatch.delenv("WAKEUP_TC_ACCESS_TOKEN", raising=False)
    with pytest.raises(ValueError, match="WAKEUP_TC_CLIENT_ID"):
        ws.wakeup_client_from_environment()


def test_invalid_mode_is_rejected_before_starting_threads(monkeypatch):
    def configure(config):
        config.config = {"global": {"wakeup_mode": "off"}}

    monkeypatch.setattr("mozilla_bitbar_devicepool.configuration_lt.ConfigurationLt.configure", configure)
    with pytest.raises(ValueError, match="global.wakeup_mode"):
        TestRunManagerLT(unit_testing_mode=True)


def test_unknown_submission_blocks_until_deadline_then_cools_down(monkeypatch):
    service = scheduler()
    service.config = {"projects": {"alpha": {"TC_WORKER_TYPE": "alpha"}}, "device_groups": {"alpha": ["a"]}}
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    service.client.tc_queue.createTask.side_effect = requests.ConnectionError("uncertain submission")
    start = NOW + dt.timedelta(hours=4)
    service.now_fn = lambda: start
    service.check(start)
    assert len(service.batches["alpha"]) == 1
    service.client.tc_queue.status.side_effect = TaskclusterRestFailure("not found", None, status_code=404)
    service.check(start + dt.timedelta(hours=1))
    assert service.batches
    service.check(start + dt.timedelta(hours=3))
    assert not service.batches
    assert service.cooldown_until["alpha"] == start + dt.timedelta(hours=3) + ws.FAILURE_COOLDOWN
