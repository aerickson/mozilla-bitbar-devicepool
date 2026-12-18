"""Inspect idle LambdaTest pools and optionally queue wake-up tasks."""

import argparse
import contextlib
import curses
import datetime as dt
import io
import os
import re
import sys
import time
from pathlib import Path

import requests
import taskcluster
import yaml
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool.taskcluster_client import TaskclusterClient

PROVISIONER = "proj-autophone"
NAME_PREFIX = "mld-wakeup:"
DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "lambdatest.yml"
LOGO = (
    r" _____ __    ____     _ _ _ _____ _____ _____ _____ _____ ",
    r"|     |  |  |    \   | | | |  _  |  |  |   __|  |  |  _  |",
    r"| | | |  |__|  |  |  | | | |     |    -|   __|  |  |   __|",
    r"|_|_|_|_____|____/   |_____|__|__|__|__|_____|_____|__|   ",
)


def infer_owner(client_id):
    """Infer an email only from the known Mozilla LDAP client ID format."""
    match = re.fullmatch(r"mozilla-auth0/ad\|Mozilla-LDAP\|([a-zA-Z0-9._-]+)(?:/[^/]+)*", client_id)
    return f"{match.group(1)}@mozilla.com" if match else None


def format_duration(minutes):
    """Format whole minutes using at most two nonzero elapsed-time units."""
    days, minutes = divmod(minutes, 24 * 60)
    years, days = divmod(days, 365)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if years:
        parts.append(f"{years}y")
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts[:2])


