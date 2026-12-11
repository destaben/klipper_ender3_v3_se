import json
import os
import tempfile
import time
import unittest

import machine_profile as mp
import rescue_now as rn
import rescue_run as rr
from test_rescue_job import synth_gcode

PROFILE = mp.load_profile(rn.DEFAULT_PROFILE)


def gcode_bytes():
    return "\n".join(synth_gcode()).encode()


def exit_offset(data: bytes, line_no: int) -> int:
    """Byte offset just after line `line_no` (1-based), as Klippy reports it."""
    return sum(len(l) + 1 for l in data.split(b"\n")[:line_no])


class FakePrinter:
    """Moonraker as seen by rescue_now: history, files, Klippy state, power device, gcode scripts. Records every call."""

    def __init__(self, state="shutdown", message="Lost communication with MCU 'mcu'", status="klippy_shutdown",
                 filename="part.gcode", bed=60.0, files=None, ready_after_power=True, shutdown_polls_after_power=0):
        self.data = gcode_bytes()
        self.state, self.message, self.status, self.filename, self.bed = state, message, status, filename, bed
        self.files = list(files or [filename])
        self.macro = {"seq": 3, "stamp": 120.5}
        self.confirm = {"seq": 0, "stamp": 0.0}
        self.calls, self.scripts, self.uploads = [], [], {}
        self.queued = []
        self.ready_after_power = ready_after_power
        self.shutdown_polls_after_power = shutdown_polls_after_power
        self.power = []

    def history_job(self):
        return {"filename": self.filename, "status": self.status, "start_time": 1000.0, "print_duration": 600.0,
                "metadata": {"size": len(self.data), "modified": 5.0}}

    def api(self, method, path, data=None, timeout=60):
        self.calls.append((method, path, data))
        if path == "/printer/info":
            if self.power and self.state != "ready" and self.shutdown_polls_after_power > 0:
                self.shutdown_polls_after_power -= 1
                return {"result": {"state": "shutdown", "state_message": "Printer is starting"}}
            if self.power and self.ready_after_power and self.shutdown_polls_after_power == 0:
                self.state, self.message = "ready", ""
            return {"result": {"state": self.state, "state_message": self.message}}
        if path.startswith("/printer/objects/query?print_stats&virtual_sdcard&toolhead&heater_bed"):
            return {"result": {"status": {"heater_bed": {"temperature": self.bed}}}}
        if path.startswith("/printer/objects/query?gcode_macro"):
            name = "gcode_macro RESCUE_CONFIRM" if "RESCUE_CONFIRM" in path else "gcode_macro RESCUE_REQUEST"
            return {"result": {"status": {name: dict(self.confirm if "CONFIRM" in name else self.macro)}}}
        if path == "/server/job_queue/status":
            return {"result": {"queued_jobs": list(self.queued), "is_paused": False}}
        if path == "/server/job_queue/pause":
            self.calls.append(("paused-queue", "", None))
            return {"result": "ok"}
        if path.startswith("/server/history/list"):
            return {"result": {"jobs": [self.history_job()]}}
        if path.startswith("/server/files/metadata"):
            return {"result": {"modified": 5.0}}
        if path.startswith("/server/files/list"):
            return {"result": [{"path": f} for f in self.files]}
        if path.startswith("/machine/device_power/"):
            self.power.append(path)
            if "/on" in path and self.ready_after_power:
                self.state, self.message = "ready", ""
            return {"result": {}}
        if path == "/printer/gcode/script":
            self.scripts.append(data["script"])
            return {"result": "ok"}
        if path.startswith("/printer/objects/query?heater_bed"):
            return {"result": {"status": {"heater_bed": {"temperature": self.bed}}}}
        if method == "POST" and path in ("/printer/restart", "/printer/firmware_restart"):
            self.state, self.message = "ready", ""
            return {"result": "ok"}
        return {"result": {}}

    def get_bytes(self, path):
        return self.data

    def upload(self, name, data):
        self.uploads[name] = data
        self.files.append(name)
        return {"result": "success"}


