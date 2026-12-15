"""print-rescue: ONE command for the whole rescue, for the person standing at the printer (owner decision, 2026-12-07).

    python3 print-rescue/rescue_now.py --host <moonraker-host> --ssh <ssh-alias> [--dry-run-only] [--margin 25]
    python3 print-rescue/rescue_now.py --local --confirm-console ...        # on the printer host, started by rescue_trigger.py

It chains the runbook (docs/print-rescue-runbook.md) and stops at the first step that fails:

  1. capture the evidence before anything is restarted (Klippy, Moonraker and kernel logs over ssh; Moonraker state over HTTP),
     then pause the Moonraker job queue
  2. tie the stop to the last history job, download the G-code that printed (size and mtime must match the history) and build
     job.json + the resume file with rescue_job.build_job (exit position from the Klippy log of THIS job only)
  3. bring Klippy back to `ready` (asks before every power cycle or restart), hold the bed hot (SET_IDLE_TIMEOUT, M140)
  4. upload the resume file without starting it
  5. pick a bare-bed probe spot: the first candidate the runner's own guard accepts with the margin
  6. wait for the bed, run rescue_run in --dry-run, show the summary
  7. ask for the confirmation, then run rescue_run for real with --allow-unverified and the margin (default 25 mm on every side):
     the terminal phrase, or with --confirm-console the macro RESCUE_CONFIRM typed in the Mainsail console
  8. always write ticket.md in the run directory, ready to paste into an issue

`--local` runs the evidence commands on this host (no ssh to itself) and defaults Moonraker to 127.0.0.1: that is how
rescue_trigger.py starts it from cron, with stdin closed (interactive=False, so a yes/no question stops instead of hanging and
the question is echoed in the Mainsail console).

The head footprint is the owner-stated one from the profile (source `user`, not calipers). Running on it with a margin is the owner's
decision; it is logged in the run and in ticket.md. Nothing here weakens a check of rescue_run.py: every motion still goes through
its guard. Standard library only. The run directory holds host data (logs, G-code): keep it out of git.
"""

import argparse
import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
import urllib.parse
import uuid
from typing import Callable, List, Optional, Tuple

import machine_profile as mp
import rescue_job as rj
import rescue_run as rr

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PROFILE = os.path.join(HERE, "profiles", "creality-ender3-v3-se.json")
DEFAULT_MARGIN = 25.0
PHRASE = "I AM AT THE PRINTER"
MACRO_PATH = "/printer/objects/query?" + urllib.parse.quote("gcode_macro RESCUE_REQUEST")
CONFIRM_PATH = "/printer/objects/query?" + urllib.parse.quote("gcode_macro RESCUE_CONFIRM")
ABNORMAL = ("klippy_shutdown", "klippy_disconnect", "error", "interrupted", "server_exit")
# A cancelled print (the owner pressed Cancel in Mainsail) is deliberately not in ABNORMAL: it is not a rescue moment.


def token_seq(tok: Optional[str]) -> int:
    """The press counter inside a "seq@stamp" token; -1 when it cannot be read.

    Both macros start at seq 0 and a Klipper restart sets them back to 0. A counter that went *backwards* is a restart,
    not a press, so the callers only ever treat a *larger* seq as a press."""
    try:
        return int(str(tok).split("@", 1)[0])
    except (TypeError, ValueError):
        return -1
# Nozzle X/Y candidates for the probe stroke, rear row first (the spot used live was X134 Y215). The runner's guard decides.
PROBE_X = (134, 110, 160, 90, 180, 70, 50)
PROBE_Y = (215, 225, 205, 195, 185, 30, 20, 40)
MAX_RECOVERY_ATTEMPTS = 3
EXIT_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)")
LOG_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)")
LOG_TAILS = (100000, 30000, 10000, 3000, 1000, 300)
LOG_FRESH_S = 120


def _print(*a):
    print(*a, flush=True)   # the run is watched live: never hold the log in a buffer


class Stop(RuntimeError):
    """A refusal: the run stops here, the reason goes to the person and to ticket.md."""


# -- plumbing (injectable for the tests) ------------------------------------------------------------------------------
def ssh_runner(alias: str) -> Callable[[str], str]:
    def run(cmd: str) -> str:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias, cmd],
                           capture_output=True, timeout=180, stdin=subprocess.DEVNULL)   # ssh would eat the answers typed for this run
        if p.returncode != 0:
            raise Stop("ssh %s failed (exit %d): %s" % (cmd.split()[0], p.returncode, p.stderr.decode(errors="replace").strip()[:300]))
        return p.stdout.decode("utf-8", "replace")
    return run


