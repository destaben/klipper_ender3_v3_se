"""Unit tests for the firmware tooling. No hardware, Docker or network."""
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import check_dict  # noqa: E402
import flash_mcus as fm  # noqa: E402

IMAGE = bytes(range(1, 251)) * 40  # 10000 bytes, not page aligned


class Interface(unittest.TestCase):
    def test_serial_main_board_is_accepted(self):
        config = {"MCU": "stm32f103xe", "RESERVE_PINS_serial": "PA10,PA9", "SERIAL_BAUD": 250000}
        self.assertEqual(check_dict.problems("main", {"config": config}), [])

    def test_usb_main_board_is_refused(self):
        # What the old tracked config built after "make olddefconfig".
        config = {"MCU": "stm32f103xe", "RESERVE_PINS_USB": "PA11,PA12"}
        self.assertEqual(len(check_dict.problems("main", {"config": config})), 3)

    def test_mmu_needs_usb_and_crystal(self):
        good = {"MCU": "stm32g0b1xx", "RESERVE_PINS_USB": "PA11,PA12", "RESERVE_PINS_crystal": "PF0,PF1"}
        self.assertEqual(check_dict.problems("mmu", {"config": good}), [])
        del good["RESERVE_PINS_crystal"]
        self.assertTrue(check_dict.problems("mmu", {"config": good}))

    def test_bad_usage(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(check_dict.main(["x", "other", "file"]), 2)


class Pins(unittest.TestCase):
    def test_klipper_commit_is_the_same_everywhere(self):
        found = {}
        for name in ("Dockerfile-firmware", "Dockerfile-klipper", "Dockerfile-mmu-fallback",
                     "sim/Dockerfile-sim", "build_firmware.sh"):
            with open(os.path.join(REPO, name), encoding="utf-8") as f:
                found[name] = re.search(r"KLIPPER_COMMIT=([0-9a-f]{40})", f.read()).group(1)
        self.assertEqual(len(set(found.values())), 1, found)


class Decisions(unittest.TestCase):
    def test_guard(self):
        self.assertIsNone(fm.refuse_reason("complete", 0, [0, 0]))
        for state, queued, targets in (("printing", 0, [0]), ("paused", 0, [0]), (None, 0, []),
                                       ("standby", 1, [0]), ("standby", 0, [0, 60])):
            self.assertTrue(fm.refuse_reason(state, queued, targets), (state, queued, targets))

    def test_mainboard_action(self):
        self.assertEqual(fm.mainboard_action("new", "new", 1), "done")
        self.assertEqual(fm.mainboard_action("old", "new", 1), "retry")
        self.assertEqual(fm.mainboard_action("old", "new", 2), "stop")
        self.assertEqual(fm.mainboard_action(None, "new", 1), "stop")

    def test_last_json(self):
        self.assertEqual(fm.last_json('noise\n{"a": 1}\n'), {"a": 1})
        with self.assertRaises(fm.Stop):
            fm.last_json("Traceback")

    def test_usb_ids(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "1-1"))
            for name, value in (("idVendor", "1d50"), ("idProduct", "614e"), ("devnum", "7")):
                with open(os.path.join(root, "1-1", name), "w", encoding="ascii") as f:
                    f.write(value + "\n")
            self.assertEqual(fm.usb_ids(root), {"1d50:614e": [7]})


class FakeFlash:
    """MMU flash that records writes and can corrupt or interrupt them."""

    def __init__(self, fail_after=None, corrupt=False):
        self.data = bytearray(b"\x11" * fm.FLASH_SIZE)
        self.writes, self.fail_after, self.corrupt = [], fail_after, corrupt

    def write_flash(self, address, data):
        if self.fail_after is not None and len(self.writes) >= self.fail_after:
            raise fm.Stop("cut")
        offset = address - fm.FLASH_BASE
        self.data[offset:offset + len(data)] = data
        if self.corrupt and address != fm.FLASH_BASE:
            self.data[offset + 5] ^= 1
        self.writes.append(address)

    def read_flash(self, _name, address=fm.FLASH_BASE, size=fm.FLASH_SIZE):
        offset = address - fm.FLASH_BASE
        return bytes(self.data[offset:offset + size])


