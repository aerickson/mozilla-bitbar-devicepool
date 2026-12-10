"""Report LambdaTest phone placement from recent Taskcluster run logs."""

import argparse
import ipaddress
import json
import os
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from io import StringIO
from itertools import count
from pathlib import Path

import requests
import taskcluster
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool.configuration_lt import ConfigurationLt
from mozilla_bitbar_devicepool.lambdatest.status import Status, StatusDataUnavailable
from mozilla_bitbar_devicepool.lambdatest.util import get_device_from_job_labels, string_list_to_list
from mozilla_bitbar_devicepool.taskcluster_client import ROOT_URL, TaskclusterClient

PROVISIONER = "proj-autophone"
WORKER_GROUP = "lambda"
LOG_NAME = "public/logs/live_backing.log"
HOST_IP = re.compile(r"""['"]HOST_IP['"]\s*:\s*['"]([^'"]+)['"]""")
DEVICE_SERIAL = re.compile(r"""['"]DEVICE_SERIAL['"]\s*:\s*['"]([^'"]+)['"]""")
CONFLICTING_LOG_HOSTS = "Conflicting HOST_IP values in run log"


def extract_host_ip(log: str, serial: str) -> str:
    """Return a single IPv4 address only when the log identifies the expected phone."""
    hosts = set(HOST_IP.findall(log))
    if not hosts:
        raise ValueError("HOST_IP missing from run log")
    if set(DEVICE_SERIAL.findall(log)) != {serial}:
        raise ValueError("DEVICE_SERIAL missing or mismatched in run log")
    addresses = {str(ipaddress.IPv4Address(host)) for host in hosts}
    if len(addresses) != 1:
        raise ValueError(CONFLICTING_LOG_HOSTS)
    return addresses.pop()


def describe_error(error):
    if isinstance(error, ValueError):
        return str(error)
    code = error.response.status_code if isinstance(error, requests.HTTPError) else getattr(error, "status_code", None)
    return f"HTTP {code}" if code else type(error).__name__


def inspect_run(queue, http, worker_type, serial, reference):
    task_id = reference["taskId"]
    run_id = reference["runId"]
    evidence = {"url": f"{ROOT_URL}/tasks/{task_id}/runs/{run_id}", "host": None}
    try:
        task = queue.status(task_id)["status"]
        run = next((item for item in task["runs"] if item["runId"] == run_id), {})
        if run.get("workerId") != serial or run.get("workerGroup") != WORKER_GROUP or task["workerType"] != worker_type:
            raise ValueError("Taskcluster run does not match worker and pool")
        evidence.update(state=run["state"], started=run.get("started"))
        url = queue.buildUrl("getArtifact", task_id, str(run_id), LOG_NAME)
        log = http.get(url, timeout=(8, 22))
        log.raise_for_status()
        evidence["host"] = extract_host_ip(log.text, serial)
    except (TaskclusterFailure, requests.RequestException, ValueError) as error:
        evidence["issue"] = describe_error(error)
    return evidence


def inspect_worker(worker_type, worker):
    serial = worker["workerId"]
    result = {
        "pool": f"{PROVISIONER}/{worker_type}",
        "group": WORKER_GROUP,
        "quarantine_until": worker.get("quarantineUntil"),
        "runs": [],
    }
    queue = taskcluster.Queue({"rootUrl": ROOT_URL, "maxRetries": 2})
    try:
        details = queue.getWorker(PROVISIONER, worker_type, WORKER_GROUP, serial)
    except TaskclusterFailure as error:
        result["worker_history_issue"] = describe_error(error)
        details = {}

    # Queue returns recentTasks oldest first. Check its newest claims first and
    # include Worker Manager's latestTask in case Queue lacks the reference.
    references = list(reversed(details.get("recentTasks", [])))
    latest = worker.get("latestTask")
    if latest and latest not in references:
        references.insert(0, latest)

    matches = 0
    with requests.Session() as http:
        for reference in references:
            run = inspect_run(queue, http, worker_type, serial, reference)
            result["runs"].append(run)
            if run["host"]:
                matches += 1
                if matches == 2:
                    break
    return result


