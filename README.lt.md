# mld: mozilla-lambdatest-devicepool

## Check private-cloud device availability

Use `lt_device_availability` with one or more LambdaTest device UDIDs or exact
phone model names. By default it opens an interactive dashboard with one row
per device, the update interval, next API check, elapsed wait time, and active
device count. Press `q` to quit. Add `--wait` to exit automatically once every
matched device reports `active`.

```shell
poetry run lt_device_availability RZCXC19G1DM
poetry run lt_device_availability RZCXC19G1DM RZCXC19G1DN --wait --interval 15
poetry run lt_device_availability RZCXC19G1DM --no-tui
```

When a phone model name is supplied, every matching physical device must be
active before `--wait` exits. `--no-tui` (and non-interactive terminals) emits
one compact status line for each API refresh instead.

## Report Docker host placement

Load your LambdaTest credentials before running the command.

```shell
poetry run lt_docker_host_report
poetry run lt_docker_host_report --stdout
poetry run lt_docker_host_report --json
```

The report shows every Docker host by default. Each host has a table listing
its phones, LambdaTest state, latest Taskcluster run, running HyperExecute job
numbers, quarantine expiry, and links to placement evidence. Phones without a
verified host appear at the end. The command checks earlier runs when the
latest log lacks placement evidence. For phones assigned to a configured
pool, runs from previous pools can provide historical evidence but placement
requires a matching run from a configured pool. By default, the command saves
a file like `lt-docker-hosts-20261210T093900Z.md` in the current directory and
prints its path. The timestamp is UTC. Use `--stdout` for Markdown on standard output
or `--json` for JSON on standard output. The command emits the partial report
and exits with status 1 if a Taskcluster pool lookup fails or the HyperExecute
job scan is incomplete.

## Pass environment variables to `lt_run_cmd` scripts

Use repeatable `--env NAME=VALUE` arguments to make values available to a
local script passed with `lt_run_cmd --script`. The script can read them as
ordinary environment variables alongside `DEVICE_SERIAL`.

```shell
poetry run lt_run_cmd --script ./collect.sh --device RZCXC19G1DM \
  --env RUN_LABEL=nightly --env RETRIES=3
```

Variable names must be shell-style names and cannot be repeated. Avoid placing
secrets directly on the command line, where they may be retained in shell
history or process listings.

Detects pending Taskcluster jobs and starts tasks at Lambdatest to handle them.

Lambdatest job launching is done via their Hyperexecute CLI tool (that handles the API requests).

## Configuration

Configuring `mld` requires creating environment variables and a yaml configuration file for Bitbar. See `config/lambdatest.yml`.

## Usage

```bash
mld --help

# run locally in debug mode (no LT API jobs started)
. ./lt_env.sh
mld --debug
```

## Deployment

### Environment Variables

For a new setup, copy [lt_env.sh.example](lt_env.sh.example) to a private
`lt_env.sh` and fill in the credentials. The Mozilla deployment env file
is stored in 1Password.

### getting the hyperexecute binary

See https://www.lambdatest.com/support/docs/hyperexecute-cli-run-tests-on-hyperexecute-grid/.


### Systemd Unit Installation

```bash
sudo cp service/lambdatest.service /etc/systemd/system/lambdatest.service
sudo systemctl daemon-reload
```

### Service Logs

To follow the log output of the lambdatest service, run:

`sudo journalctl _SYSTEMD_UNIT=lambdatest.service --follow`

## Job Tracing

Linking Taskcluster jobs to Lambdatest jobs bidrectionally.

### LT->TC

