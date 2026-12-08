import copy
import os
import unittest

import machine_profile as mp
import rescue_run as rr

PROFILE = os.path.join(os.path.dirname(__file__), "profiles", "creality-ender3-v3-se.json")

JOB = {
    "resume_file": "resume_test.gcode",
    "resume": {"park_xy": [108.953, 81.017], "layer_z": 81.6},
    "part": {"x0": 71.07, "x1": 148.93, "y0": 71.07, "y1": 148.93, "top": 81.6},
    "temps": {"bed": 60, "nozzle": 220},
}
REAR = (134.0, 215.0)
FAR_PART = {"x0": 10.0, "x1": 40.0, "y0": 100.0, "y1": 130.0, "top": 81.6}


class FakeMoonraker:
    """Just enough of Moonraker/Klipper to run the sequence: tracks X/Y/Z, relative mode, temperatures and the command log."""

    def __init__(self, probe_script=None, z_offset=2.96, queue=None, files=None, bed=60.0, print_state="standby",
                 queue_paused=False, extruder_temp=220.0):
        self.cmds, self.calls, self.xy_moves, self.home_z = [], [], [], []
        self.x = self.y = self.z = 0.0
        self.rel = False
        self.probe_script = list(probe_script or ["ok"])
        self.z_offset, self.queue, self.bed = z_offset, queue or [], bed
        self.queue_paused = queue_paused
        self.extruder_follows = extruder_temp == "follow"   # M104 sets the reported temperature (a heater that works)
        self.extruder = 220.0 if self.extruder_follows else float(extruder_temp)
        self.files = files if files is not None else ["resume_test.gcode"]
        self.targets = {"extruder": 0, "bed": 0}
        self.started = None
        self.print_state = print_state

    def _script(self, cmd):
        self.cmds.append(cmd)
        if cmd == "G91":
            self.rel = True
        elif cmd == "G90":
            self.rel = False
        elif cmd.startswith("SET_KINEMATIC_POSITION"):
            self.z = float(cmd.split("Z=")[1].split()[0])
        elif cmd == "G28 X":
            self.x = -6.0
            self.home_z.append(self.z)
        elif cmd == "G28 Y":
            self.y = -14.0
            self.home_z.append(self.z)
        elif cmd.startswith("G1 "):
            d = {}
            for tok in cmd.split()[1:]:
                if tok[0] in "XYZ":
                    d[tok[0]] = float(tok[1:])
            if "X" in d or "Y" in d:
                self.xy_moves.append((self.z, d.get("X", self.x), d.get("Y", self.y)))
            self.x = self.x + d["X"] if self.rel and "X" in d else d.get("X", self.x)
            self.y = self.y + d["Y"] if self.rel and "Y" in d else d.get("Y", self.y)
            self.z = self.z + d["Z"] if self.rel and "Z" in d else d.get("Z", self.z)
        elif cmd.startswith("M104 S"):
            self.targets["extruder"] = int(cmd.split("S")[1])
            if self.extruder_follows:
                self.extruder = float(self.targets["extruder"])
        elif cmd.startswith("PROBE"):
            r = self.probe_script.pop(0)
            if r == "ok":
                self.z = self.z_offset - 5.0
            elif r == "notrigger":
                self.z = -3.0
                return {"error": {"message": "No trigger on probe after full movement"}}
            elif r == "alarm":
                return {"error": {"message": "Probe triggered prior to movement"}}
        return {"result": "ok"}

    def __call__(self, method, path, data=None, timeout=60):
        self.calls.append((method, path))
        if path == "/printer/gcode/script":
            return self._script(data["script"])
        if path == "/printer/info":
            return {"result": {"state": "ready"}}
        if path.startswith("/printer/objects/query"):
            return {"result": {"status": {
                "toolhead": {"position": [self.x, self.y, self.z, 0]},
                "print_stats": {"state": self.print_state},
                "configfile": {"settings": {"bltouch": {"z_offset": self.z_offset}}},
                "heater_bed": {"temperature": self.bed},
                "extruder": {"temperature": self.extruder}}}}
        if path == "/server/job_queue/status":
            return {"result": {"queued_jobs": self.queue, "is_paused": self.queue_paused}}
        if path.startswith("/server/files/list"):
            return {"result": [{"path": f} for f in self.files]}
        if path == "/printer/print/start":
            self.started = data["filename"]
            return {"result": "ok"}
        return {"result": "ok"}