class FakeRunner:
    instances = []
    rc = {True: 0, False: 0}
    refuse_spots = ()

    def __init__(self, api, profile, job, spot, *, margin, allow_unverified, dry_run, sleep, log, **kw):
        self.spot, self.margin, self.allow_unverified, self.dry, self.log = spot, margin, allow_unverified, dry_run, log
        self.release = kw
        FakeRunner.instances.append(self)

    def check_probe_spot(self, x, y):
        if (x, y) in FakeRunner.refuse_spots:
            raise rr.RescueError("GUARD: test refusal")

    def run(self):
        self.log("runner", "dry" if self.dry else "live", self.spot)
        return FakeRunner.rc[self.dry]


class Base(unittest.TestCase):
    def setUp(self):
        FakeRunner.instances, FakeRunner.rc, FakeRunner.refuse_spots = [], {True: 0, False: 0}, ()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = FakePrinter()
        self.lines = []
        self.answers = ["y", rn.PHRASE]
        self.ssh_cmds = []
        self.exit_pos = exit_offset(self.p.data, 40)
        self.clock = [1_800_000_000.0]   # a fake clock that only advances on sleep: wait loops run without real time

    def say(self, *a):
        self.lines.append(" ".join(str(x) for x in a))

    def answer(self, q):
        if not self.answers:
            raise EOFError   # end of input, like a pipe that ran out
        return self.answers.pop(0)

    def ticket(self):
        with open(os.path.join(self.tmp.name, "ticket.md")) as f:
            return f.read()

    EXIT_AT = 1_800_000_000 - 1800   # 30 min before the fake printer clock

    def ssh(self, cmd):
        self.ssh_cmds.append(cmd)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.EXIT_AT)) + ".123456789Z"
        if cmd.startswith("date"):
            return "1800000000\n"
        if cmd.startswith("docker logs -t --since"):
            fresh = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(1_800_000_000 - 1)) + ".0Z INFO:root:Stats\n"
            return "noise\n%s INFO:root:Exiting SD card print (position %d)\n%s" % (stamp, self.exit_pos, fresh)
        if cmd.startswith("docker logs klipper"):
            return "old job\nExiting SD card print (position 12)\nExiting SD card print (position %d)\n" % self.exit_pos
        return "log\n"

    def rescue(self, **kw):
        kw.setdefault("runner_cls", FakeRunner)
        kw.setdefault("interactive", True)   # a terminal is attached unless a test says otherwise
        return rn.Rescue(self.p.api, self.p.get_bytes, self.p.upload, self.ssh, self.tmp.name, PROFILE,
                         ask=self.answer, say=self.say, now=lambda: self.clock[0],
                         sleep=lambda s: self.clock.__setitem__(0, self.clock[0] + s), **kw)


def _line(t, text):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".0Z " + text + "\n"


class TestDamagedDockerLog(Base):
    """A power cut leaves NUL bytes in Docker's log: `docker logs --since` stops there without an error."""
    NOW = 1_800_000_000

    def docker(self, since_text, tail_texts):
        def ssh(cmd):
            self.ssh_cmds.append(cmd)
            if cmd.startswith("date"):
                return "%d\n" % self.NOW
            if "--since" in cmd:
                return since_text
            return tail_texts.get(int(cmd.split("--tail ")[1].split()[0]), since_text)
        r = self.rescue()
        r.ssh = ssh
        return r

    def test_a_truncated_since_read_falls_back_to_tail_and_ignores_older_jobs(self):
        stale = _line(self.NOW - 9000, "INFO:root:Exiting SD card print (position 12)")
        tail = (_line(self.NOW - 9000, "INFO:root:Exiting SD card print (position 12)")
                + _line(self.NOW - 300, "INFO:root:Exiting SD card print (position 777)")
                + _line(self.NOW - 1, "INFO:root:Stats"))
        text = self.docker(stale, {3000: tail})._log_since(self.NOW - 600)
        self.assertIn("position 777", text)
        self.assertNotIn("position 12)", text)

    def test_an_exit_line_from_a_read_that_stops_early_is_never_used(self):
        stale = _line(self.NOW - 500, "INFO:root:Exiting SD card print (position 12)")   # a pause earlier in this job
        with self.assertRaises(rn.Stop):
            self.docker(stale, {})._log_since(self.NOW - 600)