Go to the 'Post Steps' tab of the selected job in the LambdaTest Hyperexecute UI (https://hyperexecute.lambdatest.com/hyperexecute/jobs). Reveal the 'Post' step's output. You should see text similar to:

generic-worker-metadata.json contents:

```json
{
  "lastTaskUrl": "https://firefox-ci-tc.services.mozilla.com/tasks/Ym_uHmb0TmC_f45Wv8uw3w/runs/0"
}
```

### TC->LT

Search for `lambdatest` in the Taskcluster job's log. You should find content similar to:

```
[task 2025-06-02T22:27:14.576Z] LambdaTest Job Number: 21724
[task 2025-06-02T22:27:14.576Z] LambdaTest Job URL: https://hyperexecute.lambdatest.com/hyperexecute/task?jobId=0e05dbf5-7cec-44a2-a63c-1d8c01525009&link=&logType=&order=&scenario_search_text=&taskId=HYPL-1611945-1748903159145866048AYB&taskStatus=
```

## Development Notes

### Differences between MBD and MLD

#### Device Pools: Server-side vs Client-side

MBD submits Bitbar tasks to several Bitbar projects. The projects map to our Taskcluster worker pools.

At Lambdatest, we can't easily create arbitary groups of devices so MLD must manage them.

### Execution Loop Overview

```bash
# overview:
#   1. do configuration / load config data
#   2. in loop:
#     a. update tc queue counts
#     b. update lt job status (how many running per group)
#     c. update lt device status (how many devices in each state per group)
#     d. calculate number of jobs to start
#     e. start jobs for the appropriate tc queue with selected devices
```

### Execution Loop Implementation Details

Ordered by complexity and date implemented.

1. starts a single job, foreground, targets device_type-os_version
  - replica of jmaher's PoC
2. starts multiple jobs, --no-track, foreground, targets device_type-os_version
  - works, current default
  - known issues
    - slow start problem: if 60 jobs come in, will take awhile to have 100% utilization (takes awhile to start jobs)
3. starts a single job with hyperexecute yaml concurrency, --no-track, foreground, targets device_type-os_version
  - didn't work (theoretically should, check with LT about my understanding of field), needs more investigation.
4. (CURRENTLY IMPLEMENTED) starts multiple jobs, --no-track, background, targets single device (device_type-os_version and udid)
  - need to track specific free devices in app
  - enables creation of multiple device pools per device type
# Idle pool wake-up (experimental)

`poetry run mld-wakeup` opens an interactive dry-run view of enabled LambdaTest
pools. Use the arrow keys to select a pool, `w` to manually wake it, `r` to
refresh, Page Up/Down to scroll, `e` to submit automatically eligible batches,
or `q` / Ctrl-C to quit. Manual wake ignores recent activity but still skips
pools with pending or claimed tasks. Refresh to see the state and worker ID of
tasks submitted in this session. The view refreshes automatically every five
minutes; use `--refresh-seconds` to change the interval. Automatic refresh never
submits tasks. Mozilla LDAP client IDs supply the task owner
email automatically; use `--owner EMAIL` to override it or for other clients. Use `--no-tui`
for a plain report, and `--pool a55-alpha` to inspect one project. The command reads
`~/.tc_token` by default; `--tc-token PATH` selects another credentials file.
The default pool and phone activity cutoffs are four days and 18 hours; override
them with `--pool-idle-days` and `--phone-idle-hours`.

`--execute` submits one `sleep 60` task per configured phone in
a fully idle pool. It skips pools with pending or claimed tasks, including
previous wake-up tasks. This is a one-shot command: it does not yet monitor
coverage or retain cooldown state between invocations. List APIs are approximate,
so simultaneous invocations could create duplicate batches.

### Wake-up client credentials and scopes

The mld wake-up scheduler uses a dedicated client for all wake-up reads and
submissions. Store its credentials in the private deployment environment
file in 1Password, using these variables:

```sh
export WAKEUP_TC_CLIENT_ID='project/autophone/...'
export WAKEUP_TC_ACCESS_TOKEN='...'
```

`mld-wakeup` uses these variables when set, falls back to `~/.tc_token`, and
accepts `--tc-token` to select a credentials file explicitly. Both variables are
required for mld's wake-up scheduler, including log-only mode.

Set `global.wakeup_mode` to `disabled` (the default), `log-only`, or `submit`.
The scheduler checks every 30 minutes but waits one hour after mld starts before
submitting any tasks. It handles fully idle pools only and spaces pool batch
starts at least five minutes apart. It rechecks each pool before starting its
batch; an outstanding or failed batch in one pool does not block other pools.
An incomplete batch logs a warning, and a batch that reached no workers is
cooled down for 18 hours. These timers and batch tracking are in memory and reset
when mld restarts. Debug mode always uses log-only behavior.

The current wake-up task uses lowest priority, project `none`, scheduler `-`,
no routes, and no task scopes. The following scopes cover the current queue
and worker lookups, task status, and task creation for the LambdaTest queues:

```text
worker-manager:list-workers:proj-autophone/gecko-t-lambda-*
queue:get-task-queue:proj-autophone/gecko-t-lambda-*
queue:pending-list:proj-autophone/gecko-t-lambda-*
queue:claimed-list:proj-autophone/gecko-t-lambda-*
queue:status:*
queue:create-task:lowest:proj-autophone/gecko-t-lambda-*
queue:create-task:project:none
queue:scheduler-id:-
```

The wildcard can be replaced with explicit worker types to restrict the
client further. Task IDs are generated at submission, so task-status access
uses `queue:status:*`. Confirm the effective scopes on the deployed Firefox CI
client before enabling submissions. A failed lookup prevents submission for
that pool.
