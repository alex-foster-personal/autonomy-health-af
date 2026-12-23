# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Run read-only health commands and record whether they all passed.

A failed, malformed or timed-out probe makes the result unhealthy, and an old
receipt is never reported as healthy. Paused or completed work is whatever each
probe says it is. This program does not start or resume any task.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Probe:
    name: str
    argv: list[str]
    timeout_seconds: float
    healthy_field: str | None
    progress_stale_seconds: float | None


@dataclass(frozen=True)
class Config:
    probes: list[Probe]
    receipt: Path
    interval_seconds: float
    stale_seconds: float


def _read_config(path: Path) -> Config:
    data = json.loads(path.read_text())
    probes = [Probe(**item) for item in data["probes"]]
    if not probes or len({item.name for item in probes}) != len(probes):
        raise ValueError("probes must be nonempty with unique names")
    for probe in probes:
        if (
            not probe.name
            or not isinstance(probe.argv, list)
            or not probe.argv
            or not all(isinstance(arg, str) and arg for arg in probe.argv)
        ):
            raise ValueError("each probe requires a name and nonempty argv strings")
        if (
            not math.isfinite(probe.timeout_seconds)
            or probe.timeout_seconds <= 0
            or (
                probe.healthy_field is not None
                and not isinstance(probe.healthy_field, str)
            )
            or probe.healthy_field == ""
        ):
            raise ValueError(
                "each probe requires a positive timeout and healthy_field string or null"
            )
        if probe.progress_stale_seconds is not None and (
            not math.isfinite(probe.progress_stale_seconds)
            or probe.progress_stale_seconds <= 0
        ):
            raise ValueError(
                "progress_stale_seconds must be positive and finite, or explicitly null"
            )
    config = Config(
        probes,
        Path(data["receipt"]),
        float(data["interval_seconds"]),
        float(data["stale_seconds"]),
    )
    if not config.receipt.is_absolute():
        raise ValueError("receipt must be an absolute path")
    if (
        not all(
            math.isfinite(value)
            for value in (config.interval_seconds, config.stale_seconds)
        )
        or config.interval_seconds <= 0
        or config.stale_seconds <= config.interval_seconds
    ):
        raise ValueError("stale_seconds must exceed positive interval_seconds")
    return config


def _probe(probe: Probe) -> dict[str, Any]:
    started = time.monotonic()
    process = subprocess.Popen(
        probe.argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, _ = process.communicate(timeout=probe.timeout_seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # The group has already exited (macOS reports a zombie-only group as
            # PermissionError), or cannot be signalled; wait() below tells which.
            pass
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return {
                "name": probe.name,
                "healthy": False,
                "error": "probe timeout; process did not reap within one second",
            }
        return {"name": probe.name, "healthy": False, "error": "probe timed out"}
    result: dict[str, Any] = {
        "name": probe.name,
        "healthy": False,
        "exit_code": process.returncode,
        "duration_seconds": round(time.monotonic() - started, 3),
    }
    try:
        payload = json.loads(stdout)
    except (ValueError, RecursionError):  # includes bytes that are not text
        result["error"] = "probe did not return a JSON object"
        return result
    if not isinstance(payload, dict) or (
        probe.healthy_field is not None
        and type(payload.get(probe.healthy_field)) is not bool
    ):
        result["error"] = "probe omitted its required boolean health field"
        return result
    result["healthy"] = process.returncode == 0 and (
        probe.healthy_field is None or payload[probe.healthy_field]
    )
    # Deliberately do not persist arbitrary output, commands, credentials or task text.
    for field in ("last_progress_at", "checked_at", "intentional_state", "state"):
        if field in payload:
            result[field] = payload[field]
    if not result["healthy"]:
        result["error"] = "peer reports unhealthy; inspect that peer's local status"
    elif probe.progress_stale_seconds is not None and payload.get("state") not in (
        "paused",
        "completed",
    ):
        try:
            progress_age = time.time() - float(payload["last_progress_at"])
        except (KeyError, TypeError, ValueError, OverflowError):
            result.update(healthy=False, error="peer omitted valid task progress time")
            return result
        if (
            not math.isfinite(progress_age)
            or progress_age < 0
            or progress_age > probe.progress_stale_seconds
        ):
            result.update(
                healthy=False,
                error="task progress is stale or future-dated; the task is not interrupted",
            )
    return result


def _write_receipt(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _check(config: Config) -> dict[str, Any]:
    results = []
    for probe in config.probes:
        try:
            results.append(_probe(probe))
        except (OSError, ValueError, OverflowError) as error:
            results.append({"name": probe.name, "healthy": False, "error": str(error)})
    payload = {
        "healthy": all(item["healthy"] for item in results),
        "checked_at": time.time(),
        "probes": results,
    }
    _write_receipt(config.receipt, payload)
    return payload


def _status(config: Config) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(config.receipt.read_text())
    age = time.time() - float(payload["checked_at"])
    if not math.isfinite(age) or age < 0 or age > config.stale_seconds:
        return {"healthy": False, "error": "observer receipt is stale or future-dated"}
    if type(payload.get("healthy")) is not bool:
        raise ValueError("receipt has no boolean health field")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("command", choices=("check", "watch", "status"))
    arguments = parser.parse_args()
    config = _read_config(arguments.config)
    if arguments.command == "status":
        payload = _status(config)
        print(json.dumps(payload), flush=True)
        return 0 if payload["healthy"] else 1
    if arguments.command == "check":
        payload = _check(config)
        print(json.dumps(payload), flush=True)
        return 0 if payload["healthy"] else 1
    previous: list[tuple[str, bool, str | None]] | None = None
    while True:
        payload = _check(config)
        state = [
            (item["name"], item["healthy"], item.get("error"))
            for item in payload["probes"]
        ]
        if state != previous:
            print(json.dumps(payload), flush=True)
            previous = state
        time.sleep(config.interval_seconds)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        print(json.dumps({"healthy": False, "error": str(error)}), file=sys.stderr)
        raise SystemExit(1) from error