class TestHappyPath(Base):
    def test_full_run_captures_first_and_runs_dry_then_live_with_the_margin(self):
        r = self.rescue()
        self.assertEqual(r.go(), 0)
        # evidence before any restart: the first ssh command is the log capture, and no power call happened before it
        self.assertEqual(self.ssh_cmds[0], "docker logs klipper 2>&1")
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "evidence", "klippy.log")))
        first_power = next(i for i, c in enumerate(self.p.calls) if c[1].startswith("/machine/device_power"))
        first_history = next(i for i, c in enumerate(self.p.calls) if c[1].startswith("/server/history"))
        self.assertLess(first_history, first_power)
        self.assertEqual(self.p.power, ["/machine/device_power/off?printer", "/machine/device_power/on?printer"])
        self.assertIn("M140 S60", self.p.scripts)
        self.assertIn("SET_IDLE_TIMEOUT TIMEOUT=14400", self.p.scripts)
        self.assertEqual([i.dry for i in FakeRunner.instances if i.spot == r.probe_spot][-2:], [True, False])
        for i in FakeRunner.instances:
            self.assertEqual(i.margin, 25.0)
            self.assertTrue(i.allow_unverified)
        self.assertEqual(len(self.p.uploads), 1)
        self.assertIn("STARTED", self.ticket())

    def test_the_exit_line_comes_from_the_log_since_the_job_started(self):
        r = self.rescue()
        r.go()
        self.assertIn("docker logs -t --since 940 klipper 2>&1", self.ssh_cmds)
        self.assertEqual(r.job["stop"]["exit_pos"], self.exit_pos)   # not the older job's 12

    def test_a_queued_job_pauses_the_queue_and_the_person_is_told(self):
        self.p.queued = [{"filename": "next.gcode"}]
        self.assertEqual(self.rescue().go(), 0)
        self.assertIn(("paused-queue", "", None), self.p.calls)
        self.assertIn("still PAUSED", "\n".join(self.lines))

    def test_an_empty_queue_is_not_paused(self):
        self.assertEqual(self.rescue().go(), 0)
        self.assertNotIn(("paused-queue", "", None), self.p.calls)

    def test_wait_request_starts_only_after_the_button_is_pressed(self):
        self.p.bed = 60.0
        r = self.rescue(wait_request=True, request_timeout=3600)
        polls = []
        original = self.p.api

        def press_after_two_polls(method, path, data=None, timeout=60):
            if path.startswith("/printer/objects/query?gcode_macro"):
                polls.append(1)
                if len(polls) == 3:   # baseline, then the press
                    self.p.macro = {"seq": 4, "stamp": 130.0}
            return original(method, path, data, timeout)
        r.api = press_after_two_polls
        self.assertEqual(r.go(), 0)
        self.assertGreaterEqual(len(polls), 3)
        self.assertTrue(any("request received" in l for l in self.lines))

    def test_wait_request_without_the_macro_stops_before_any_motion(self):
        original = self.p.api
        self.p.api = lambda m, p, d=None, t=60: {"result": {"status": {}}} if p.startswith("/printer/objects/query?gcode_macro") else original(m, p, d, t)
        self.answers = ["y"]
        self.assertEqual(self.rescue(wait_request=True).go(), 2)
        self.assertTrue(all(i.dry for i in FakeRunner.instances))

    def test_the_macro_is_not_queried_without_the_flag(self):
        self.assertEqual(self.rescue().go(), 0)
        self.assertFalse(any("gcode_macro" in c[1] for c in self.p.calls))

    def test_console_confirmation_starts_only_after_the_phrase_in_mainsail(self):
        self.answers = ["y"]   # the power cycle; in this mode there is no terminal phrase
        r = self.rescue(confirm_console=True, confirm_timeout=3600)
        original, polls = r.api, []

        def press(method, path, data=None, timeout=60):
            if "RESCUE_CONFIRM" in path:
                polls.append(1)
                if len(polls) == 3:   # the baseline read by wait_for_confirm, then the typed phrase
                    self.p.confirm = {"seq": 1, "stamp": 200.0}
            return original(method, path, data, timeout)
        r.api = press
        self.assertEqual(r.go(), 0)
        self.assertGreaterEqual(len(polls), 3)
        self.assertTrue(any('RESCUE_CONFIRM PHRASE="I AM AT THE PRINTER"' in l for l in self.lines))
        self.assertEqual([i.dry for i in FakeRunner.instances if i.spot == r.probe_spot][-1], False)

    def test_console_confirmation_ignores_a_phrase_typed_at_the_terminal(self):
        self.answers = ["y", rn.PHRASE]
        self.assertEqual(self.rescue(confirm_console=True, confirm_timeout=60).go(), 2)
        self.assertIn("no RESCUE_CONFIRM", self.ticket())
        self.assertTrue(all(i.dry for i in FakeRunner.instances))

    def test_console_confirmation_without_the_macro_stops_before_any_motion(self):
        original = self.p.api
        self.p.api = lambda m, p, d=None, t=60: {"result": {"status": {}}} if "RESCUE_CONFIRM" in p else original(m, p, d, t)
        self.answers = ["y"]
        self.assertEqual(self.rescue(confirm_console=True).go(), 2)
        self.assertIn("RESCUE_CONFIRM macro is not installed", self.ticket())
        self.assertTrue(all(i.dry for i in FakeRunner.instances))

    def test_a_klipper_restart_resetting_the_counter_is_not_the_confirmation(self):
        # The counter starts at 0 and a Klipper restart sets it back: a reset must never be read as a typed phrase.
        self.p.confirm = {"seq": 1, "stamp": 100.0}   # a phrase was already accepted in an earlier attempt
        self.answers = ["y"]
        r = self.rescue(confirm_console=True, confirm_timeout=40)
        original, polls = r.api, []

        def restart(method, path, data=None, timeout=60):
            if "RESCUE_CONFIRM" in path:
                polls.append(1)
                if len(polls) > 1:   # the first read is the baseline, taken before the restart
                    self.p.confirm = {"seq": 0, "stamp": 0.0}   # FIRMWARE_RESTART in Mainsail
            return original(method, path, data, timeout)
        r.api = restart
        self.assertEqual(r.go(), 2)
        self.assertIn("was reset", "\n".join(self.lines))
        self.assertIn("no RESCUE_CONFIRM", self.ticket())
        self.assertTrue(all(i.dry for i in FakeRunner.instances))

    def test_a_press_after_a_restart_still_confirms(self):
        self.p.confirm = {"seq": 2, "stamp": 100.0}
        self.answers = ["y"]
        r = self.rescue(confirm_console=True, confirm_timeout=3600)
        original, polls = r.api, []

        def reset_then_press(method, path, data=None, timeout=60):
            if "RESCUE_CONFIRM" in path:
                polls.append(1)
                if len(polls) == 2:
                    self.p.confirm = {"seq": 0, "stamp": 0.0}   # the restart
                elif len(polls) == 4:
                    self.p.confirm = {"seq": 1, "stamp": 7.0}   # the phrase typed after it
            return original(method, path, data, timeout)
        r.api = reset_then_press
        self.assertEqual(r.go(), 0)
        self.assertIn("was reset", "\n".join(self.lines))
        self.assertIn("confirmation received", "\n".join(self.lines))
        self.assertEqual([i.dry for i in FakeRunner.instances if i.spot == r.probe_spot][-1], False)

    def test_an_end_time_of_zero_is_not_a_stop_time(self):
        # A power cut writes no exit line; a history end_time of 0.0 must not claim a stop 28 million minutes old.
        r = self.rescue(exit_pos=self.exit_pos)
        job = self.p.history_job()
        job.update(end_time=0.0, start_time=0.0)
        self.p.history_job = lambda: job
        r.capture()
        r.build()
        self.assertIsNone(r.stop_age_s)

    def test_dry_run_only_never_starts_the_live_runner(self):
        self.assertEqual(self.rescue(dry_run_only=True).go(), 0)
        self.assertTrue(all(i.dry for i in FakeRunner.instances))


