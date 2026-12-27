import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class PidFileValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        for name in ("pidfile.sh", "kill-exporter.sh", "run_exporter.sh"):
            shutil.copy2(REPO_ROOT / name, self.dir / name)
        self.pidfile = self.dir / "exporter.pid"
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self._write_stub("sudo", '#!/usr/bin/env bash\nexec "$@"\n')
        self._write_stub("apt-get", "#!/usr/bin/env bash\nexit 0\n")
        self._write_stub("sleep", "#!/usr/bin/env bash\nexit 0\n")
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")

    def _write_stub(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)

    def _start_process(self, args):
        process = subprocess.Popen(args)

        def stop():
            if process.poll() is None:
                process.kill()
            process.wait()

        self.addCleanup(stop)
        return process

    def _start_sleep(self):
        return self._start_process(["sleep", "30"])

    def _start_exporter(self):
        script = self.dir / "exporter.py"
        script.write_text("import time\ntime.sleep(30)\n")
        return self._start_process([sys.executable, str(script)])

    def _read_valid_pid(self, contents=None, path=None):
        if path is None:
            path = self.pidfile
            if contents is not None:
                path.write_text(contents)
        return subprocess.run(
            ["bash", "-c", 'source "$1"; read_valid_pid "$2"', "bash",
             str(self.dir / "pidfile.sh"), str(path)],
            capture_output=True, text=True,
        )

    def test_accepts_single_positive_integer(self):
        result = self._read_valid_pid("42\n")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "42")

    def test_rejects_missing_empty_and_malformed_pid_files(self):
        self.assertNotEqual(self._read_valid_pid(path=self.pidfile).returncode, 0)
        for contents in ("", "0", "1", "-1", "12 34", "abc",
                         "99999999999999999999"):
            with self.subTest(contents=contents):
                self.assertNotEqual(
                    self._read_valid_pid(contents).returncode, 0
                )

    def test_scripts_abort_when_pid_helper_is_missing(self):
        (self.dir / "pidfile.sh").unlink()
        self.pidfile.write_text("42\n")

        for script in ("kill-exporter.sh", "run_exporter.sh"):
            with self.subTest(script=script):
                result = subprocess.run(
                    ["bash", str(self.dir / script)],
                    capture_output=True, text=True, timeout=10,
                    env=dict(self.env, PYTHON="/bin/true"),
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn("Missing PID helper", result.stderr)
                self.assertEqual(self.pidfile.read_text(), "42\n")
                self.assertNotIn("Exporter started", result.stdout)

    def test_kill_script_refuses_invalid_pid_without_signaling(self):
        marker = self.dir / "sudo-called"
        self._write_stub(
            "sudo", f'#!/usr/bin/env bash\ntouch "{marker}"\nexit 0\n'
        )
        self.pidfile.write_text("0\n")

        result = subprocess.run(
            ["bash", str(self.dir / "kill-exporter.sh")],
            capture_output=True, text=True, env=self.env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertFalse(marker.exists())
        self.assertFalse(self.pidfile.exists())

    def test_kill_script_signals_valid_running_pid(self):
        process = self._start_exporter()
        self.pidfile.write_text(f"{process.pid}\n")

        result = subprocess.run(
            ["bash", str(self.dir / "kill-exporter.sh")],
            capture_output=True, text=True, env=self.env, timeout=10,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        process.wait(timeout=5)
        self.assertFalse(self.pidfile.exists())

    def test_kill_script_refuses_unrelated_pid_without_signaling(self):
        process = self._start_sleep()
        marker = self.dir / "sudo-called"
        self._write_stub(
            "sudo", f'#!/usr/bin/env bash\ntouch "{marker}"\nexit 0\n'
        )
        self.pidfile.write_text(f"{process.pid}\n")

        result = subprocess.run(
            ["bash", str(self.dir / "kill-exporter.sh")],
            capture_output=True, text=True, env=self.env, timeout=10,
        )

        self.assertEqual(result.returncode, 1)
        self.assertFalse(marker.exists())
        self.assertFalse(self.pidfile.exists())
        self.assertIsNone(process.poll())

    def test_kill_script_keeps_pidfile_when_force_kill_silently_fails(self):
        process = self._start_exporter()
        self.pidfile.write_text(f"{process.pid}\n")
        # sudo reports success but never signals, simulating a raced or
        # permission-blocked kill that leaves the exporter running.
        self._write_stub("sudo", "#!/usr/bin/env bash\nexit 0\n")

        result = subprocess.run(
            ["bash", str(self.dir / "kill-exporter.sh")],
            capture_output=True, text=True, env=self.env, timeout=10,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("Failed to kill exporter", result.stdout)
        self.assertEqual(self.pidfile.read_text().strip(), str(process.pid))
        self.assertIsNone(process.poll())

    def test_kill_script_keeps_pidfile_when_term_fails_and_kill_fails(self):
        process = self._start_exporter()
        self.pidfile.write_text(f"{process.pid}\n")
        # TERM is refused, KILL "succeeds" without signaling.
        self._write_stub(
            "sudo", '#!/usr/bin/env bash\n[ "$2" = "-KILL" ] && exit 0\nexit 1\n'
        )

        result = subprocess.run(
            ["bash", str(self.dir / "kill-exporter.sh")],
            capture_output=True, text=True, env=self.env, timeout=10,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("Failed to kill exporter", result.stdout)
        self.assertEqual(self.pidfile.read_text().strip(), str(process.pid))
        self.assertIsNone(process.poll())

    def test_run_script_treats_invalid_pid_as_stale_and_starts(self):
        self.pidfile.write_text("0\n")

        result = subprocess.run(
            ["bash", str(self.dir / "run_exporter.sh")],
            capture_output=True, text=True, timeout=10,
            env=dict(self.env, PYTHON="/bin/true"),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("does not reference a running exporter", result.stdout)
        self.assertIn("Exporter started", result.stdout)

    def test_run_script_treats_unrelated_pid_as_stale_and_starts(self):
        process = self._start_sleep()
        self.pidfile.write_text(f"{process.pid}\n")

        result = subprocess.run(
            ["bash", str(self.dir / "run_exporter.sh")],
            capture_output=True, text=True, timeout=10,
            env=dict(self.env, PYTHON="/bin/true"),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("does not reference a running exporter", result.stdout)
        self.assertIn("Exporter started", result.stdout)
        self.assertNotEqual(self.pidfile.read_text().strip(), str(process.pid))

    def test_run_script_does_not_start_when_pid_is_running(self):
        process = self._start_exporter()
        self.pidfile.write_text(f"{process.pid}\n")

        result = subprocess.run(
            ["bash", str(self.dir / "run_exporter.sh")],
            capture_output=True, text=True, timeout=10,
            env=dict(self.env, PYTHON="/bin/true"),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Exporter already running with PID {process.pid}",
                      result.stdout)
        self.assertEqual(self.pidfile.read_text().strip(), str(process.pid))

    def test_run_script_warns_when_unprivileged_cannot_monitor_disks(self):
        groups = subprocess.run(
            ["id", "-nG"], capture_output=True, text=True
        ).stdout.split()
        if os.geteuid() == 0 or "disk" in groups:
            self.skipTest("running with disk-monitoring privileges")

        result = subprocess.run(
            ["bash", str(self.dir / "run_exporter.sh")],
            capture_output=True, text=True, timeout=10,
            env=dict(self.env, PYTHON="/bin/true"),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cannot use iotop/smartctl", result.stderr)

    @unittest.skipUnless(shutil.which("flock"), "flock command not available")
    def test_run_script_defers_to_concurrent_start(self):
        lockfile = self.dir / ".exporter.lock"
        with open(lockfile, "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

            result = subprocess.run(
                ["bash", str(self.dir / "run_exporter.sh")],
                capture_output=True, text=True, timeout=10,
                env=dict(self.env, PYTHON="/bin/true"),
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Another start is already in progress", result.stdout)
        self.assertNotIn("Exporter started", result.stdout)
        self.assertFalse(self.pidfile.exists())

    @unittest.skipUnless(shutil.which("flock"), "flock command not available")
    def test_run_script_releases_lock_after_starting_daemon(self):
        fake_python = self.dir / "fake-python"
        fake_python.write_text(
            "#!/usr/bin/env bash\n"
            f"exec {sys.executable} -c 'import time; time.sleep(30)'\n"
        )
        fake_python.chmod(0o755)

        result = subprocess.run(
            ["bash", str(self.dir / "run_exporter.sh")],
            capture_output=True, text=True, timeout=10,
            env=dict(self.env, PYTHON=str(fake_python)),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Exporter started", result.stdout)
        pid = int(self.pidfile.read_text())

        def stop():
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

        self.addCleanup(stop)
        # The daemon must not inherit the start lock, or later starts would
        # always think another start is in progress.
        with open(self.dir / ".exporter.lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
