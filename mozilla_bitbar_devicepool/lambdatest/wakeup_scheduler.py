"""Conservative, in-memory scheduling for idle LambdaTest pools."""

import datetime as dt
import logging
import os

import requests
import taskcluster
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool.lambdatest.wakeup import NAME_PREFIX, PROVISIONER, inspect_pool, make_task
from mozilla_bitbar_devicepool.taskcluster_client import TaskclusterClient


class _WakeupLogger(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"{self.extra['header']} {msg}", kwargs


LOGGER = _WakeupLogger(logging.getLogger(__name__), {"header": f"[ {'Wake-up':<12} ]"})
STARTUP_GRACE = dt.timedelta(hours=4)
CHECK_INTERVAL_SECONDS = 30 * 60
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


def format_activity(timestamp, now):
    """Describe an activity age while retaining its UTC reference time."""
    if timestamp is None:
        return "unknown"
    seconds = (now - timestamp).total_seconds()
    minutes = int(abs(seconds) // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    age = " ".join(parts)
    relative = f"in {age}" if seconds < 0 else f"{age} ago"
    return f"{relative} ({timestamp.astimezone(dt.timezone.utc):%Y-%m-%d %H:%M UTC})"


class WakeupScheduler:
    """One scheduler per mld process; task and cooldown state is in memory."""

    def __init__(self, config, mode, shutdown_event, client, started_at):
        self.config = config
        self.mode = mode
        self.shutdown_event = shutdown_event
        self.client = client
        self.started_at = started_at
        self.batches = {}
        self.cooldown_until = {}
        self.uncertain_until = {}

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
            self.check(dt.datetime.now(dt.timezone.utc))
            self.shutdown_event.wait(CHECK_INTERVAL_SECONDS)

    def check(self, now):
        in_grace = now - self.started_at < STARTUP_GRACE
        observations = []
        errors = False
        for name, worker_type, devices in self.pools():
            if self.shutdown_event.is_set():
                return
            try:
                observation = inspect_pool(self.client, worker_type, now, POOL_IDLE, PHONE_IDLE)
            except (TaskclusterFailure, requests.RequestException, ValueError, KeyError) as exc:
                LOGGER.warning("%s: cannot inspect pool: %s", name, exc)
                errors = True
                continue
            observations.append((name, worker_type, devices, observation))
            LOGGER.info(
                "%s: pool=%s, worker=%s; pool_due=%s, phone_due=%s",
                name,
                format_activity(observation["latest_pool"], now),
                format_activity(observation["latest_worker"], now),
                "yes" if observation["pool_due"] else "no",
                "yes" if observation["phone_due"] else "no",
            )
            if observation["outstanding"]:
                self.batches.setdefault(name, set()).update(observation["outstanding"])
        # A failed scan could hide an existing wake-up batch. Do not submit another.
        if errors:
            return

        active = False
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
                return
            if any(status.get("state") not in TERMINAL_STATES for status in statuses):
                active = True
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
                LOGGER.info("%s: configured phones not reached: %s", name, ", ".join(sorted(missing)))
            if not workers:
                self.cooldown_until[name] = now + FAILURE_COOLDOWN
                LOGGER.warning("%s: no workers reached; retry after %s", name, self.cooldown_until[name])
            for task_id in task_ids:
                self.uncertain_until.pop(task_id, None)
            del self.batches[name]
        if active:
            LOGGER.info("Batch already outstanding; no other pool will be started")
            return

        for name, worker_type, devices, observation in observations:
            if self.shutdown_event.is_set():
                return
            if observation["queued_work"]:
                LOGGER.info("%s: skipped: %d tasks pending or claimed", name, observation["queued_work"])
                continue
            if observation["outstanding"]:
                LOGGER.info("%s: skipped: wake-up tasks pending or claimed", name)
                continue
            if observation.get("unknown"):
                LOGGER.info("%s: skipped: worker activity is unknown", name)
                continue
            if not observation["due"]:
                LOGGER.info("%s: skipped: recent activity", name)
                continue
            if now < self.cooldown_until.get(name, now):
                LOGGER.info("%s: cooling down until %s", name, self.cooldown_until[name])
                continue
            if in_grace:
                LOGGER.info(
                    "%s: %d tasks due, but startup grace prevents submission until %s",
                    name,
                    len(devices),
                    self.started_at + STARTUP_GRACE,
                )
                continue
            LOGGER.info("%s: %s submit %d tasks", name, "would" if self.mode == "log-only" else "will", len(devices))
            if self.mode == "log-only":
                continue
            batch_name = now.strftime("%Y%m%dT%H%M%SZ")
            self.batches[name] = set()
            try:
                for index in range(len(devices)):
                    if self.shutdown_event.is_set():
                        break
                    task_id = taskcluster.slugId()
                    task_name = f"{NAME_PREFIX}{name}:{batch_name}:{index + 1}"
                    task = make_task(f"{PROVISIONER}/{worker_type}", task_name, TASK_OWNER, now, TASK_DEADLINE_HOURS)
                    # Track before the request: a timeout may happen after Taskcluster accepted it.
                    self.batches[name].add(task_id)
                    self.uncertain_until[task_id] = now + dt.timedelta(hours=TASK_DEADLINE_HOURS, minutes=30)
                    self.client.tc_queue.createTask(task_id, task)
                    self.uncertain_until.pop(task_id, None)
                    LOGGER.info("%s: submitted task %s", name, task_id)
            except (TaskclusterFailure, requests.RequestException, ValueError, KeyError) as exc:
                LOGGER.warning("%s: submission failed: %s", name, exc)
                self.cooldown_until[name] = now + FAILURE_COOLDOWN
            # Start at most one pool per check, even after a partial submission.
            return