def local_runner() -> Callable[[str], str]:
    """The evidence commands, run on the printer host itself (the Pi), for the watcher that has no ssh to itself."""
    def run(cmd: str) -> str:
        try:
            p = subprocess.run(["sh", "-c", cmd], capture_output=True, timeout=180, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise Stop("local command timed out: %s" % cmd.split()[0])
        if p.returncode != 0:
            raise Stop("local command failed (exit %d): %s" %
                       (p.returncode, p.stderr.decode(errors="replace").strip()[:300]))
        return p.stdout.decode("utf-8", "replace")
    return run


def http_upload(host: str) -> Callable[[str, bytes], dict]:
    def upload(name: str, data: bytes) -> dict:
        import urllib.request
        b = uuid.uuid4().hex
        parts = [("--%s\r\nContent-Disposition: form-data; name=\"print\"\r\n\r\nfalse\r\n" % b).encode(),
                 ("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                  "Content-Type: application/octet-stream\r\n\r\n" % (b, name)).encode(), data, ("\r\n--%s--\r\n" % b).encode()]
        req = urllib.request.Request("http://%s/server/files/upload" % host, data=b"".join(parts), method="POST",
                                     headers={"Content-Type": "multipart/form-data; boundary=%s" % b})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    return upload


def http_get_bytes(host: str) -> Callable[[str], bytes]:
    def get(path: str) -> bytes:
        import urllib.request
        with urllib.request.urlopen("http://%s%s" % (host, path), timeout=120) as r:
            return r.read()
    return get


class Rescue:
    def __init__(self, api: Callable, get_bytes: Callable, upload: Callable, ssh: Callable, out_dir: str, profile: dict, *,
                 margin: float = DEFAULT_MARGIN, rate_bps: Optional[float] = None, exit_pos: Optional[int] = None,
                 original: Optional[str] = None, probe_spot: Optional[Tuple[float, float]] = None, dry_run_only: bool = False,
                 release_heat: float = 150.0, release_lift: float = 1.0, release_dwell: float = 8.0,
                 wait_request: bool = False, request_timeout: float = 1800.0,
                 confirm_console: bool = False, confirm_timeout: float = 900.0, interactive: bool = True,
                 ask: Callable = input, say: Callable = _print, sleep: Callable = time.sleep, now: Callable = time.time,
                 runner_cls=rr.Runner):
        self.api, self.get_bytes, self.upload, self.ssh = api, get_bytes, upload, ssh
        self.dir, self.profile, self.margin = out_dir, profile, margin
        self.rate_bps, self.exit_pos, self.original, self.probe_spot = rate_bps, exit_pos, original, probe_spot
        self.dry_only, self.ask, self.say, self.sleep, self.now = dry_run_only, ask, say, sleep, now
        self.runner_cls = runner_cls
        self.release = dict(release_heat=release_heat, release_lift=release_lift, release_dwell=release_dwell)
        self.wait_request, self.request_timeout = wait_request, request_timeout
        self.confirm_console, self.confirm_timeout = confirm_console, confirm_timeout
        self.interactive = interactive
        self.job: Optional[dict] = None
        self.history: Optional[dict] = None
        self.steps: List[str] = []
        self.run_log: List[str] = []
        self.outcome = "not started"
        self.queue_paused = False
        self.bed_at_capture: Optional[float] = None
        self.stop_age_s: Optional[float] = None

    # -- small helpers ---------------------------------------------------------------------------------------------------
    def log(self, *a):
        line = " ".join(str(x) for x in a)
        self.run_log.append(time.strftime("%H:%M:%S ") + line)
        self.say(line)

    def step(self, name: str):
        self.steps.append(name)
        self.log("\n== %s" % name)

    def save(self, name: str, data, mode: int = 0o600):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        if isinstance(data, (dict, list)):
            data = json.dumps(data, indent=2)
        if isinstance(data, str):
            data = data.encode("utf-8", "surrogateescape")
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "wb") as f:
            f.write(data)
        return path

    def get_json(self, path: str) -> dict:
        r = self.api("GET", path)
        if not isinstance(r, dict) or "error" in r:
            raise Stop("GET %s failed: %s" % (path.split("?")[0], (r or {}).get("error")))
        return r["result"]

    def gcode(self, cmd: str):
        self.log("  >", cmd)
        r = self.api("POST", "/printer/gcode/script", {"script": cmd}, 60)
        if "error" in r:
            raise Stop("%s failed: %s" % (cmd, r["error"].get("message")))

    def confirm(self, question: str) -> bool:
        if not self.interactive:   # no terminal (the cron trigger): a yes/no cannot be asked here
            self.log("  NO TERMINAL: %s" % question)
            self.announce("%s Nothing moves. Do it in Mainsail, then press RESCUE_REQUEST again." % question)
            return False
        try:
            answer = self.ask("%s Type y to go on: " % question)
        except EOFError:   # no terminal (a pipe ran out, a cron): nobody confirmed, so nothing happens
            self.log("  no answer (end of input): treated as no")
            return False
        return answer.strip().lower() in ("y", "yes", "s", "si", "sí")

    def announce(self, msg: str):
        """Best effort: also put the line in the Mainsail console when the run was started from console mode."""
        if not self.confirm_console:
            return
        try:
            script = "RESPOND MSG='print rescue: %s'" % msg.replace("'", " ").replace("\n", " ")
            self.api("POST", "/printer/gcode/script", {"script": script}, 30)
        except Exception:
            pass   # a console message must never be the reason a rescue stops

    # -- 1. evidence -------------------------------------------------------------------------------------------------------
    def capture(self):
        self.step("1. Capture the evidence (nothing restarted yet)")
        for name, cmd in (("klippy.log", "docker logs klipper 2>&1"), ("moonraker.log", "docker logs moonraker 2>&1"),
                          ("kernel.log", "journalctl -k --no-pager")):
            try:
                self.log("  saved", os.path.relpath(self.save("evidence/" + name, self.ssh(cmd)), self.dir))
            except Exception as e:   # keep going: the HTTP state below is still worth saving, the job step needs the Klippy log
                self.log("  MISSING %s: %s" % (name, e))
        for name, path in (("info.json", "/printer/info"), ("queue.json", "/server/job_queue/status"),
                           ("history.json", "/server/history/list?limit=3"),
                           ("objects.json", "/printer/objects/query?print_stats&virtual_sdcard&toolhead&heater_bed&extruder&webhooks")):
            try:
                r = self.api("GET", path)
                self.save("evidence/" + name, r)
                if name == "objects.json":
                    self.bed_at_capture = float(r["result"]["status"]["heater_bed"]["temperature"])
                    self.log("  bed now: %.1f C" % self.bed_at_capture)
            except Exception as e:
                self.log("  MISSING %s: %s" % (name, e))
        try:   # pause only when something is queued: a restart must not start it. An empty queue is left untouched.
            q = self.get_json("/server/job_queue/status")
            if q.get("queued_jobs") and not q.get("is_paused"):
                r = self.api("POST", "/server/job_queue/pause", {})
                if "error" in r:
                    self.log("  could not pause the job queue: %s" % r["error"])
                else:
                    self.queue_paused = True
                    self.log("  %d queued job(s): job queue paused" % len(q["queued_jobs"]))
            else:
                self.log("  job queue: %s, not touched" % ("paused" if q.get("is_paused") else "empty"))
        except Exception as e:
            self.log("  job queue: could not read its status (%s): not touched" % e)

    # -- 2. job ------------------------------------------------------------------------------------------------------------
    def _exit_age(self, text: str) -> Optional[float]:
        """Seconds since the stop, from the Klippy log's own timestamp (docker logs -t) against the printer's clock."""
        m = None
        for line in text.splitlines():
            if "Exiting SD card print" in line:
                m = EXIT_TS_RE.match(line)
        if not m:
            return None
        try:
            t = datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()
            return max(0.0, float(self.ssh("date +%s").strip()) - t)
        except (ValueError, Stop):
            return None

    def _log_since(self, since: int) -> str:
        """The Klippy log from `since` up to now. A power cut leaves NUL bytes in Docker's json log, and `docker logs`
        silently stops reading there, so a read is only trusted when its last line is recent (Klippy logs every second).
        Otherwise read from the end with --tail, which starts after the damage."""
        try:
            now = float(self.ssh("date +%s").strip())
        except ValueError:
            raise Stop("cannot read the printer's clock: pass --exit-pos (see the runbook, step 3)")

        def stamp(line: str) -> Optional[float]:
            m = LOG_TS_RE.match(line)
            if not m:
                return None
            t = datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
            return t.replace(tzinfo=datetime.timezone.utc).timestamp()

        for window in ["--since %d" % since] + ["--tail %d" % n for n in LOG_TAILS]:
            text = self.ssh("docker logs -t %s klipper 2>&1" % window)
            stamped = [(stamp(line), line) for line in text.splitlines()]
            newest = next((t for t, _ in reversed(stamped) if t is not None), None)
            if newest is not None and now - newest <= LOG_FRESH_S:
                if window.startswith("--since"):
                    return text
                self.log("  docker logs --since stops early (damaged log, power cut?): read with %s" % window)
                return "".join(line + "\n" for t, line in stamped if t is not None and t >= since)
        raise Stop("cannot read the Klippy log up to now (is Klippy running?): an exit line read from it could be an old one. "
                   "Pass --exit-pos <virtual_sdcard.file_position of the last poll> (see the runbook, step 3)")

    def _download(self, name: str, size: Optional[int], modified: Optional[float]) -> str:
        meta = self.get_json("/server/files/metadata?filename=" + urllib.parse.quote(name))
        if modified is not None and float(meta.get("modified", -1)) != float(modified):
            raise Stop("%s was modified after the job that printed: it is not the file that printed" % name)
        data = self.get_bytes("/server/files/gcodes/" + urllib.parse.quote(name))
        if size is not None and len(data) != int(size):
            raise Stop("%s has %d bytes, the job that printed had %d: it is not the file that printed" % (name, len(data), size))
        return self.save("gcode/" + os.path.basename(name), data)

    def build(self):
        self.step("2. Build the job from the last history job")
        try:
            h = self.get_json("/server/history/list?limit=1")["jobs"][0]
        except (IndexError, KeyError, TypeError):
            raise Stop("no job in the Moonraker history")
        self.history = h
        name, status = h.get("filename", ""), h.get("status")
        self.log("  last job: %s, status %s" % (name, status))
        if not name or name.startswith("/") or ".." in name.split("/"):
            raise Stop("unsafe file name in the history: %r" % name)
        if status not in ABNORMAL:
            raise Stop("the last job ended with status %r: not a stop that needs a rescue" % status)
        md = h.get("metadata")
        if not isinstance(md, dict) or md.get("size") is None or md.get("modified") is None:
            raise Stop("the history job has no size/mtime metadata: cannot prove that the G-code on the printer is the one that "
                       "printed. Refusing: re-upload it or rescue by hand")
        printed = self._download(name, md["size"], md["modified"])
        base = os.path.basename(name)
        if base.startswith("resume_"):
            if not self.original:
                raise Stop("the job that stopped is itself a resume file: pass --original <the first G-code's name on the printer>")
            gcode, exit_file = self._download(self.original, None, None), printed
        else:
            gcode, exit_file = printed, None
        start = float(h.get("start_time") or 0)
        dur = float(h.get("print_duration") or 0)
        end = h.get("end_time")
        if end is None and start and dur:
            end = start + dur
        if self.exit_pos is None:
            if not start:
                raise Stop("the history job has no start time: the exit line cannot be tied to it (pass --exit-pos)")
            # Only the log written since this job started: an exit line of an older job cannot be picked up.
            text = self._log_since(int(start - 60))
            log = self.save("evidence/klippy-this-job.log", text)
            st = rj.parse_stop_state(text)
            self.stop_age_s = self._exit_age(text)
            if st["exit_pos"] is None:
                raise Stop("no 'Exiting SD card print' line since the job started (a power cut writes none). "
                           "Pass --exit-pos <virtual_sdcard.file_position of the last poll> (see the runbook, step 3)")
        else:
            log = None
        if self.stop_age_s is None and end:   # a power cut writes no exit line: use the history's end time (0.0 is no time)
            try:
                self.stop_age_s = max(0.0, float(self.now()) - float(end))
            except (TypeError, ValueError):
                self.stop_age_s = None
        rate = self.rate_bps
        if not rate:
            pos = self.exit_pos if self.exit_pos is not None else st["exit_pos"]
            if dur < 60:
                raise Stop("the history has no usable print duration: pass --rate-bps")
            rate = pos / dur
            self.log("  file rate %.0f B/s (average of this job: %d bytes in %.0f s; --rate-bps overrides it)" % (rate, pos, dur))
        stem = os.path.splitext(os.path.basename(self.original or base))[0]
        resume_name = "resume_%s_%s.gcode" % ("".join(c if c.isalnum() or c in "._-" else "_" for c in stem)[:80],
                                             time.strftime("%Y%m%d-%H%M", time.localtime(self.now())))
        try:
            job, resume = rj.build_job(gcode, log, exit_file, self.exit_pos, 3.0, rate, resume_name)
            rj.write_outputs(os.path.join(self.dir, "job.json"), os.path.join(self.dir, resume_name),
                             json.dumps(job, indent=2), "\n".join(resume))
        except (rj.JobError, OSError) as e:
            raise Stop("job builder refused: %s" % e)
        self.job = job
        self.log("  stop line   : %s  (line %s)" % (job["stop"]["exit_line_text"], job["stop"]["exit_line_original"]))
        self.log("  resume line : %s  (line %s, layer Z %s)" % (job["resume"]["text"], job["resume"]["line_original"], job["resume"]["layer_z"]))
        p = job["part"]
        self.log("  part box    : X %.1f-%.1f  Y %.1f-%.1f  top %s" % (p["x0"], p["x1"], p["y0"], p["y1"], p["top"]))
        self.log("  temps       : bed %s, nozzle %s" % (job["temps"]["bed"], job["temps"]["nozzle"]))

    # -- 3. Klippy back to ready, bed hot ------------------------------------------------------------------------------------
    def klippy_state(self) -> Tuple[str, str]:
        try:
            r = self.api("GET", "/printer/info")["result"]
            return r.get("state", "?"), r.get("state_message", "")
        except Exception as e:
            return "unreachable", str(e)

    def wait_ready(self, tmax: float = 240, settle: bool = True) -> str:
        """`settle`: return as soon as Klippy reaches any settled state (the first look before any action). After an action,
        `settle=False` waits through the `shutdown` of a rebooting Klippy instead of asking for a second power cycle."""
        t0 = self.now()
        st = "?"
        while self.now() - t0 < tmax:
            st, _ = self.klippy_state()
            if st == "ready" or (settle and st in ("shutdown", "error")):
                return st
            self.sleep(4)
        return st

    def recover(self):
        self.step("3. Bring Klippy back to ready")
        for _ in range(MAX_RECOVERY_ATTEMPTS):
            st, msg = self.klippy_state()
            self.log("  Klippy: %s %s" % (st, msg.strip().splitlines()[0] if msg.strip() else ""))
            if st == "ready":
                break
            if st not in ("shutdown", "error"):
                st = self.wait_ready()
                continue
            if "mmu_temp.cfg" in msg:
                action, what = ("POST", "/printer/restart"), "restart Klippy (the MMU include was not there yet)"
            elif "PICO_MMU" in msg and "Lost communication" not in msg:
                action, what = ("POST", "/printer/firmware_restart"), "firmware restart (the MMU Pico kept its shutdown)"
            else:
                action, what = None, "power-cycle the printer (plug off 25 s, then on)"
            if not self.confirm("Next: %s." % what):
                raise Stop("stopped by the person before: %s" % what)
            if action:
                self.api(action[0], action[1], {})
            else:
                for a in ("off", "on"):
                    r = self.api("POST", "/machine/device_power/%s?printer" % a, {})
                    if isinstance(r, dict) and "error" in r:
                        raise Stop("power %s failed: %s" % (a, r["error"].get("message")))
                    if a == "off":
                        self.sleep(25)
            self.sleep(8)
            st = self.wait_ready(tmax=300, settle=False)   # a powered-on printer boots into `shutdown` for a while
            self.log("  after %s: Klippy is %s" % (what.split(" (")[0], st))
            if st == "ready":
                break
        st, msg = self.klippy_state()
        if st != "ready":
            raise Stop("Klippy is still %s after %d attempts: %s" % (st, MAX_RECOVERY_ATTEMPTS, msg.strip()[:200]))
        self.gcode("SET_IDLE_TIMEOUT TIMEOUT=14400")
        self.gcode("M140 S%d" % self.job["temps"]["bed"])

    # -- 3b. the Mainsail button ---------------------------------------------------------------------------------------------
    def request_token(self):
        """The macro's request token ("seq@stamp"); None when the macro is not installed."""
        try:
            r = self.api("GET", MACRO_PATH)
            m = (r.get("result") or {}).get("status", {}).get("gcode_macro RESCUE_REQUEST")
        except (AttributeError, TypeError):
            return None
        if not m:
            return None
        return "%s@%s" % (m.get("seq"), m.get("stamp"))

    def wait_for_request(self):
        self.step("3b. Wait for the RESCUE_REQUEST button (Mainsail)")
        base = self.request_token()
        if base is None:
            raise Stop("the RESCUE_REQUEST macro is not installed on this Klippy (config/macros/rescue_request.cfg + restart); "
                       "press nothing, or rerun without --wait-request")
        self.log("  Klippy is %s. Press RESCUE_REQUEST in Mainsail (waits %d min)." % (self.klippy_state()[0], self.request_timeout / 60))
        t0 = self.now()
        while self.now() - t0 < self.request_timeout:
            self.sleep(5)
            tok = self.request_token()
            if tok is not None and tok != base:
                self.log("  request received: %s" % tok)
                return
        raise Stop("no RESCUE_REQUEST press in %d min: nothing built, nothing moved" % (self.request_timeout / 60))

    # -- 7b. the console confirmation -----------------------------------------------------------------------------------------
    def confirm_token(self):
        """The RESCUE_CONFIRM token ("seq@stamp"); None when the macro is not installed."""
        try:
            r = self.api("GET", CONFIRM_PATH)
            m = (r.get("result") or {}).get("status", {}).get("gcode_macro RESCUE_CONFIRM")
        except (AttributeError, TypeError):
            return None
        if not m:
            return None
        return "%s@%s" % (m.get("seq"), m.get("stamp"))

    def wait_for_confirm(self):
        self.step("7b. Wait for the RESCUE_CONFIRM phrase in the Mainsail console")
        base = self.confirm_token()
        if base is None:
            raise Stop("the RESCUE_CONFIRM macro is not installed on this Klippy (config/macros/rescue_request.cfg + restart); "
                       "nothing moved")
        self.log('  In the Mainsail console type exactly: RESCUE_CONFIRM PHRASE="%s"' % PHRASE)
        self.log("  (waits %d min; a phrase typed before this line does not count: type it again)" % (self.confirm_timeout / 60))
        t0 = self.now()
        base_seq = token_seq(base)
        while self.now() - t0 < self.confirm_timeout:
            self.sleep(5)
            tok = self.confirm_token()
            if tok is None:
                continue
            seq = token_seq(tok)
            if seq < base_seq:   # Klippy restarted: the counter went back. A reset is NOT a confirmation; wait for a real press
                self.log("  RESCUE_CONFIRM was reset (%s -> %s): a restart is not a confirmation, type the phrase again" % (base, tok))
                base, base_seq = tok, seq
                continue
            if seq > base_seq:
                self.log("  confirmation received: %s" % tok)
                return
        raise Stop("no RESCUE_CONFIRM in %d min: nothing moved; the bed stays hot, the resume file stays on the printer"
                   % (self.confirm_timeout / 60))

    # -- 4. upload -----------------------------------------------------------------------------------------------------------
    def upload_resume(self):
        self.step("4. Upload the resume file (not started)")
        name = self.job["resume_file"]
        names = [f["path"] for f in self.get_json("/server/files/list?root=gcodes")]
        if name in names:
            raise Stop("%s already exists on the printer: refusing to overwrite it" % name)
        with open(os.path.join(self.dir, name), "rb") as f:
            r = self.upload(name, f.read())
        if not isinstance(r, dict) or "error" in r:
            raise Stop("upload failed: %s" % r)
        self.log("  uploaded", name)

    # -- 5. probe spot -------------------------------------------------------------------------------------------------------
    def _runner(self, spot, dry: bool, log: Callable = None):
        return self.runner_cls(self.api, self.profile, self.job, spot, margin=self.margin, allow_unverified=True,
                               dry_run=dry, sleep=self.sleep, log=log or (lambda *a: None), **self.release)

    def pick_probe_spot(self):
        self.step("5. Pick a bare-bed probe spot (head box + %g mm on every side)" % self.margin)
        cands = [self.probe_spot] if self.probe_spot else [(float(x), float(y)) for y in PROBE_Y for x in PROBE_X]
        last = None
        for spot in cands:
            try:
                self._runner(spot, True).check_probe_spot(*spot)
            except rr.RescueError as e:
                last = e
                continue
            self.probe_spot = spot
            self.log("  probe spot: nozzle X%g Y%g" % spot)
            return
        raise Stop("no probe spot clears the part with a %g mm margin (last refusal: %s). The part is too big for this margin: "
                   "rerun with --probe-spot X,Y or a smaller --margin only if you accept the risk" % (self.margin, last))

    # -- 6/7. dry run, confirmation, live run --------------------------------------------------------------------------------
    def suffered_cooling(self) -> bool:
        """The part sticks to a hot bed. If it has been off a while and the bed was cold when the run started, the part may
        have lifted off: the person has to look at it before anything moves (owner, 2026-12-07)."""
        return self.stop_age_s is not None and self.stop_age_s > 900 and (self.bed_at_capture or 0) < 40

    def wait_bed(self, tmax: float = 1200):
        bed = self.job["temps"]["bed"]
        t0 = self.now()
        while self.now() - t0 < tmax:
            t = self.get_json("/printer/objects/query?heater_bed")["status"]["heater_bed"]["temperature"]
            if t >= bed - 5:
                self.log("  bed %.1f C" % t)
                return
            self.sleep(10)
        raise Stop("the bed did not reach %s C" % bed)

    def run_runner(self, dry: bool) -> int:
        lines: List[str] = []

        def tee(*a):
            s = " ".join(str(x) for x in a)
            lines.append(s)
            self.say(s)
        rc = self._runner(self.probe_spot, dry, tee).run()
        self.save("run-%s.log" % ("dry" if dry else "live"), "\n".join(lines) + "\n")
        self.run_log.extend(("  | " + s) for s in lines[-40:])
        return rc

    def note_cold_bed(self):
        """A press of RESCUE_REQUEST is the owner's statement that the part is still attached (owner, 2026-12-08), so a cold
        bed is a note in the ticket, not a second question: the person already touched the printer to press it."""
        if not self.suffered_cooling():
            return
        bed = "unknown" if self.bed_at_capture is None else "%.1f C" % self.bed_at_capture
        self.log("  Note: the bed was %s and the stop is %d min old: the part may have come off. The press of RESCUE_REQUEST is "
                 "taken as 'I looked and it is still attached'." % (bed, self.stop_age_s / 60))

    def go(self) -> int:
        try:
            self.capture()
            self.build()
            self.recover()
            if self.wait_request:
                self.wait_for_request()
            self.upload_resume()
            self.pick_probe_spot()
            self.step("6. Look at the part, wait for the bed, then dry run (reads only)")
            self.note_cold_bed()
            self.wait_bed()
            if self.run_runner(True) != 0:
                raise Stop("the dry run refused (see run-dry.log)")
            if self.dry_only:
                self.outcome = "dry run only: passed, nothing moved"
                return 0
            self.step("7. Live run")
            self.wait_bed()   # nothing moves before the bed is back at temperature
            self.log("  Head box: owner-stated, NOT measured, + %g mm on every side (owner decision 2026-12-07)." % self.margin)
            self.log("  Stand at the printer with a finger on the emergency stop for the whole run.")
            if self.confirm_console:
                self.wait_for_confirm()
            else:
                typed = self.ask('Type "%s" to start the live run: ' % PHRASE).strip()
                if typed != PHRASE:
                    raise Stop("not confirmed (typed %r): nothing moved; the bed stays hot, the resume file stays on the printer" % typed)
            rc = self.run_runner(False)
            self.outcome = "STARTED: the print is running from the resume line" if rc == 0 else "FAILED during the live run (see run-live.log)"
            return 0 if rc == 0 else 1
        except Stop as e:
            self.outcome = "STOPPED at '%s': %s" % (self.steps[-1] if self.steps else "start", e)
            self.log("\nSTOP:", e)
            return 2
        except (KeyboardInterrupt, rr.Terminated):
            self.outcome = "INTERRUPTED at '%s'" % (self.steps[-1] if self.steps else "start")
            self.log("\nINTERRUPTED")
            return 130
        except Exception as e:   # no traceback left as the only record: the ticket must say what happened (cron has no terminal)
            self.outcome = "ERROR at '%s': %s: %s" % (self.steps[-1] if self.steps else "start", type(e).__name__, e)
            self.log("\nERROR:", type(e).__name__, e)
            self.log(traceback.format_exc())
            return 1
        finally:
            path = self.write_ticket()
            self.say("\nRun directory: %s\nTicket draft : %s (review it before posting: it is for a public repository)" % (self.dir, path))
            if self.queue_paused:
                self.say("The Moonraker job queue is still PAUSED (this run paused it so a queued job would not start on a restart): "
                         "resume it in Mainsail when you want queued jobs to run again.")

    # -- 8. ticket ----------------------------------------------------------------------------------------------------------
    def write_ticket(self) -> str:
        h, j = self.history or {}, self.job or {}
        out = ["## Print rescue run (rescue_now.py)", "",
               "Outcome: **%s**" % self.outcome, "",
               "| Item | Value |", "|---|---|",
               "| Date | %s |" % time.strftime("%Y-%m-%d %H:%M", time.localtime(self.now())),
               "| History job | status `%s`, print duration %s s |" % (h.get("status"), h.get("print_duration")),
               "| Head box | owner-stated, + %g mm margin (`--allow-unverified`) |" % self.margin,
               "| Probe spot | %s |" % (self.probe_spot,)]
        if self.stop_age_s is not None:
            bed = "unknown" if self.bed_at_capture is None else "%.1f C" % self.bed_at_capture
            out.append("| Bed at capture | %s, stop %d min old |" % (bed, self.stop_age_s / 60))
        if j:
            out += ["| Stop | line %s `%s` (exit byte %s) |" % (j["stop"]["exit_line_original"], j["stop"]["exit_line_text"], j["stop"]["exit_pos"]),
                    "| Resume | line %s `%s`, layer Z %s |" % (j["resume"]["line_original"], j["resume"]["text"], j["resume"]["layer_z"]),
                    "| Overlap | %s bytes at %s B/s |" % (j["overlap"]["bytes"], j["overlap"]["rate_bytes_per_s"]),
                    "| Part box | X %.1f-%.1f Y %.1f-%.1f top %s |" % (j["part"]["x0"], j["part"]["x1"], j["part"]["y0"], j["part"]["y1"], j["part"]["top"]),
                    "| Temps | bed %s, nozzle %s |" % (j["temps"]["bed"], j["temps"]["nozzle"])]
        out += ["", "Steps reached: " + " -> ".join(s.split(" ")[0].rstrip(".") for s in self.steps), "",
                "<details><summary>Run log</summary>", "", "```"] + self.run_log[-150:] + ["```", "", "</details>", "",
                "Evidence (logs, G-code, job.json) stays in the local run directory: it holds host data. Attach only what is needed."]
        return self.save("ticket.md", "\n".join(out) + "\n", 0o600)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rescue a stopped print in one command (finger on the emergency stop).")
    ap.add_argument("--host", help="Moonraker host[:port] (default 127.0.0.1 with --local)")
    ap.add_argument("--ssh", help="ssh alias of the printer host (for docker logs and the kernel journal); not needed with --local")
    ap.add_argument("--local", action="store_true",
                    help="run ON the printer host itself (the cron trigger): no ssh, logs and journal read locally")
    ap.add_argument("--profile", default=DEFAULT_PROFILE)
    ap.add_argument("--margin", type=float, default=DEFAULT_MARGIN, help="mm added on every side of the owner-stated head box (default 25)")
    ap.add_argument("--out-dir", help="run directory (default ~/print-rescue-runs/<date-time>)")
    ap.add_argument("--rate-bps", type=float, help="file rate in bytes/s (default: this job's average from the history)")
    ap.add_argument("--exit-pos", type=int, help="byte offset of the stop when the log has none (power cut): last virtual_sdcard.file_position")
    ap.add_argument("--original", help="name on the printer of the FIRST G-code, when the job that stopped was itself a resume file")
    ap.add_argument("--probe-spot", help="nozzle X,Y of the probe stroke (default: the first candidate the guard accepts)")
    ap.add_argument("--release-heat", type=float, default=150.0, help="nozzle C for the slow release lift before moving (0 disables)")
    ap.add_argument("--release-lift", type=float, default=1.0, help="mm of the slow first lift that breaks the nozzle-part bond")
    ap.add_argument("--release-dwell", type=float, default=8.0, help="seconds at the release temperature before that lift")
    ap.add_argument("--wait-request", action="store_true",
                    help="after Klippy is ready, wait for a RESCUE_REQUEST press in Mainsail before building and running")
    ap.add_argument("--request-timeout", type=float, default=1800.0, help="seconds to wait for that press (default 30 min)")
    ap.add_argument("--confirm-console", action="store_true",
                    help="ask for the phrase in the Mainsail console (RESCUE_CONFIRM ...) instead of on the terminal")
    ap.add_argument("--confirm-timeout", type=float, default=900.0, help="seconds to wait for that phrase (default 15 min)")
    ap.add_argument("--dry-run-only", action="store_true", help="stop after the dry run (still captures, restarts Klippy if needed, heats the bed and uploads)")
    a = ap.parse_args(argv)
    if a.margin < 10:
        print("REFUSED: --margin below 10 mm is not allowed on the owner-stated head box", file=sys.stderr)
        return 2
    if a.local:
        a.host = a.host or "127.0.0.1"
    elif not (a.host and a.ssh):
        print("REFUSED: --host and --ssh are required (or --local on the printer host)", file=sys.stderr)
        return 2
    try:
        profile = mp.load_profile(a.profile)
        spot = tuple(float(v) for v in a.probe_spot.split(",")) if a.probe_spot else None
        if spot is not None and len(spot) != 2:
            raise ValueError("--probe-spot needs X,Y")
    except (OSError, ValueError, mp.ProfileError) as e:
        print("REFUSED:", e, file=sys.stderr)
        return 2
    out = a.out_dir or os.path.join(os.path.expanduser("~"), "print-rescue-runs", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out, mode=0o700, exist_ok=True)
    signal.signal(signal.SIGTERM, rr.on_sigterm)
    r = Rescue(rr.http_api(a.host), http_get_bytes(a.host), http_upload(a.host),
               local_runner() if a.local else ssh_runner(a.ssh), out, profile,
               margin=a.margin, rate_bps=a.rate_bps, exit_pos=a.exit_pos, original=a.original, probe_spot=spot,
               dry_run_only=a.dry_run_only, release_heat=a.release_heat, release_lift=a.release_lift,
               release_dwell=a.release_dwell, wait_request=a.wait_request, request_timeout=a.request_timeout,
               confirm_console=a.confirm_console, confirm_timeout=a.confirm_timeout, interactive=sys.stdin.isatty())
    return r.go()


if __name__ == "__main__":
    sys.exit(main())
