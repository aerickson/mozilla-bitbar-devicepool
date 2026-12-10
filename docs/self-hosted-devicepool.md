# Self-hosted Android devicepool

**Status** — Working draft

Build a devicepool manager in this repository, in the same role as `mbd` and
`mld`, for Android phones attached to Linux hosts we operate. The manager starts
Docker containers that run Generic Worker. The execution path uses our hosts,
Docker, and Firefox CI Taskcluster and has no dependency on LambdaTest or Bitbar.
Start with one host and keep the same division of responsibilities when we add more.

## Who dispatches what

**The devicepool manager decides which phone to start.** It reads pending counts
per Taskcluster worker pool, looks at ready phones assigned to that pool, and asks
the host that owns a selected phone to start a worker.

**The host controls access to the phone.** It reserves the phone, launches the
container, and holds the reservation until the container is gone and the phone has
passed cleanup and readiness checks.

**Generic Worker claims the actual task from Taskcluster.** The start request
names a device and a worker pool. Taskcluster provides task priority, claim
coordination, and retry handling. Generic Worker runs the existing payload and
reports logs, artifacts, and results.

```text
Taskcluster pending counts → Devicepool manager → Host launcher → Docker worker
                                                       │               │
                                                  reserves phone       └─ claims task from Taskcluster
```

## Reuse from this repository

| Reuse | Build for our hosts |
| --- | --- |
| [Taskcluster pending counts and quarantine lookup](../mozilla_bitbar_devicepool/taskcluster_client.py), plus the pool-to-device mapping and capacity policy in the [mld manager](../mozilla_bitbar_devicepool/test_run_manager_lt.py) as references. | A new entry point and a host inventory that supplies device readiness and current worker state. |
| The [v10 worker configuration](../mozilla_bitbar_devicepool/lambdatest/user_scripts/v10-disable-network-capture/files/worker-runner-config.yml.template) and [setup script](../mozilla_bitbar_devicepool/lambdatest/user_scripts/v10-disable-network-capture/setup_script.sh) as references for tool versions, environment, one-task workers, live logs, and Taskcluster Proxy. | A pinned worker image and a small entrypoint that receive device identity and scoped worker configuration at runtime. |
| The existing Taskcluster task payload and test harness. | USB assignment, readiness checks, device recovery, and Docker lifecycle management. |

## First implementation on one host

1. Configure a dedicated canary worker pool and two phones of the same model. The
   host inventory maps each phone's hardware serial to a stable Taskcluster
   worker ID and pool. Confirm the worker registration and credential setup with
   Firefox CI. [Taskcluster static provider](https://docs.taskcluster.net/docs/reference/core/worker-manager/static)
2. Run the manager and launcher in one service. In each poll, count workers
   already starting or waiting for a claim against pending demand. Cap starts
   by the number of ready phones and the host concurrency limit. Pending counts
   can lag and a worker may start after the queue clears, so bound its idle wait.
3. Reserve the phone before calling Docker. Start a fresh container for one task
   with only that phone's USB device passed through and an ADB server inside the
   container. The host service holds Docker access. Resolve the current USB node
   from the phone's identity before launch since the node can change on reconnect.
4. After the worker exits, collect its startup and exit logs, clean up the phone,
   and confirm it is online before offering it again. Quarantine a device that
   fails recovery and record the reason. Label containers with the phone and
   launch ID so the service can recover reservations after a restart.

Record the host, phone, worker pool, image version, launch ID, and Taskcluster
task and run IDs where available. That gives operators a way to connect a
Treeherder result to the host's USB and container events.

## Adding a second host

Put the host launcher behind an authenticated agent API. The manager reads
inventory and worker state from each agent, then sends a start request to the
host that physically owns the chosen phone. The API initially needs inventory,
start, and launch status. Add a drain operation when we need host maintenance
without interrupting active tasks.

The host agent must reserve the phone atomically and handle retries of the same
launch ID without creating a second container. Give each host a heartbeat or
inventory freshness deadline. The manager stops scheduling on a stale host. The
host retains local ownership of any running workers and reconciles its containers
before advertising capacity again. The manager can rebuild its view from the
agents after a restart. This keeps dispatch safe even if the manager times out
after the host has already started a worker.

## Pilot acceptance

- Run a real Firefox CI task end to end and check live logs, artifacts, and worker
  identity. Before submitting a standalone Raptor job, compare its bootstrap with
  the production worker and verify archive extraction and baseline-profile
  generation before the harness can clear or uninstall Fenix.
- Run two phones concurrently. Reboot or unplug one during a task and verify
  that the other task keeps running, the affected run follows the Taskcluster
  infrastructure failure path, and the phone re-enters service only after recovery.
- Restart the manager while a worker runs. Verify that it discovers the existing
  container and cannot double-book the phone. On two hosts, also retry a start
  request after dropping its response.
- Compare Raptor timing and variance with one and two active phones on the same
  host. Use the results to set host concurrency and decide whether to adjust USB
  topology or CPU allocation before expanding the pool.

## Open decisions

- Which host, phone model, and worker pool should we use for the pilot?
- Does direct USB passthrough cover the harness's ADB forwarding and reboot
  behavior? If it falls short, evaluate a host-managed ADB service that exposes
  only the assigned phone and verify forwarding and reverse forwarding again.
- What phone state must we restore between runs, and when do we reboot versus
  quarantine? Decide which failures should recover automatically and which need
  an operator.
- How should we provision worker credentials and separate pools by hardware,
  capabilities, and task trust level? Resolve this before expanding beyond the
  canary workload.
- What launch latency and host overhead would justify keeping an idle worker
  ready? Measure queue-to-claim time and idle cost during the pilot.