class MmuFlash(unittest.TestCase):
    def test_writes_the_whole_image(self):
        flash = FakeFlash()
        fm.flash_mmu(flash, IMAGE)
        self.assertEqual(bytes(flash.data[:len(IMAGE)]), IMAGE)

    def test_a_cut_between_writes_leaves_it_starting_in_dfu(self):
        for done in (1, 2):
            flash = FakeFlash(fail_after=done)
            with self.assertRaises(fm.Stop):
                fm.flash_mmu(flash, IMAGE)
            self.assertEqual(flash.data[:4], b"\xff" * 4, f"cut after {done} writes")

    def test_a_bad_body_never_gets_page_0(self):
        flash = FakeFlash(corrupt=True)
        with self.assertRaises(fm.Stop):
            fm.flash_mmu(flash, IMAGE)
        self.assertEqual(flash.data[:4], b"\xff" * 4)

    def test_impossible_images_are_refused(self):
        for image in (b"", b"\x01" * fm.PAGE, b"\x01" * (fm.FLASH_SIZE + 1), b"\xff" * 5000):
            with self.assertRaises(fm.Stop):
                fm.write_plan(image)


class MmuRestore(unittest.TestCase):
    def run_mmu(self, version, starts=True):
        """The mmu phase with a backup already taken and a board that reports `version`."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fm.glob, "glob", return_value=["/dev/mmu"]), \
                mock.patch.object(fm, "check_bundle"), mock.patch.object(fm, "usb_ids", return_value={fm.DFU_USB: [1]}), \
                mock.patch.object(fm, "enter_dfu"), mock.patch.object(fm, "target", return_value="new"), \
                mock.patch.object(fm, "flash_mmu") as flash:
            for name, data in (("klipper.bin", b"NEW"), ("mmu-backup.bin", b"OLD")):
                with open(os.path.join(d, name), "wb") as f:
                    f.write(data)
            m = FakeMachine(d, {"version": [version]})
            m.bundle = lambda *parts: os.path.join(d, parts[-1])
            m.start_firmware = lambda: starts
            m.wait_usb = lambda *_args: True
            try:
                fm.mmu(m)
                error = None
            except fm.Stop as e:
                error = str(e)
        return error, [call.args[1] for call in flash.call_args_list]

    def test_new_version_is_kept(self):
        self.assertEqual(self.run_mmu({"version": "new"}), (None, [b"NEW"]))

    def test_wrong_or_missing_version_restores_the_backup(self):
        for answer in ({"version": "old"}, fm.Stop("no port"), subprocess.TimeoutExpired("x", 1)):
            error, flashed = self.run_mmu(answer)
            self.assertEqual(flashed, [b"NEW", b"OLD"])
            self.assertIn("backup restored", error)

    def test_firmware_that_does_not_start_restores_the_backup(self):
        error, flashed = self.run_mmu({"version": "new"}, starts=False)
        self.assertEqual(flashed, [b"NEW", b"OLD"])
        self.assertIn("on the bus: False", error)


class Interruption(unittest.TestCase):
    def test_interrupted_tool_container_is_removed(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fm.subprocess, "run") as run:
            run.side_effect = [fm.Stop("signal 15"), None]
            with self.assertRaises(fm.Stop):
                fm.Machine(d, "image").tool("dfu-util")
        started, removed = (call.args[0] for call in run.call_args_list)
        self.assertEqual(started[started.index("--name") + 1], fm.TOOL)
        self.assertEqual(removed, ("docker", "rm", "-f", fm.TOOL))

    def test_power_on_phases_need_a_checked_card(self):
        for phase in fm.POWER_ON_PHASES:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                fm.main([phase, "--image", "x"])


class PowerGuard(unittest.TestCase):
    def test_a_queued_job_does_not_block_the_final_power_off(self):
        with tempfile.TemporaryDirectory() as d:
            m = fm.Machine(d, "image")
            m.guard = mock.Mock(side_effect=fm.Stop("1 job(s) queued"))
            m.api = lambda path, _method: {"printer": path.rsplit("=", 1)[1]}
            with self.assertRaises(fm.Stop):
                m.power("off")  # Klipper running: something may be printing
            m.klipper_stopped = True
            m.power("off")
            with self.assertRaises(fm.Stop):
                m.power("on")


class Containers(unittest.TestCase):
    def test_partial_stop_is_still_undone(self):
        with tempfile.TemporaryDirectory() as d:
            m = fm.Machine(d, "image")
            m.guard = lambda: None
            m.run = mock.Mock(side_effect=fm.Stop("mmu-fallback would not stop"))
            with self.assertRaises(fm.Stop):
                m.containers("stop")
            self.assertTrue(m.klipper_stopped)


class FakeMachine:
    def __init__(self, directory, answers):
        self.out, self.answers, self.calls = directory, answers, []
        self.keep_power = False

    def say(self, text):
        self.calls.append("say " + text)

    def containers(self, action):
        self.calls.append("containers " + action)

    def power(self, action):
        self.calls.append("power " + action)

    def sd(self, action, *_args, timeout=0):
        self.calls.append(action)
        answer = self.answers[action].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class MainBoard(unittest.TestCase):
    LIST = {"version": "old", "files": [{"name": "a.bin"}]}

    def flash(self, **answers):
        answers.setdefault("list", [self.LIST])
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fm, "check_bundle"), mock.patch.object(fm.time, "sleep"), \
                mock.patch.object(fm.glob, "glob", return_value=["/dev/main"]), \
                mock.patch.object(fm, "target", return_value="new"):
            m = FakeMachine(d, answers)
            try:
                fm.mainboard(m)
                m.error = None
            except fm.Stop as e:
                m.error = str(e)
        m.steps = [c for c in m.calls if not c.startswith("say")]
        return m

    def test_flash_then_clean(self):
        m = self.flash(upload=[{"files": ["n.bin"]}], version=[{"version": "new"}], clean=[{"files": []}])
        self.assertIsNone(m.error)
        self.assertEqual(m.steps, ["containers stop", "power on", "list", "upload", "power off", "power on",
                                   "version", "clean"])

    def test_unreadable_card_writes_nothing(self):
        m = self.flash(list=[fm.Stop("no card")])
        self.assertNotIn("upload", m.steps)
        self.assertNotIn("power off", m.steps)

    def test_failed_upload_is_cleaned_before_any_power_cycle(self):
        m = self.flash(upload=[fm.Stop("cut")], clean=[{"files": []}])
        self.assertIn("unchanged", m.error)
        self.assertEqual(m.steps[-2:], ["upload", "clean"])
        self.assertFalse(m.keep_power)

    def test_partial_file_that_cannot_be_removed_keeps_the_power_on(self):
        m = self.flash(upload=[fm.Stop("cut")], clean=[fm.Stop("dead")])
        self.assertTrue(m.keep_power)
        self.assertIn("DO NOT power-cycle", m.error)

    def test_ignored_file_is_retried_once(self):
        up = [{"files": ["n.bin"]}, {"files": ["n.bin"]}]
        m = self.flash(upload=up, version=[{"version": "old"}, {"version": "old"}], clean=[{"files": []}])
        self.assertEqual(m.steps[-1], "clean")
        self.assertEqual(m.steps.count("upload"), 2)
        self.assertIn("not updated", m.error)

    def test_silent_board_is_not_flashed_again(self):
        m = self.flash(upload=[{"files": ["n.bin"]}], version=[subprocess.TimeoutExpired("x", 1)], clean=[fm.Stop("dead")])
        self.assertIn("not updated", m.error)
        self.assertEqual(m.steps.count("upload"), 1)


if __name__ == "__main__":
    unittest.main()
