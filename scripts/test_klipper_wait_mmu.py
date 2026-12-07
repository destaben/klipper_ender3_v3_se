"""Tests for scripts/klipper-wait-mmu.sh, run as a subprocess against a temp dir.

Standard library only. The script gets a clean environment, so PRINTER_MODE and
MMU_LINKS_WAIT from the developer's shell have no effect on the tests.
"""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "klipper-wait-mmu.sh")
SH = shutil.which("dash") or "sh"
if SH == "sh":
    # The target (Debian) runs the script under dash; say so when this run does not.
    sys.stderr.write("WARNING: dash not found, klipper-wait-mmu.sh tests run under sh\n")
# The command the script execs at the end; its marker shows that the exec happened.
CHILD = [sys.executable, "-c", "print('child-ran')"]
PATH = "/usr/bin:/bin"


class KlipperWaitMmuTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.links = os.path.join(self.tmp, "links")
        os.mkdir(self.links)

    def env(self, **extra):
        environ = {"PATH": PATH, "MMU_LINK_DIR_IN_CONTAINER": self.links, "MMU_LINKS_WAIT": "2"}
        environ.update(extra)
        return environ

    def run_script(self, command=None, **extra):
        start = time.monotonic()
        r = subprocess.run([SH, SCRIPT] + (CHILD if command is None else command),
                           env=self.env(**extra), capture_output=True, text=True, timeout=60)
        r.elapsed = time.monotonic() - start
        return r

    def make_links(self, pty=False):
        """Write mmu_temp.cfg and the mmu symlink. With pty=True the target exists."""
        open(os.path.join(self.links, "mmu_temp.cfg"), "w").close()
        target = os.path.join(self.tmp, "virtual-pty")
        if pty:
            open(target, "w").close()
        os.symlink(target, os.path.join(self.links, "mmu"))

    def test_links_present_run_without_waiting(self):
        self.make_links()
        r = self.run_script(MMU_LINKS_WAIT="60")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("child-ran", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertLess(r.elapsed, 10)

    def test_tracked_default_skips_the_wait(self):
        open(os.path.join(self.links, ".tracked-default"), "w").close()
        r = self.run_script(MMU_LINKS_WAIT="60")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("child-ran", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertLess(r.elapsed, 10)

    def test_wait_zero_disables_the_wait(self):
        r = self.run_script(MMU_LINKS_WAIT="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("child-ran", r.stdout)
        self.assertNotIn("not ready", r.stderr)
        self.assertLess(r.elapsed, 10)

    def test_links_appearing_midway_end_the_wait(self):
        timer = threading.Timer(1.5, self.make_links)
        timer.start()
        self.addCleanup(timer.join)
        r = self.run_script(MMU_LINKS_WAIT="20")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("child-ran", r.stdout)
        self.assertNotIn("not ready", r.stderr)
        self.assertGreaterEqual(r.elapsed, 1)
        self.assertLess(r.elapsed, 15)

    def test_timeout_warns_on_stderr_and_still_execs(self):
        r = self.run_script(MMU_LINKS_WAIT="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("child-ran", r.stdout)
        self.assertIn("MMU links not ready after 1s, starting anyway", r.stderr)

    def test_non_real_mode_needs_the_pty_unless_print_latch(self):
        cases = [
            # (name, PRINTER_MODE, pty exists, print_latch exists, expect the wait to time out)
            ("auto without pty waits", "auto", False, False, True),
            ("sim without pty waits", "sim", False, False, True),
            ("auto with pty does not wait", "auto", True, False, False),
            ("auto with print_latch does not wait", "auto", False, True, False),
        ]
        for name, mode, pty, latch, expect_timeout in cases:
            with self.subTest(name):
                # Start from an empty dir: the pty target lives outside the links dir,
                # so it must be removed too, or the next case would find it.
                shutil.rmtree(self.links, ignore_errors=True)
                os.mkdir(self.links)
                target = os.path.join(self.tmp, "virtual-pty")
                if os.path.lexists(target):
                    os.remove(target)
                self.make_links(pty=pty)
                if latch:
                    open(os.path.join(self.links, "print_latch"), "w").close()
                r = self.run_script(MMU_LINKS_WAIT="1", PRINTER_MODE=mode)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("child-ran", r.stdout)
                self.assertEqual("not ready" in r.stderr, expect_timeout, r.stderr)

    def test_real_mode_does_not_need_the_pty(self):
        self.make_links(pty=False)
        r = self.run_script(MMU_LINKS_WAIT="60", PRINTER_MODE="real")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertLess(r.elapsed, 10)

    def test_sigterm_during_the_wait_exits_143_at_once(self):
        # A stub sleep records its PID and then sleeps for 30 s. It takes the PID of
        # the script's background sleep, so the test can wait for "the wait has
        # started" (the trap is set before that) and can kill the stub afterwards.
        fake_bin = os.path.join(self.tmp, "fakebin")
        os.mkdir(fake_bin)
        marker = os.path.join(self.tmp, "sleep-started")
        stub = os.path.join(fake_bin, "sleep")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\necho $$ > '%s'\nexec /bin/sleep 30 >/dev/null 2>&1\n" % marker)
        os.chmod(stub, 0o755)
        environ = self.env(MMU_LINKS_WAIT="30")
        environ["PATH"] = fake_bin + ":" + PATH
        proc = subprocess.Popen([SH, SCRIPT] + CHILD, env=environ,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def kill_stub():
            if os.path.exists(marker):
                with open(marker) as f:
                    pid = int(f.read().strip())
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.addCleanup(kill_stub)

        deadline = time.monotonic() + 10
        while not os.path.exists(marker):
            self.assertLess(time.monotonic(), deadline, "script never started waiting")
            time.sleep(0.05)
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 143, err)
        self.assertLess(time.monotonic() - sent, 5)
        self.assertNotIn("child-ran", out)
        self.assertNotIn("starting anyway", err)

    def test_missing_command_is_a_usage_error(self):
        r = self.run_script(command=[])
        self.assertEqual(r.returncode, 2)
        self.assertIn("no command", r.stderr)

    def test_invalid_wait_warns_and_falls_back_to_the_default(self):
        # Links present, so the fallback of 60 s does not make the test slow.
        self.make_links()
        for value in ("soon", "-5", "1.5", "1000000000", "99999999999999999999"):
            with self.subTest(value):
                r = self.run_script(MMU_LINKS_WAIT=value)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("child-ran", r.stdout)
                self.assertIn("MMU_LINKS_WAIT must be a whole number", r.stderr)
                self.assertLess(r.elapsed, 10)

    def test_nine_digit_wait_is_valid(self):
        # The boundary of the digit limit: 9 digits are accepted without a warning.
        self.make_links()
        r = self.run_script(MMU_LINKS_WAIT="999999999")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("child-ran", r.stdout)
        self.assertEqual(r.stderr, "")

    def test_symlink_without_mmu_temp_cfg_still_waits(self):
        os.symlink(os.path.join(self.tmp, "virtual-pty"), os.path.join(self.links, "mmu"))
        r = self.run_script(MMU_LINKS_WAIT="1")
        self.assertIn("MMU links not ready after 1s", r.stderr)
        self.assertIn("child-ran", r.stdout)

    def test_regular_file_instead_of_symlink_at_mmu_still_waits(self):
        open(os.path.join(self.links, "mmu_temp.cfg"), "w").close()
        open(os.path.join(self.links, "mmu"), "w").close()
        r = self.run_script(MMU_LINKS_WAIT="1")
        self.assertIn("MMU links not ready after 1s", r.stderr)
        self.assertIn("child-ran", r.stdout)

    def test_huge_wait_without_links_still_waits_the_default(self):
        # Not skipped silently: the value is replaced by 60, so a short outer
        # timeout shows the script is still waiting.
        proc = subprocess.Popen([SH, SCRIPT] + CHILD, env=self.env(MMU_LINKS_WAIT="99999999999999999999"),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.communicate(timeout=3)


if __name__ == "__main__":
    unittest.main()
