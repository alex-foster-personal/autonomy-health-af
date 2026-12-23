# autonomy-health-af

Started Sun 6 Sep 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

autonomy-health-af is a small observer that runs read-only health commands you supply, records whether they all passed, and reports a failure if a command breaks, a task stops making progress, or the observer itself stops running. It is for people who leave long-running agents, workers or jobs unattended and want to check on them from a separate process, ideally on a separate machine.

![A health check that turns false when a coding agent stops making progress, turns true when it moves again, and reports a dead watcher.](docs/demo.svg)

It is one Python file, `peer_health.py`, using only the standard library.

## Requirements

- macOS or Linux. Windows is not supported.
- Python 3.10 or newer. Check with `python3 --version`; the `python3` that ships with Apple's command line tools can be older.
- `ssh`, only if your probes reach other machines.

## Install

```sh
git clone https://github.com/alex-foster-personal/autonomy-health-af.git
cd autonomy-health-af
```

There is nothing else to install.

## Use

Try the included example from the repository folder:

```sh
mkdir -m 700 /tmp/autonomy-health-af-demo
touch /tmp/autonomy-health-af-demo/heartbeat
python3 peer_health.py --config examples/config.example.json check
python3 peer_health.py --config examples/config.example.json status
```

If `mkdir` says the folder already exists, make sure it is yours before going on, or use another path here and in the config. On a shared machine, another user who owns that folder could change the result.

`check` prints something like this and exits 0:

```json
{"healthy": true, "checked_at": 1800000000.0, "probes": [{"name": "local-task", "healthy": true, "exit_code": 0, "duration_seconds": 0.03, "last_progress_at": 1799999999.0, "state": "active"}]}
```

Remove the heartbeat file and run `check` again: it exits 1 and reports the probe as unhealthy.

| Command | What it does | Exit code |
|:--|:--|:--|
| `check` | Runs every probe once, writes the receipt, prints it | 0 if all healthy, otherwise 1 |
| `watch` | Repeats `check`, printing only when a probe's health or error changes | Runs until stopped |
| `status` | Reads the last receipt without running probes | 0 if healthy and recent, otherwise 1 |

A bad config or a missing receipt prints a JSON error to stderr and exits 1.

## Configuration

A JSON file. All fields are required.

| Field | Meaning |
|:--|:--|
| `probes` | Non-empty list of probes |
| `receipt` | Absolute path of the result file |
| `interval_seconds` | Pause between rounds in `watch` |
| `stale_seconds` | Age at which `status` rejects a receipt. Must exceed `interval_seconds`; make it larger than the interval plus all probe timeouts added together |

Each probe:

| Field | Meaning |
|:--|:--|
| `name` | Unique label |
| `argv` | Command and arguments as a list. No shell is involved, so `~`, `$VAR` and pipes are not expanded. Relative paths are resolved from the folder the observer runs in |
| `timeout_seconds` | Time limit for the command |
| `healthy_field` | Name of a boolean in the command's JSON output, or `null` to judge by exit code alone |
| `progress_stale_seconds` | Maximum age of `last_progress_at`, or `null` for things that have no progress to track |

## Writing a probe

A probe is any command that prints one JSON object to stdout. It is healthy when it exits 0 and, if `healthy_field` is set, that field is `true`. With `healthy_field: null` it must still print a JSON object.

When `progress_stale_seconds` is set, the object must also contain `last_progress_at` (Unix time in seconds), unless its `state` is `"paused"` or `"completed"`. A missing, old or future time is unhealthy.

`examples/probe_heartbeat.py` is a working probe based on a file that your task touches. Writing `paused` or `completed` into that file turns off the progress check until you empty it again.

To check another machine, make `ssh` the command, as in `examples/config.ssh.example.json`. Copy the probe to that machine first and change the host name and paths. `BatchMode=yes` stops `ssh` waiting for a password, so key login must already work. `ssh` passes the remote arguments through the remote shell, so quote anything containing spaces or shell characters.

## Run it continuously

Put `peer_health.py` and your `config.json` in one folder, and use absolute paths in the config for probe scripts and the receipt. Keep the receipt in a folder only you can write to. Run `check` by hand first. Background services have a short `PATH`, so give full paths to interpreters and other programs.

**Linux (systemd user service):**

```sh
mkdir -p ~/.local/share/autonomy-health-af ~/.config/systemd/user
cp peer_health.py ~/.local/share/autonomy-health-af/
# create ~/.local/share/autonomy-health-af/config.json
cp examples/autonomy-health-af.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now autonomy-health-af
journalctl --user -u autonomy-health-af -f
```

The unit runs `/usr/bin/python3`; edit it if your Python 3.10 or newer is elsewhere. To keep it running while you are logged out, run `loginctl enable-linger "$USER"`.

**macOS (launchd):** copy `examples/io.github.alex-foster-personal.autonomy-health-af.plist` to `~/Library/LaunchAgents/`, replace every `/ABSOLUTE/PATH`, then:

```sh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.github.alex-foster-personal.autonomy-health-af.plist
```

## Uninstall

Linux:

```sh
systemctl --user disable --now autonomy-health-af
rm ~/.config/systemd/user/autonomy-health-af.service
systemctl --user daemon-reload
rm -r ~/.local/share/autonomy-health-af
```

If you enabled lingering only for this, also run `loginctl disable-linger "$USER"`.

macOS:

```sh
launchctl bootout gui/$(id -u)/io.github.alex-foster-personal.autonomy-health-af
rm ~/Library/LaunchAgents/io.github.alex-foster-personal.autonomy-health-af.plist
```

Then delete the folder you made and any receipt outside it.

## How it works

Probes run one after another, each in its own process group. On timeout the group is killed and the output pipes are closed, so a leftover child cannot stall the observer. The receipt is written to a temporary file with owner-only permissions and renamed into place.

The receipt holds the overall result and time, and each probe's name and result. An unhealthy probe also has an error message. A command that finished has its exit code and duration. If it also printed a JSON object with any required health field, `last_progress_at`, `checked_at`, `state` and `intentional_state` are kept when present. Those four values are copied as they are, so do not put secrets in them. Other probe output, including stderr, is not stored. If a command cannot be started, the stored error can include the program's path.

A recent receipt shows that the checks ran. It shows progress only for probes that set `progress_stale_seconds`.

## Test

```sh
python3 -m unittest -v
```

The tests start real subprocesses and write temporary files under `.tmp/`.

## Known gaps

- No notifications. You need something else to call `status` or read the logs and alert you.
- Nothing watches the observer unless you run `status` from somewhere else.
- Probes run one at a time, so slow probes delay the others and lengthen each round.
- Probe output is held in memory with no size limit.
- If a round cannot write the receipt (for example, the disk is full), `check` or `watch` exits with an error (the service templates restart `watch`), and `status` keeps reading the previous receipt until it is older than `stale_seconds`.
- A child process that moves to its own process group can outlive a timeout.
- A timeout on an `ssh` probe kills the local `ssh`; the command on the other machine may keep running.
- Stopping `watch` during a probe can leave that probe running. The systemd unit cleans this up with `KillMode=control-group`.
- Progress times from another machine depend on both clocks agreeing. A clock running ahead can look future-dated.
- `status` does not compare the receipt with the current config. After editing the config, run `check` or restart `watch`.
- The systemd and launchd examples are templates; the tests do not install or run them.

## Licence

Apache-2.0. Copyright 2026 Alex Foster. See `LICENSE`.