def build_report(config, inventory, tc):
    phones = {
        serial: {"serial": serial, "model": model, "lt_state": state, "workers": []}
        for model, devices in inventory.items()
        for serial, state in devices.items()
    }
    for project, devices in config["device_groups"].items():
        for serial in devices or []:
            phone = phones.setdefault(serial, {"serial": serial, "model": None, "lt_state": None, "workers": []})
            phone.setdefault("configured_pools", []).append(project)

    pool_errors = {}
    worker_types = sorted(
        {entry["TC_WORKER_TYPE"] for entry in config["projects"].values() if "TC_WORKER_TYPE" in entry}
    )
    with ThreadPoolExecutor(max_workers=10) as executor:
        scans = []
        for worker_type in worker_types:
            try:
                workers = tc.get_workers(PROVISIONER, worker_type)
            except TaskclusterFailure as error:
                pool_errors[worker_type] = describe_error(error)
                continue
            scans.extend(
                (worker["workerId"], executor.submit(inspect_worker, worker_type, worker))
                for worker in workers
                if worker["workerGroup"] == WORKER_GROUP and worker["workerId"] in phones
            )
        for serial, future in scans:
            phones[serial]["workers"].append(future.result())

    counts = Counter()
    for phone in phones.values():
        configured_worker_pools = {
            f"{PROVISIONER}/{worker_type}"
            for project in phone.get("configured_pools", [])
            if (worker_type := config["projects"].get(project, {}).get("TC_WORKER_TYPE"))
        }
        runs = [run for worker in phone["workers"] for run in worker["runs"]]
        runs.sort(key=lambda run: run.get("started") or "", reverse=True)
        evidence = [run for run in runs if run["host"]]
        hosts = {run["host"] for run in evidence}
        conflicting = len(hosts) > 1 or any(run.get("issue") == CONFLICTING_LOG_HOSTS for run in runs)
        has_current_pool_evidence = not configured_worker_pools or any(
            run["host"]
            for worker in phone["workers"]
            if worker["pool"] in configured_worker_pools
            for run in worker["runs"]
        )
        phone["latest_run"] = next((run for run in runs if "state" in run), None)
        phone["host_evidence"] = evidence
        phone["host"] = evidence[0]["host"] if evidence and has_current_pool_evidence and not conflicting else None
        if phone["host"]:
            counts[phone["host"]] += 1
        elif conflicting:
            phone["placement_issue"] = "Conflicting host IPs in recent run logs"
        elif evidence and not has_current_pool_evidence:
            phone["placement_issue"] = "Host evidence only from outside the configured pools"
        elif not phone["workers"]:
            phone["placement_issue"] = "No worker record in the listed pools"
        else:
            phone["placement_issue"] = "No matching host IP in recent run logs"

    return {
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "inventory_count": sum(len(devices) for devices in inventory.values()),
        "host_counts": dict(sorted(counts.items(), key=lambda item: ipaddress.IPv4Address(item[0]))),
        "unverified_count": len(phones) - sum(counts.values()),
        "pool_errors": pool_errors,
        "phones": sorted(phones.values(), key=lambda phone: phone["serial"]),
    }


def add_running_jobs(report, scan):
    phones = {phone["serial"]: phone for phone in report["phones"]}
    for phone in phones.values():
        phone["running_jobs"] = []
    for job in scan["data"]:
        serial = get_device_from_job_labels(string_list_to_list(job.get("job_label")), known_device_ids=phones)
        if serial and job.get("job_number") is not None:
            phones[serial]["running_jobs"].append(job["job_number"])
    report["running_jobs_incomplete_reason"] = scan["incomplete_reason"]


def run_link(run, label):
    return f"[{label}]({run['url']})"


def quarantine_label(until, snapshot):
    if not until:
        return "Unset"
    expires = datetime.fromisoformat(until.replace("Z", "+00:00"))
    state = "Active until" if expires > snapshot else "Expired"
    return f"{state} {expires:%Y-%m-%d %H:%M UTC}"


def print_report(report, *, stream=None):
    snapshot = datetime.fromisoformat(report["as_of"])
    write_line = partial(print, file=stream)
    groups = defaultdict(list)
    for phone in report["phones"]:
        groups[phone["host"]].append(phone)

    write_line("# LambdaTest Docker host report")
    write_line(
        f"\n{snapshot:%Y-%m-%d %H:%M UTC} · **{report['inventory_count']} phones in LambdaTest** · "
        f"**{sum(report['host_counts'].values())} mapped across {len(report['host_counts'])} hosts** · "
        f"**{report['unverified_count']} unverified**"
    )
    write_line("\nPlacement links point to runs that recorded both the phone serial and `HOST_IP`.")
    for pool, error in report["pool_errors"].items():
        write_line(f"\nTaskcluster pool `{pool}` could not be listed ({error}).")
    if report["running_jobs_incomplete_reason"]:
        write_line(
            f"\nHyperExecute scan incomplete ({report['running_jobs_incomplete_reason']}). "
            "A dash means the scan returned no matching job."
        )

    hosts = [report["host_filter"]] if report.get("host_filter") else report["host_counts"]
    for host in hosts:
        phones = groups[host]
        states = Counter(phone["lt_state"] or "missing from inventory" for phone in phones)
        write_line(f"\n## `{host}` · {len(phones)} {'phone' if len(phones) == 1 else 'phones'}")
        if not phones:
            continue
        write_line("\n" + ", ".join(f"{count} {state}" for state, count in sorted(states.items())))
        print_phone_table(phones, snapshot, write_line)

    if groups[None]:
        unverified = sorted(groups[None], key=lambda phone: (phone.get("configured_pools", []), phone["serial"]))
        write_line(f"\n## Unverified placement · {len(unverified)} phones")
        print_phone_table(unverified, snapshot, write_line, show_issue=True)


