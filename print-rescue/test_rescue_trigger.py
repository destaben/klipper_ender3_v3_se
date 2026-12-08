import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import rescue_now as rn
import rescue_run as rr
import rescue_trigger as rt


class Fake:
    """Moonraker as the trigger sees it: only the four reads the decision needs, plus the console."""

    def __init__(self):
        self.routes = {
            rn.MACRO_PATH: {"result": {"status": {"gcode_macro RESCUE_REQUEST": {"seq": 0, "stamp": 0.0}}}},
            "/printer/info": {"result": {"state": "ready"}},
            "/printer/objects/query?print_stats": {"result": {"status": {"print_stats": {"state": "standby"}}}},
            "/server/history/list?limit=1": {"result": {"jobs": [{"status": "klippy_shutdown"}]}},
        }
        self.calls, self.scripts = [], []

    def api(self, method, path, data=None, timeout=60):
        self.calls.append((method, path, data))
        if path == "/printer/gcode/script":
            self.scripts.append(data["script"])
            return {"result": "ok"}
        return self.routes.get(path, {"result": {}})

    def press(self, seq=4, stamp=130.0):
        self.routes[rn.MACRO_PATH] = {"result": {"status": {"gcode_macro RESCUE_REQUEST": {"seq": seq, "stamp": stamp}}}}

    def route(self, path, value):
        self.routes[path] = value


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = Fake()
        self.lines, self.ran = [], []

    def say(self, *a):
        self.lines.append(" ".join(str(x) for x in a))

    def agent(self, rc=0):
        def run(argv):
            self.ran.append(list(argv))
            return rc
        return run

    def trigger(self, **kw):
        kw.setdefault("agent_argv", ["python3", "rescue_now.py", "--local"])
        kw.setdefault("run", self.agent())
        return rt.Trigger(self.f.api, self.tmp.name, say=self.say, now=lambda: 1_800_000_000.0, **kw)

    def state(self):
        with open(os.path.join(self.tmp.name, "trigger.json")) as f:
            return json.load(f)