def make(fake, allow=True, **kw):
    out = []
    profile = mp.load_profile(PROFILE)
    r = rr.Runner(fake, profile, copy.deepcopy(JOB), REAR, allow_unverified=allow, sleep=lambda s: None, log=lambda *a: out.append(" ".join(map(str, a))), **kw)
    return r, out


class TestGuards(unittest.TestCase):
    def setUp(self):
        self.r, _ = make(FakeMoonraker())

    def test_low_travel_from_the_rear_to_the_park_point_is_blocked(self):
        for z in (50.0, 85.0):
            with self.assertRaises(rr.RescueError):
                self.r.check_xy_move(REAR, (108.953, 81.017), z)

    def test_the_same_travel_is_allowed_at_travel_height(self):
        self.r.check_xy_move(REAR, (108.953, 81.017), 100.0)

    def test_probe_spot_over_the_part_or_with_the_crossbar_over_it_is_refused(self):
        with self.assertRaises(rr.RescueError):
            self.r.check_probe_spot(110.0, 146.0)
        with self.assertRaises(rr.RescueError):
            self.r.check_probe_spot(110.0, 30.0)   # the head would sweep over the part
        self.r.check_probe_spot(*REAR)

    def test_probe_spot_past_x_max_safe_is_refused_when_the_head_clears_the_part(self):
        # Regression: only the bed and x_max were checked, so X=210 (past x_max_safe 205) passed whenever the head box
        # missed the part. This part is far from X=210, so only the x_max_safe rule can refuse the spot.
        self.r.part = FAR_PART
        with self.assertRaises(rr.RescueError) as cm:
            self.r.check_probe_spot(210.0, 100.0)
        self.assertIn("x_max_safe", str(cm.exception))

    def test_probe_spot_in_the_cutter_lever_zone_is_refused(self):
        self.r.part = FAR_PART
        with self.assertRaises(rr.RescueError) as cm:
            self.r.check_probe_spot(205.0, 60.0)   # X=205 is inside the cutter lever zone (X >= 205), x_max_safe is not exceeded
        self.assertIn("cutter lever", str(cm.exception))

    def test_margin_grows_the_head_box_only_when_unverified(self):
        a, _ = make(FakeMoonraker())
        self.assertTrue(a.unverified)
        x0, x1, y0, y1 = a.head_rect(100.0, 100.0)
        self.assertEqual((x0, x1, y0, y1), (100 - 70 - 10, 100 + 100 + 10, 100 - 50 - 10, 100 + 65 + 10))


