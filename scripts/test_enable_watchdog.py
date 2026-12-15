"""Tests for scripts/enable-watchdog.sh, run as a subprocess against a temp dir."""
import os
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "enable-watchdog.sh")
WANT = "[Manager]\nRuntimeWatchdogSec=15\nShutdownWatchdogSec=2min\n"


class EnableWatchdogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dev = os.path.join(self.tmp, "watchdog")
        self.conf_dir = os.path.join(self.tmp, "conf")
        self.conf = os.path.join(self.conf_dir, "watchdog.conf")

    def run_script(self):
        env = {"PATH": "/usr/bin:/bin", "WATCHDOG_DEV": self.dev,
               "WATCHDOG_CONF_DIR": self.conf_dir, "WATCHDOG_NO_REEXEC": "1"}
        return subprocess.run(["sh", SCRIPT], env=env, capture_output=True, text=True)

    def test_writes_config_when_device_exists(self):
        open(self.dev, "w").close()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self.conf) as f:
            self.assertEqual(f.read(), WANT)

    def test_second_run_changes_nothing(self):
        open(self.dev, "w").close()
        self.run_script()
        mtime = os.stat(self.conf).st_mtime_ns
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already configured", result.stdout)
        self.assertEqual(os.stat(self.conf).st_mtime_ns, mtime)

    def test_without_device_warns_and_writes_nothing(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0)
        self.assertIn("WARNING", result.stderr)
        self.assertFalse(os.path.exists(self.conf_dir))


if __name__ == "__main__":
    unittest.main()
