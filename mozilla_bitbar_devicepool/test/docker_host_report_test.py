import json
import sys
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from mozilla_bitbar_devicepool.lambdatest import docker_host_report as report


@pytest.mark.parametrize(
    "log, error",
    [
        ("""'HOST_IP': '10.146.2.47', 'DEVICE_SERIAL': 'other'""", "mismatched"),
        ("""'HOST_IP': '', 'DEVICE_SERIAL': 'phone'""", "HOST_IP missing"),
        ("""'HOST_IP': '10.146.2.47', 'HOST_IP': '10.146.2.48', 'DEVICE_SERIAL': 'phone'""", "Conflicting"),
    ],
)
def test_extract_host_ip_rejects_uncertain_placement(log, error):
    with pytest.raises(ValueError, match=error):
        report.extract_host_ip(log, "phone")


def test_uses_previous_run_when_current_run_has_no_host(monkeypatch):
    worker = {"workerGroup": "lambda", "workerId": "phone", "latestTask": {"taskId": "new", "runId": 1}}
    queue = Mock()
    queue.getWorker.return_value = {"recentTasks": [{"taskId": "old", "runId": 0}, worker["latestTask"]]}
    queue.buildUrl.side_effect = lambda _endpoint, task_id, *_args: task_id
    queue.status.side_effect = [
        {
            "status": {
                "workerType": "test-pool",
                "runs": [
                    {"runId": 0, "workerId": "another-phone", "workerGroup": "lambda", "state": "failed"},
                    {
                        "runId": 1,
                        "workerId": "phone",
                        "workerGroup": "lambda",
                        "state": "running",
                        "started": "2026-12-10T09:00:00Z",
                    },
                ],
            },
        },
        {
            "status": {
                "workerType": "test-pool",
                "runs": [
                    {
                        "runId": 0,
                        "workerId": "phone",
                        "workerGroup": "lambda",
                        "state": "completed",
                        "started": "2026-12-10T08:00:00Z",
                    },
                ],
            },
        },
    ]
    monkeypatch.setattr(report.taskcluster, "Queue", lambda _: queue)
    http = Mock()
    http.get.side_effect = [
        Mock(text="starting task"),
        Mock(text="""'HOST_IP': '10.146.2.47', 'DEVICE_SERIAL': 'phone'"""),
    ]
    monkeypatch.setattr(report.requests, "Session", lambda: nullcontext(http))

    tc = Mock()
    tc.get_workers.return_value = [worker]
    config = {"projects": {"perf": {"TC_WORKER_TYPE": "test-pool"}}, "device_groups": {"perf": ["phone"]}}
    result = report.build_report(config, {"A55": {"phone": "busy", "unknown": "active"}}, tc)

    phone, unknown = result["phones"]
    assert result["host_counts"] == {"10.146.2.47": 1}
    assert result["unverified_count"] == 1
    assert phone["latest_run"]["state"] == "running"
    assert phone["latest_run"]["url"].endswith("/new/runs/1")
    assert phone["host_evidence"][0]["url"].endswith("/old/runs/0")
    assert unknown["host"] is None


def test_old_pool_run_stays_historical_when_configured_pool_lookup_fails(monkeypatch):
    old_run = {
        "url": "https://example.org/tasks/old/runs/0",
        "host": "10.146.2.47",
        "state": "completed",
        "started": "2026-12-10T08:00:00Z",
    }
    old_worker = {"workerGroup": "lambda", "workerId": "phone"}
    tc = Mock()
    tc.get_workers.side_effect = [report.TaskclusterFailure("unavailable"), [old_worker]]
    inspect_worker = Mock(return_value={"pool": "proj-autophone/old-pool", "runs": [old_run]})
    monkeypatch.setattr(report, "inspect_worker", inspect_worker)
    config = {
        "projects": {
            "old": {"TC_WORKER_TYPE": "old-pool"},
            "new": {"TC_WORKER_TYPE": "new-pool"},
        },
        "device_groups": {"new": ["phone"]},
    }

    result = report.build_report(config, {"A55": {"phone": "active"}}, tc)

    inspect_worker.assert_called_once_with("old-pool", old_worker)
    assert result["pool_errors"] == {"new-pool": "TaskclusterFailure"}
    assert result["host_counts"] == {}
    assert result["unverified_count"] == 1
    (phone,) = result["phones"]
    assert phone["host"] is None
    assert phone["host_evidence"] == [old_run]
    assert phone["placement_issue"] == "Host evidence only from outside the configured pools"


