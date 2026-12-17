"""Conservative, in-memory scheduling for idle LambdaTest pools."""

import datetime as dt
import logging
import math
import os
import time

import requests
import taskcluster
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool.lambdatest.wakeup import (
    NAME_PREFIX,
    PROVISIONER,
    format_activity,
    format_duration,
    format_idle_reason,
    inspect_pool,
    make_task,
)
from mozilla_bitbar_devicepool.taskcluster_client import TaskclusterClient


class _WakeupLogger(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"{self.extra['header']} {msg}", kwargs


LOGGER = _WakeupLogger(logging.getLogger(__name__), {"header": f"[ {'Wake-up':<12} ]"})
STARTUP_GRACE = dt.timedelta(hours=1)
CHECK_INTERVAL_SECONDS = 30 * 60
POOL_START_SPACING_SECONDS = 5 * 60
POOL_IDLE = dt.timedelta(days=4)
PHONE_IDLE = dt.timedelta(hours=18)
FAILURE_COOLDOWN = dt.timedelta(hours=18)
TASK_DEADLINE_HOURS = 2
TASK_OWNER = "nobody@mozilla.com"
TERMINAL_STATES = {"completed", "failed", "exception"}


def wakeup_client_from_environment():
    client_id = os.environ.get("WAKEUP_TC_CLIENT_ID")
    token = os.environ.get("WAKEUP_TC_ACCESS_TOKEN")
    if not client_id or not token:
        raise ValueError("WAKEUP_TC_CLIENT_ID and WAKEUP_TC_ACCESS_TOKEN are required")
    return TaskclusterClient(credentials={"clientId": client_id, "accessToken": token})


def format_remaining(deadline, now):
    """Round remaining time up so a positive wait never appears as zero."""
    minutes = math.ceil(max(0, (deadline - now).total_seconds()) / 60)
    return f"{format_duration(minutes)} left"


def format_activity_field(observation, now):
    pool = observation["latest_pool"]
    worker = observation["latest_worker"]
    if pool == worker:
        return f"{{p=w: {format_activity(pool, now)}}}"
    return f"{{p: {format_activity(pool, now)}, w: {format_activity(worker, now)}}}"


def log_pool_decisions(decisions, now):
    """Align decision and activity fields within this scan without truncation."""
    if not decisions:
        return
    rows = [
        (name, observation, f"{decision},", f"{format_activity_field(observation, now)},")
        for name, observation, decision in decisions
    ]
    name_width = max(9, *(len(name) for name, _, _, _ in rows))
    decision_width = max(len(decision) for _, _, decision, _ in rows)
    activity_width = max(len(activity) for _, _, _, activity in rows)
    for name, observation, decision, activity in rows:
        LOGGER.info(
            "%-*s: %-*s activity=%-*s pool_due=%s, phone_due=%s",
            name_width,
            name,
            decision_width,
            decision,
            activity_width,
            activity,
            "yes" if observation["pool_due"] else "no",
            "yes" if observation["phone_due"] else "no",
        )


def log_pool_decision(name, observation, decision, now):
    log_pool_decisions([(name, observation, decision)], now)


class WakeupScheduler:
    """One scheduler per mld process; task and cooldown state is in memory."""

    def __init__(self, config, mode, shutdown_event, client, started_at, *, now_fn=None, monotonic_fn=None):
        self.config = config
        self.mode = mode
        self.shutdown_event = shutdown_event
        self.client = client
        self.started_at = started_at
        self.batches = {}
        self.cooldown_until = {}
        self.uncertain_until = {}
        self.now_fn = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
        self.monotonic_fn = monotonic_fn or time.monotonic
        self.last_start = None

    def pools(self):
        for name, project in self.config.get("projects", {}).items():
            devices = self.config.get("device_groups", {}).get(name) or []
            if isinstance(devices, str):
                devices = devices.split()
            if project.get("disabled") or not project.get("TC_WORKER_TYPE") or not devices:
                continue
            yield name, project["TC_WORKER_TYPE"], set(devices)

    def run(self):
        LOGGER.info("Scheduler %s; startup grace %s", self.mode, STARTUP_GRACE)
        while not self.shutdown_event.is_set():
            scan_started = self.monotonic_fn()
            self.check(dt.datetime.now(dt.timezone.utc))
            elapsed = self.monotonic_fn() - scan_started
            self.shutdown_event.wait(max(0, CHECK_INTERVAL_SECONDS - elapsed))

    def check(self, now):
        in_grace = now - self.started_at < STARTUP_GRACE
        observations = []
        for name, worker_type, devices in self.pools():
            if self.shutdown_event.is_set():
                return
            try:
                observation = inspect_pool(self.client, worker_type, now, POOL_IDLE, PHONE_IDLE)
            except (TaskclusterFailure, requests.RequestException, ValueError, KeyError) as exc:
                LOGGER.warning("%s: cannot inspect pool: %s", name, exc)
                continue
            observations.append((name, worker_type, devices, observation))
            if observation["outstanding"]:
                self.batches.setdefault(name, set()).update(observation["outstanding"])

        blocked_pools = set()
        for name, task_ids in list(self.batches.items()):
            try:
                statuses = []
                for task_id in task_ids:
                    try:
                        statuses.append(self.client.tc_queue.status(task_id)["status"])
                    except TaskclusterFailure as exc:
                        if (
                            getattr(exc, "status_code", None) == 404
                            and task_id in self.uncertain_until
                            and now >= self.uncertain_until[task_id]
                        ):
                            LOGGER.warning("%s: task %s was not found after its deadline", name, task_id)
                            continue
                        raise
            except (TaskclusterFailure, requests.RequestException, KeyError) as exc:
                LOGGER.warning("%s: cannot check batch status: %s", name, exc)
                blocked_pools.add(name)
                continue
            if any(status.get("state") not in TERMINAL_STATES for status in statuses):
                blocked_pools.add(name)
                continue
            workers = {
                run.get("workerId") for status in statuses for run in status.get("runs", []) if run.get("workerId")
            }
            LOGGER.info("%s: batch finished; workers reached: %s", name, ", ".join(sorted(workers)) or "none")
            configured = self.config.get("device_groups", {}).get(name) or []
            if isinstance(configured, str):
                configured = configured.split()
            missing = set(configured) - workers
            if missing:
                LOGGER.warning(
                    "%s: incomplete wake-up: %d/%d configured workers reached; not reached: %s",
                    name,
                    len(set(configured) & workers),
                    len(set(configured)),
                    ", ".join(sorted(missing)),
                )
            if not workers:
                self.cooldown_until[name] = now + FAILURE_COOLDOWN
                LOGGER.warning(
                    "%s: no workers reached; retry in %s",
                    name,
                    format_duration(int(FAILURE_COOLDOWN.total_seconds() // 60)),
                )
            for task_id in task_ids:
                self.uncertain_until.pop(task_id, None)
            del self.batches[name]

        candidates = []
        decisions = []
        for name, worker_type, devices, observation in observations:
            if self.shutdown_event.is_set():
                return
            if observation["queued_work"]:
                decisions.append((name, observation, f"skip: {observation['queued_work']} pending/claimed"))
                continue
            if observation["outstanding"]:
                decisions.append((name, observation, "skip: wake-up batch pending"))
                continue
            if observation.get("unknown"):
                decisions.append((name, observation, "skip: worker activity unknown"))
                continue
            if not observation["due"]:
                decisions.append((name, observation, "skip: recent activity"))
                continue
            if name in blocked_pools or name in self.batches:
                decisions.append((name, observation, "skip: batch active or status unknown"))
                continue
            if now < self.cooldown_until.get(name, now):
                remaining = format_remaining(self.cooldown_until[name], now)
                decisions.append((name, observation, f"skip: cooldown ({remaining})"))
                continue
            if in_grace and self.mode != "log-only":
                remaining = format_remaining(self.started_at + STARTUP_GRACE, now)
                decisions.append((name, observation, f"skip: startup grace ({remaining})"))
                continue
            action = "would submit" if self.mode == "log-only" else "plan:"
            reason = format_idle_reason(observation["latest_pool"], now, PHONE_IDLE)
            decision = f"{action} {len(devices)} tasks ({reason})"
            decisions.append((name, observation, decision))
            candidates.append((name, worker_type, devices))

        log_pool_decisions(decisions, now)
        if not candidates:
            return
        first_name, _, first_devices = candidates[0]
        remaining_minutes = (len(candidates) - 1) * POOL_START_SPACING_SECONDS // 60
        grace_minutes = math.ceil((self.started_at + STARTUP_GRACE - now).total_seconds() / 60) if in_grace else 0
        when = f"in {grace_minutes}m (startup grace)" if in_grace else "now"
        summary = (
            f"{len(candidates)} pools, {sum(len(devices) for _, _, devices in candidates)} tasks due; "
            f"{'would' if self.mode == 'log-only' else 'plan to'} start {first_name} ({len(first_devices)}) {when}"
        )
        if len(candidates) > 1:
            summary += f", then every 5m; last ~{remaining_minutes}m later"
        LOGGER.info("%s", summary)
        if self.mode == "log-only":
            return

        for name, worker_type, devices in candidates:
            if self.shutdown_event.is_set():
                return
            if self.last_start is not None:
                remaining = POOL_START_SPACING_SECONDS - (self.monotonic_fn() - self.last_start)
                if remaining > 0:
                    LOGGER.info("%s: waiting %.0fs before rechecking pool", name, remaining)
                    if self.shutdown_event.wait(remaining):
                        return
            if self.shutdown_event.is_set():
                return
            submission_time = self.now_fn()
            try:
                current = inspect_pool(self.client, worker_type, submission_time, POOL_IDLE, PHONE_IDLE)
            except (TaskclusterFailure, requests.RequestException, ValueError, KeyError) as exc:
                LOGGER.warning("%s: cannot recheck pool before submission: %s", name, exc)
                continue
            if current["queued_work"] or current["outstanding"] or not current["due"] or current.get("unknown"):
                log_pool_decision(name, current, "skip: pool changed before submission", submission_time)
                continue
            if self.shutdown_event.is_set():
                return
            batch_name = submission_time.strftime("%Y%m%dT%H%M%SZ")
            self.batches[name] = set()
            self.last_start = self.monotonic_fn()
            LOGGER.info("%s: starting wake-up batch of %d tasks", name, len(devices))
            try:
                for index in range(len(devices)):
                    if self.shutdown_event.is_set():
                        break
                    task_id = taskcluster.slugId()
                    task_name = f"{NAME_PREFIX}{name}:{batch_name}:{index + 1}"
                    task = make_task(
                        f"{PROVISIONER}/{worker_type}", task_name, TASK_OWNER, submission_time, TASK_DEADLINE_HOURS
                    )
                    # Track before the request: a timeout may happen after Taskcluster accepted it.
                    self.batches[name].add(task_id)
                    self.uncertain_until[task_id] = submission_time + dt.timedelta(
                        hours=TASK_DEADLINE_HOURS, minutes=30
                    )
                    self.client.tc_queue.createTask(task_id, task)
                    self.uncertain_until.pop(task_id, None)
                    LOGGER.info("%s: submitted task %s", name, task_id)
            except (TaskclusterFailure, requests.RequestException, ValueError, KeyError) as exc:
                LOGGER.warning("%s: submission failed: %s", name, exc)
                self.cooldown_until[name] = submission_time + FAILURE_COOLDOWN
