# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Monitor Firefox CI pools and request Android worker launches."""

import argparse
import logging
import re
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
import yaml
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool.taskcluster_client import TaskclusterClient

DEFAULT_POOL = "proj-autophone/gecko-t-self-hosted-test-1"
DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "mmd.yml"
DEFAULT_INTERVAL = 30
DEVICE_STATUS_TIMEOUT = 18
LAUNCH_TIMEOUT = 25
logger = logging.getLogger(__name__)


def load_config(path):
    """Read the manager's polling interval and pool launch settings."""
    with path.open(encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file)
    if not isinstance(config, dict) or config.keys() - {"poll_interval_seconds", "pools"}:
        raise ValueError("expected a mapping with poll_interval_seconds and pools")

    pools = config.get("pools")
    if not isinstance(pools, dict) or not pools:
        raise ValueError("pools must be a nonempty mapping")

    for pool, settings in pools.items():
        if not isinstance(settings, dict) or settings.keys() - {"launch_url", "post", "device_serials"}:
            raise ValueError(f"{pool}: expected a mapping with optional launch_url, post, and device_serials")
        if "post" in settings and settings["post"] not in ([], ["reboot"]):
            raise ValueError(f"{pool}: post must be [] or [reboot]")
        if "device_serials" in settings:
            serials = settings["device_serials"]
            if (
                not isinstance(serials, list)
                or not serials
                or any(not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", serial) for serial in serials)
                or len(set(serials)) != len(serials)
            ):
                raise ValueError(f"{pool}: device_serials must be a nonempty list of unique USB serials")
    return config.get("poll_interval_seconds", DEFAULT_INTERVAL), pools


def validate_pools(pools):
    launch_urls = set()
    for pool, settings in pools.items():
        parts = pool.split("/") if isinstance(pool, str) else []
        if len(parts) != 2 or any(not part or any(char.isspace() for char in part) for part in parts):
            raise ValueError("pool IDs must be provisioner/worker-type pairs")
        launch_url = settings.get("launch_url")
        if launch_url is None:
            continue
        if not isinstance(launch_url, str):
            raise TypeError(f"{pool}: launch_url must be an HTTP or HTTPS URL")
        url = urlsplit(launch_url)
        if url.scheme not in {"http", "https"} or not url.hostname:
            raise ValueError(f"{pool}: launch_url must be an HTTP or HTTPS URL")
        if launch_url in launch_urls:
            raise ValueError(f"{pool}: each active pool needs its own launcher URL")
        launch_urls.add(launch_url)


def launcher_inventory(launch_url):
    launcher = urlsplit(launch_url)
    status_url = urlunsplit((launcher.scheme, launcher.netloc, "/v1/devices", "", ""))
    response = requests.get(status_url, timeout=DEVICE_STATUS_TIMEOUT, allow_redirects=False)
    if response.status_code != HTTPStatus.OK:
        raise ValueError(f"launcher returned HTTP {response.status_code}")

    payload = response.json()
    devices = payload.get("devices") if isinstance(payload, dict) else None
    if not isinstance(devices, list) or any(
        not isinstance(device, dict)
        or not isinstance(device.get("serial"), str)
        or not device["serial"]
        or not isinstance(device.get("pool"), (str, type(None)))
        or not isinstance(device.get("state"), str)
        for device in devices
    ):
        raise ValueError("launcher returned an invalid device inventory")
    return devices, payload.get("available_worker_slots")


def poll_once(client, pool, launch_url, post=None, *, dry_run=False, device_serials=None):
    """Check the pool and report whether this polling cycle succeeded."""
    provisioner, worker_type = pool.split("/")
    try:
        pending = client.get_pending_tasks(provisioner, worker_type)
    except (TaskclusterFailure, requests.RequestException) as exc:
        logger.error("%s: queue lookup failed: %s", pool, exc)
        return False

    if type(pending) is not int or pending < 0:
        logger.error("%s: invalid pending count: %r", pool, pending)
        return False
    if not pending and not (dry_run and launch_url):
        logger.info("%s: 0 pending tasks; no launch", pool)
        return True
    if launch_url is None:
        logger.info("%s: %d pending tasks; would request a worker launch", pool, pending)
        return True

    try:
        devices, worker_slots = launcher_inventory(launch_url)
        if device_serials is None:
            if any("pool" not in device for device in devices):
                raise ValueError("launcher returned an invalid device inventory")
            ready = any(device["pool"] == pool and device["state"] == "ready" for device in devices)
        else:
            if type(worker_slots) is not int or worker_slots < 0:
                raise ValueError("launcher did not report available worker slots for this roster")
            states = {device["serial"]: device["state"] for device in devices}
            if len(states) != len(devices):
                raise ValueError("launcher returned duplicate device serials")
            ready_serials = [serial for serial in device_serials if states.get(serial) == "ready"]
            launches = ready_serials[: min(pending, worker_slots)]
            ready = bool(ready_serials)
    except (requests.RequestException, ValueError) as exc:
        logger.error("%s: device state check failed: %s", pool, exc)
        return False
    if not ready:
        logger.info("%s: %d pending tasks; no ready phones, waiting", pool, pending)
        return True
    if device_serials is not None:
        logger.info("%s: %d ready roster phones; %d available worker slots", pool, len(ready_serials), worker_slots)
        if dry_run:
            logger.info("%s: would request %d worker launches", pool, len(launches))
            return True
        succeeded = True
        for serial in launches:
            payload = {"post": post or [], "pool": pool, "device_serial": serial}
            if not request_launch(pool, pending, launch_url, payload):
                succeeded = False
        return succeeded
    if dry_run:
        decision = "would request a worker launch" if pending else "no launch needed"
        logger.info("%s: %d pending tasks; ready phone; %s", pool, pending, decision)
        return True

    return request_launch(pool, pending, launch_url, None if post is None else {"post": post})


def request_launch(pool, pending, launch_url, payload):
    try:
        request = {} if payload is None else {"json": payload}
        response = requests.post(launch_url, timeout=LAUNCH_TIMEOUT, allow_redirects=False, **request)
    except requests.RequestException as exc:
        logger.error("%s: launcher request failed: %s", pool, exc)
        return False

    if response.status_code == HTTPStatus.ACCEPTED:
        logger.info("%s: %d pending tasks; worker launch accepted", pool, pending)
    elif response.status_code == HTTPStatus.CONFLICT:
        logger.info("%s: %d pending tasks; phone already occupied", pool, pending)
    else:
        logger.error("%s: launcher returned HTTP %d", pool, response.status_code)
        return False
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="YAML config file (default: config/mmd.yml in the checkout)")
    parser.add_argument("--pool", help="Poll only this Taskcluster pool")
    parser.add_argument("--interval", type=float, help="Override seconds between polls")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--debug",
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Check the queue and device readiness without launching workers",
    )
    mode.add_argument("--launch-url", help="Enable launches via the PoC HTTP endpoint, including /start")
    args = parser.parse_args(argv)

    config_path = args.config or DEFAULT_CONFIG
    interval, pools = DEFAULT_INTERVAL, {DEFAULT_POOL: {}}
    try:
        if args.config is not None or config_path.exists():
            interval, pools = load_config(config_path)
        validate_pools(pools)
        if args.pool is not None:
            pools = {args.pool: pools.get(args.pool, {})}
        if args.launch_url is not None:
            if len(pools) != 1:
                raise ValueError("--launch-url requires a single pool; select one with --pool")
            pools = {pool: {**settings, "launch_url": args.launch_url} for pool, settings in pools.items()}
        validate_pools(pools)
        if args.interval is not None:
            interval = args.interval
        if type(interval) not in (int, float) or not 0 < float(interval) < float("inf"):
            raise ValueError("poll interval must be a finite number greater than zero")
    except (OSError, OverflowError, TypeError, ValueError, yaml.YAMLError) as exc:
        parser.error(str(exc))

    logger.setLevel(logging.INFO)
    try:
        client = TaskclusterClient()
        while True:
            success = True
            for pool, settings in pools.items():
                if not poll_once(
                    client,
                    pool,
                    settings.get("launch_url"),
                    settings.get("post"),
                    dry_run=args.dry_run,
                    device_serials=settings.get("device_serials"),
                ):
                    success = False
            if args.once:
                return 0 if success else 1
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
