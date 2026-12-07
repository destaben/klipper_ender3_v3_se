"""Tests for scripts/rpi-metrics.sh using a PATH-stubbed vcgencmd.

Standard library only. If promtool is on PATH (or RPI_PROMTOOL names a
command), the output is also checked with `promtool check metrics`.
"""
import fcntl
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rpi-metrics.sh")
SH = shutil.which("dash") or "sh"

WIRELESS = (
    "Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n"
    " face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n"
    " wlan0: 0000   60.  -50.  -256        0      0      0      0      0        0\n"
)

# Fake journalctl: records its arguments, then emulates -k and --cursor-file=FILE
# (print the lines after the stored cursor, store the cursor of the last one printed).
# Fixture lines are "<cursor><TAB><short-unix line>".
JOURNALCTL_STUB = """#!/bin/sh
echo "$*" >> "%(calls)s"
%(mode)s
cf=
for a in "$@"; do
    case $a in --cursor-file=*) cf=${a#--cursor-file=} ;; esac
done
start=
if [ -n "$cf" ] && [ -s "$cf" ]; then
    start=$(cat "$cf")
fi
awk -F '\\t' -v start="$start" -v cf="$cf" '
    BEGIN { found = (start == "") }
    !found { if ($1 == start) found = 1; next }
    { print $2; last = $1 }
    END {
        if (!found) { print "Failed to seek to cursor" > "/dev/stderr"; exit 1 }
        if (last != "" && cf != "") print last > cf
    }
' "%(journal)s"
"""
JOURNAL_MODES = {
    "ok": "",
    "fail": 'echo "Failed to open journal" >&2\nexit 1',
    "hint": ('echo "Hint: You are currently not seeing messages from other users and the system."\n'
             'echo "-- No entries --"\nexit 0'),
}

U1 = "1700000001.000001 pi kernel: usb 1-1.2: new full-speed USB device number 4"
URB1 = "1700000100.250000 pi kernel: ch341-uart ttyUSB0: urb stopped: -32"
URB2 = "1700000200.500000 pi kernel: ch341-uart ttyUSB0: urb stopped: -32"
URB3 = "1700000500.000001 pi kernel: ch341-uart ttyUSB0: urb stopped: -32"
DISC1 = "1700000300.750000 pi kernel: ch341-uart ttyUSB0: now disconnected from ttyUSB0"
DISC2 = "1700000600.000000 pi kernel: ch341-uart ttyUSB0: now disconnected from ttyUSB0"
# Not counted: other driver with the same text, other URB error code, other device messages.
NOISE = [
    "1700000410.000000 pi kernel: xhci-hcd: urb stopped: -32",
    "1700000420.000000 pi kernel: ch341-uart ttyUSB0: urb stopped: -71",
    "1700000430.000000 pi kernel: usb 1-1.2: device descriptor read/64, error -71",
]
JOURNAL = [("s=t;i=1", U1), ("s=t;i=2", URB1), ("s=t;i=3", URB2), ("s=t;i=4", DISC1)] + [
    ("s=t;i=n%d" % i, line) for i, line in enumerate(NOISE)]


class RpiMetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out = os.path.join(self.tmp, "out")
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.out)
        os.mkdir(self.bin)
        self.calls = os.path.join(self.tmp, "calls.log")
        self.journal = os.path.join(self.tmp, "journal.txt")
        self.jcalls = os.path.join(self.tmp, "journalctl-calls.log")
        open(self.journal, "w").close()
        # Hermetic: shadow any real vcgencmd (e.g. on a Pi) with one that fails.
        self.write_stub("vcgencmd", "#!/bin/sh\nexit 127\n")
        # Same for journalctl: by default the USB source is unavailable.
        self.write_stub("journalctl", "#!/bin/sh\nexit 127\n")

    def write_stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, 0o755)

    def stub_journalctl(self, mode="ok"):
        self.write_stub("journalctl", JOURNALCTL_STUB % {
            "calls": self.jcalls, "journal": self.journal, "mode": JOURNAL_MODES[mode]})

    def write_journal(self, lines):
        with open(self.journal, "w") as f:
            for cursor, text in lines:
                f.write("%s\t%s\n" % (cursor, text))

    def journal_calls(self):
        if not os.path.exists(self.jcalls):
            return []
        with open(self.jcalls) as f:
            return f.read().splitlines()

    def state_path(self):
        return os.path.join(self.out, ".rpi-usb-errors.state")

    def read_state(self):
        with open(self.state_path()) as f:
            return f.read()

    def usb_values(self):
        return {k: v for k, v in self.values().items() if k.startswith("rpi_usb_serial")}

    def out_names(self):
        return set(os.listdir(self.out))

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def stub_vcgencmd(self, throttled="throttled=0x50005", volts="volt=1.2000V",
                      temp="temp=51.0'C", clock="frequency(48)=1500398464"):
        body = (
            "#!/bin/sh\n"
            'echo "$*" >> "%s"\n'
            'case "$1 $2" in\n'
            '  "get_throttled ") echo "%s";;\n'
            '  "measure_volts core") echo "%s";;\n'
            '  "measure_temp ") echo "%s";;\n'
            '  "measure_clock arm") echo "%s";;\n'
            "  *) exit 1;;\n"
            "esac\n"
        ) % (self.calls, throttled, volts, temp, clock)
        path = os.path.join(self.bin, "vcgencmd")
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def run_script(self, thermal="51234\n", cpufreq="1500000\n", wireless=WIRELESS, args=None, extra_env=None):
        env = {
            "PATH": self.bin + os.pathsep + "/usr/bin:/bin",
            "RPI_THERMAL_FILE": self.write("thermal", thermal) if thermal is not None
            else os.path.join(self.tmp, "no-thermal"),
            "RPI_CPUFREQ_FILE": self.write("cpufreq", cpufreq) if cpufreq is not None
            else os.path.join(self.tmp, "no-cpufreq"),
            "RPI_WIRELESS_FILE": self.write("wireless", wireless) if wireless is not None
            else os.path.join(self.tmp, "no-wireless"),
        }
        env.update(extra_env or {})
        return subprocess.run([SH, SCRIPT] + ([self.out] if args is None else args), env=env,
                              capture_output=True, text=True)

    def prom(self):
        with open(os.path.join(self.out, "rpi.prom")) as f:
            return f.read()

    def values(self):
        result = {}
        for line in self.prom().splitlines():
            if line and not line.startswith("#"):
                key, _, val = line.rpartition(" ")
                result[key] = val
        return result

    def test_full_output(self):
        self.stub_vcgencmd()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        v = self.values()
        self.assertEqual(v["rpi_throttled_bitmask"], str(0x50005))
        self.assertEqual(v['rpi_throttled_flag{flag="under_voltage"}'], "1")
        self.assertEqual(v['rpi_throttled_flag{flag="arm_freq_capped"}'], "0")
        self.assertEqual(v['rpi_throttled_flag{flag="throttled"}'], "1")
        self.assertEqual(v['rpi_throttled_flag{flag="soft_temp_limit"}'], "0")
        self.assertEqual(v['rpi_throttled_flag{flag="under_voltage_occurred"}'], "1")
        self.assertEqual(v['rpi_throttled_flag{flag="throttled_occurred"}'], "1")
        self.assertEqual(v['rpi_throttled_flag{flag="soft_temp_limit_occurred"}'], "0")
        self.assertEqual(v["rpi_core_volts"], "1.2000")
        self.assertEqual(v["rpi_cpu_temp_celsius"], "51.2")
        self.assertEqual(v["rpi_arm_clock_hz"], "1500000000")
        self.assertEqual(v['rpi_wifi_signal_dbm{interface="wlan0"}'], "-50")
        self.assertEqual(v['rpi_wifi_link_quality{interface="wlan0"}'], "60")
        self.assertIn("rpi_metrics_last_run_timestamp_seconds", v)

    def test_only_two_vcgencmd_calls_when_sysfs_present(self):
        self.stub_vcgencmd()
        self.run_script()
        with open(self.calls) as f:
            calls = f.read().splitlines()
        self.assertEqual(sorted(calls), ["get_throttled", "measure_volts core"])

    def test_vcgencmd_fallback_for_temp_and_clock(self):
        self.stub_vcgencmd()
        r = self.run_script(thermal=None, cpufreq=None)
        self.assertEqual(r.returncode, 0, r.stderr)
        v = self.values()
        self.assertEqual(v["rpi_cpu_temp_celsius"], "51.0")
        self.assertEqual(v["rpi_arm_clock_hz"], "1500398464")

    def test_no_vcgencmd_omits_its_metrics(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        v = self.values()
        self.assertNotIn("rpi_throttled_bitmask", v)
        self.assertNotIn("rpi_core_volts", v)
        self.assertIn("rpi_cpu_temp_celsius", v)

    def test_garbage_vcgencmd_output_is_omitted(self):
        self.stub_vcgencmd(throttled="throttled=oops", volts="error=1")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        v = self.values()
        self.assertNotIn("rpi_throttled_bitmask", v)
        self.assertNotIn("rpi_core_volts", v)

    def test_malformed_hex_and_volts_are_omitted(self):
        for hexval in ("throttled=0x", "throttled=0x1zz"):
            self.stub_vcgencmd(throttled=hexval, volts="volt=1.2.3V")
            r = self.run_script()
            self.assertEqual(r.returncode, 0, r.stderr)
            v = self.values()
            self.assertNotIn("rpi_throttled_bitmask", v)
            self.assertNotIn("rpi_core_volts", v)
            self.assertIn("rpi_cpu_temp_celsius", v)

    def test_lone_dash_and_dot_are_omitted(self):
        self.stub_vcgencmd()
        r = self.run_script(wireless=WIRELESS.replace("60.  -50.", "-.  -."), thermal="x\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("rpi_wifi", self.prom())

    def test_unsafe_iface_label_skips_wifi(self):
        self.stub_vcgencmd()
        r = self.run_script(wireless=WIRELESS.replace("wlan0", 'a"b'),
                            extra_env={"RPI_WIFI_IFACE": 'a"b'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("rpi_wifi", self.prom())

    def test_missing_wifi_interface_omits_wifi(self):
        self.stub_vcgencmd()
        self.run_script(wireless=WIRELESS.replace("wlan0", "wlan9"))
        self.assertNotIn("rpi_wifi_signal_dbm", self.prom())

    def test_atomic_no_leftover_temp_files(self):
        self.stub_vcgencmd()
        self.run_script()
        # the empty lock file stays where flock exists (Linux)
        self.assertEqual(set(os.listdir(self.out)) - {".rpi-usb-errors.lock"}, {"rpi.prom"})
        mode = os.stat(os.path.join(self.out, "rpi.prom")).st_mode & 0o777
        self.assertEqual(mode, 0o644)

    def test_bad_args(self):
        self.assertEqual(self.run_script(args=[]).returncode, 2)
        self.assertEqual(self.run_script(args=[os.path.join(self.tmp, "nope")]).returncode, 2)

    def test_promtool_check_metrics(self):
        cmd = shlex.split(os.environ.get("RPI_PROMTOOL", "")) or (
            ["promtool"] if shutil.which("promtool") else None)
        if not cmd:
            self.skipTest("promtool not available")
        self.stub_vcgencmd()
        self.run_script()
        with open(os.path.join(self.out, "rpi.prom")) as f:
            r = subprocess.run(cmd + ["check", "metrics"], stdin=f,
                               capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    # --- USB serial errors (kernel journal) ---

    def test_usb_errors_counted_per_type_with_last_timestamps(self):
        self.stub_vcgencmd()
        self.write_journal(JOURNAL)
        self.stub_journalctl()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        v = self.values()
        self.assertEqual(v['rpi_usb_serial_errors_total{type="urb_stopped"}'], "2")
        self.assertEqual(v['rpi_usb_serial_errors_total{type="disconnect"}'], "1")
        self.assertEqual(v['rpi_usb_serial_error_last_timestamp_seconds{type="urb_stopped"}'],
                         "1700000200.500000")
        self.assertEqual(v['rpi_usb_serial_error_last_timestamp_seconds{type="disconnect"}'],
                         "1700000300.750000")
        self.assertIn("rpi_throttled_bitmask", v)  # the other metrics are still written

    def test_journal_is_read_once_per_run_with_kernel_cursor_file(self):
        self.stub_vcgencmd()
        self.write_journal(JOURNAL)
        self.stub_journalctl()
        self.run_script()
        calls = self.journal_calls()
        self.assertEqual(len(calls), 1)
        args = calls[0].split()
        self.assertIn("_TRANSPORT=kernel", args)
        self.assertNotIn("-k", args)  # -k would limit the read to the current boot
        self.assertTrue(any(a.startswith("--cursor-file=") for a in args), args)

    def test_usb_state_is_hidden_and_leaves_no_temp_files(self):
        self.stub_vcgencmd()
        self.write_journal(JOURNAL)
        self.stub_journalctl()
        self.run_script()
        names = self.out_names()
        self.assertIn(".rpi-usb-errors.state", names)
        self.assertTrue(names <= {"rpi.prom", ".rpi-usb-errors.state", ".rpi-usb-errors.lock"}, names)

    def test_each_journal_line_is_counted_once_across_runs(self):
        self.stub_vcgencmd()
        self.write_journal(JOURNAL)
        self.stub_journalctl()
        self.run_script()
        self.write_journal(JOURNAL + [("s=t;i=8", URB3), ("s=t;i=9", DISC2)])
        self.run_script()
        v = self.usb_values()
        self.assertEqual(v['rpi_usb_serial_errors_total{type="urb_stopped"}'], "3")
        self.assertEqual(v['rpi_usb_serial_errors_total{type="disconnect"}'], "2")
        self.assertEqual(v['rpi_usb_serial_error_last_timestamp_seconds{type="urb_stopped"}'],
                         "1700000500.000001")
        self.assertEqual(v['rpi_usb_serial_error_last_timestamp_seconds{type="disconnect"}'],
                         "1700000600.000000")
        # A run with no new lines keeps the counts and timestamps.
        self.run_script()
        self.assertEqual(self.usb_values(), v)
        self.assertEqual(len(self.journal_calls()), 3)

    def test_zero_counts_without_timestamps_when_no_errors_seen(self):
        self.stub_vcgencmd()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=n0", NOISE[0])])
        self.stub_journalctl()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        v = self.usb_values()
        self.assertEqual(v['rpi_usb_serial_errors_total{type="urb_stopped"}'], "0")
        self.assertEqual(v['rpi_usb_serial_errors_total{type="disconnect"}'], "0")
        self.assertFalse(any("last_timestamp" in k for k in v), v)

    def test_missing_journalctl_omits_usb_metrics_without_state(self):
        self.stub_vcgencmd()
        r = self.run_script(extra_env={"RPI_JOURNALCTL": os.path.join(self.tmp, "no-journalctl")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.usb_values(), {})
        self.assertIn("rpi_cpu_temp_celsius", self.values())
        self.assertEqual(self.out_names() - {".rpi-usb-errors.lock"}, {"rpi.prom"})

    def test_default_unavailable_journalctl_omits_usb_metrics(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.usb_values(), {})
        self.assertEqual(self.out_names() - {".rpi-usb-errors.lock"}, {"rpi.prom"})

    def test_failed_run_neither_loses_nor_double_counts_events(self):
        self.stub_vcgencmd()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=2", URB1)])
        self.stub_journalctl()
        self.run_script()
        state_before = self.read_state()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=2", URB1), ("s=t;i=3", URB2), ("s=t;i=4", DISC1)])
        self.stub_journalctl("fail")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.usb_values(), {})
        self.assertEqual(self.read_state(), state_before)
        self.stub_journalctl()
        self.run_script()
        v = self.usb_values()
        self.assertEqual(v['rpi_usb_serial_errors_total{type="urb_stopped"}'], "2")
        self.assertEqual(v['rpi_usb_serial_errors_total{type="disconnect"}'], "1")

    def test_failed_state_write_keeps_the_previous_state(self):
        self.stub_vcgencmd()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=2", URB1)])
        self.stub_journalctl()
        self.run_script()
        state_before = self.read_state()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=2", URB1), ("s=t;i=3", URB2)])
        # A full disk: the state writer (cat reading a heredoc, no arguments) writes
        # one line and fails. Other cat calls behave normally.
        self.write_stub("cat", '#!/bin/sh\n[ $# -gt 0 ] && exec /bin/cat "$@"\nhead -n 1\nexit 1\n')
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.usb_values(), {})
        self.assertEqual(self.read_state(), state_before)
        self.assertIn("rpi_cpu_temp_celsius", self.values())

    def test_hint_about_missing_journal_access_is_not_a_zero(self):
        self.stub_vcgencmd()
        self.write_journal(JOURNAL)
        self.stub_journalctl("hint")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.usb_values(), {})
        self.assertEqual(self.out_names() - {".rpi-usb-errors.lock"}, {"rpi.prom"})

    def test_corrupt_state_is_discarded_and_journal_read_again(self):
        self.stub_vcgencmd()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=2", URB1), ("s=t;i=3", DISC1)])
        self.stub_journalctl()
        with open(self.state_path(), "w") as f:
            f.write("urb_stopped=oops\n\x00 garbage\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("corrupt", r.stderr.lower())
        self.assertIn("rpi_cpu_temp_celsius", self.values())
        v = self.usb_values()
        self.assertEqual(v['rpi_usb_serial_errors_total{type="urb_stopped"}'], "1")
        self.assertEqual(v['rpi_usb_serial_errors_total{type="disconnect"}'], "1")
        # The rewritten state is valid and incremental again.
        self.run_script()
        self.assertEqual(len(self.journal_calls()), 2)
        self.assertEqual(self.usb_values(), v)

    def test_rejected_saved_cursor_is_unavailable_not_zero(self):
        self.stub_vcgencmd()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=2", URB1)])
        self.stub_journalctl()
        with open(self.state_path(), "w") as f:
            f.write("urb_stopped=5\ndisconnect=1\ncursor=s=gone;i=1\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.usb_values(), {})
        self.assertIn("urb_stopped=5", self.read_state())
        # Documented recovery: drop the cursor line; the retained journal is read once.
        with open(self.state_path()) as f:
            kept = [l for l in f.read().splitlines() if not l.startswith("cursor=")]
        with open(self.state_path(), "w") as f:
            f.write("\n".join(kept) + "\n")
        self.run_script()
        v = self.usb_values()
        self.assertEqual(v['rpi_usb_serial_errors_total{type="urb_stopped"}'], "6")
        self.assertEqual(v['rpi_usb_serial_errors_total{type="disconnect"}'], "1")

    @unittest.skipUnless(shutil.which("flock"), "flock not available")
    def test_overlapping_run_skips_usb_instead_of_racing(self):
        self.stub_vcgencmd()
        self.write_journal([("s=t;i=1", U1), ("s=t;i=2", URB1)])
        self.stub_journalctl()
        with open(os.path.join(self.out, ".rpi-usb-errors.lock"), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.usb_values(), {})
        self.assertEqual(self.journal_calls(), [])
        self.assertIn("rpi_cpu_temp_celsius", self.values())


INSTALLER = os.path.join(os.path.dirname(SCRIPT), "install-rpi-cron.sh")


class InstallCronTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        self.tab = os.path.join(self.tmp, "tab")
        stub = (
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  *-l*) if [ -f "%s" ]; then cat "%s"; else echo "no crontab for x" >&2; exit 1; fi;;\n'
            '  *) cat > "%s";;\n'
            "esac\n"
        ) % (self.tab, self.tab, self.tab)
        path = os.path.join(self.bin, "crontab")
        with open(path, "w") as f:
            f.write(stub)
        os.chmod(path, 0o755)

    def run_installer(self, repo):
        env = {"PATH": self.bin + os.pathsep + "/usr/bin:/bin", "USER": "tester"}
        return subprocess.run([SH, INSTALLER, repo], env=env, capture_output=True, text=True)

    def test_safe_path_installs_once_and_keeps_other_jobs(self):
        repo = os.path.join(self.tmp, "repo")
        os.mkdir(repo)
        with open(self.tab, "w") as f:
            f.write("0 5 * * * other\n")
        for _ in range(2):
            r = self.run_installer(repo)
            self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.tab) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], "0 5 * * * other")
        self.assertEqual(len([l for l in lines if "rpi-metrics.sh" in l]), 1)
        self.assertTrue(os.path.isdir(os.path.join(repo, "textfile")))

    def test_non_utf8_crontab_is_preserved_byte_for_byte(self):
        repo = os.path.join(self.tmp, "repo-bin")
        os.mkdir(repo)
        with open(self.tab, "wb") as f:
            f.write(b"0 5 * * * echo caf\xe9\n30 6 * * * other\n")
        env = {"PATH": self.bin + os.pathsep + "/usr/bin:/bin", "USER": "tester",
               "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
        r = subprocess.run([SH, INSTALLER, repo], env=env, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.tab, "rb") as f:
            data = f.read()
        self.assertTrue(data.startswith(b"0 5 * * * echo caf\xe9\n30 6 * * * other\n"), data)
        self.assertNotIn(b"Binary file", data)
        self.assertEqual(data.count(b"rpi-metrics.sh"), 1)

    def test_unsafe_paths_are_refused(self):
        for name in ("a$(touch pwned)b", "a`id`b", "a b", "a%b", 'a"b', "a'b", "a;b"):
            repo = os.path.join(self.tmp, name)
            os.makedirs(repo)
            r = self.run_installer(repo)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(self.tab), name)
            self.assertIn("WARNING", r.stderr + r.stdout)

    def test_symlinked_or_non_directory_textfile_is_refused(self):
        victim = os.path.join(self.tmp, "victim")
        os.mkdir(victim)
        repo = os.path.join(self.tmp, "repo-link")
        os.mkdir(repo)
        os.symlink(victim, os.path.join(repo, "textfile"))
        repo2 = os.path.join(self.tmp, "repo-file")
        os.mkdir(repo2)
        with open(os.path.join(repo2, "textfile"), "w") as f:
            f.write("x")
        for r_ in (repo, repo2):
            r = self.run_installer(r_)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(self.tab))
            self.assertIn("WARNING", r.stderr)


if __name__ == "__main__":
    unittest.main()