class TestRefusals(Base):
    def test_wrong_phrase_never_starts_the_live_runner(self):
        self.answers = ["y", "yes"]
        self.assertEqual(self.rescue().go(), 2)
        self.assertTrue(all(i.dry for i in FakeRunner.instances))
        self.assertIn("not confirmed", self.ticket())

    def test_declining_the_power_cycle_stops_before_any_power_call(self):
        self.answers = ["n"]
        self.assertEqual(self.rescue().go(), 2)
        self.assertEqual(self.p.power, [])
        self.assertEqual(FakeRunner.instances, [])

    def test_end_of_input_at_the_power_question_is_a_clean_stop(self):
        self.answers = []
        self.assertEqual(self.rescue().go(), 2)
        self.assertEqual(self.p.power, [])
        self.assertIn("no answer (end of input)", "\n".join(self.lines))

    def test_a_power_cycle_that_boots_into_shutdown_is_not_asked_twice(self):
        self.p.shutdown_polls_after_power = 3
        self.p.bed = 60.0   # still hot: no "did the part come off?" question
        self.answers = ["y", rn.PHRASE]
        self.assertEqual(self.rescue().go(), 0)
        self.assertEqual(self.p.power.count("/machine/device_power/off?printer"), 1)

    def test_a_part_that_sat_on_a_cold_bed_is_only_noted_not_asked(self):
        # The press of RESCUE_REQUEST is the owner's statement that the part is still attached (owner, 2026-12-08).
        self.answers = []   # any question would raise EOFError
        for console in (False, True):
            self.lines.clear()
            r = self.rescue(confirm_console=console)
            r.bed_at_capture, r.stop_age_s = 24.0, 3600.0
            r.note_cold_bed()
            self.assertIn("taken as 'I looked and it is still attached'", "\n".join(self.lines))
            self.assertFalse(any("is it still" in l for l in self.lines))

    def test_a_missing_bed_reading_does_not_crash_the_cold_bed_note(self):
        r = self.rescue(confirm_console=True)
        r.bed_at_capture, r.stop_age_s = None, 3600.0
        r.note_cold_bed()
        self.assertIn("bed was unknown", "\n".join(self.lines))

    def test_a_normal_end_is_not_rescued(self):
        self.p.status = "completed"
        self.assertEqual(self.rescue().go(), 2)
        self.assertEqual(self.p.power, [])
        self.assertEqual(self.p.uploads, {})

    def test_a_different_file_on_the_printer_is_refused(self):
        self.p.data = self.p.data + b"; edited\n"
        self.p.history_job = lambda: {"filename": "part.gcode", "status": "klippy_shutdown", "start_time": 1000.0,
                                      "print_duration": 600.0, "metadata": {"size": 10, "modified": 5.0}}
        self.assertEqual(self.rescue().go(), 2)
        self.assertEqual(self.p.uploads, {})

    def test_no_exit_line_since_the_job_started_asks_for_exit_pos(self):
        self.ssh = lambda cmd: "1800000000\n" if cmd.startswith("date") else _line(1_800_000_000, "no exit here")
        r = self.rescue()
        self.assertEqual(r.go(), 2)
        self.assertIn("--exit-pos", r.outcome)

    def test_a_resume_file_job_needs_the_original_name(self):
        self.p.filename = "resume_part_20261207-1000.gcode"
        r = self.rescue()
        self.assertEqual(r.go(), 2)
        self.assertIn("--original", r.outcome)

    def test_an_existing_resume_file_on_the_printer_is_not_overwritten(self):
        r = self.rescue()
        r.capture(); r.build(); r.recover()
        self.p.files.append(r.job["resume_file"])
        with self.assertRaises(rn.Stop):
            r.upload_resume()
        self.assertEqual(self.p.uploads, {})

    def test_no_probe_spot_clear_of_the_part_stops_before_the_dry_run(self):
        FakeRunner.refuse_spots = tuple((float(x), float(y)) for y in rn.PROBE_Y for x in rn.PROBE_X)
        r = self.rescue()
        self.assertEqual(r.go(), 2)
        self.assertIn("no probe spot", r.outcome)
        self.assertFalse(any(hasattr(i, "ran") for i in FakeRunner.instances))

    def test_a_failed_dry_run_never_asks_for_the_phrase(self):
        FakeRunner.rc = {True: 1, False: 0}
        self.answers = ["y"]   # a second ask would pop from an empty list and fail the test
        self.assertEqual(self.rescue().go(), 2)

    def test_margin_below_10_is_refused_by_the_cli(self):
        self.assertEqual(rn.main(["--host", "h", "--ssh", "a", "--margin", "5"]), 2)


