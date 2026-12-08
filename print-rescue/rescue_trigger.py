"""print-rescue: the macro-only trigger, for a cron job on the printer host (owner decision, 2026-12-08).

    python3 print-rescue/rescue_trigger.py --check        # decide and print, run nothing
    python3 print-rescue/rescue_trigger.py                # from cron, every minute

The person at the printer never opens a terminal:

  1. after the stop, a Firmware Restart in Mainsail brings Klippy back to `ready`
  2. press RESCUE_REQUEST in Mainsail: the macro bumps (seq, stamp), nothing else
  3. this script sees the new token and runs rescue_now.py --local --confirm-console, which captures the evidence, builds the
     resume job, uploads it, picks the probe spot, heats the bed and passes a dry run
  4. in the Mainsail console, type RESCUE_CONFIRM PHRASE="I AM AT THE PRINTER"
  5. the live run starts

It only starts a run when ALL of these hold, so a restart or a stray tap is a no-op:
  * a RESCUE_REQUEST macro is installed and its token changed since the last handled press
  * Klippy is `ready`
  * print_stats is not `printing` or `paused`
  * the last Moonraker history job ended abnormal (a stop that needs a rescue)

A lock file keeps one run at a time: the cron ticks during a run exit at once. The handled token is written before the agent
starts, so a crash cannot make the next tick launch a second run for the same press; pressing the macro again is the retry.
State and log live in --state-dir (default ~/.local/state/print-rescue), never in the repository. Standard library only.
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time

import rescue_now as rn
import rescue_run as rr

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE = os.path.join(os.path.expanduser("~"), ".local", "state", "print-rescue")
RUNNING = ("printing", "paused")   # a print stopped by a G-code error keeps Klippy ready and is rescued; a live print is not


def _say(msg: str):
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


class Trigger:
    def __init__(self, api, state_dir: str, agent_argv=None, run=None, say=_say, now=time.time):
        self.api, self.dir, self.say, self.now = api, state_dir, say, now
        self.agent_argv = agent_argv or []
        self.execute = run or self.spawn

    # -- state ------------------------------------------------------------------------------------------------------------
    def _path(self, name: str) -> str:
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        return os.path.join(self.dir, name)

    def load(self) -> dict:
        try:
            with open(self._path("trigger.json"), "r", encoding="utf-8") as f:
                st = json.load(f)
            return st if isinstance(st, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, st: dict):
        path = self._path("trigger.json")
        tmp = path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    # -- Moonraker --------------------------------------------------------------------------------------------------------
    def token(self):
        """The request token "seq@stamp"; None when the macro is not installed."""
        try:
            r = self.api("GET", rn.MACRO_PATH)
            m = (r.get("result") or {}).get("status", {}).get("gcode_macro RESCUE_REQUEST")
        except (AttributeError, TypeError):
            return None
        if not m:
            return None
        return "%s@%s" % (m.get("seq"), m.get("stamp"))

    def get(self, path: str) -> dict:
        r = self.api("GET", path)
        return (r.get("result") or {}) if isinstance(r, dict) and "error" not in r else {}

    def announce(self, msg: str):
        """Best effort: one line in the Mainsail console, where the person is looking."""
        try:
            script = "RESPOND MSG='print rescue: %s'" % msg.replace("'", " ").replace("\n", " ")[:200]
            self.api("POST", "/printer/gcode/script", {"script": script}, 30)
        except Exception:
            pass   # a console message must never be the reason the trigger stops

    # -- the decision ------------------------------------------------------------------------------------------------------
    def check(self, tok=None) -> str:
        """One of: no-macro, nothing, not-ready, printing, print-state-unknown, no-failure, run."""
        tok = tok if tok is not None else self.token()
        if tok is None:
            return "no-macro"
        if rn.token_seq(tok) < 1:
            # Never pressed, or reset to 0@0.0 by a Klipper restart. The seq is bumped by the macro and only by it, so a
            # counter at (or back to) zero is not a human action: without this a restart would fire the agent by itself.
            return "nothing"
        if self.load().get("handled") == tok:
            return "nothing"
        info = self.get("/printer/info")
        if info.get("state") != "ready":
            return "not-ready"
        ps = self.get("/printer/objects/query?print_stats").get("status", {}).get("print_stats") or {}
        if not ps.get("state"):
            # A failed read is not "no print running": heating the bed under a live print is the one thing not to risk.
            return "print-state-unknown"
        if ps["state"] in RUNNING:
            return "printing"
        jobs = self.get("/server/history/list?limit=1").get("jobs") or []
        if not jobs or jobs[0].get("status") not in rn.ABNORMAL:
            return "no-failure"
        return "run"

    def mark(self, tok: str, **kw):
        st = self.load()
        st.update(handled=tok, last_run=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.now())), **kw)
        self.save(st)

    # -- the agent --------------------------------------------------------------------------------------------------------
    def spawn(self, argv) -> int:
        try:
            return subprocess.run(argv, stdin=subprocess.DEVNULL, timeout=3 * 3600).returncode
        except subprocess.TimeoutExpired:
            return 124

    def fire(self, tok: str) -> int:
        """Write the token as handled first, then run the agent. A crash leaves the token handled: press again to retry."""
        self.mark(tok, outcome="running", last_verdict="run")
        self.say("RESCUE_REQUEST %s: starting %s" % (tok, " ".join(self.agent_argv)))
        self.announce("request %s received. Preparing the rescue; watch this console." % tok)
        rc = self.execute(self.agent_argv)
        self.mark(tok, outcome="exit %d" % rc)
        self.say("agent exit %d" % rc)
        self.announce("agent exit %d. See the ticket in the run directory." % rc)
        return rc


def _rotate(dirname: str):
    """The cron line appends to trigger.log; rotate it here, cron has no logrotate of its own."""
    path = os.path.join(dirname, "trigger.log")
    try:
        if os.path.getsize(path) > 1 << 20:
            os.replace(path, path + ".1")
    except OSError:
        pass


def agent_command(host: str, margin: float, dry_run_only: bool = False):
    """The agent, run on this host: no ssh to itself, and the confirmation is typed in the Mainsail console."""
    cmd = [sys.executable, os.path.join(HERE, "rescue_now.py"), "--local", "--host", host,
           "--confirm-console", "--margin", str(margin)]
    if dry_run_only:
        cmd.append("--dry-run-only")
    return cmd


def main(argv=None, run=None) -> int:
    ap = argparse.ArgumentParser(description="Start the print rescue when RESCUE_REQUEST was pressed (cron, printer host).")
    ap.add_argument("--host", default="127.0.0.1", help="Moonraker host[:port] (default 127.0.0.1)")
    ap.add_argument("--state-dir", default=DEFAULT_STATE, help="state, lock and log directory (default ~/.local/state/print-rescue)")
    ap.add_argument("--margin", type=float, default=rn.DEFAULT_MARGIN, help="mm added on every side of the head box (default 25)")
    ap.add_argument("--dry-run-only", action="store_true", help="pass --dry-run-only to the agent (heats the bed, moves nothing)")
    ap.add_argument("--check", action="store_true", help="print the decision and exit (nothing is run)")
    a = ap.parse_args(argv)

    os.makedirs(a.state_dir, mode=0o700, exist_ok=True)
    _rotate(a.state_dir)
    lock = os.open(os.path.join(a.state_dir, "trigger.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0   # a run is already in progress: this tick does nothing

    agent = agent_command(a.host, a.margin, a.dry_run_only)
    t = Trigger(rr.http_api(a.host), a.state_dir, agent_argv=agent, run=run)
    try:
        tok = t.token()
        verdict = t.check(tok)
    except Exception as e:   # Moonraker unreachable or a half answer: try again next minute, handle nothing
        _say("check failed: %s: %s" % (type(e).__name__, e))
        return 0
    st = t.load()
    if a.check:
        print("token %s, handled %s -> %s" % (tok, st.get("handled"), verdict))
        return 0
    if verdict != "run":
        changed = st.get("last_token") != tok
        if st.get("last_verdict") != verdict or changed:   # log a reason once per change, not every minute
            t.save(dict(st, last_verdict=verdict, last_token=tok))
            _say("%s: not starting a rescue" % verdict)
            if changed and verdict == "no-failure":
                # The macro said "the worker prepares a plan"; if the trigger will never run, say so where the person looks.
                t.announce("no rescue: the last print did not stop abnormally (a Cancel is not a rescue). Nothing moves.")
        return 0
    return t.fire(tok)


if __name__ == "__main__":
    sys.exit(main())
