"""Unit tests for usb_recover.py. No hardware, Docker or network."""
import fcntl
import os
import signal
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flash_mcus as fm  # noqa: E402
import usb_recover as ur  # noqa: E402

LOG = """\
100.000001 pi kernel: usb 1-1.1.2: new full-speed USB device number 50 using dwc2
101.000001 pi kernel: usb 1-1.1.2: device descriptor read/64, error -71
102.000001 pi kernel: usb 1-1.1-port2: attempt power cycle
103.000001 pi kernel: usb 1-1.1-port2: unable to enumerate USB device
104.000001 pi kernel: usb 1-1-port2: unable to enumerate USB device
105.000001 pi kernel: usb usb1-port1: unable to enumerate USB device
""".splitlines()


class Detection(unittest.TestCase):
    def test_both_failed_ports_are_found(self):
        self.assertEqual(ur.stuck_ports(LOG), {"1-1.1.2": 103.000001, "1-1.2": 104.000001})

    def test_a_device_that_came_back_is_not_stuck(self):
        back = LOG + ["110.5 pi kernel: usb 1-1.1.2: New USB device found, idVendor=1d50"]
        self.assertEqual(list(ur.stuck_ports(back)), ["1-1.2"])

    def test_due_once_per_failure_after_settling_and_within_the_limit(self):
        stuck = {"1-1.2": 1000.0}
        self.assertTrue(ur.due(stuck, [], 1100))
        self.assertFalse(ur.due(stuck, [], 1030))  # the kernel may still be retrying
        self.assertFalse(ur.due(stuck, [1050], 1200))  # already handled
        self.assertFalse(ur.due(stuck, [800, 850, 900], 1100))  # hourly limit
        self.assertFalse(ur.due({}, [], 1100))


class Guard(unittest.TestCase):
    def test_allowed_when_idle(self):
        for args in ((False, "complete", 0, [0, 0], 200), (True, "standby", 0, [0, 0], 25), (True, None, 0, [], None)):
            self.assertIsNone(ur.blocked_reason(*args), args)

    def test_refused_when_busy(self):
        for args in ((False, "printing", 0, [0], None), (False, "paused", 0, [0], None),
                     (False, "standby", 1, [0], None), (False, "standby", 0, [0, 60], None),
                     (True, "complete", 0, [0], 25), (True, "error", 0, [0], 25), (True, "standby", 0, [0], 120)):
            self.assertTrue(ur.blocked_reason(*args), args)


class Recover(unittest.TestCase):
    def setUp(self):
        for number in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, number, signal.getsignal(number))

    def run_recover(self, blocked=None, present=None, klipper="true\n", force=False, cycle_error=None,
                    hub=True, state=None):
        with tempfile.TemporaryDirectory() as d:
            m = fm.Machine(d, "image")
            calls = []
            if state:
                seeded = ur.State(m)
                seeded.data = state
                seeded.save()

            def run(*cmd, **_kwargs):
                calls.append(" ".join(cmd[:2]))
                if cmd[0] == "journalctl":
                    return "\n".join(LOG)
                return klipper if cmd[:2] == ("docker", "inspect") else ""

            m.run, m.wait_usb = run, lambda *_args: True
            with mock.patch.object(ur, "uhubctl", side_effect=cycle_error) as hubctl, \
                    mock.patch.object(ur, "printer_blocked", return_value=blocked), \
                    mock.patch.object(ur, "network_on_usb", return_value=False), \
                    mock.patch.object(ur.os.path, "exists", return_value=hub), \
                    mock.patch.object(fm, "usb_ids", return_value=present or {}):
                try:
                    ur.recover(m, force)
                except fm.Stop:
                    pass
            self.scripts = [call.args[1] for call in hubctl.call_args_list]
        return calls, self.scripts.count(ur.CYCLE)

    def test_stuck_board_is_recovered(self):
        calls, cycles = self.run_recover()
        self.assertEqual(cycles, 1)
        self.assertLess(calls.index("docker stop"), calls.index("docker start"))

    def test_nothing_is_done_when_both_boards_are_there(self):
        self.assertEqual(self.run_recover(present={fm.MMU_USB: [1], ur.MAIN_USB: [2]}), ([], 0))

    def test_a_busy_printer_or_a_stopped_klipper_is_left_alone(self):
        for kwargs in ({"blocked": "printing"}, {"klipper": "false\n"}, {"blocked": "printing", "force": True}):
            calls, cycles = self.run_recover(**kwargs)
            self.assertEqual(cycles, 0, kwargs)
            self.assertNotIn("docker stop", calls)

    def test_klipper_is_started_again_if_the_switch_fails(self):
        calls, _ = self.run_recover(cycle_error=[fm.Stop("signal 15"), None])
        self.assertIn("docker start", calls)
        self.assertEqual(self.scripts, [ur.CYCLE, ur.ON])

    def test_a_missing_hub_is_only_switched_on(self):
        calls, cycles = self.run_recover(hub=False, blocked="printing")
        self.assertEqual((cycles, self.scripts), (0, [ur.ON]))
        self.assertNotIn("docker stop", calls)

    def test_a_run_that_died_half_way_is_undone(self):
        calls, cycles = self.run_recover(state={"stopped": True}, klipper="false\n")
        self.assertEqual((cycles, self.scripts), (0, [ur.ON]))
        self.assertIn("docker start", calls)

    def test_force_keeps_the_hourly_limit(self):
        now = ur.time.time()
        self.assertEqual(self.run_recover(force=True, state={"attempts": [now - 3, now - 2, now - 1]})[1], 0)


class Fallback(unittest.TestCase):
    def blocked(self, plug, klippy):
        def api(path, *_args):
            if "device_power" in path:
                return {"printer": plug}
            return {"queued_jobs": []} if "job_queue" in path else {"klippy_state": klippy}

        m = mock.Mock(api=api, objects=mock.Mock(side_effect=KeyError("extruder")))
        return ur.printer_blocked(m)

    def test_klippy_down_is_recoverable_and_anything_else_is_not(self):
        self.assertIsNone(self.blocked("on", "error"))  # the usual case: the MMU is missing at start
        self.assertTrue(self.blocked("on", "ready"))


class Lock(unittest.TestCase):
    def test_does_nothing_while_a_flash_run_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ur, "recover") as recover:
            os.makedirs(os.path.join(d, "out"))
            with open(os.path.join(d, "out", "lock"), "w", encoding="ascii") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(ur.main(["--dir", d]), 0)
        recover.assert_not_called()


class Network(unittest.TestCase):
    def test_only_a_usb_default_route_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "platform/usb1/eth"))
            os.makedirs(os.path.join(d, "platform/mmc/wlan"))
            for name, target in (("eth0", "platform/usb1/eth"), ("wlan0", "platform/mmc/wlan")):
                os.makedirs(os.path.join(d, "net", name))
                os.symlink(os.path.join(d, target), os.path.join(d, "net", name, "device"))
            routes = os.path.join(d, "route")
            for name, expected in (("wlan0", False), ("eth0", True)):
                with open(routes, "w", encoding="ascii") as f:
                    f.write(f"Iface Destination\n{name} 00000000 x\n")
                self.assertEqual(ur.network_on_usb(routes, os.path.join(d, "net")), expected)


if __name__ == "__main__":
    unittest.main()