class TestSsh(unittest.TestCase):
    def test_ssh_never_reads_the_answers_typed_for_this_run(self):
        import subprocess
        import rescue_now
        seen = {}

        class R:
            returncode, stdout, stderr = 0, b"ok", b""

        def fake_run(argv, **kw):
            seen.update(kw)
            return R()
        original = subprocess.run
        subprocess.run = fake_run
        try:
            self.assertEqual(rescue_now.ssh_runner("printer")("date +%s"), "ok")
        finally:
            subprocess.run = original
        self.assertEqual(seen.get("stdin"), subprocess.DEVNULL)


class TestRecovery(Base):
    def test_missing_mmu_include_is_a_klippy_restart_not_a_power_cycle(self):
        self.p.state, self.p.message = "error", "Include file '/run/klipper/mmu_temp.cfg' does not exist"
        r = self.rescue()
        r.job = {"temps": {"bed": 60}}
        r.recover()
        self.assertIn(("POST", "/printer/restart", {}), self.p.calls)
        self.assertEqual(self.p.power, [])

    def test_still_not_ready_after_the_attempts_stops(self):
        self.p.ready_after_power = False
        self.answers = ["y"] * rn.MAX_RECOVERY_ATTEMPTS
        r = self.rescue()
        r.job = {"temps": {"bed": 60}}
        with self.assertRaises(rn.Stop):
            r.recover()
        self.assertNotIn("M140 S60", self.p.scripts)