def test_default_report_groups_all_hosts_and_keeps_unverified_phones(capsys):
    run = {"url": "https://example.org/task", "state": "running", "started": "2026-12-10T08:00:00Z"}
    sample = {
        "as_of": "2026-12-10T09:00:00+00:00",
        "host_counts": {"10.146.2.47": 2, "10.146.2.48": 1},
        "inventory_count": 4,
        "unverified_count": 1,
        "pool_errors": {},
        "phones": [
            {
                "serial": serial,
                "host": host,
                "lt_state": "busy",
                "latest_run": run,
                "host_evidence": [run] if host else [],
                "workers": [],
                "configured_pools": ["perf"],
                "placement_issue": "No matching host IP",
            }
            for serial, host in [
                ("A48", "10.146.2.48"),
                ("B47", "10.146.2.47"),
                ("C48", None),
                ("D47", "10.146.2.47"),
            ]
        ],
    }
    report.add_running_jobs(
        sample,
        {"data": [{"job_label": '["tcdp","perf","B47"]', "job_number": 123}], "incomplete_reason": "cursor stalled"},
    )
    report.print_report(sample)
    output = capsys.readouterr().out
    assert output.index("## `10.146.2.47`") < output.index("`B47`") < output.index("`D47`")
    assert output.index("`D47`") < output.index("## `10.146.2.48`") < output.index("`A48`")
    assert output.index("## Unverified placement") < output.index("`C48`")
    assert "| `B47` | busy | [running](https://example.org/task) | 123 |" in output
    assert "No matching host IP" in output
    assert "HyperExecute scan incomplete (cursor stalled)" in output


@pytest.mark.parametrize("flag", [None, "--stdout", "--json"])
@pytest.mark.parametrize("incomplete_reason", [None, "HTTP 503"])
def test_cli_output_destinations(flag, incomplete_reason, monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LT_USERNAME", "user")
    monkeypatch.setenv("LT_ACCESS_KEY", "key")
    monkeypatch.setattr(sys, "argv", ["lt_docker_host_report", *([flag] if flag else [])])
    monkeypatch.setattr(report, "ConfigurationLt", Mock())
    monkeypatch.setattr(report, "TaskclusterClient", Mock())
    status = Mock()
    status.get_running_job_scan.return_value = {"data": [], "incomplete_reason": incomplete_reason}
    monkeypatch.setattr(report, "Status", Mock(return_value=status))
    sample = {
        "as_of": "2026-12-10T09:00:00+00:00",
        "host_counts": {},
        "inventory_count": 0,
        "unverified_count": 0,
        "pool_errors": {},
        "phones": [],
    }
    monkeypatch.setattr(report, "build_report", Mock(return_value=sample))

    if flag is None:
        existing = tmp_path / "lt-docker-hosts-20261210T090000Z.md"
        existing.write_text("Earlier report", encoding="utf-8")

    assert report.main() == (1 if incomplete_reason else 0)
    stdout = capsys.readouterr().out
    if flag is None:
        saved = tmp_path / "lt-docker-hosts-20261210T090000Z-2.md"
        assert stdout == f"Saved Markdown report to {saved}\n"
        markdown = saved.read_text(encoding="utf-8")
        assert existing.read_text(encoding="utf-8") == "Earlier report"
    elif flag == "--json":
        assert list(tmp_path.iterdir()) == []
        data = json.loads(stdout)
        assert data["as_of"] == sample["as_of"]
        assert data["running_jobs_incomplete_reason"] == incomplete_reason
        return
    else:
        assert list(tmp_path.iterdir()) == []
        markdown = stdout

    assert markdown.startswith("# LambdaTest Docker host report\n")
    if incomplete_reason:
        assert f"HyperExecute scan incomplete ({incomplete_reason})" in markdown