def format_activity(timestamp, now):
    """Describe an activity age using at most two nonzero elapsed-time units."""
    if timestamp is None:
        return "unknown"
    seconds = (now - timestamp).total_seconds()
    age = format_duration(int(abs(seconds) // 60))
    return f"in {age}" if seconds < 0 else f"{age} ago"


def format_idle_reason(last_activity, now, cutoff):
    """Describe why activity is due against the configured idle cutoff."""
    if last_activity is None:
        return "no activity record"
    overdue = now - last_activity - cutoff
    overdue_minutes = max(0, int(overdue.total_seconds() // 60))
    cutoff_hours = cutoff.total_seconds() / 3600
    return f"{format_duration(overdue_minutes)} past {cutoff_hours:g}h cutoff"


def run_tui(argv, refresh_seconds=300):
    """Run the one-shot inspector in a terminal, refreshing on demand."""

    def screen(window):
        curses.curs_set(0)
        window.keypad(True)
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_CYAN, -1)
            curses.init_pair(2, curses.COLOR_GREEN, -1)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            curses.init_pair(4, curses.COLOR_MAGENTA, -1)
        colors = curses.has_colors()
        lines = []
        message = ""
        scroll = 0
        pools = []
        selected = 0
        tracked_tasks = {}
        activity = "Loading pool activity..."
        next_refresh = 0

        def show_activity(text):
            nonlocal activity
            activity = text
            height, width = window.getmaxyx()
            row = len(LOGO) + 2
            if row < height and width > 1:
                try:
                    window.move(row, 0)
                    window.clrtoeol()
                    window.addnstr(row, 0, f"● {text}", width - 1, curses.A_BOLD)
                    window.refresh()
                except curses.error:
                    pass

        def refresh(execute=False, manual_pool=None):
            nonlocal lines, pools, selected, tracked_tasks
            output = io.StringIO()
            command = [*argv, "--no-tui"]
            if execute:
                command.append("--execute")
            if manual_pool:
                command.extend(["--pool", manual_pool, "--manual"])
            for task_id, pool_name in tracked_tasks.items():
                command.extend(["--task-status", pool_name, task_id])
            show_activity(f"{'Submitting wake-up tasks' if execute else 'Refreshing pool activity'}...")
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                try:
                    code = _main(command, progress=show_activity)
                except SystemExit as exc:
                    code = exc.code
            result_lines = output.getvalue().splitlines()
            submitted = 0
            for line in result_lines:
                match = re.match(r"^  submitted (\S+) mld-wakeup:([^:]+):", line)
                if match and match.group(1) not in tracked_tasks:
                    tracked_tasks[match.group(1)] = match.group(2)
                    submitted += 1
            if code:
                result_lines.append("Some pools could not be checked; see errors above.")
            finished = dt.datetime.now().astimezone().strftime("%H:%M:%S %Z")
            show_activity(f"{'Finished with errors' if code else 'Updated'} at {finished}")
            if manual_pool:
                lines = [*lines, "", f"Manual wake result: {manual_pool}", *result_lines]
            else:
                lines = result_lines
                pools = []
                for line in lines:
                    match = re.match(r"^([^ :]+): (\d+) configured, (\d+) visible;", line)
                    if match:
                        pools.append((match.group(1), int(match.group(2)), int(match.group(3))))
                selected = min(selected, max(0, len(pools) - 1))
            return submitted, code

        height, width = window.getmaxyx()
        cyan = curses.color_pair(1) | curses.A_BOLD if colors else curses.A_BOLD
        for row, line in enumerate(LOGO):
            if row < height and width > 1:
                window.addnstr(row, 0, line, width - 1, cyan)
        if len(LOGO) + 1 < height and width > 1:
            window.addnstr(
                len(LOGO) + 1, 0, "Idle pools | arrows select  w wake  r refresh  q quit", width - 1, curses.A_BOLD
            )
        show_activity("Loading pool activity... (Ctrl-C to quit)")
        window.refresh()
        refresh()
        next_refresh = time.monotonic() + refresh_seconds
        window.timeout(1000)
        while True:
            window.erase()
            height, width = window.getmaxyx()

            def draw(row, text, attr=0, height=height, width=width):
                if 0 <= row < height and width > 1:
                    try:
                        window.addnstr(row, 0, text, width - 1, attr)
                    except curses.error:
                        pass

            cyan = curses.color_pair(1) | curses.A_BOLD if colors else curses.A_BOLD
            for row, line in enumerate(LOGO):
                draw(row, line, cyan)
            row = len(LOGO) + 1
            draw(row, "Idle pools | arrows select  w wake  e auto  r refresh  q quit", curses.A_BOLD)
            remaining = max(0, int(next_refresh - time.monotonic()))
            draw(row + 1, f"● {activity} | auto-refresh in {remaining // 60}:{remaining % 60:02d}", curses.A_BOLD)
            available_rows = max(0, height - row - 4)
            for index, line in enumerate(lines[scroll : scroll + available_rows]):
                attr = 0
                if colors and (
                    "would submit" in line
                    or "submitted" in line
                    or line.strip() == "skip: pool has recent worker activity"
                ):
                    attr = curses.color_pair(2) | curses.A_BOLD
                elif colors and ("skip:" in line or "failed" in line.lower()):
                    attr = curses.color_pair(3)
                elif colors and "[PARTIAL]" in line:
                    attr = curses.color_pair(4) | curses.A_BOLD
                if pools and line.startswith(f"{pools[selected][0]}: "):
                    attr |= curses.A_REVERSE
                draw(row + index + 3, line, attr)
            draw(height - 1, message, curses.A_BOLD)
            window.refresh()
            key = window.getch()
            if key in (ord("q"), ord("Q"), 3):
                return
            if time.monotonic() >= next_refresh:
                refresh()
                next_refresh = time.monotonic() + refresh_seconds
                message = "Automatically refreshed."
                if key == -1:
                    continue
            if key == curses.KEY_DOWN:
                selected = min(selected + 1, max(0, len(pools) - 1))
            elif key == curses.KEY_UP:
                selected = max(0, selected - 1)
            elif key == curses.KEY_NPAGE:
                scroll = min(scroll + available_rows, max(0, len(lines) - available_rows))
            elif key == curses.KEY_PPAGE:
                scroll = max(0, scroll - available_rows)
            if pools and key in (curses.KEY_DOWN, curses.KEY_UP):
                selected_line = next(
                    (i for i, line in enumerate(lines) if line.startswith(f"{pools[selected][0]}: ")), 0
                )
                if selected_line < scroll:
                    scroll = selected_line
                elif selected_line >= scroll + available_rows:
                    scroll = max(0, selected_line - available_rows + 1)
            if key in (ord("r"), ord("R")):
                message = "Refreshing..."
                draw(height - 1, message)
                window.refresh()
                refresh()
                next_refresh = time.monotonic() + refresh_seconds
                scroll = 0
                message = "Refreshed."
            elif key in (ord("e"), ord("E")):
                message = "Submit the currently eligible batches? Press y to confirm."
                draw(height - 1, message)
                window.refresh()
                window.timeout(-1)
                confirmation = window.getch()
                window.timeout(1000)
                if confirmation in (ord("y"), ord("Y")):
                    refresh(execute=True)
                    next_refresh = time.monotonic() + refresh_seconds
                    scroll = 0
                    message = "Submission finished. Press r to refresh."
                else:
                    message = "Submission cancelled."
            elif key in (ord("w"), ord("W")) and pools:
                pool, configured, visible = pools[selected]
                message = f"Wake {pool}? {configured} tasks, {visible} visible. Press y to confirm."
                draw(height - 1, message)
                window.clrtoeol()
                window.refresh()
                window.timeout(-1)
                confirmation = window.getch()
                window.timeout(1000)
                if confirmation in (ord("y"), ord("Y")):
                    submitted, code = refresh(execute=True, manual_pool=pool)
                    if code:
                        message = f"Wake failed after submitting {submitted} tasks; scroll down for details."
                    elif submitted:
                        unit = "task" if submitted == 1 else "tasks"
                        message = f"{submitted} {unit} submitted for {pool}; press r to check progress."
                    else:
                        message = f"No tasks submitted for {pool}; scroll down for details."
                else:
                    message = "Manual wake cancelled."

    try:
        curses.wrapper(screen)
    except KeyboardInterrupt:
        pass


def timestamp(value):
    if not value:
        return None
    result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Taskcluster returned a timestamp without a timezone")
    return result


def pages(method, queue_id):
    items = []
    method(queue_id, paginationHandler=lambda page: items.extend(page.get("tasks", [])))
    return items


def inspect_pool(client, worker_type, now, pool_cutoff, phone_cutoff, progress=None):
    """Return the current activity and any in-flight wake-up tasks."""
    queue_id = f"{PROVISIONER}/{worker_type}"
    if progress:
        progress("checking workers")
    workers = client.get_workers(PROVISIONER, worker_type)
    if progress:
        progress("checking pool activity")
    try:
        queue = client.tc_queue.getTaskQueue(queue_id)
    except TaskclusterFailure as exc:
        if getattr(exc, "status_code", None) != 404:
            raise
        queue = {}
    outstanding = []
    queued_work = 0
    for method in (client.tc_queue.listPendingTasks, client.tc_queue.listClaimedTasks):
        if progress:
            progress(
                "checking pending tasks" if method == client.tc_queue.listPendingTasks else "checking running tasks"
            )
        for item in pages(method, queue_id):
            queued_work += 1
            name = item.get("task", {}).get("metadata", {}).get("name", "")
            if name.startswith(NAME_PREFIX):
                outstanding.append(item["taskId"])
    pool_activity = timestamp(queue.get("lastDateActive"))
    worker_times = [timestamp(worker.get("lastDateActive")) for worker in workers]
    latest_worker = max((value for value in worker_times if value), default=None)
    latest_pool = max((value for value in (pool_activity, latest_worker) if value), default=None)
    # Do not mistake a worker with an unknown timestamp for an idle worker.
    unknown = any(value is None for value in worker_times)
    recent_worker = latest_pool is not None and now - latest_pool < phone_cutoff
    pool_due = latest_pool is None or now - latest_pool >= pool_cutoff
    phone_due = not recent_worker
    return {
        "workers": workers,
        "latest_pool": latest_pool,
        "latest_worker": latest_worker,
        "outstanding": outstanding,
        "queued_work": queued_work,
        "pool_due": pool_due,
        "phone_due": phone_due,
        "due": not unknown and phone_due,
        "unknown": unknown,
    }


def make_task(queue_id, name, owner, now, deadline_hours):
    def iso(value):
        return value.isoformat().replace("+00:00", "Z")

    return {
        "taskQueueId": queue_id,
        "created": iso(now),
        "deadline": iso(now + dt.timedelta(hours=deadline_hours)),
        "expires": iso(now + dt.timedelta(days=7)),
        "metadata": {
            "name": name,
            "description": (
                "Android devicepool submits this short task to bring an idle worker online and keep its pool "
                "and worker records visible in Taskcluster. It sleeps for 60 seconds and runs no tests.\n\n"
                "Maintained by Release Operations. Questions? Contact us in Slack #relops.\n\n"
                "[About this feature](https://github.com/mozilla-platform-ops/mozilla-bitbar-devicepool/blob/master/README.lt.md#idle-pool-wake-up-experimental)."
            ),
            "owner": owner,
            "source": "https://github.com/mozilla-platform-ops/mozilla-bitbar-devicepool",
        },
        "payload": {"command": [["sleep", "60"]], "maxRunTime": 300},
        "priority": "lowest",
        "retries": 0,
    }


def _main(argv=None, progress=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Actually submit tasks (default: dry run)")
    parser.add_argument("--pool", help="Only inspect this project name")
    parser.add_argument("--manual", action="store_true", help="Wake the selected pool regardless of recent activity")
    parser.add_argument("--task-status", nargs=2, action="append", default=[], help=argparse.SUPPRESS)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--pool-idle-days", type=float, default=4)
    parser.add_argument("--phone-idle-hours", type=float, default=18)
    parser.add_argument("--refresh-seconds", type=int, default=300, help="TUI refresh interval (default: 300 seconds)")
    parser.add_argument("--deadline-hours", type=float, default=2)
    parser.add_argument("--owner", help="Task owner email (inferred for Mozilla LDAP clients)")
    parser.add_argument("--no-tui", action="store_true", help="Print a noninteractive report")
    parser.add_argument(
        "--tc-token",
        type=Path,
        help="Taskcluster credentials file (overrides wake-up environment credentials)",
    )
    args = parser.parse_args(argv)
    if args.manual and not args.pool:
        parser.error("--manual requires --pool")
    if min(args.pool_idle_days, args.phone_idle_hours, args.deadline_hours, args.refresh_seconds) <= 0:
        parser.error("cutoffs and deadline must be positive")
    if not args.no_tui and not args.execute and sys.stdin.isatty() and sys.stdout.isatty():
        run_tui(argv, refresh_seconds=args.refresh_seconds)
        return 0
    with args.config.open() as stream:
        config = yaml.safe_load(stream)
    projects = config.get("projects", {})
    defaults = projects.get("defaults", {})
    if args.pool and args.pool not in projects:
        parser.error(f"unknown pool: {args.pool}")
    wakeup_id = os.environ.get("WAKEUP_TC_CLIENT_ID")
    wakeup_token = os.environ.get("WAKEUP_TC_ACCESS_TOKEN")
    if args.tc_token:
        client = TaskclusterClient(credentials_path=args.tc_token)
    elif wakeup_id and wakeup_token:
        client = TaskclusterClient(credentials={"clientId": wakeup_id, "accessToken": wakeup_token})
    elif wakeup_id or wakeup_token:
        parser.error("set both WAKEUP_TC_CLIENT_ID and WAKEUP_TC_ACCESS_TOKEN")
    else:
        client = TaskclusterClient(credentials_path=Path("~/.tc_token").expanduser())
    args.owner = args.owner or infer_owner(client.tc_client_id)
    if args.execute and not args.owner:
        parser.error("could not infer task owner from client ID; provide --owner EMAIL")
    now = dt.datetime.now(dt.timezone.utc)
    print(
        f"{'EXECUTE' if args.execute else 'DRY RUN'}: pool cutoff {args.pool_idle_days:g}d; phone cutoff {args.phone_idle_hours:g}h"
    )
    print(f"Task owner: {args.owner or 'not inferred; use --owner EMAIL to submit'}")
    failed = False
    for name, values in projects.items():
        if name == "defaults" or (args.pool and name != args.pool):
            continue
        project = {**defaults, **(values or {})}
        devices = config.get("device_groups", {}).get(name) or []
        if isinstance(devices, str):
            devices = devices.split()
        worker_type = project.get("TC_WORKER_TYPE")
        if project.get("disabled") or not devices or not worker_type:
            print(f"{name}: skipped (disabled, empty, or unconfigured)")
            continue
        try:
            if progress:
                progress(f"Checking {name}...")
            result = inspect_pool(
                client,
                worker_type,
                now,
                dt.timedelta(days=args.pool_idle_days),
                dt.timedelta(hours=args.phone_idle_hours),
                progress=(lambda step, name=name: progress(f"{name}: {step}...")) if progress else None,
            )
            configured_ids = set(devices)
            visible_ids = {worker.get("workerId") for worker in result["workers"]} & configured_ids
            visible_count = len(visible_ids)
            partial = " [PARTIAL]" if 0 < visible_count < len(configured_ids) else ""
            print(
                f"{name}: {len(configured_ids)} configured, {visible_count} visible;{partial} "
                f"pool activity={format_activity(result['latest_pool'], now)}, "
                f"worker activity={format_activity(result['latest_worker'], now)}"
            )
            if result["outstanding"]:
                print(f"  skip: {len(result['outstanding'])} wake-up tasks pending or claimed")
            elif result["queued_work"]:
                print(f"  skip: {result['queued_work']} other tasks pending or claimed")
            elif result["unknown"] and not args.manual:
                print("  skip: a worker has an unknown activity timestamp")
            elif not result["due"] and not args.manual:
                coverage_note = "" if visible_count == len(configured_ids) else " (incomplete visibility)"
                print(f"  skip: pool has recent worker activity{coverage_note}")
            else:
                if args.manual:
                    reason = "manual wake"
                else:
                    reason = format_idle_reason(result["latest_pool"], now, dt.timedelta(hours=args.phone_idle_hours))
                print(
                    f"  {'submit' if args.execute else 'would submit'} {len(devices)} concurrent sleep 60 tasks "
                    f"({reason})"
                )
                if args.execute:
                    batch = now.strftime("%Y%m%dT%H%M%SZ")
                    for index in range(len(devices)):
                        if progress:
                            progress(f"{name}: submitting task {index + 1} of {len(devices)}...")
                        task_id = taskcluster.slugId()
                        task_name = f"{NAME_PREFIX}{name}:{batch}:{index + 1}"
                        task = make_task(
                            f"{PROVISIONER}/{worker_type}", task_name, args.owner, now, args.deadline_hours
                        )
                        client.tc_queue.createTask(task_id, task)
                        print(f"  submitted {task_id} {task_name}")
        except (TaskclusterFailure, requests.RequestException, ValueError, KeyError) as exc:
            print(f"{name}: Taskcluster lookup or submission failed: {exc}", file=sys.stderr)
            failed = True
    if args.task_status:
        grouped_tasks = {}
        for pool_name, task_id in args.task_status:
            grouped_tasks.setdefault(pool_name, []).append(task_id)
        for pool_name, task_ids in grouped_tasks.items():
            print(f"Tracked wake-up tasks: {pool_name}")
            for task_id in task_ids:
                try:
                    if progress:
                        progress(f"Checking task {task_id}...")
                    status = client.tc_queue.status(task_id)["status"]
                    runs = status.get("runs", [])
                    worker = runs[-1].get("workerId") if runs else None
                    print(f"  {task_id}: {status.get('state', 'unknown')} worker={worker or 'not yet assigned'}")
                except (TaskclusterFailure, requests.RequestException, KeyError) as exc:
                    print(f"  {task_id}: status lookup failed: {exc}", file=sys.stderr)
                    failed = True
    return 1 if failed else 0


def main(argv=None):
    try:
        return _main(argv)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