class TestProbeSpotWithTheRealGuard(Base):
    """The real Runner guard, the real profile, the 2026-11-08 vase box: 25 mm must still find a rear spot, and a part that
    covers the bed must find none."""

    def job(self, part):
        return {"resume_file": "r.gcode", "resume": {"park_xy": [110, 80], "layer_z": part["top"]}, "part": part,
                "temps": {"bed": 60, "nozzle": 220}}

    def test_vase_gets_a_rear_spot_that_clears_the_25_mm_box(self):
        r = self.rescue(runner_cls=rr.Runner)
        r.job = self.job({"x0": 71.07, "x1": 148.93, "y0": 71.07, "y1": 148.93, "top": 81.6})
        r.pick_probe_spot()
        x, y = r.probe_spot
        head = rr.Runner(self.p.api, PROFILE, r.job, r.probe_spot, margin=25, allow_unverified=True).head
        self.assertGreater(y - head["front"] - 25, 148.93)

    def test_a_bed_sized_part_gets_no_spot(self):
        r = self.rescue(runner_cls=rr.Runner)
        r.job = self.job({"x0": 5.0, "x1": 215.0, "y0": 5.0, "y1": 215.0, "top": 20.0})
        with self.assertRaises(rn.Stop):
            r.pick_probe_spot()


class TestConsoleNoTerminal(Base):
    """The trigger runs the agent from cron: stdin is not a terminal, so nothing may wait on it."""

    def test_a_power_cycle_is_refused_and_explained_in_the_console(self):
        self.answers = []   # any ask would raise EOFError
        self.assertEqual(self.rescue(confirm_console=True, interactive=False).go(), 2)
        self.assertEqual(self.p.power, [])
        self.assertTrue(any("NO TERMINAL" in l for l in self.lines))
        self.assertTrue(any("RESPOND" in s and "power-cycle" in s for s in self.p.scripts))

    def test_an_unexpected_error_is_written_to_the_ticket(self):
        r = self.rescue()
        def boom():
            raise ValueError("boom in the middle")
        r.build = boom
        self.assertEqual(r.go(), 1)
        self.assertIn("ERROR", self.ticket())
        self.assertIn("ValueError: boom in the middle", self.ticket())


class TestLocalRunner(unittest.TestCase):
    def test_the_local_runner_runs_the_command_here_and_returns_its_output(self):
        self.assertEqual(rn.local_runner()("echo from-the-pi").strip(), "from-the-pi")

    def test_a_failing_local_command_is_a_stop_with_its_exit_code(self):
        with self.assertRaises(rn.Stop) as c:
            rn.local_runner()("exit 3")
        self.assertIn("exit 3", str(c.exception))


class TestCli(unittest.TestCase):
    def test_the_cli_needs_host_and_ssh_unless_it_runs_locally(self):
        self.assertEqual(rn.main(["--host", "h"]), 2)


if __name__ == "__main__":
    unittest.main()
