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


def test_recovered_batch_blocks_other_pools(monkeypatch):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(side_effect=[observation(outstanding=["existing"]), observation()]))
    service.client.tc_queue.status.return_value = {"status": {"state": "running", "runs": []}}
    service.check(NOW + dt.timedelta(hours=4))
    service.client.tc_queue.createTask.assert_not_called()
    assert service.batches == {"alpha": {"existing"}}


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


def test_any_scan_failure_blocks_all_submissions(monkeypatch):
    service = scheduler()
    monkeypatch.setattr(ws, "inspect_pool", Mock(side_effect=[requests.ConnectionError("offline"), observation()]))
    service.check(NOW + dt.timedelta(hours=4))
    service.client.tc_queue.createTask.assert_not_called()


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