def print_phone_table(phones, snapshot, write_line, *, show_issue=False):
    scopes = sorted({f"`{worker['pool']}` / `{worker['group']}`" for phone in phones for worker in phone["workers"]})
    if scopes:
        write_line("\nTaskcluster pool / worker group " + ", ".join(scopes))

    columns = [
        "Phone / worker ID",
        "LambdaTest",
        "Latest Taskcluster run",
        "Running HyperExecute jobs",
        "Quarantine",
        "Host evidence (UTC)",
    ]
    if show_issue:
        columns.extend(("Configured pools", "Placement issue"))
    write_line("\n| " + " | ".join(columns) + " |")
    write_line("| " + " | ".join(["---"] * len(columns)) + " |")
    for phone in phones:
        run = phone["latest_run"]
        jobs = ", ".join(str(number) for number in phone["running_jobs"])
        quarantines = []
        for worker in phone["workers"]:
            quarantine = quarantine_label(worker["quarantine_until"], snapshot)
            if len(scopes) > 1:
                quarantine = f"`{worker['pool']}` / `{worker['group']}` {quarantine}"
            quarantines.append(quarantine)
        evidence = []
        for observed in phone["host_evidence"]:
            started = observed["started"]
            label = datetime.fromisoformat(started.replace("Z", "+00:00")).strftime("%b %d %H:%M") if started else "run"
            if show_issue:
                label = f"{observed['host']} {label}"
            evidence.append(run_link(observed, label))
        row = [
            f"`{phone['serial']}`",
            phone["lt_state"] or "Missing from inventory",
            run_link(run, run["state"]) if run else "—",
            jobs or "—",
            "<br>".join(quarantines) or "—",
            " · ".join(evidence) or "—",
        ]
        if show_issue:
            row.extend((", ".join(phone.get("configured_pools", [])) or "—", phone["placement_issue"]))
        write_line("| " + " | ".join(row) + " |")


def save_report(report):
    snapshot = datetime.fromisoformat(report["as_of"]).astimezone(timezone.utc)
    stem = f"lt-docker-hosts-{snapshot:%Y%m%dT%H%M%SZ}"
    markdown = StringIO()
    print_report(report, stream=markdown)
    directory = Path.cwd()
    for number in count(1):
        suffix = "" if number == 1 else f"-{number}"
        path = directory / f"{stem}{suffix}.md"
        try:
            output = path.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        try:
            with output:
                output.write(markdown.getvalue())
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="LambdaTest YAML config path")
    parser.add_argument(
        "--host", type=ipaddress.IPv4Address, help="Limit phone details to one host (default: all hosts)"
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--stdout", action="store_true", help="Print Markdown instead of saving a timestamped file")
    output.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args()

    username, access_key = os.environ.get("LT_USERNAME"), os.environ.get("LT_ACCESS_KEY")
    if not username or not access_key:
        parser.error("set LT_USERNAME and LT_ACCESS_KEY before running the report")

    # This reporting command only needs the YAML and read-only APIs.
    config = ConfigurationLt(ci_mode_envvars=True, lightweight=True, quiet=True)
    config.configure(config_path=args.config)
    status = Status(username, access_key)
    try:
        inventory = status.get_device_list(require_inventory=True)
    except StatusDataUnavailable as error:
        raise SystemExit(str(error)) from error
    report = build_report(config.get_config(), inventory, TaskclusterClient())
    add_running_jobs(report, status.get_running_job_scan())
    if args.host:
        report["host_filter"] = str(args.host)
        report["phones"] = [phone for phone in report["phones"] if phone["host"] == report["host_filter"]]
    if args.json:
        print(json.dumps(report, indent=2))
    elif args.stdout:
        print_report(report)
    else:
        try:
            path = save_report(report)
        except OSError as error:
            raise SystemExit(f"Could not save the Markdown report: {error}") from error
        print(f"Saved Markdown report to {path}")
    return int(bool(report["pool_errors"] or report["running_jobs_incomplete_reason"]))


if __name__ == "__main__":
    raise SystemExit(main())
