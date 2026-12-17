import datetime as dt
import logging
import threading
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


def scheduler(mode="submit"):
    queue = SimpleNamespace(createTask=Mock(), status=Mock())
    return ws.WakeupScheduler(CONFIG, mode, threading.Event(), SimpleNamespace(tc_queue=queue), NOW)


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


def test_startup_grace_and_one_pool_at_a_time(monkeypatch):
    service = scheduler()
    inspect = Mock(return_value=observation())
    monkeypatch.setattr(ws, "inspect_pool", inspect)
    service.check(NOW + dt.timedelta(hours=3))
    assert inspect.call_count == 2
    service.client.tc_queue.createTask.assert_not_called()
    service.check(NOW + dt.timedelta(hours=4))
    assert service.client.tc_queue.createTask.call_count == 2
    assert set(service.batches) == {"alpha"}
    service.client.tc_queue.status.return_value = {"status": {"state": "pending", "runs": []}}
    service.check(NOW + dt.timedelta(hours=5))
    assert service.client.tc_queue.createTask.call_count == 2


def test_log_only_does_not_submit(monkeypatch):
    service = scheduler("log-only")
    monkeypatch.setattr(ws, "inspect_pool", Mock(return_value=observation()))
    service.check(NOW + dt.timedelta(hours=4))
    service.client.tc_queue.createTask.assert_not_called()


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


def test_scheduler_logs_specific_skip_reasons(monkeypatch, caplog):
    service = scheduler("log-only")
    monkeypatch.setattr(
        ws,
        "inspect_pool",
        Mock(side_effect=[observation(queued_work=3), observation(due=False)]),
    )
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=4))
    assert "alpha    : skipped: 3 pending/claimed" in caplog.text
    assert "beta     : skipped: recent activity" in caplog.text
    pool_logs = [r.getMessage() for r in caplog.records if ": skipped:" in r.getMessage()]
    assert len(pool_logs) == 2
    assert all("pool=" in line and "pool_due=" in line for line in pool_logs)
    assert pool_logs[0].index("pool=") == pool_logs[1].index("pool=")
    assert pool_logs[0].index("worker=") == pool_logs[1].index("worker=")


def test_long_wakeup_decision_is_not_truncated(caplog):
    decision = "skipped: worker activity is unknown"
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        ws.log_pool_decision("alpha", observation(), decision, NOW)
    assert decision in caplog.text


def test_recovered_batch_blocks_other_pools(monkeypatch, caplog):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(side_effect=[observation(outstanding=["existing"]), observation()]))
    service.client.tc_queue.status.return_value = {"status": {"state": "running", "runs": []}}
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=4))
    service.client.tc_queue.createTask.assert_not_called()
    assert service.batches == {"alpha": {"existing"}}
    assert "beta     : skipped: another wake-up batch is outstanding," in caplog.text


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


def test_any_scan_failure_blocks_all_submissions(monkeypatch, caplog):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(side_effect=[requests.ConnectionError("offline"), observation()]))
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        service.check(NOW + dt.timedelta(hours=4))
    service.client.tc_queue.createTask.assert_not_called()
    assert "beta     : skipped: another pool could not be inspected," in caplog.text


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
    service.check(start)
    assert len(service.batches["alpha"]) == 1
    service.client.tc_queue.status.side_effect = TaskclusterRestFailure("not found", None, status_code=404)
    service.check(start + dt.timedelta(hours=1))
    assert service.batches
    service.check(start + dt.timedelta(hours=3))
    assert not service.batches
    assert service.cooldown_until["alpha"] == start + dt.timedelta(hours=3) + ws.FAILURE_COOLDOWN
