# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Monitor a Firefox CI pool and start the single-phone Docker worker."""

import argparse
import logging
import math
import time
from http import HTTPStatus

import requests
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool.taskcluster_client import TaskclusterClient

DEFAULT_POOL = "proj-autophone/gecko-t-self-hosted-test-1"
LAUNCH_TIMEOUT = 25
logger = logging.getLogger(__name__)


def poll_once(client, pool, launch_url):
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
    if not pending:
        logger.info("%s: 0 pending tasks; no launch", pool)
        return True
    if launch_url is None:
        logger.info("%s: %d pending tasks; would request a worker launch", pool, pending)
        return True

    try:
        response = requests.post(launch_url, timeout=LAUNCH_TIMEOUT, allow_redirects=False)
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
    parser.add_argument("--pool", default=DEFAULT_POOL, help=f"Taskcluster pool ID (default: {DEFAULT_POOL})")
    parser.add_argument("--interval", type=float, default=30, help="Seconds between polls (default: 30)")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Report launch decisions without starting workers (default)"
    )
    mode.add_argument("--launch-url", help="Enable launches via the PoC HTTP endpoint, including /start")
    args = parser.parse_args(argv)

    pool_parts = args.pool.split("/")
    if len(pool_parts) != 2 or any(not part or any(char.isspace() for char in part) for part in pool_parts):
        parser.error("--pool must be a provisioner/worker-type pair")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be a finite number greater than zero")

    logger.setLevel(logging.INFO)
    try:
        client = TaskclusterClient()
        while True:
            success = poll_once(client, args.pool, args.launch_url)
            if args.once:
                return 0 if success else 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