class TestRun(unittest.TestCase):
    def test_refuses_without_the_unverified_permission_and_sends_no_motion(self):
        f = FakeMoonraker()
        r, out = make(f, allow=False)
        self.assertEqual(r.run(), 1)
        self.assertTrue(any("R13" in l for l in out))
        self.assertFalse([c for c in f.cmds if c.startswith(("G28", "G1 X", "PROBE"))])

    def test_a_refused_preflight_sends_no_command_at_all(self):
        # Regression: the abort cleanup ran after every refusal, so a rejected run still sent M104 S0 and a
        # relative Z lift. With a print active that would switch off the nozzle and raise Z on a live job.
        cases = [
            ("a print is active", dict(print_state="printing"), True),
            ("a paused print", dict(print_state="paused"), True),
            ("R13 unverified without the permission", {}, False),
            ("cold bed", dict(bed=30.0), True),
            ("z_offset mismatch", dict(z_offset=3.035), True),
            ("missing resume file", dict(files=[]), True),
            ("queued job", dict(queue=[{"filename": "x"}]), True),
        ]
        for name, kw, allow in cases:
            f = FakeMoonraker(**kw)
            r, out = make(f, allow=allow)
            self.assertEqual(r.run(), 1, name)
            self.assertEqual(f.cmds, [], "%s: no command may reach the printer, got %s" % (name, f.cmds))

    def test_a_probe_spot_past_x_max_safe_is_refused_by_preflight_and_dry_run_without_any_command(self):
        for dry in (False, True):
            f = FakeMoonraker()
            r, out = make(f, dry_run=dry)
            r.part = FAR_PART
            r.job["resume"]["park_xy"] = [25.0, 115.0]   # inside FAR_PART, so the probe spot is the refusal under test
            r.probe_spot = (210.0, 100.0)
            self.assertEqual(r.run(), 1, "dry_run=%s" % dry)
            self.assertTrue(any("x_max_safe" in l for l in out), out)
            self.assertEqual(f.cmds, [], "dry_run=%s: no command may reach the printer" % dry)
            self.assertEqual([c for c in f.calls if c[0] != "GET"], [], "dry_run=%s: only reads are allowed" % dry)

    def test_a_failure_after_motion_started_still_cools_and_lifts(self):
        f = FakeMoonraker()
        r, out = make(f)
        r.probe_z = lambda: (_ for _ in ()).throw(rr.RescueError("probe failed"))
        self.assertEqual(r.run(), 1)
        self.assertIn("M104 S0", f.cmds)
        self.assertIn("G1 Z10 F300", f.cmds)

    def test_the_safe_lift_check_counts_the_abort_lift_and_cuts_no_power(self):
        # 155 + 83.64 stays under the limit (245) on its own, but not with the 10 mm lift of a later abort.
        f = FakeMoonraker(probe_script=["alarm", "ok"])
        r, out = make(f)
        r.lift_z = 155.0
        self.assertEqual(r.run(), 1)
        self.assertTrue(any("no safe lift" in l for l in out), out)
        self.assertFalse([p for _, p in f.calls if p.startswith("/machine/device_power")])

    def test_a_failed_heater_off_still_lifts_and_restores_absolute_mode(self):
        f = FakeMoonraker()

        def failing(method, path, data=None, timeout=60):
            if data and data.get("script") == "M104 S0":
                raise OSError("connection reset")
            return f(method, path, data, timeout)
        r, out = make(failing)
        r.probe_z = lambda: (_ for _ in ()).throw(rr.RescueError("probe failed"))
        self.assertEqual(r.run(), 1)
        self.assertIn("G1 Z10 F300", f.cmds)
        self.assertFalse(f.rel)
        self.assertTrue(any("heater off failed" in l for l in out), out)

    def test_an_interrupt_on_the_relative_mode_request_still_restores_absolute_mode(self):
        f = FakeMoonraker()
        r, out = make(f)
        r.begun = True
        original = r.gcode

        def interrupted(cmd, *a, **kw):
            original(cmd, *a, **kw)
            if cmd == "G91":
                raise KeyboardInterrupt
        r.gcode = interrupted
        with self.assertRaises(KeyboardInterrupt):
            r.abort_hot("x")
        self.assertFalse(f.rel)

    def test_a_slow_release_lift_precedes_the_full_lift_with_a_hot_nozzle(self):
        f = FakeMoonraker(probe_script=["ok"])
        r, out = make(f)
        self.assertEqual(r.run(), 0, out)
        c = f.cmds
        i_kin = c.index("SET_KINEMATIC_POSITION Z=81.6 SET_HOMED=z")
        i_rel = c.index("G1 Z1.0 F60")
        i_lift = c.index("G1 Z10.00 F600")
        self.assertLess(i_kin, c.index("M104 S150"))
        self.assertLess(c.index("M104 S150"), i_rel)
        self.assertLess(i_rel, c.index("G1 Z10.00 F600"))
        self.assertLess(i_lift, c.index("G28 X"))
        # the nozzle is off again before it travels, so the probe stroke is cold
        self.assertIn("M104 S0", c[:c.index("PROBE PROBE_SPEED=5")])

    def test_release_can_be_disabled(self):
        f = FakeMoonraker(probe_script=["ok"])
        r, out = make(f, release_heat=0)
        self.assertEqual(r.run(), 0, out)
        self.assertNotIn("M104 S150", f.cmds)

    def test_full_sequence_order_and_height_of_every_xy_move(self):
        f = FakeMoonraker(probe_script=["ok"])
        r, out = make(f)
        self.assertEqual(r.run(), 0, out)
        c = f.cmds
        self.assertLess(c.index("SET_KINEMATIC_POSITION Z=81.6 SET_HOMED=z"), c.index("G28 X"))
        self.assertLess(c.index("G28 X"), c.index("G28 Y"))
        self.assertLess(c.index("G28 Y"), c.index("PROBE PROBE_SPEED=5"))
        self.assertIn("SET_KINEMATIC_POSITION Z=2.96 SET_HOMED=z", c)
        self.assertEqual(f.started, "resume_test.gcode")
        self.assertIn("M140 S60", c)
        self.assertIn("M104 S220", c)
        # the file starts last, after the prime of 2.5 mm on the printed bead, with the nozzle at the layer Z
        self.assertEqual(c[-1], "G1 E2.5 F300")
        self.assertAlmostEqual(f.z, 81.6, places=2)
        # every XY move happened at Z >= part top + clearance, or with the head box clear of the part
        for z, x, y in f.xy_moves:
            self.assertTrue(z >= 86.6 or not r.hits_part(x, y), (z, x, y))

    def test_a_stroke_without_a_trigger_stops_the_run(self):
        # A silent probe must not be driven further down: no second stroke and no new Z declaration.
        f = FakeMoonraker(probe_script=["notrigger", "ok"])
        r, out = make(f)
        self.assertEqual(r.run(), 1, out)
        self.assertEqual(f.cmds.count("PROBE PROBE_SPEED=5"), 1)
        after = f.cmds[f.cmds.index("PROBE PROBE_SPEED=5") + 1:]
        self.assertFalse([c for c in after if c.startswith("SET_KINEMATIC_POSITION")], after)
        self.assertEqual(after, ["M104 S0", "G91", "G1 Z10 F300", "G90"])
        self.assertTrue(any("check the probe pin" in l for l in out), out)
        self.assertIsNone(f.started)

    def test_a_failed_power_off_stops_the_run_and_cools(self):
        f = FakeMoonraker(probe_script=["alarm", "ok"])
        original = f.__call__

        def failing(method, path, data=None, timeout=60):
            if path.startswith("/machine/device_power/off"):
                return {"error": {"message": "plug unreachable"}}
            return original(method, path, data, timeout)
        r, out = make(failing)
        f.calls = []
        self.assertEqual(r.run(), 1)
        self.assertTrue(any("power off failed" in l for l in out))
        self.assertNotIn("/machine/device_power/on?printer", [p for _, p in f.calls])

    def test_latched_probe_power_cycles_then_succeeds(self):
        f = FakeMoonraker(probe_script=["alarm", "ok"])
        r, out = make(f)
        self.assertEqual(r.run(), 0, out)
        paths = [p for _, p in f.calls]
        self.assertLess(paths.index("/machine/device_power/off?printer"), paths.index("/machine/device_power/on?printer"))
        self.assertEqual(f.cmds.count("G28 X"), 2)
        self.assertEqual(f.started, "resume_test.gcode")

    def test_power_cycle_declares_the_lower_bound_and_lifts_before_homing(self):
        # Regression: the power-cycle path declared Z=lift_z before G28 X/Y, although the head may be low over the part.
        f = FakeMoonraker(probe_script=["alarm", "ok"])
        r, out = make(f)
        self.assertEqual(r.run(), 0, out)
        c = f.cmds
        before_rehome = c[:[i for i, x in enumerate(c) if x == "G28 X"][1]]
        declared = max(i for i, x in enumerate(before_rehome) if x.startswith("SET_KINEMATIC_POSITION Z="))
        self.assertEqual(before_rehome[declared], "SET_KINEMATIC_POSITION Z=2.96 SET_HOMED=z")
        lift = before_rehome[declared + 1:]
        self.assertEqual(lift[0], "G91")
        self.assertTrue(any(x.startswith("G1 Z") for x in lift))
        self.assertEqual(lift[-1], "G90")
        # clearance height: part top + the 5 mm margin of check_xy_move, with the head tier starting at the nozzle (z_from 0)
        self.assertTrue(all(z >= 86.6 - 0.05 for z in f.home_z[2:]), f.home_z)

    def test_power_cycle_refuses_when_no_lift_is_safe_and_cuts_no_power(self):
        f = FakeMoonraker(probe_script=["alarm", "ok"])
        r, out = make(f)
        r.lift_z = 240.0   # the head may already be at 240; a lift of 84 mm more would reach 324 mm, past the 250 mm axis
        self.assertEqual(r.run(), 1)
        self.assertTrue(any("MANUAL" in l for l in out), out)
        self.assertEqual([p for _, p in f.calls if "device_power" in p], [])
        self.assertEqual(f.cmds.count("G28 X"), 1)
        self.assertEqual(f.cmds.count("G28 Y"), 1)

    def test_a_lift_that_cannot_be_commanded_stops_before_homing(self):
        f = FakeMoonraker(probe_script=["alarm", "ok"])
        original = f._script

        def refusing(cmd):
            if cmd.startswith("G1 Z") and any(p.endswith("/device_power/on?printer") for _, p in f.calls):
                f.cmds.append(cmd)
                return {"error": {"message": "Move out of range"}}
            return original(cmd)
        f._script = refusing
        r, out = make(f)
        self.assertEqual(r.run(), 1)
        self.assertEqual(f.cmds.count("G28 X"), 1)
        self.assertIn("M104 S0", f.cmds)

    def test_ctrl_c_during_a_run_cools_and_lifts_then_propagates(self):
        f = FakeMoonraker()
        r, out = make(f)
        r.probe_z = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            r.run()
        self.assertIn("M104 S0", f.cmds)
        self.assertIn("G1 Z10 F300", f.cmds)
        self.assertLess(f.cmds.index("M104 S0"), f.cmds.index("G1 Z10 F300"))

    def test_sigterm_during_a_run_cools_and_lifts_then_propagates(self):
        f = FakeMoonraker()
        r, out = make(f)
        r.probe_z = lambda: (_ for _ in ()).throw(rr.Terminated("SIGTERM"))
        with self.assertRaises(rr.Terminated):
            r.run()
        self.assertIn("M104 S0", f.cmds)
        self.assertIn("G1 Z10 F300", f.cmds)

    def test_the_sigterm_handler_turns_the_signal_into_a_stop(self):
        with self.assertRaises(rr.Terminated):
            rr.on_sigterm(15, None)

    def test_a_second_interrupt_during_cleanup_does_not_skip_the_heater_off(self):
        f = FakeMoonraker()
        r, out = make(f)
        r.probe_z = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        original = f._script
        hits = []

        def interrupted_once(cmd):
            if cmd == "M104 S0" and not hits:
                hits.append(cmd)
                f.cmds.append(cmd)
                raise KeyboardInterrupt()
            return original(cmd)
        f._script = interrupted_once
        with self.assertRaises(KeyboardInterrupt):
            r.run()
        self.assertEqual(f.cmds[-5:], ["M104 S0", "M104 S0", "G91", "G1 Z10 F300", "G90"])

    def test_ctrl_c_during_preflight_sends_nothing(self):
        f = FakeMoonraker()
        r, out = make(f)
        r.preflight = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            r.run()
        self.assertEqual(f.cmds, [])

    def test_a_refused_lift_in_the_cleanup_still_restores_absolute_mode(self):
        f = FakeMoonraker()
        original = f._script

        def refusing_lift(cmd):
            if cmd == "G1 Z10 F300":
                f.cmds.append(cmd)
                return {"error": {"message": "lift refused"}}
            return original(cmd)
        f._script = refusing_lift
        r, out = make(f)
        r.probe_z = lambda: (_ for _ in ()).throw(rr.RescueError("probe failed"))
        self.assertEqual(r.run(), 1)
        self.assertEqual(f.cmds[-4:], ["M104 S0", "G91", "G1 Z10 F300", "G90"])

    def test_cold_bed_is_refused(self):
        f = FakeMoonraker(bed=30.0)
        r, out = make(f)
        self.assertEqual(r.run(), 1)
        self.assertFalse([c for c in f.cmds if c.startswith("G28")])

    def test_z_offset_mismatch_is_refused(self):
        f = FakeMoonraker(z_offset=3.035)
        r, out = make(f)
        self.assertEqual(r.run(), 1)
        self.assertTrue(any("R14" in l for l in out))

    def test_missing_resume_file_or_queued_job_is_refused(self):
        for kw in ({"files": []}, {"queue": [{"filename": "x"}]}):
            f = FakeMoonraker(**kw)
            r, _ = make(f)
            self.assertEqual(r.run(), 1)
            self.assertFalse([c for c in f.cmds if c.startswith("G28")])

    def test_a_paused_queue_with_jobs_is_accepted_and_they_stay_queued(self):
        f = FakeMoonraker(queue=[{"filename": "next.gcode"}], queue_paused=True)
        r, out = make(f)
        self.assertEqual(r.run(), 0, out)
        self.assertEqual(f.started, "resume_test.gcode")
        self.assertEqual(f.queue, [{"filename": "next.gcode"}])   # the run must not start or drop them
        self.assertTrue(any("paused with 1 job" in l for l in out), out)

    def test_the_nozzle_cooling_returns_as_soon_as_it_is_cool_enough(self):
        f = FakeMoonraker(probe_script=["ok"], extruder_temp="follow")   # M104 sets the reported temperature
        r, out = make(f)
        self.assertEqual(r.run(), 0, out)
        self.assertIn("nozzle 0 C", "\n".join(out))   # M104 S0 was already sent: cold enough at once
        self.assertIn("PROBE PROBE_SPEED=5", f.cmds)

    def test_a_nozzle_that_never_reaches_the_release_temperature_is_lifted_anyway(self):
        f = FakeMoonraker(extruder_temp=40.0)   # a heater that never warms: the release must not abort the run
        r, out = make(f)
        r.release_nozzle()
        self.assertTrue(any("lifting at the current temperature" in l for l in out), out)
        self.assertIn("G1 Z1.0 F60", f.cmds)

    def test_hot_dwell_over_the_limit_cools_and_lifts_instead_of_starting(self):
        f = FakeMoonraker()
        r, out = make(f)
        r.max_dwell = -1.0
        self.assertEqual(r.run(), 1)
        self.assertIsNone(f.started)
        self.assertIn("M104 S0", f.cmds)

    def test_dry_run_changes_nothing(self):
        f = FakeMoonraker()
        r, _ = make(f, dry_run=True)
        self.assertEqual(r.run(), 0)
        self.assertEqual(f.cmds, [])
        self.assertIsNone(f.started)


if __name__ == "__main__":
    unittest.main()
