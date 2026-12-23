"""Tests that run the real program with real subprocesses and files."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("peer_health.py")


class PeerHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = Path(__file__).parent / ".tmp"
        scratch.mkdir(exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(prefix=".tmp_test_", dir=scratch)
        self.root = Path(self.directory.name).resolve()
        self.receipt = self.root / "receipt.json"
        self.config = self.root / "config.json"

    def tearDown(self) -> None:
        self.directory.cleanup()

    def configure(self, argv: list[str], timeout: float = 1) -> None:
        self.config.write_text(
            json.dumps(
                {
                    "probes": [
                        {
                            "name": "filesystem",
                            "argv": argv,
                            "timeout_seconds": timeout,
                            "healthy_field": "ok",
                            "progress_stale_seconds": None,
                        }
                    ],
                    "receipt": str(self.receipt),
                    "interval_seconds": 1,
                    "stale_seconds": 3,
                }
            )
        )

    def run_command(self, command: str = "check") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--config", str(self.config), command],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    def test_real_filesystem_health_and_stale_observer(self) -> None:
        self.configure(
            [
                sys.executable,
                "-c",
                "import json,os; print(json.dumps({'ok': os.path.isdir('/')}))",
            ]
        )
        result = self.run_command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["healthy"])
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_command("status").returncode, 0)
        payload = json.loads(self.receipt.read_text())
        payload["checked_at"] = 1
        self.receipt.write_text(json.dumps(payload))
        self.assertEqual(self.run_command("status").returncode, 1)

    def test_missing_path_unhealthy_without_leaking_stdout(self) -> None:
        self.configure(
            [
                sys.executable,
                "-c",
                "import json,os,sys; print(json.dumps({'ok':os.path.exists(sys.argv[1]),'private':'do-not-copy'}))",
                str(self.root / "absent"),
            ]
        )
        result = self.run_command()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("do-not-copy", self.receipt.read_text())

    def test_failed_command_and_missing_executable(self) -> None:
        self.configure([sys.executable, "-c", "raise SystemExit(2)"])
        result = self.run_command()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["probes"][0]["exit_code"], 2)
        self.configure([str(self.root / "absent")])
        result = self.run_command()
        self.assertEqual(result.returncode, 1)
        self.assertIn("absent", json.loads(result.stdout)["probes"][0]["error"])

    def test_explicit_exit_status_health_contract(self) -> None:
        self.configure(
            [
                sys.executable,
                "-c",
                "import json,os; print(json.dumps({'exists': os.path.isdir('/')}))",
            ]
        )
        self.assertEqual(self.run_command().returncode, 1)
        data = json.loads(self.config.read_text())
        data["probes"][0]["healthy_field"] = None
        self.config.write_text(json.dumps(data))
        self.assertEqual(self.run_command().returncode, 0)

    def test_stale_progress_is_red_but_explicit_pause_is_respected(self) -> None:
        activity = self.root / "activity"
        activity.touch()
        os.utime(activity, (1, 1))
        code = "import json,os,sys; print(json.dumps({'ok':os.path.isfile(sys.argv[1]),'last_progress_at':os.stat(sys.argv[1]).st_mtime,'state':sys.argv[2]}))"
        self.configure([sys.executable, "-c", code, str(activity), "active"])
        data = json.loads(self.config.read_text())
        data["probes"][0]["progress_stale_seconds"] = 60
        self.config.write_text(json.dumps(data))
        self.assertEqual(self.run_command().returncode, 1)
        data["probes"][0]["argv"][-1] = "paused"
        self.config.write_text(json.dumps(data))
        self.assertEqual(self.run_command().returncode, 0)

    def test_timeout_is_red_and_bounded(self) -> None:
        self.configure(
            [sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1
        )
        result = self.run_command()
        self.assertEqual(result.returncode, 1)
        self.assertIn("probe timed out", result.stdout)

    def test_timeout_kills_the_whole_process_group(self) -> None:
        child_pid = self.root / "child.pid"
        code = "import subprocess,sys,time,pathlib; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(20)"
        self.configure([sys.executable, "-c", code, str(child_pid)], timeout=1)
        self.assertIn("probe timed out", self.run_command().stdout)
        self.assertTrue(child_pid.exists(), "probe never started its child")
        pid = int(child_pid.read_text())
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        self.fail("a child in the probe's process group outlived the timeout")

    def test_detached_pipe_holder_does_not_extend_timeout(self) -> None:
        child_pid = self.root / "child.pid"
        code = "import subprocess,sys,time,pathlib; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],start_new_session=True); pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(20)"
        self.configure([sys.executable, "-c", code, str(child_pid)], timeout=1)
        started = time.monotonic()
        try:
            result = self.run_command()
            self.assertEqual(result.returncode, 1)
            self.assertIn("probe timed out", result.stdout)
            self.assertLess(time.monotonic() - started, 3)
            self.assertTrue(child_pid.exists(), "probe never started its child")
        finally:
            if child_pid.exists():
                os.kill(int(child_pid.read_text()), signal.SIGKILL)

    def test_nonfinite_timing_configuration_cannot_claim_health(self) -> None:
        self.configure(
            [
                sys.executable,
                "-c",
                "import json,os; print(json.dumps({'ok': os.path.isdir('/')}))",
            ]
        )
        self.assertEqual(self.run_command().returncode, 0)
        self.receipt.unlink()
        original = json.loads(self.config.read_text())
        for field in ("interval_seconds", "stale_seconds"):
            for value in (float("nan"), float("inf")):
                data = dict(original, **{field: value})
                self.config.write_text(json.dumps(data))
                self.assertEqual(self.run_command().returncode, 1)
        original["probes"][0]["timeout_seconds"] = float("nan")
        self.config.write_text(json.dumps(original))
        self.assertEqual(self.run_command().returncode, 1)
        self.assertFalse(self.receipt.exists())

    def test_non_text_output_is_red_and_replaces_green_receipt(self) -> None:
        self.configure(
            [
                sys.executable,
                "-c",
                "print(chr(123) + chr(34) + 'ok' + chr(34) + ': true}')",
            ]
        )
        self.assertEqual(self.run_command().returncode, 0)
        self.configure(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([255]))"]
        )
        self.assertEqual(self.run_command().returncode, 1)
        self.assertFalse(json.loads(self.receipt.read_text())["healthy"])

    def test_oversized_progress_time_is_red_and_replaces_green_receipt(self) -> None:
        code = "import json,sys; print(json.dumps({'ok': True, 'last_progress_at': int(sys.argv[1])}))"
        self.configure([sys.executable, "-c", code, str(int(time.time()) - 1)])
        data = json.loads(self.config.read_text())
        data["probes"][0]["progress_stale_seconds"] = 60
        self.config.write_text(json.dumps(data))
        self.assertEqual(self.run_command().returncode, 0)
        data["probes"][0]["argv"][-1] = "1" + "0" * 400
        self.config.write_text(json.dumps(data))
        self.assertEqual(self.run_command().returncode, 1)
        self.assertFalse(json.loads(self.receipt.read_text())["healthy"])

    def test_unrunnable_probe_replaces_green_receipt(self) -> None:
        good = [sys.executable, "-c", "print('{\"ok\": true}')"]
        # A NUL byte makes Popen raise ValueError; a vast timeout overflows the wait.
        for argv, timeout in ((["a\0b"], 1), (good, 1e300)):
            self.configure(good)
            self.assertEqual(self.run_command().returncode, 0)
            self.configure(argv, timeout=timeout)
            self.assertEqual(self.run_command().returncode, 1)
            self.assertEqual(self.run_command("status").returncode, 1)

    def test_oversized_config_number_is_a_json_error(self) -> None:
        self.configure([sys.executable, "-c", "pass"], timeout=10**400)
        result = self.run_command()
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stderr)["healthy"])

    def test_argv_must_be_a_list(self) -> None:
        self.configure("true")
        result = self.run_command()
        self.assertEqual(result.returncode, 1)
        self.assertIn("argv", result.stderr)
        self.assertFalse(self.receipt.exists())

    def test_exited_probe_with_detached_pipe_holder_is_a_timeout(self) -> None:
        child_pid = self.root / "child.pid"
        code = "import subprocess,sys,pathlib; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],start_new_session=True); pathlib.Path(sys.argv[1]).write_text(str(p.pid))"
        self.configure([sys.executable, "-c", code, str(child_pid)], timeout=1)
        try:
            result = self.run_command()
            self.assertEqual(result.returncode, 1)
            self.assertIn("probe timed out", result.stdout)
        finally:
            if child_pid.exists():
                os.kill(int(child_pid.read_text()), signal.SIGKILL)

    def test_failed_receipt_write_leaves_no_temporary_file(self) -> None:
        self.configure([sys.executable, "-c", "pass"])
        self.receipt.mkdir()  # a directory cannot be replaced by the new receipt
        result = self.run_command()
        self.assertEqual(result.returncode, 1)
        self.assertIn('"healthy": false', result.stderr)
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_missing_receipt_is_not_healthy(self) -> None:
        self.configure([sys.executable, "-c", "pass"])
        result = self.run_command("status")
        self.assertEqual(result.returncode, 1)
        self.assertIn('"healthy": false', result.stderr)

    def test_watch_logs_only_changes(self) -> None:
        flag = self.root / "flag"
        flag.touch()
        code = (
            "import json,os,sys; print(json.dumps({'ok': os.path.exists(sys.argv[1])}))"
        )
        self.configure([sys.executable, "-c", code, str(flag)])
        data = json.loads(self.config.read_text())
        data["interval_seconds"] = 0.1
        self.config.write_text(json.dumps(data))
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--config", str(self.config), "watch"],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert process.stdout is not None
            self.assertTrue(json.loads(process.stdout.readline())["healthy"])
            time.sleep(0.5)  # several unchanged checks, which must not be logged
            flag.unlink()
            self.assertFalse(json.loads(process.stdout.readline())["healthy"])
        finally:
            process.kill()
            process.communicate()

    def test_example_config_runs_from_the_repository(self) -> None:
        root = SCRIPT.parent
        data = json.loads((root / "examples" / "config.example.json").read_text())
        heartbeat = self.root / "heartbeat"
        heartbeat.touch()
        data["receipt"] = str(self.receipt)
        data["probes"][0]["argv"][-1] = str(heartbeat)
        self.config.write_text(json.dumps(data))
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--config", str(self.config), "check"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_non_json_and_nonzero_healthy_report_are_red(self) -> None:
        self.configure([sys.executable, "-c", "import os; print(os.stat('/'))"])
        self.assertEqual(self.run_command().returncode, 1)
        self.configure(
            [
                sys.executable,
                "-c",
                "import json,os; print(json.dumps({'ok': os.path.isdir('/')})); raise SystemExit(2)",
            ]
        )
        self.assertEqual(self.run_command().returncode, 1)


if __name__ == "__main__":
    unittest.main()