class TestDecision(Base):
    def test_a_press_on_an_abnormal_job_runs_the_agent_and_marks_the_token(self):
        self.f.press()
        t = self.trigger()
        self.assertEqual(t.check(), "run")
        self.assertEqual(t.fire(t.token()), 0)
        self.assertEqual(self.ran, [["python3", "rescue_now.py", "--local"]])
        self.assertEqual(self.state()["handled"], "4@130.0")

    def test_the_same_press_is_never_launched_twice(self):
        self.f.press()
        t = self.trigger()
        t.fire(t.token())
        self.assertEqual(t.check(), "nothing")
        self.assertEqual(len(self.ran), 1)

    def test_a_new_press_after_a_failed_run_is_launched_again(self):
        self.f.press(4, 130.0)
        t = self.trigger()
        t.fire(t.token())
        self.f.press(5, 180.0)
        self.assertEqual(t.check(), "run")
        t.fire(t.token())
        self.assertEqual(len(self.ran), 2)

    def test_the_token_is_marked_before_the_agent_starts(self):
        self.f.press()
        seen = {}

        def run(argv):
            with open(os.path.join(self.tmp.name, "trigger.json")) as f:
                seen.update(json.load(f))
            return 3
        t = self.trigger(run=run)
        self.assertEqual(t.fire(t.token()), 3)
        self.assertEqual(seen["handled"], "4@130.0")
        self.assertEqual(seen["outcome"], "running")
        self.assertEqual(self.state()["outcome"], "exit 3")

    def test_a_press_while_klippy_is_shutdown_is_not_handled_and_runs_once_ready(self):
        self.f.route("/printer/info", {"result": {"state": "shutdown"}})
        self.f.press()
        t = self.trigger()
        self.assertEqual(t.check(), "not-ready")
        self.assertNotIn("handled", t.load())
        self.f.route("/printer/info", {"result": {"state": "ready"}})
        self.assertEqual(t.check(), "run")

    def test_a_press_while_a_print_is_running_is_ignored(self):
        for st in ("printing", "paused"):
            self.f.route("/printer/objects/query?print_stats", {"result": {"status": {"print_stats": {"state": st}}}})
            self.f.press()
            self.assertEqual(self.trigger().check(), "printing", st)

    def test_a_counter_at_zero_is_not_a_press(self):
        # The macro starts at 0 and a Klipper restart sets it back to 0. Only the macro bumps it, so 0 can never be a press.
        self.f.press(0, 0.0)
        self.assertEqual(self.trigger().check(), "nothing")
        self.assertEqual(self.ran, [])

    def test_a_restart_that_resets_the_counter_is_not_a_press(self):
        self.f.press(5, 300.0)
        t = self.trigger()
        t.fire(t.token())
        self.f.press(0, 0.0)   # FIRMWARE_RESTART in Mainsail
        self.assertEqual(t.check(), "nothing")
        self.assertEqual(len(self.ran), 1)
        self.f.press(1, 40.0)  # a real press after the restart
        self.assertEqual(t.check(), "run")

    def test_a_failed_print_state_read_refuses_instead_of_assuming_no_print(self):
        self.f.press()
        self.f.route("/printer/objects/query?print_stats", {"error": {"message": "boom"}})
        self.assertEqual(self.trigger().check(), "print-state-unknown")
        self.assertEqual(self.ran, [])

    def test_a_press_after_a_completed_job_is_ignored(self):
        self.f.route("/server/history/list?limit=1", {"result": {"jobs": [{"status": "completed"}]}})
        self.f.press()
        self.assertEqual(self.trigger().check(), "no-failure")
        self.assertEqual(self.ran, [])

    def test_without_the_macro_nothing_happens(self):
        self.f.route(rn.MACRO_PATH, {"result": {"status": {}}})
        self.assertEqual(self.trigger().check(), "no-macro")
        self.assertEqual(self.ran, [])

    def test_a_gcode_error_that_kept_klippy_ready_still_runs(self):
        self.f.route("/printer/objects/query?print_stats", {"result": {"status": {"print_stats": {"state": "error"}}}})
        self.f.route("/server/history/list?limit=1", {"result": {"jobs": [{"status": "error"}]}})
        self.f.press()
        self.assertEqual(self.trigger().check(), "run")

    def test_the_console_tells_the_person_the_request_was_seen(self):
        self.f.press()
        t = self.trigger()
        t.fire(t.token())
        self.assertTrue(any("RESPOND" in s and "received" in s for s in self.f.scripts))
        self.assertTrue(any("agent exit 0" in l for l in self.lines))


class TestCommand(unittest.TestCase):
    def test_the_agent_runs_here_and_confirms_in_the_console(self):
        cmd = rt.agent_command("127.0.0.1", 25.0)
        self.assertIn("--local", cmd)
        self.assertIn("--confirm-console", cmd)
        self.assertNotIn("--ssh", cmd)
        self.assertEqual(cmd[cmd.index("--margin") + 1], "25.0")

    def test_dry_run_only_is_passed_through(self):
        self.assertIn("--dry-run-only", rt.agent_command("127.0.0.1", 25.0, True))
        self.assertNotIn("--dry-run-only", rt.agent_command("127.0.0.1", 25.0))


class TestMain(Base):
    def run_main(self, argv, run=None):
        with mock.patch.object(rr, "http_api", lambda host: self.f.api):
            return rt.main(["--state-dir", self.tmp.name] + argv, run=run or self.agent())

    def test_check_prints_the_decision_and_runs_nothing(self):
        self.f.press()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_main(["--check"]), 0)
        self.assertIn("-> run", out.getvalue())
        self.assertEqual(self.ran, [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "trigger.json")))

    def test_a_press_starts_the_agent_and_writes_the_state(self):
        self.f.press()
        self.assertEqual(self.run_main([]), 0)
        self.assertEqual(len(self.ran), 1)
        self.assertEqual(self.state()["handled"], "4@130.0")

    def test_a_reason_is_logged_once_not_every_minute(self):
        self.f.route("/printer/info", {"result": {"state": "shutdown"}})
        self.f.press()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main([])
            self.run_main([])
        self.assertEqual(out.getvalue().count("not-ready: not starting"), 1)
