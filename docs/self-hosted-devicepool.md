# Self-hosted Android devicepool

**Status** — Working draft

Build a devicepool manager in this repository, in the same role as `mbd` and
`mld`, for Android phones attached to Linux hosts we operate. The manager asks
the device-lab launcher (DLL) to start Docker containers that run Generic Worker.
The execution path uses our hosts, Docker, and Firefox CI Taskcluster. Start with
one host and keep the same division of responsibilities when we add more.

The office pilot will use an Ubuntu host connected over Ethernet. The host
shares that connection with the test phones over USB, with phone Wi-Fi off to
avoid adding radio load to the office network.

## Next milestone

Bring up one Ubuntu lab host with eight Android phones running Firefox CI jobs
at the same time, with one worker per phone and one DLL listener for the host.
Set the pilot host's DLL worker limit to eight for the full-capacity run.

1. Validate one phone on native Ubuntu (`mtd-s7v`, `mtd-q5f`). Run two Firefox
   CI canaries on the same phone. Verify direct USB, container-owned ADB, public
   HTTPS with the phone's radios off, and unattended recovery between jobs.
2. Repeat the passing Mac shared-DLL scheduling test on Ubuntu
   (`mtd-o6v`, `mtd-915`). Queue three canaries with two phones. Two should
   overlap on distinct workers, and the third should wait for a free slot.
   Reboot one lab phone after its job exits while the other phone's task
   continues.
3. Enroll all eight phones and verify that eight Firefox CI jobs overlap and
   complete on distinct workers. Verify that DLL recovers reservations after a
   restart and can keep scheduling healthy phones while an offline or
   quarantined phone is withheld. Run a representative Firefox Android workload
   at full occupancy and measure USB contention, host CPU load, and Raptor timing.

After the Toronto pilot, bring a second host online and operate it remotely
alongside Toronto. See [the second-host milestone](#remotely-operated-second-host).

## Single-host status

The Mac PoC completed three consecutive Firefox CI jobs on one USB-connected
Pixel 7, then passed a three-canary run through one DLL listener with a Pixel 7
and Pixel 10 Pro. The first two jobs overlapped, and the third waited for a
worker slot. The main Ubuntu validation is whether a worker can own the USB
connection directly and recover the phone for the next job.

These percentages are rough shares of the scope for an unattended Ubuntu host.
They include existing capabilities and exclude multi-host dispatch. They reflect
engineering judgment rather than measured effort or Ubuntu completion.

| Status | Estimated share | What we know and what remains |
| --- | ---: | --- |
| **Proven on a real phone** | **25%** | `mmd` drove three consecutive Firefox CI canaries on the same Pixel 7 over Mac USB ADB. DLL rejected overlapping starts, and each fresh container verified phone networking, ran one task, uploaded an artifact, and released the slot. The standalone networking demo also reached public HTTP with airplane mode on and Wi-Fi off. |
| **Established in Firefox CI** | **30%** | Generic Worker claims Taskcluster jobs and reports results, live logs, and artifacts. The existing Android bootstrap and worker-to-pool mapping give us the integration pattern. The canary exercised this lifecycle. Verify the Ubuntu worker image against the existing test harness before running a production-style Raptor job. |
| **Implemented, awaiting Ubuntu validation** | **15%** | The launcher has a direct USB mode that resolves the phone's current device node by serial and passes it through to the container. A fixture verified lookup after the node number changes. On Ubuntu, verify that the container's own ADB server reaches `device` state, that the phone can reach a public HTTPS endpoint with its radios off, and that unplugging and reconnecting the phone works on the next start. |
| **Known work for an unattended host** | **20%** | Add reboot and cleanup after each task, hold the reservation until the phone recovers, recover reservations after a launcher restart, and quarantine phones that fail recovery with a visible reason. The worker already checks ADB and phone-side networking before claiming work. |
| **Operational unknowns** | **10%** | Measure how reliably ADB and reverse tethering recover after a reboot. Run two phones at once to find out whether shared USB or host resources affect recovery or Raptor measurements. |

## Who dispatches what

**The manager owns pool eligibility.** `mmd` polls Taskcluster for pending
counts and decides which phones are eligible for each pool using its pool
configuration and Taskcluster quarantine state. It selects a phone for a
single-host launch or supplies eligible phones to the Fleet API for placement.

**DLL controls phone reservations and host capacity.** It enforces the
worker limit in the host's local configuration across all launches, starts the
container, and holds the phone reservation through cleanup and recovery. Even
phones assigned to different pools share the CPU and USB buses of their host.

**The worker wrapper prepares and recovers Android.** It starts ADB and
Gnirehtet, verifies phone networking, and starts Generic Worker. The proposed
post-job hook takes care of reboot after Generic Worker finishes.

**Generic Worker claims the actual task from Taskcluster.** Taskcluster provides
task priority, claim coordination, and retry handling. Generic Worker runs the
payload and reports logs, artifacts, and results.

```text
Taskcluster pending counts → Devicepool manager → Host launcher → Docker worker
                                                       │               │
                                                  reserves phone       └─ claims task from Taskcluster
```

## Reuse from existing workers

| Reuse | Build for our hosts |
| --- | --- |
| [Taskcluster pending counts and quarantine lookup](../mozilla_bitbar_devicepool/taskcluster_client.py), plus the pool-to-device mapping and capacity policy in the [mld manager](../mozilla_bitbar_devicepool/test_run_manager_lt.py) as references. | A new entry point and a host inventory that supplies device readiness and current worker state. |
| The production [`mozilla-bitbar-docker` image](https://github.com/mozilla-platform-ops/mozilla-bitbar-docker) for Android test dependencies, tool versions, the task environment, and the container entrypoint. | A pinned worker image that includes the PoC's USB networking and accepts device identity and scoped worker configuration at runtime. |
| The [Ronin Puppet Ubuntu 24.04 hardware worker migration](https://github.com/mozilla-platform-ops/ronin_puppet/commit/5d5af3013bfdadcdd651d9a2fbc6cc7f07c8dc30) for direct Generic Worker v115+ startup and configuration. | A complete `generic-worker.config` for the canary pool, with a stable worker ID, one-task limit, short idle timeout, and credentials supplied at runtime. |
| The existing Taskcluster task payload and test harness. | USB assignment, readiness checks, device recovery, and Docker lifecycle management. |

### Worker image and job recipe revisions

DLL owns the worker image and pins it by digest. The image ships the Android
tools, Generic Worker, Gnirehtet, and the code for the normal worker lifecycle.
This is the equivalent of BitBar's `DOCKER_IMAGE_VERSION`. `mmd` owns the
per-pool job recipe. Keep it in `mmd.yml` for now and use typed settings such
as `post: [reboot]` to select behavior already supported by the image. Named
recipe files can serve pools that share the same settings.
[BitBar image configuration](../config/config-v3-server.yml) ·
[LambdaTest user script configuration](../config/lambdatest.yml)

LambdaTest's versioned user scripts gave us a way to test runtime changes on
a vendor-managed image. Preserve that ability for controlled
comparisons in the device lab. Use the same worker image digest and comparable
phones for the baseline and candidate runs. If the change needs code, let a
test-pool recipe request an approved script bundle pinned to a revision. DLL
mounts the bundle read-only for that launch. For example, `test-1` can use the
image's recovery hook while `test-2` uses a candidate hook on the same image.

Use external scripts for controlled tests and one-off diagnosis or recovery.
Fold a proven change into the next image when it becomes part of the normal
worker lifecycle. Keep the image digest, recipe revision, and any script
bundle revision in the launch record so a canary result can be reproduced.
The current PoC uses a local image tag and inline recipes. Release pinning
and selecting a script bundle are proposed.

## `mmd` PoC

`mmd` is a Python console entry point beside `mbd` and `mld`. It reads
[config/mmd.yml](../config/mmd.yml) by default. The checked-in config polls
`proj-autophone/gecko-t-self-hosted-test-1` every 30 seconds and sends launch
requests to the local DLL. Use `--debug` (also `--dry-run`) to check the queue
and DLL readiness without launching workers, even when the queue is empty.

```sh
poetry run mmd
poetry run mmd --debug
```

The process beside Docker is the **device-lab launcher (DLL)**. In the current
PoC, one DLL instance serves one configured pool and phone. Set the pool's
`launch_url` to that instance's `/start` endpoint to enable launches, or use
`null` to monitor the pool in read-only mode. Each active pool currently uses
a distinct launcher URL.

A positive pending count triggers a device-state check. When DLL reports a
ready phone for the requested pool, `mmd` sends a loopback `POST /start`.
If the pool has a `post` setting, the request carries that list as JSON.
The checked-in canary pool uses `post: []`, so it leaves reboot timing to the
task. For dedicated Mac fleet phones that pass unattended recovery, enable
`post: [reboot]` to send `{"post": ["reboot"]}` and run the hook after Generic
Worker finishes a task. DLL also accepts an empty body for manual launches.

The HTTP `202` response contains the `container_id` once Docker starts the
container. HTTP `409` means the phone is occupied, and `503` means the launch
failed. Generic Worker claims the actual task and reports its result to
Taskcluster.

### Device state

DLL serves `GET /v1/devices` on the same loopback port. The PoC reports its
configured serial and pool. A networking-only instance reports a null pool.

```json
{
  "devices": [
    {
      "serial": "example-phone-serial",
      "pool": "proj-autophone/gecko-t-self-hosted-test-1",
      "state": "ready"
    }
  ]
}
```

An existing worker container makes the phone `busy`. On macOS, DLL requires
authorized ADB, `sys.boot_completed=1`, and an unlocked Android user before
it returns `ready`. A phone still booting or waiting for its first unlock is
`recovering`. An absent or unauthorized phone is `offline`. On Linux the
PoC checks for the USB device node. In both modes, the worker still verifies
ADB and Android networking before claiming a task. If DLL cannot check the
reservation or its status command fails, it returns `503`.

`mmd` reads `/v1/devices` from the same host and port as the launch URL. It
waits until the next poll when no phone in the pool is ready or the device
state check fails. DLL still reserves the device at launch time because its
state can change between requests. Reuse the snapshot in future multi-host
check-ins.

For the shared launcher, have DLL report available worker slots alongside
phone identities, hardware attributes, and local readiness. `mmd` uses this
inventory to apply its pool eligibility rules and size requests for the host.

Add Taskcluster quarantine support to `mmd` using the existing per-pool
quarantine lookup. Match quarantined worker IDs to device serials and omit
those phones from eligible capacity. DLL reports local recovery failures with
a quarantine reason.

### Proposed shared launcher endpoint

Bead `mtd-o6v` tracks implementation of this request.

For the single-pool pilot, copy [the config example](../config/mmd.yml) to
`config/mmd.local.yml` and enable `device_serials` with the eligible phones'
USB serials. The local file is Git-ignored. Start one DLL on the host with
`--serial` for each attached lab phone and `--max-workers 8` when all eight
phones are enrolled. Use `--host-adb` on Mac, where DLL allocates a consecutive
range of ports starting at `--relay-port`, and direct USB on native Ubuntu.
Stop the single-phone launcher before switching to the shared listener.
Run `mmd --config config/mmd.local.yml --once --dry-run` to verify inventory and
available slots before enabling launches. Keep `post: []` for non-reboot tests.

The single-pool launcher builds a separate worker configuration and signing
volume for each phone from the host's existing worker credentials. For this
local path, `mmd` sends the pool, selected phone serial, and requested
post-job actions to `POST /start`. The shared listener reports
`available_worker_slots` beside the phone inventory. `mmd` bounds starts using
pending demand, ready roster phones, and those host slots.

The proposed fleet request adds a launch ID and per-launch worker credentials.
It uses an `application/json` body.

```json
{
  "pool": "proj-autophone/gecko-t-self-hosted-test-1",
  "launch_id": "example-launch-001",
  "device_serial": "example-phone-serial",
  "post": ["reboot"],
  "worker_credentials": {
    "client_id": "project/autophone/gecko-t-self-hosted-test",
    "access_token": "<worker-token>"
  }
}
```

`mmd` supplies an eligible `device_serial` and the target Taskcluster `pool`.
DLL uses the pool for Generic Worker configuration and launch records. It
checks that the phone is local, ready, and unreserved and that the host has a
slot. Reuse the same `launch_id` on retries so DLL can return the recorded
outcome. DLL holds the phone's reservation through the job, reboot, and recovery.

For fleet launches, `mmd` supplies Taskcluster worker credentials with each
launch, following the LambdaTest and BitBar model. DLL writes them to the temporary Generic
Worker config for that launch and keeps them out of logs and durable launch
records. Requests between hosts use verified HTTPS.

### Enable the canary worker

The image pins Generic Worker 115.0.1, livelog, and the Taskcluster proxy. The
container starts ADB and Gnirehtet, then waits for Android to receive the
expected HTTP response from Firefox's connectivity endpoint. Once Android is
online, the container runs `generic-worker run --config …` as the unprivileged
`worker` user. Gnirehtet stays up for the task. The container requests VPN
shutdown on exit. The Mac PoC can also reboot and recover the phone after a task
with `--reboot-after-task`. Direct USB recovery on Ubuntu still needs validation.

The [Firefox CI worker client](https://github.com/mozilla-releng/fxci-config/pull/1468)
is `project/autophone/gecko-t-self-hosted-test`. It can claim work from
`proj-autophone/gecko-t-self-hosted-test-*` and use worker identities and
live-log tunnels under `device-lab`. A single client can serve `test-1`,
`test-2`, and `test-3`. A later hardware-specific pool needs its own claim grant.

For a new setup, copy
[mmd_env.sh.example](../mmd_env.sh.example) to a private `mmd_env.sh`. Fill in
the token from 1Password and set `MMD_DEVICE_SERIAL` to the phone's USB serial
from `adb devices -l`. `mmd` can read queue counts anonymously or use the
existing Taskcluster credential lookup. The worker token goes to Generic Worker.

```sh
docker build -t devicepool-usb-phone:poc poc/usb-phone
. ./mmd_env.sh
python3 poc/usb-phone/launcher.py
```

Add `--host-adb` for the Mac fallback. Use `--serial` to override the configured
phone. The launcher uses `device-lab` as the worker group, the serial as the
worker ID, and `test-1` as the default pool. Use `--pool` to select another
pool or `--worker-config` to supply a complete private JSON config. For the
networking-only demo, start the launcher without the worker credential vars or
a worker config.

The launcher generates a private temporary JSON config, mounts it read-only,
and removes it when the launcher exits. A Docker volume retains the worker
signing key. The worker exits after one task or an idle timeout. Use trusted
canary tasks because the Generic Worker insecure engine runs them as the same
Unix user that can read the worker credentials.

Verify the queue and DLL readiness with `mmd --once --debug`, then run `mmd` to enable launches.
Submit one canary task using [canary.sh](../poc/usb-phone/canary.sh) as the
script passed to `create_tc_task.py --script-file`. It checks ADB and networking from the phone,
logs the Android build and radio settings, and writes
`public/out/device-lab-canary.txt`, including the kernel boot ID for
before-and-after reboot comparisons. Trace the pending count, HTTP launch,
worker claim, and task result. Confirm the Android VPN prompt has been approved
and keep Wi-Fi and mobile data off while verifying USB networking.

The arm64 image reached the claim endpoint on a local stub queue, exited on
idle, and stopped the relay. With a simulated relay failure, it exited before
starting Generic Worker. Three real Firefox CI canaries then passed
back-to-back on one Pixel 7 via the Mac launcher. Each used a fresh container
and uploaded its Android networking result. A follow-up ADB canary recorded
Android 17, SDK 37, and the build and security patch levels.
[First batch task](https://firefox-ci-tc.services.mozilla.com/tasks/fZgmIOtMR-6_hpY3UHALbg) ·
[Last batch task](https://firefox-ci-tc.services.mozilla.com/tasks/XZnLt1kdSUS1Mx1DxU59Ww) ·
[Device-info task](https://firefox-ci-tc.services.mozilla.com/tasks/8_xzGyMqTeCDu0LpwShE2Q)

The first standalone canary claimed work from `test-1` even though the Worker
Manager pool lookup had returned HTTP `404`. Confirm the pool definition and
task routing for the Ubuntu pilot before rollout.

## First implementation on one host

1. Configure a dedicated canary worker pool and start with one phone. The host
   inventory maps each phone's hardware serial to a stable Taskcluster worker ID.
   Configure pool eligibility in `mmd` and confirm the standalone worker
   credential setup with Firefox CI.
2. Run the manager and launcher on the same host. In each poll, count workers
   already starting or waiting for a claim against pending demand. Bound new
   requests by both eligible ready phones and the available slots DLL reports.
   Pending counts can lag and a worker may start after the queue clears, so
   bound its idle wait.
3. Reserve the phone and a host worker slot atomically before calling Docker.
   Count all starting and running workers against the host limit.
   Release the worker slot if launch fails or the container exits. Start a fresh
   container for one task with only that phone's USB device passed through and
   an ADB server inside the container. The host service holds Docker access.
   Resolve the current USB node by serial before launch because the node can
   change on reconnect. Bring up USB networking and check connectivity from
   Android before starting Generic Worker.
4. After the worker exits, collect its startup and exit logs and keep the phone
   reserved through cleanup and reboot. Wait for Android to finish booting and
   for ADB to reconnect before offering the phone again. Quarantine a device
   that fails recovery and record the reason. Label containers with the phone
   and launch ID so the service can recover reservations after a restart.

Include the host, phone, worker pool, launch ID, and Taskcluster task and run
IDs where available in the launch record. That gives operators a way to
connect a Treeherder result to the host's USB and container events.

### Reboot between jobs

The pool's `post` list selects any reboot DLL should perform after the task.
Use an empty list when the task or harness requests reboot as its final
device action. Mid-task reboot and resume are outside the pilot scope.

DLL holds the reservation through disconnect, boot, and Android user unlock.
On Ubuntu, resolve the phone's current USB node by serial for the next
container. That worker starts its own relay and checks phone networking before
claiming work. Bead `mtd-q5f` tracks Ubuntu validation of the task-exit reboot.

In the Mac canary, the task issued the reboot as its final device action and
reported completion. `mmd` held the queued follow-up through the phone going
offline and the transient status failure. After the phone became ready, the
follow-up reported a different boot ID and passed with airplane mode on and
Wi-Fi off.
[Task-exit reboot](https://firefox-ci-tc.services.mozilla.com/tasks/F3XwP2AmRwqdDNE6i1hk1g) ·
[Follow-up task](https://firefox-ci-tc.services.mozilla.com/tasks/r2VH2Um-S_qpNhQ2ztWE_w)

A separate Mac probe showed that ADB can reconnect while Android still reports
`RUNNING_LOCKED` and Gnirehtet cannot start. That result informs DLL's
first-unlock readiness check between jobs.
[Mid-task reboot probe](https://firefox-ci-tc.services.mozilla.com/tasks/rrvVxcmIQB2MsxH2pZIQ8g)

Bead `mtd-zfa` tracks single-phone reboot recovery. In the manual Mac test,
the Pixel rebooted even though the `adb reboot` command timed out. DLL
reported `recovering`, and the follow-up canary ran with a new boot ID and
working USB networking. The existing ADB authorization and VPN consent
survived the reboot.
[Baseline task](https://firefox-ci-tc.services.mozilla.com/tasks/vHWtVxBjR2WYPdYHguq5Aw) ·
[Post-reboot task](https://firefox-ci-tc.services.mozilla.com/tasks/9Xlmjrj7R7C0Tf9yfh-6Fg)

On the Mac, run DLL with `--host-adb` so it can perform the `reboot` action.
For manual launches with an empty request body, the `--reboot-after-task`
flag sets the equivalent policy. After Generic Worker finishes reporting the
task, the wrapper stops Gnirehtet and requests `adb reboot`. DLL keeps the
slot reserved and returns `409` while the phone recovers. Before releasing it, the wrapper
checks that the same serial answers ADB, `sys.boot_completed` is `1`, the
current Android user is unlocked, and `/proc/sys/kernel/random/boot_id` has
changed. DLL reports interrupted or
timed-out recoveries as quarantined, backed by state under
`~/.local/state/device-lab/recovery/<serial>`. The Ubuntu implementation
will also need to resolve the USB node again after the device re-enumerates.

In the automatic Mac test, two canaries ran on different boot IDs and both
verified phone networking. `mmd` held the second task while DLL reported
`recovering`. The phone also rebooted again after the second job and returned
to `ready` about 20 seconds after DLL first reported recovery.
[First automatic-reboot task](https://firefox-ci-tc.services.mozilla.com/tasks/pPfS-aPUTLuKrh9uijjKcQ) ·
[Second automatic-reboot task](https://firefox-ci-tc.services.mozilla.com/tasks/Boi67B2ORoefZ26SkB4wew)

Cleanup also needs to clear the agreed test app data, profiles, and files.
The next worker restores USB networking and verifies connectivity before
claiming a task.

On December 10, 2026, two separate raw HyperExecute `lt_run_cmd` jobs ran on the
same LambdaTest `test-1` phone without our reboot hook. Both read
`/proc/sys/kernel/random/boot_id` and `/proc/uptime`. The boot ID stayed the same
and uptime increased by 395.27 seconds, confirming that the phone did not reboot
between those sessions. Our regular LambdaTest v10 job explicitly requests a
reboot in its HyperExecute `post` hook. The probe covered the raw private-cloud
job configuration used by `lt_run_cmd`.
[Raw diagnostic job](../mozilla_bitbar_devicepool/lambdatest/run_cmd.py) ·
[Mozilla v10 post-job hook](../mozilla_bitbar_devicepool/lambdatest/user_scripts/v10-disable-network-capture/hyperexecute.yaml.tmpl) ·
[HyperExecute YAML reference](https://www.testmuai.com/support/docs/deep-dive-into-hyperexecute-yaml/#post)

### Fleet phone setup checklist

- **Enroll a dedicated lab phone.** Start from the fleet's approved OS build
  or a clean reset. Record the model, serial, build, security patch, pool,
  host, USB port, and cable. Keep personal accounts and data off the device.
  Use a dedicated test account when a workload needs one.
- **Set Screen lock to None on dedicated unattended phones.** Reboot and
  verify that Android reports `RUNNING_UNLOCKED` without anyone touching
  the phone. On the Pixel, ADB and `sys.boot_completed` returned before
  the first unlock, while Gnirehtet's activity remained unavailable.
  Treat phones that require a first unlock as operator-attended until we
  have an unattended recovery method for them.
  [Android Direct Boot](https://developer.android.com/privacy-and-security/direct-boot)
- **Enable USB debugging and authorize the assigned ADB key.** Test that
  the phone reconnects with the same serial after reboot and cable replug.
  Confirm that the worker can install and launch the APKs its tests need.
  [Android USB debugging](https://developer.android.com/tools/adb#Enabling)
- **Configure USB reverse tethering.** Install the pinned Gnirehtet APK
  and approve its Android VPN prompt. For the pilot, use airplane mode
  with Wi-Fi off and the host on Ethernet. Check actual Wi-Fi status
  after restart and verify a phone-side HTTP request through the relay.
- **Set the power and display baseline.** Use a reliable data cable and a
  powered USB port. Keep the display awake while charging for workloads
  that require it. Record orientation, brightness, locale, and animation
  settings where they affect reproducibility.
  [Android developer options](https://developer.android.com/studio/debug/dev-options)
- **Control software and test state.** Schedule OS and app updates outside
  test windows and rerun the provisioning canary after changes. Apply the
  pool's cleanup policy to test apps, browser profiles, and files between
  runs while retaining the fleet's ADB and VPN setup.
- **Qualify the phone before adding capacity.** Run the ADB and networking
  canary, reboot, and run it again. Compare boot IDs, verify DLL waits for
  readiness, and record any operator steps still required.

BitBar documents post-run app and data cleanup and pre-run reboots. LambdaTest
documents configurable reset and retention for private devices. Our LambdaTest
setup script keeps the screen awake while powered, and our post-job hook
requests a reboot. The vendor lock-screen settings for our pools are
unverified.
[BitBar device cleaning](https://support.smartbear.com/bitbar/docs/general-information/handling-user-data/) ·
[LambdaTest private device reset and retention](https://www.testmuai.com/support/docs/public-cloud-vs-private-cloud/) ·
[Mozilla LambdaTest setup script](../mozilla_bitbar_devicepool/lambdatest/user_scripts/v10-disable-network-capture/setup_script.sh)

### Office device inventory and concurrency

On December 14, 2026, two canaries in
`proj-autophone/gecko-t-self-hosted-test-1` passed on the same Mac and
overlapped for about 29 seconds. Each phone had a distinct Taskcluster worker ID
and a temporary single-phone DLL instance with its own Docker container,
signing volume, and Gnirehtet relay port. Both relay logs recorded a connected
client, and both canaries verified ADB properties and phone-side HTTP. Reboot
was disabled and radio settings were left as configured. Both temporary VPN
sessions ended after the test.
[Pixel 7 canary](https://firefox-ci-tc.services.mozilla.com/tasks/L905VIpeSuiaSTYUfWilqA) ·
[Pixel 10 Pro canary](https://firefox-ci-tc.services.mozilla.com/tasks/NMKLYCg2TNaXDi_6f83gfg)

On December 15, 2026, `mmd` dispatched three canaries from the same pool
through one DLL listener with `--max-workers 2` and `post: []`. The first two
ran on separate phones with separate Gnirehtet relays and overlapped for 36.5
seconds. The third stayed queued while both slots were occupied and passed
on the Pixel 10 Pro after a slot opened. All three verified ADB properties
and phone-side HTTP.
[First Pixel 10 Pro canary](https://firefox-ci-tc.services.mozilla.com/tasks/fmJsr4I9SfCBoX4YNzEQIw) ·
[Pixel 7 canary](https://firefox-ci-tc.services.mozilla.com/tasks/PcJGXNcoQhOh8Lh2vKRYlw) ·
[Queued follow-up canary](https://firefox-ci-tc.services.mozilla.com/tasks/ICQ4X4MYRYihMYNcXoHERQ)

After the test, Gnirehtet was still running on the Pixel 10 Pro. Stopping the
app explicitly ended the lingering VPN service. Both phones' Gnirehtet
services were confirmed stopped, and the test queue was empty. Verify
automatic VPN shutdown during the pilot.

Bead `mtd-915` tracks the remaining Ubuntu and reboot checks. Repeat the
two-phone scheduling test on lab hardware, then reboot one phone after its
job exits while the other phone's task continues. Verify DLL withholds the
rebooting phone until it recovers.

The office tower is intended to hold a diverse Android inventory for occasional
tests. Track model, Android version, hardware serial, and physical USB slot.
Each request needs a matching available phone.

Set the maximum number of concurrent workers in each host's local DLL
configuration. Choose the limit using measurements of CPU headroom, USB bus
contention, and the topology of onboard controllers, hubs, and PCIe USB cards
under the workloads that host will run. A host can have more eligible phones
than worker slots.

Use several externally powered hubs on separate upstream ports, keep some
direct ports available, and map the real topology with `lsusb -t`. The Galaxy A55
uses USB 2.0. A55s on the same hub share its USB 2.0 uplink even when the hub
also supports USB 3. Validate that the full inventory enumerates and stays
charged. Add independent USB controllers if concurrent USB transfers show
contention.
[Samsung A55 specs](https://www.samsung.com/uk/smartphones/galaxy-a/galaxy-a55-5g-awesome-iceblue-128gb-sm-a556blbaeub/) ·
[USB hub architecture](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/usb-faq--introductory-level)

Use single-phone Raptor runs as the baseline for two- and eight-phone runs.
Mozilla previously reported seven to eight phones per BitBar host and observed
host CPU contention during Browsertime runs. For later Dell tower sizing,
evaluate 16–24 attached phones using the pilot measurements.
[BitBar capacity and host contention](https://bugzilla.mozilla.org/show_bug.cgi?id=1814835)

## Phone networking over USB

The intended direction is Android → USB → Linux host → wired Ethernet. Android
calls the opposite direction USB tethering, so the pilot needs **USB reverse
tethering**. Keep phone Wi-Fi off and disable mobile data during validation so a
fallback route cannot mask an issue with USB. The host uses its Ethernet uplink
for the manager and Taskcluster connections as well.
[Android tethering](https://support.google.com/android/answer/9059108)

Evaluate an ADB-based relay such as Gnirehtet on the pilot phones. It uses an
Android VPN interface and relays IPv4 TCP and UDP. Start with the relay in the
same per-phone container as the ADB server so it shares the existing USB
assignment and worker lifecycle. Check that Android can resolve DNS and reach
the required HTTPS endpoints before the worker starts claiming tasks. Check
that harness cleanup of ADB reverse mappings leaves the relay functional, and
that device provisioning can handle the VPN consent prompt.
[Gnirehtet](https://github.com/Genymobile/gnirehtet)

On Ubuntu, `adb reverse` carries traffic over USB to the Gnirehtet relay on
container loopback. The relay opens outbound connections through Docker's
normal networking and the host's wired uplink. The Mac demo uses an extra
`socat` forward and published loopback port because the Mac runs the ADB server.
On Ubuntu, all worker containers can reuse the same internal ports. One HTTP
listener per host is enough for DLL. On the Mac, each simultaneously active
worker would need a distinct published relay port.

For the PoC, the image pins the Gnirehtet release and verifies its SHA-256.
Before wider rollout, review the source, build the APK and relay from a pinned
revision, and sign the APK with a key we control.

Measure Raptor variance and ADB transfer times with both phones active. The
relay and test tooling share the ADB transport, so traffic from the relay can
affect measurements. If the relay changes workload behavior, evaluate an
Ethernet-over-USB mode supported by the pilot hardware while keeping phone Wi-Fi
off.

### One-phone demo with Docker Desktop

Plug the phone into the Mac and authorize macOS ADB. The HTTP launcher starts
the same worker image used by the direct USB PoC. In this mode the container's
ADB client uses `host.docker.internal:5037` to reach the Mac ADB server. The
phone stays on USB. The Gnirehtet relay runs in the worker container and is
published on the Mac's loopback port `28481`, where the ADB reverse connection
terminates. Start from the repo root, with `PHONE_SERIAL` set to the spare
phone's serial.

```sh
adb start-server
adb devices -l
docker build -t devicepool-usb-phone:poc poc/usb-phone
python3 poc/usb-phone/launcher.py --host-adb --serial PHONE_SERIAL
```

From another terminal, run `curl -i -X POST http://127.0.0.1:28480/start` and
`docker logs -f devicepool-usb-phone`. Approve Android's VPN prompt when it
appears. Put the phone in airplane mode, keep Wi-Fi off, and load a page from
the phone. Stop the Android Gnirehtet session from its notification before
stopping the worker with
`docker stop devicepool-usb-phone`.

**Mac demo verified, December 10, 2026.** The HTTP launcher returned `202`
and rejected a second start with `409`. The worker installed and started
Gnirehtet via macOS ADB over USB. The Pixel 7 received HTTP 200 and the expected
response body from a temporary Mac HTTP server while in airplane mode with Wi-Fi
off. A separate request made from Android returned HTTP 200 from `example.com`
with the same radio settings.

The production equivalent uses the direct USB mode below. It starts its own
ADB server and keeps the relay in the container with no published port.
[Docker Desktop host networking](https://docs.docker.com/desktop/features/networking/networking-how-tos/)

### Direct USB proof of concept

Bead `mtd-s7v` tracks direct USB and reverse-tethering validation on Ubuntu,
including ADB forwarding and recovery when the phone re-enumerates. If
container-owned ADB cannot support those operations, evaluate a host ADB
service that exposes only the assigned phone.

In direct USB mode, ADB and the Gnirehtet relay run inside one Linux Docker
container. The Linux Docker engine must see the phone as a USB device, and the
worker container receives only that device node. Start by testing launch and
networking independently of Taskcluster, then use the same mode for the Ubuntu
canary.

Docker Desktop can import a USB/IP device into its Linux VM. An exporter on
macOS has to share the physical phone first. One candidate, `usbipd-mac`, has
documented a case where USB import succeeds but ADB does not finish its
handshake. Use `adb devices -l` inside the container to check that the phone
reaches `device` state. If that route fails, use a QEMU-backed Linux VM on the
Mac with USB forwarding, and run Docker and the launcher inside the VM. The
same container and launcher also run on native Linux.
[Docker Desktop USB/IP](https://docs.docker.com/desktop/features/usbip/) ·
[usbipd-mac ADB validation](https://github.com/beriberikix/usbipd-mac/blob/main/Documentation/development/android-adb-validation.md) ·
[UTM USB forwarding](https://docs.getutm.app/guest-support/sharing/usb/)

Build the PoC image, then give the local launcher the spare phone's serial. Run
these commands from the repo root on the Linux Docker host or inside the Linux
guest. The launcher resolves the USB node from that serial on each request.
When running the launcher on macOS against Docker Desktop, add `--usb-device`
with the current `/dev/bus/usb/BBB/DDD` node from Docker Desktop's Linux VM.

```sh
docker build -t devicepool-usb-phone:poc poc/usb-phone
python3 poc/usb-phone/launcher.py --serial PHONE_SERIAL
```

From another terminal on the launcher host, call the endpoint and follow the
container log. The launcher binds to loopback, accepts `POST /start` with an
empty body, and returns `202` with a container ID. A second start while the phone
is occupied returns `409`. The image and device come from the local launcher
configuration. A dedicated Docker volume preserves the container's ADB key.

```sh
curl -i -X POST http://127.0.0.1:28480/start
docker logs -f devicepool-usb-phone
```

Approve the container's ADB key and Android's VPN prompt on first use. Turn off
phone Wi-Fi and mobile data, then load an HTTPS page in Firefox on the phone.
Use the Ubuntu host's wired Ethernet uplink for the pilot. Stop the container with
`docker stop devicepool-usb-phone`. Reconnect the phone and repeat the request.
On Linux the next request should find the new USB node automatically.

**Mac test, December 10, 2026.** On macOS 26.7.3 with Docker Desktop 4.101,
the Mac's ADB server authorized a Pixel 7 over USB. After releasing it from
the Mac ADB server, a temporary loopback-only build of `usbipd-mac` (`1c2ab45`)
exported the phone. Docker Desktop imported it and exposed a USB device node.
The live HTTP call returned `202` and a second start returned `409`. ADB inside
the worker detected the phone's serial but stayed `offline` with Debian ADB
29.0.6 and 34.0.5. The 34.0.5 libusb backend also reported `offline`. The
reverse-tethering test remains pending because the worker did not reach
Android authorization.

## Managing multiple DLL hosts

Run a DLL agent beside Docker on each host and give `mmd` one logical Fleet API.
For the two-host trial, run the API alongside `mmd`. If it later needs separate
deployment or multiple replicas, use one endpoint backed by shared durable
state for inventory and launch assignments.

- **`mmd`** calculates demand from Taskcluster pending counts and workers
  already starting or waiting to claim work. It supplies the target pool and
  eligible phones for placement. Pool eligibility can evolve in `mmd`
  independently of how agents manage hardware.
- **Fleet API** tracks host and phone inventory, available worker slots, and
  launch status. It selects eligible phones on hosts with fresh check-ins and
  room for more workers, accounting for outstanding assignments. Operators
  can drain a host before maintenance, quarantine a phone, and inspect why
  a request is waiting for capacity.
- **DLL agent** checks in over outbound HTTPS. It rechecks the requested phone
  and host slot, reserves both before starting Docker, and manages local
  recovery. Generic Worker communicates directly with Taskcluster for task
  claims, logs, artifacts, and results.

### Remotely operated second host

After the Toronto single-host pilot, bring a second lab host online and run
Firefox CI canaries on both hosts through the same Fleet API. A second office
host is sufficient to prove remote operation. Plan for someone on site to
connect or replace physical hardware when needed.

- Enroll the host with its own identity. Verify that the agent receives
  versioned configuration and reports the applied revision, phone readiness,
  worker capacity, and health.
- Drain the host remotely and let active jobs finish. Roll out a DLL update,
  run a canary, and return the host to service. Exercise rollback and verify
  that the DLL software and worker image can be rolled back independently.
- Restart the host and verify that it checks in again, reconciles its phones
  and reservations, and resumes taking work. When a problem needs someone on
  site, identify the affected host and phone or USB port.

### Volunteer-hosted lab kits

A longer-term option is to ship willing employees a small managed host, such
as a Mac mini, a set of Android phones, and a labeled USB harness. The host
would check in over outbound HTTPS and receive configuration and updates from
RelOps. Volunteers would connect power and Ethernet and help with occasional
physical maintenance. RelOps would handle software updates, monitoring, and
recovery. A hosting incentive could recognize volunteers for keeping the kit
available during an agreed window.

If we try a volunteer-hosted kit, start with one after the second-host
milestone. Compare uptime, support time, and cost per healthy device-hour
with the office lab, including hardware, shipping, spares, and operator time.
Start with general Android CI and measure host-to-host variability before
using the kits for Raptor comparisons. Use the results to decide whether
to expand and what hardware to ship.

### Proposed wire protocol

Start with one JSON endpoint, `POST /v1/check-in`, called at a short interval with
one request in flight per agent. Consider long polling if the interval adds
meaningful launch latency.

| Direction | Contents |
| --- | --- |
| Agent → Fleet API | Phone IDs, hardware attributes, local readiness, available worker slots, and launch status. The check-in also serves as the heartbeat. |
| Fleet API → agent | Zero or more `start` instructions with the shared launcher request fields and an expiry. The reply also acknowledges reported launch results. |

Retry delivery with the same launch ID until the agent reports it or the request
expires. The agent records the reservation durably before starting Docker and
returns the recorded outcome on duplicate delivery. It rejects expired starts,
starts for unknown or unavailable phones, and new launches when the host has
no worker slots available. It reports terminal results until the Fleet API
acknowledges them. Docker labels let the agent reconcile launches after a crash
between reserving a phone and recording the container state.

If check-ins stop, the Fleet API stops assigning launches to that host.
Outstanding starts reserve the selected phone and consume capacity until a
check-in accounts for them or they expire. Running workers can finish through
Taskcluster. A reconnecting agent reconciles its containers and reservations
before advertising capacity again. After an API restart, wait for fresh
inventory before dispatching to a host.

### Transport and host authentication

Use standard HTTPS with server certificate and hostname validation. Give each
agent its own randomly generated bearer token, provisioned through host secret
management. The Fleet API maps that token to exactly one host and its allowed
inventory. Rotation or revocation is per host. Keep tokens out of logs, URLs,
and worker containers. This is separate from Taskcluster worker authentication.
[Bearer token transport](https://www.rfc-editor.org/rfc/rfc6750.html#section-5.3)

Certificate verification lets the agent confirm it is talking to the manager
before sending its token or accepting a start instruction. A TLS connection with
verification disabled can encrypt traffic to an impostor. A TLS pre-shared key
can authenticate peers without certificates because both sides prove possession
of the key during the handshake. Use HTTPS for the pilot. With outbound agent
connections, only the Fleet API needs a server certificate. Use an existing
ingress with automated renewal if available, or an ACME-capable reverse proxy
on a standalone manager.
[TLS 1.3 authentication](https://www.rfc-editor.org/rfc/rfc8446.html#section-1) ·
[Caddy automated renewal](https://caddyserver.com/docs/automatic-https)

For private TLS, install the public certificate of a long-lived private CA as
an explicit trust bundle on each agent. Issue the manager a server certificate
for its hostname under that CA. The manager can renew its certificate and rotate
its key while agents keep the same trust bundle. An initial pilot can also trust
a self-signed manager certificate directly. Replacing that certificate requires
updating the agents' trust bundles. If the manager calls agents directly, each
agent needs a server certificate, and the manager can use one CA bundle for all
of them.
[Requests TLS verification](https://requests.readthedocs.io/en/stable/user/advanced/#ssl-cert-verification)

The agent accepts a typed `start` instruction and constructs the Docker launch
from local configuration, including the approved image and device mapping. The
wire protocol has no shell command, Docker socket, or port-forwarding operation.
If the manager is reachable over an existing private network or VPN, use it as
the network path and keep HTTPS and per-host identity. Mutual TLS is an option
if host certificate provisioning and rotation are already available.

## Pilot acceptance

- On the Ubuntu host, pass one attached phone's USB device directly into the
  worker container and verify that the container's own ADB server reaches
  `device` state. Confirm that Android can make an HTTPS request over USB with
  Wi-Fi and mobile data off, then reconnect the phone and repeat through the
  same `POST /start` endpoint.
- Observe a real Firefox CI canary task in `mmd`, confirm that it triggers a
  single launch, and check live logs, artifacts, and worker identity. Before
  submitting a standalone Raptor job, compare its bootstrap with the
  production worker and verify archive extraction and baseline-profile
  generation before the harness can clear or uninstall Fenix.
- After the first task, verify that cleanup and reboot complete automatically,
  then run a second task on the same phone. Compare kernel boot IDs to verify
  the reboot and confirm USB networking returns before the second task is claimed.
- Queue three canaries with two eligible phones. Verify two run on distinct
  workers and the third waits. Reboot one phone after its job exits while the
  other task continues. Verify that DLL withholds the rebooting phone and
  checks readiness before the next worker claims a task. Keep Wi-Fi and mobile
  data off on both phones. Separately, verify that unexpected USB loss follows
  Taskcluster's infrastructure failure path and leaves the other task running.
- Verify that Gnirehtet stops on each phone after its worker exits, including
  after back-to-back jobs.
- Configure a worker limit below the number of eligible phones and verify that
  simultaneous requests across pools cannot exceed it. Then set the pilot
  host's limit to eight and verify that eight canaries overlap on distinct
  workers and all complete. Restart DLL while a worker is running and verify
  that it counts the existing worker and restores the phone reservation before
  accepting launches. Verify that an offline or quarantined phone stays out of
  scheduling while jobs continue on eligible phones.
- Run a representative Firefox Android workload with eight active phones.
  Compare Raptor timing and variance at one, two, and eight active phones on
  the same host. Use the results to identify any USB topology or CPU allocation
  changes needed to sustain eight concurrent jobs.

## TODOs

These follow-ups are tracked here until they need their own beads.

- **Set up the Ubuntu office pilot.** Choose the first phone models and
  inventory their serials and USB slots. Verify Firefox CI pool definitions,
  task routing, and worker grants. Decide how to separate pools by hardware,
  capabilities, and task trust level.
- **Add Taskcluster quarantine to `mmd`.** Match quarantined workers to
  phone serials, exclude them from eligible capacity, and surface recovery
  failures from DLL.
- **Define cleanup between jobs.** Decide which app data, profiles, and files
  to clear and which recovery failures need an operator.
- **Recover reservations after restart.** Reconcile Docker labels and saved
  launch state so a restart preserves reservations for running and recovering
  phones.
- **Validate the Firefox Android harness on Ubuntu.** Compare its bootstrap
  with the production worker and verify archive extraction and baseline-profile
  generation before running a standalone Raptor job.
- **Measure host capacity and launch overhead.** Record USB transfer time,
  host CPU load, queue-to-claim latency, and idle-worker cost during pilot runs.
- **Audit and package Gnirehtet.** Review pinned source, reproduce the relay
  and APK builds, and sign the APK with a key we control before wider rollout.
- **Bring a second host online.** Implement Fleet API placement and remote
  operations once the Toronto pilot works. Test retrying a start after
  dropping the check-in reply, rejecting a revoked token, and rejecting
  inventory reported by another host's token.
